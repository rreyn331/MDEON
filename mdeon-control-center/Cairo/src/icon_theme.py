"""
Icon engine using the active GTK icon theme, with XDG file-search fallbacks.
"""

import subprocess
import shutil
import ctypes
from pathlib import Path
import logging
import os
import sys

import cairo

import gi
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk

logger = logging.getLogger("icon_theme")

HAVE_RSVG = False
try:
    import gi
    gi.require_version('Rsvg', '2.0')
    from gi.repository import Rsvg
    HAVE_RSVG = True
except Exception:
    pass

HAVE_PIL = False
try:
    from PIL import Image
    import io as pil_io
    HAVE_PIL = True
except Exception:
    pass

HAVE_GDK_PIXBUF = False
try:
    gdk_pixbuf = ctypes.cdll.LoadLibrary("libgdk-pixbuf-2.0.so.0")
    gdk_pixbuf.gdk_pixbuf_new_from_file_at_scale.restype = ctypes.c_void_p
    gdk_pixbuf.gdk_pixbuf_new_from_file_at_scale.argtypes = [
        ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p
    ]
    gdk_pixbuf.gdk_pixbuf_get_pixels.restype = ctypes.c_void_p
    gdk_pixbuf.gdk_pixbuf_get_pixels.argtypes = [ctypes.c_void_p]
    gdk_pixbuf.gdk_pixbuf_get_rowstride.restype = ctypes.c_int
    gdk_pixbuf.gdk_pixbuf_get_rowstride.argtypes = [ctypes.c_void_p]
    gdk_pixbuf.gdk_pixbuf_get_n_channels.restype = ctypes.c_int
    gdk_pixbuf.gdk_pixbuf_get_n_channels.argtypes = [ctypes.c_void_p]
    gdk_pixbuf.gdk_pixbuf_get_width.restype = ctypes.c_int
    gdk_pixbuf.gdk_pixbuf_get_width.argtypes = [ctypes.c_void_p]
    gdk_pixbuf.gdk_pixbuf_get_height.restype = ctypes.c_int
    gdk_pixbuf.gdk_pixbuf_get_height.argtypes = [ctypes.c_void_p]

    gobject = ctypes.cdll.LoadLibrary("libgobject-2.0.so.0")
    gobject.g_object_unref.argtypes = [ctypes.c_void_p]
    HAVE_GDK_PIXBUF = True
except Exception:
    pass

