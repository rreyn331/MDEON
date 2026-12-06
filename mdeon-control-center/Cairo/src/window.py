"""
Pure Cairo + Xlib control center window.
- Smooth scrollbar dragging
- Smaller wheel steps
- Fixed GTK icon theme initialization (via icon_theme.py)
- Includes visual search box and robust icon lookups
"""

import subprocess
import math
import ctypes
import os
from pathlib import Path

import cairo
import Xlib.display
import Xlib.X
import Xlib.XK
import Xlib.Xutil

from catalog import get_items
from launcher import launch
from icon_theme import XdgIconTheme


def get_window_backend(environment=None):
    """Choose a native Wayland window for Wayland sessions, otherwise X11."""
    environment = os.environ if environment is None else environment
    session_type = environment.get("XDG_SESSION_TYPE", "").strip().casefold()
    if session_type == "wayland":
        return "gtk"
    if session_type != "x11" and environment.get("WAYLAND_DISPLAY") and not environment.get("DISPLAY"):
        return "gtk"
    return "x11"


def _ordered_match_score(text, query):
    if not text or not query:
        return 0

    positions = []
    start = 0
    for character in query:
        position = text.find(character, start)
        if position == -1:
            return 0
        positions.append(position)
        start = position + 1

    span = positions[-1] - positions[0]
    gaps = span - (len(query) - 1)
    return 60 + max(0, 20 - positions[0]) + max(0, 20 - gaps)


# ----------------------------------------------------------------------
# libX11 ctypes bindings
# ----------------------------------------------------------------------
_x11 = None
try:
    _x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
except OSError:
    try:
        _x11 = ctypes.cdll.LoadLibrary("libX11.so")
    except OSError:
        raise RuntimeError("Cannot load libX11")

if _x11:
    _x11.XOpenDisplay.restype = ctypes.c_void_p
    _x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    _x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

    _x11.XDefaultVisual.restype = ctypes.c_void_p
    _x11.XDefaultVisual.argtypes = [ctypes.c_void_p, ctypes.c_int]

    _x11.XCreateGC.restype = ctypes.c_void_p
    _x11.XCreateGC.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    _x11.XFreeGC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

    _x11.XCreateImage.restype = ctypes.c_void_p
    _x11.XCreateImage.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
        ctypes.c_int, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int,
    ]
    _x11.XPutImage.restype = ctypes.c_int
    _x11.XPutImage.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint, ctypes.c_uint,
    ]
    _x11.XFlush.argtypes = [ctypes.c_void_p]
    _x11.XDestroyImage.argtypes = [ctypes.c_void_p]