class XdgIconTheme:
    BASE_DIRS = [
        Path.home() / ".local/share/icons",
        Path.home() / ".icons",
        Path("/usr/local/share/icons"),
        Path("/usr/share/icons"),
        Path("/usr/share/pixmaps"),
    ]
    EXTENSIONS = [".png", ".svg", ".xpm", ".svgz"]
    DESKTOP_APP_DIRS = [
        Path.home() / ".local/share/applications",
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
    ]

    def __init__(self, target_size=48):
        self.target_size = target_size
        self.cache = {}
        display = Gdk.Display.get_default()
        self.gtk_icon_theme = (
            Gtk.IconTheme.get_for_display(display) if display is not None else None
        )

    def get_cairo_surface(self, icon_names, is_dir=False):
        """Simple lookup (used by sidebar and grid items)."""
        return self._resolve_surface(icon_names)

    def get_surface_for_desktop_item(self, icon_names, desktop_file_path=None, exec_command=None):
        surf = self._resolve_surface(icon_names)
        if surf:
            return surf

        desktop_path = desktop_file_path
        if not desktop_path and exec_command:
            desktop_path = self._find_desktop_file_by_exec(exec_command)

        if desktop_path:
            try:
                with open(desktop_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if line.startswith("Icon="):
                            icon_value = line.split("=", 1)[1].strip()
                            if icon_value:
                                surf = self._resolve_surface([icon_value])
                                if surf:
                                    return surf
            except Exception as e:
                logger.debug(f"Could not read .desktop: {e}")

        return None

    def _resolve_surface(self, icon_names):
        if isinstance(icon_names, str):
            icon_names = [icon_names]
        
        expanded = []
        for name in icon_names:
            if not name:
                continue
            expanded.append(name)
            # If a clean name was passed, also check if there's a desktop file matching it
            if not name.endswith(".desktop"):
                expanded.append(f"{name}.desktop")

        cache_key = tuple(expanded)
        if cache_key in self.cache:
            return self.cache[cache_key]

        surf = None
        path = None
        for name in expanded:
            path = self._find_icon_path(name)
            if path:
                break
        if path:
            surf = self._load_surface_from_file(path)

        self.cache[cache_key] = surf
        return surf

    def _find_icon_path(self, name):
        if not name:
            return None

        return self._theme_icon_path(name) or self._manually_find_icon([name])

    def _find_desktop_file_by_exec(self, exec_command):
        if not exec_command:
            return None
        for dir in self.DESKTOP_APP_DIRS:
            if not dir.is_dir():
                continue
            for desktop_file in dir.glob("*.desktop"):
                try:
                    content = desktop_file.read_text(encoding="utf-8", errors="ignore")
                    for line in content.splitlines():
                        if line.strip().startswith("Exec="):
                            exec_value = line.split("=", 1)[1].strip()
                            exec_base = exec_value.split("%")[0].strip().split()[0]
                            if exec_command in exec_base or exec_base in exec_command:
                                return str(desktop_file)
                except Exception:
                    continue
        return None

    def _find_desktop_file_by_id(self, desktop_id):
        if not desktop_id:
            return None
        if not desktop_id.endswith(".desktop"):
            desktop_id += ".desktop"
        for dir in self.DESKTOP_APP_DIRS:
            candidate = dir / desktop_id
            if candidate.is_file():
                return str(candidate)
        return None

    def _manually_find_icon(self, icon_names):
        for name in icon_names:
            if not name:
                continue

            if name.startswith("/") and Path(name).is_file():
                return name

            # If it's a .desktop ID or filename, parse its Icon= key directly
            desktop_path = None
            if name.endswith(".desktop") or "." in name and not any(name.endswith(ext) for ext in self.EXTENSIONS):
                desktop_path = self._find_desktop_file_by_id(name)
                if not desktop_path and Path(name).is_file():
                    desktop_path = name

            if desktop_path:
                try:
                    with open(desktop_path, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if line.startswith("Icon="):
                                icon_val = line.split("=", 1)[1].strip()
                                if icon_val and icon_val != name:
                                    themed_path = self._theme_icon_path(icon_val)
                                    if themed_path:
                                        return themed_path
                                    res = self._manually_find_icon([icon_val])
                                    if res:
                                        return res
                except Exception:
                    pass

            base = name.split(".")[0]

            for base_dir in self.BASE_DIRS:
                if not base_dir.is_dir():
                    continue
                for theme_name in ["hicolor", "gnome", "Adwaita", "breeze", "elementary", "Papirus", "ubuntu-mono-dark"]:
                    theme_dir = base_dir / theme_name
                    if not theme_dir.is_dir():
                        continue
                    for size_dir in [
                        f"{self.target_size}x{self.target_size}",
                        "scalable",
                        f"{self.target_size*2}x{self.target_size*2}",
                        "48x48",
                        "32x32",
                        ""
                    ]:
                        for ext in self.EXTENSIONS:
                            for cat in ["apps", "categories", "devices", "mimetypes", "places", "status"]:
                                cand = theme_dir / size_dir / cat / f"{base}{ext}"
                                if cand.is_file():
                                    return str(cand)
                    for ext in self.EXTENSIONS:
                        cand = theme_dir / f"{base}{ext}"
                        if cand.is_file():
                            return str(cand)

            for ext in self.EXTENSIONS:
                cand = Path("/usr/share/pixmaps") / f"{base}{ext}"
                if cand.is_file():
                    return str(cand)

        return None

    def _theme_icon_path(self, name):
        if not self.gtk_icon_theme or not name or not self.gtk_icon_theme.has_icon(name):
            return None

        paintable = self.gtk_icon_theme.lookup_icon(
            name,
            [],
            self.target_size,
            1,
            Gtk.TextDirection.NONE,
            Gtk.IconLookupFlags(0),
        )
        icon_file = paintable.get_file()
        return icon_file.get_path() if icon_file else None

    def _load_surface_from_file(self, path):
        if not path:
            return None

        if path.endswith((".svg", ".svgz")) and HAVE_RSVG:
            try:
                handle = Rsvg.Handle.new_from_file(path)
                surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.target_size, self.target_size)
                cr = cairo.Context(surf)
                dim = handle.get_dimensions()
                if dim.width > 0 and dim.height > 0:
                    cr.scale(self.target_size / dim.width, self.target_size / dim.height)
                handle.render_cairo(cr)
                return surf
            except Exception as e:
                logger.debug(f"RSVG error: {e}")

        try:
            img = cairo.ImageSurface.create_from_png(path)
            w, h = img.get_width(), img.get_height()
            if w == self.target_size and h == self.target_size:
                return img
            scaled = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.target_size, self.target_size)
            cr = cairo.Context(scaled)
            cr.scale(self.target_size / w, self.target_size / h)
            cr.set_source_surface(img, 0, 0)
            cr.paint()
            return scaled
        except Exception:
            pass

        if HAVE_GDK_PIXBUF:
            try:
                pb = gdk_pixbuf.gdk_pixbuf_new_from_file_at_scale(
                    path.encode("utf-8"), self.target_size, self.target_size, True, None
                )
                if pb:
                    w = gdk_pixbuf.gdk_pixbuf_get_width(pb)
                    h = gdk_pixbuf.gdk_pixbuf_get_height(pb)
                    stride = gdk_pixbuf.gdk_pixbuf_get_rowstride(pb)
                    n_ch = gdk_pixbuf.gdk_pixbuf_get_n_channels(pb)
                    pixels_ptr = gdk_pixbuf.gdk_pixbuf_get_pixels(pb)
                    raw = ctypes.string_at(pixels_ptr, stride * h)
                    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
                    dst = surf.get_data()
                    for y in range(h):
                        src_row = raw[y * stride : y * stride + w * 4]
                        dst[y * surf.get_stride() : y * surf.get_stride() + w * 4] = src_row
                    surf.mark_dirty()
                    gobject.g_object_unref(pb)
                    if w != self.target_size or h != self.target_size:
                        scaled = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.target_size, self.target_size)
                        cr = cairo.Context(scaled)
                        cr.scale(self.target_size / w, self.target_size / h)
                        cr.set_source_surface(surf, 0, 0)
                        cr.paint()
                        return scaled
                    return surf
            except Exception as e:
                logger.debug(f"GdkPixbuf: {e}")

        if HAVE_PIL:
            try:
                im = Image.open(path).convert("RGBA")
                buf = pil_io.BytesIO()
                im.save(buf, format="PNG")
                buf.seek(0)
                img = cairo.ImageSurface.create_from_png(buf)
                w, h = img.get_width(), img.get_height()
                if w == self.target_size and h == self.target_size:
                    return img
                scaled = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.target_size, self.target_size)
                cr = cairo.Context(scaled)
                cr.scale(self.target_size / w, self.target_size / h)
                cr.set_source_surface(img, 0, 0)
                cr.paint()
                return scaled
            except Exception as e:
                logger.debug(f"Pillow: {e}")

        return None