class ControlCenterWindow:
    def __init__(self, backend="x11"):
        self.categories = get_items()
        self.selected_category = 0
        self.search_query = ""
        self.scroll_offset = 0
        self.max_scroll = 0
        self.backend = backend

        self.sidebar_width = 200
        self.item_padding = 10
        self.item_width = 140
        self.item_height = 130

        # Scrollbar dragging state
        self.scrollbar_dragging = False
        self.drag_start_y = 0
        self.drag_start_offset = 0

        self.width = 800
        self.height = 500

        self.display_obj = None
        self.window = None
        self.xdisplay = None
        self.gc = None
        self._ximage = None
        self._ximage_buf = None
        self.gtk_area = None

        if self.backend == "x11":
            self._init_x11_window()

        self.surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.width, self.height)
        self.ctx = cairo.Context(self.surface)
        if self.backend == "x11":
            self._update_ximage()

        # ----- Icon engine -----
        self.icon_theme = XdgIconTheme(target_size=64)

        self.running = True

    def _init_x11_window(self):
        self.display_obj = Xlib.display.Display()
        self.screen = self.display_obj.screen()
        self.root = self.screen.root

        root_visual_id = self.screen.root_visual
        self._visual_obj = None
        for depth_obj in self.screen.allowed_depths:
            for visual in depth_obj.visuals:
                if visual.visual_id == root_visual_id:
                    self._visual_obj = visual
                    break
            if self._visual_obj:
                break
        if self._visual_obj is None:
            raise RuntimeError("Cannot find root visual object")

        self.depth = self.screen.root_depth
        self.window = self.root.create_window(
            0, 0, self.width, self.height, 0,
            self.depth,
            Xlib.X.InputOutput,
            self._visual_obj.visual_id,
            background_pixel=self.screen.black_pixel,
            event_mask=(
                Xlib.X.ExposureMask |
                Xlib.X.ButtonPressMask |
                Xlib.X.ButtonReleaseMask |
                Xlib.X.PointerMotionMask |
                Xlib.X.KeyPressMask |
                Xlib.X.StructureNotifyMask
            ),
        )
        self.window.set_wm_name("MDEON Control Center")
        self.window.set_wm_protocols([self.display_obj.intern_atom("WM_DELETE_WINDOW")])
        self.window.map()

        self.xdisplay = _x11.XOpenDisplay(None)
        screen_number = self.display_obj.get_default_screen()
        self.visual_ptr = _x11.XDefaultVisual(self.xdisplay, screen_number)
        self.gc = _x11.XCreateGC(self.xdisplay, ctypes.c_ulong(self.window.id), 0, None)

    def _update_ximage(self):
        if self._ximage is not None:
            _x11.XDestroyImage(self._ximage)
            self._ximage = None
        w = self.surface.get_width()
        h = self.surface.get_height()
        stride = self.surface.get_stride()
        buf = memoryview(self.surface.get_data())
        self._ximage_buf = (ctypes.c_char * (stride * h)).from_buffer(buf)
        self._ximage = _x11.XCreateImage(
            self.xdisplay, self.visual_ptr, ctypes.c_uint(self.depth),
            Xlib.X.ZPixmap, 0, self._ximage_buf,
            ctypes.c_uint(w), ctypes.c_uint(h), 32, stride
        )

    def cleanup_native_resources(self):
        if hasattr(self, '_ximage') and self._ximage is not None:
            _x11.XDestroyImage(self._ximage)
            self._ximage = None
        if hasattr(self, 'gc') and self.gc is not None:
            _x11.XFreeGC(self.xdisplay, self.gc)
            self.gc = None
        if hasattr(self, 'xdisplay') and self.xdisplay is not None:
            _x11.XCloseDisplay(self.xdisplay)
            self.xdisplay = None

    def __del__(self):
        self.cleanup_native_resources()

    # ------------------------------------------------------------------
    # Drawing
    # ------------------------------------------------------------------
    def redraw(self):
        self._draw_ui()
        if self.backend == "x11":
            self._put_image()
        elif self.gtk_area is not None:
            self.gtk_area.queue_draw()

    def _draw_ui(self):
        cr = self.ctx
        w, h = self.surface.get_width(), self.surface.get_height()

        # Background
        cr.set_source_rgb(0.92, 0.92, 0.92)
        cr.paint()

        # Sidebar
        cr.rectangle(0, 0, self.sidebar_width, h)
        cr.set_source_rgb(0.88, 0.88, 0.88)
        cr.fill()

        y = 10
        for i, cat in enumerate(self.categories):
            if i == self.selected_category:
                cr.set_source_rgb(0.75, 0.82, 0.9)
                cr.rectangle(0, y, self.sidebar_width, 40)
                cr.fill()
            self._draw_sidebar_item(cr, cat, y)
            y += 42

        # Main area background
        cr.rectangle(self.sidebar_width, 0, w - self.sidebar_width, h)
        cr.set_source_rgb(1, 1, 1)
        cr.fill()

        # --- Draw Search Box ---
        search_box_x = self.sidebar_width + 20
        search_box_y = 15
        search_box_w = w - self.sidebar_width - 40
        search_box_h = 32

        cr.rectangle(search_box_x, search_box_y, search_box_w, search_box_h)
        cr.set_source_rgb(0.95, 0.95, 0.95)
        cr.fill_preserve()
        cr.set_source_rgb(0.7, 0.7, 0.7)
        cr.set_line_width(1)
        cr.stroke()

        cr.set_source_rgb(0.3, 0.3, 0.3)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13)
        
        display_text = self.search_query if self.search_query else "Type to search..."
        if not self.search_query:
            cr.set_source_rgb(0.6, 0.6, 0.6)
        cr.move_to(search_box_x + 10, search_box_y + 21)
        cr.show_text(display_text)
        # -----------------------

        items = self._get_search_results() if self.search_query else (
            self.categories[self.selected_category]["items"]
            if 0 <= self.selected_category < len(self.categories) else []
        )

        x_start = self.sidebar_width + 20
        y_start = 65 - self.scroll_offset
        avail = w - self.sidebar_width - 20
        cols = max(1, avail // (self.item_width + self.item_padding))

        for idx, item in enumerate(items):
            col = idx % cols
            row = idx // cols
            x = x_start + col * (self.item_width + self.item_padding)
            y = y_start + row * (self.item_height + self.item_padding)
            if y + self.item_height > 0 and y < h:
                self._draw_grid_item(cr, item, x, y)

        total = len(items)
        self.max_scroll = max(0, math.ceil(total / cols) * (self.item_height + self.item_padding) - (h - 50))

        # Scrollbar
        if self.max_scroll > 0:
            bar_h = max(30, h * h / (h + self.max_scroll))
            bar_y = self.scroll_offset * h / (h + self.max_scroll)
            cr.rectangle(w - 10, bar_y, 6, bar_h)
            cr.set_source_rgba(0, 0, 0, 0.3)
            cr.fill()

    def _draw_sidebar_item(self, cr, cat, y):
        icon_names = [cat.get("icon"), "preferences-system", "applications-other"]
        icon_surf = self.icon_theme.get_cairo_surface([n for n in icon_names if n])
        
        if icon_surf:
            cr.save()
            cr.translate(8, y + 8)
            cr.scale(24 / icon_surf.get_width(), 24 / icon_surf.get_height())
            cr.set_source_surface(icon_surf, 0, 0)
            cr.paint()
            cr.restore()
        else:
            cx, cy = 20, y + 20
            cr.arc(cx, cy, 12, 0, 2 * math.pi)
            cr.set_source_rgb(0.5, 0.5, 0.5)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(12)
            ext = cr.text_extents(cat["name"][0].upper())
            cr.move_to(cx - ext.width / 2, cy + ext.height / 2)
            cr.show_text(cat["name"][0].upper())

        cr.set_source_rgb(0, 0, 0)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(13)
        cr.move_to(40, y + 28)
        cr.show_text(cat["name"])

    def _draw_grid_item(self, cr, item, x, y):
        cr.rectangle(x, y, self.item_width, self.item_height)
        cr.set_source_rgb(0.97, 0.97, 0.97)
        cr.fill_preserve()
        cr.set_source_rgb(0.7, 0.7, 0.7)
        cr.set_line_width(1)
        cr.stroke()

        raw_icon = item.get("icon")
        command = item.get("command")
        
        search_names = []
        if raw_icon and raw_icon not in ["applications-system", "applications-other", "emblem-system", "application-default-icon"]:
            search_names.append(raw_icon)
            
        icon_surf = self.icon_theme.get_surface_for_desktop_item(
            search_names, 
            desktop_file_path=command if command and command.endswith(".desktop") else None,
            exec_command=command
        )

        if icon_surf:
            cr.save()
            cr.translate(x + (self.item_width - 64) / 2, y + 10)
            iw, ih = icon_surf.get_width(), icon_surf.get_height()
            if iw != 64 or ih != 64:
                cr.scale(64 / iw, 64 / ih)
            cr.set_source_surface(icon_surf, 0, 0)
            cr.paint()
            cr.restore()
        else:
            cx, cy = x + self.item_width // 2, y + 10 + 32
            cr.arc(cx, cy, 32, 0, 2 * math.pi)
            cr.set_source_rgb(0.6, 0.6, 0.6)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(24)
            name_str = item["name"] if item.get("name") else "?"
            ext = cr.text_extents(name_str[0].upper())
            cr.move_to(cx - ext.width / 2, cy + ext.height / 2)
            cr.show_text(name_str[0].upper())

        cr.set_source_rgb(0, 0, 0)
        cr.set_font_size(11)
        lines = self._wrap_text(cr, item["name"], self.item_width - 10)
        text_y = y + 80
        for line in lines[:2]:
            ext = cr.text_extents(line)
            cr.move_to(x + (self.item_width - ext.width) / 2, text_y)
            cr.show_text(line)
            text_y += 14

    def _wrap_text(self, cr, text, max_w):
        words = text.split()
        lines = []
        cur = ""
        for w in words:
            test = f"{cur} {w}".strip()
            if cr.text_extents(test).width <= max_w:
                cur = test
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines

    def _put_image(self):
        _x11.XPutImage(
            self.xdisplay, ctypes.c_ulong(self.window.id), self.gc, self._ximage,
            0, 0, 0, 0,
            ctypes.c_uint(self.surface.get_width()),
            ctypes.c_uint(self.surface.get_height()),
        )
        _x11.XFlush(self.xdisplay)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def run(self):
        self.redraw()
        while self.running:
            try:
                event = self.display_obj.next_event()
            except Xlib.error.ConnectionClosedError:
                break

            if event.type == Xlib.X.Expose:
                self.redraw()
            elif event.type == Xlib.X.ConfigureNotify:
                old_w, old_h = self.width, self.height
                self.width = event.width
                self.height = event.height
                if self.width != old_w or self.height != old_h:
                    self.surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.width, self.height)
                    self.ctx = cairo.Context(self.surface)
                    self._update_ximage()
                    self.redraw()
            elif event.type == Xlib.X.ButtonPress:
                self._on_button_press(event.event_x, event.event_y, event.detail)
            elif event.type == Xlib.X.ButtonRelease:
                self._on_button_release(event.event_x, event.event_y, event.detail)
            elif event.type == Xlib.X.MotionNotify:
                self._on_motion(event.event_x, event.event_y)
            elif event.type == Xlib.X.KeyPress:
                self._on_key(event)
            elif event.type == Xlib.X.ClientMessage:
                if event.client_type == self.display_obj.intern_atom("WM_PROTOCOLS"):
                    if event.data.data32[0] == self.display_obj.intern_atom("WM_DELETE_WINDOW"):
                        self.running = False
                        break

        self.cleanup_native_resources()
        self.display_obj.close()

    @classmethod
    def run_gtk(cls):
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        application = Gtk.Application(application_id="io.mdeon.ControlCenter")

        def on_activate(app):
            window = Gtk.ApplicationWindow(application=app)
            control_center = cls(backend="gtk")
            window.set_title("MDEON Control Center")
            window.set_default_size(control_center.width, control_center.height)

            area = Gtk.DrawingArea()
            area.set_content_width(control_center.width)
            area.set_content_height(control_center.height)
            area.set_size_request(600, 400)
            area.set_focusable(True)
            control_center.gtk_area = area

            def draw(_area, context, width, height):
                if (control_center.width, control_center.height) != (width, height):
                    control_center.width = width
                    control_center.height = height
                    control_center.surface = cairo.ImageSurface(
                        cairo.FORMAT_ARGB32, width, height
                    )
                    control_center.ctx = cairo.Context(control_center.surface)
                control_center._draw_ui()
                context.set_source_surface(control_center.surface, 0, 0)
                context.paint()

            area.set_draw_func(draw)

            click = Gtk.GestureClick.new()

            def on_pressed(gesture, _count, x, y):
                control_center.pointer = (x, y)
                area.grab_focus()
                control_center._on_button_press(
                    x, y, gesture.get_current_button()
                )

            def on_released(gesture, _count, x, y):
                control_center._on_button_release(
                    x, y, gesture.get_current_button()
                )

            click.connect("pressed", on_pressed)
            click.connect("released", on_released)
            area.add_controller(click)

            motion = Gtk.EventControllerMotion.new()

            def on_motion(_controller, x, y):
                control_center.pointer = (x, y)
                control_center._on_motion(x, y)

            motion.connect("motion", on_motion)
            area.add_controller(motion)

            scroll = Gtk.EventControllerScroll.new(
                Gtk.EventControllerScrollFlags.VERTICAL
            )

            def on_scroll(_controller, _dx, dy):
                x, y = getattr(control_center, "pointer", (0, 0))
                control_center._on_button_press(x, y, 5 if dy > 0 else 4)
                return True

            scroll.connect("scroll", on_scroll)
            area.add_controller(scroll)

            keys = Gtk.EventControllerKey.new()

            def on_key(_controller, keyval, _keycode, modifiers):
                blocked = (
                    Gdk.ModifierType.CONTROL_MASK
                    | Gdk.ModifierType.ALT_MASK
                    | Gdk.ModifierType.SUPER_MASK
                )
                text = ""
                if not modifiers & blocked:
                    codepoint = Gdk.keyval_to_unicode(keyval)
                    if codepoint:
                        candidate = chr(codepoint)
                        if candidate.isprintable():
                            text = candidate
                control_center._handle_key(keyval, text)
                return True

            keys.connect("key-pressed", on_key)
            area.add_controller(keys)

            window.set_child(area)
            window.present()
            area.grab_focus()
            control_center.redraw()

        application.connect("activate", on_activate)
        application.run([])

    def _on_button_press(self, x, y, detail):
        x, y = int(x), int(y)
        w, h = self.width, self.height

        if detail in (4, 5):
            delta = -40 if detail == 4 else 40
            self.scroll_offset = max(0, min(self.max_scroll, self.scroll_offset + delta))
            self.redraw()
            return

        if x >= w - 10 and self.max_scroll > 0:
            bar_h = max(30, h * h / (h + self.max_scroll))
            bar_y = self.scroll_offset * h / (h + self.max_scroll)
            if bar_y <= y <= bar_y + bar_h:
                self.scrollbar_dragging = True
                self.drag_start_y = y
                self.drag_start_offset = self.scroll_offset
            else:
                target = int(y * (h + self.max_scroll) / h) - h // 2
                self.scroll_offset = max(0, min(self.max_scroll, target))
            self.redraw()
            return

        if x <= self.sidebar_width:
            idx = (y - 10) // 42
            if 0 <= idx < len(self.categories):
                self.selected_category = idx
                self.search_query = ""
                self.scroll_offset = 0
                self.redraw()
            return

        items = self._get_search_results() if self.search_query else (
            self.categories[self.selected_category]["items"]
            if 0 <= self.selected_category < len(self.categories) else []
        )

        x_start = self.sidebar_width + 20
        y_start = 65 - self.scroll_offset
        avail = w - self.sidebar_width - 20
        cols = max(1, avail // (self.item_width + self.item_padding))

        rel_x = x - x_start
        rel_y = y - y_start
        if rel_x < 0 or rel_y < 0:
            return

        col = int(rel_x // (self.item_width + self.item_padding))
        row = int(rel_y // (self.item_height + self.item_padding))
        idx = row * cols + col

        if 0 <= idx < len(items):
            item_col = idx % cols
            item_row = idx // cols
            item_x = x_start + item_col * (self.item_width + self.item_padding)
            item_y = y_start + item_row * (self.item_height + self.item_padding)

            if item_x <= x <= item_x + self.item_width and item_y <= y <= item_y + self.item_height:
                launch(items[idx]["command"])

    def _on_button_release(self, x, y, detail):
        x, y = int(x), int(y)
        if self.scrollbar_dragging:
            self.scrollbar_dragging = False
            self.redraw()

    def _on_motion(self, x, y):
        x, y = int(x), int(y)
        if self.scrollbar_dragging:
            h = self.height
            if self.max_scroll > 0:
                delta_y = y - self.drag_start_y
                self.scroll_offset = max(
                    0,
                    min(self.max_scroll,
                        int(self.drag_start_offset + delta_y * (h + self.max_scroll) / h))
                )
                self.redraw()

    def _on_key(self, event):
        keysym = self.display_obj.keycode_to_keysym(event.detail, 0)
        char = Xlib.XK.keysym_to_string(keysym)
        self._handle_key(keysym, char if char and len(char) == 1 else "")

    def _handle_key(self, keysym, char=""):
        if keysym == Xlib.XK.XK_Escape:
            self.search_query = ""
            self.scroll_offset = 0
        elif keysym == Xlib.XK.XK_BackSpace:
            self.search_query = self.search_query[:-1]
            self.scroll_offset = 0
        elif keysym in (Xlib.XK.XK_Return, Xlib.XK.XK_KP_Enter):
            if self.search_query:
                res = self._get_search_results()
                if res:
                    launch(res[0]["command"])
                    return
        elif keysym == Xlib.XK.XK_Up:
            self.scroll_offset = max(0, self.scroll_offset - 40)
        elif keysym == Xlib.XK.XK_Down:
            self.scroll_offset = min(self.max_scroll, self.scroll_offset + 40)
        else:
            if char and len(char) == 1:
                self.search_query += char
                self.scroll_offset = 0
        self.redraw()

    def _get_search_results(self):
        scored_results = []
        seen = set()
        query_terms = self.search_query.strip().casefold().split()
        if not query_terms:
            results = []
            for category in self.categories:
                for item in category["items"]:
                    command = item["command"].casefold()
                    if command not in seen:
                        seen.add(command)
                        results.append(item)
            return results

        for cat in self.categories:
            for item in cat["items"]:
                cmd = item["command"].casefold()
                if cmd in seen:
                    continue

                name = item["name"].casefold()
                description = (item.get("description") or item.get("comment") or "").casefold()
                executable = (item.get("executable") or "").casefold()
                categories = (item.get("search_categories") or cat["name"]).casefold()
                searchable = " ".join((name, description, executable, categories, cmd))

                score = 0
                for term in query_terms:
                    if name == term:
                        score += 120
                    elif name.startswith(term):
                        score += 80
                    elif term in name:
                        score += 50
                    else:
                        score += _ordered_match_score(name, term)
                    if term in description:
                        score += 12
                    if term in executable:
                        score += 10
                    if term in categories:
                        score += 8
                    if term in searchable:
                        score += 5

                if score > 0:
                    seen.add(cmd)
                    scored_results.append((score, name, item))

        scored_results.sort(key=lambda result: (-result[0], result[1]))
        return [item for _, _, item in scored_results]