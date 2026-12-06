"""Cairo window support using native X11 and Wayland protocols."""

import ctypes
import mmap
import os
import select
import tempfile

import cairo


KEY_BACKSPACE = 0xFF08
KEY_TAB = 0xFF09
KEY_RETURN = 0xFF0D
KEY_ESCAPE = 0xFF1B
KEY_HOME = 0xFF50
KEY_LEFT = 0xFF51
KEY_UP = 0xFF52
KEY_RIGHT = 0xFF53
KEY_DOWN = 0xFF54
KEY_END = 0xFF57
KEY_DELETE = 0xFFFF
KEY_PAGE_UP = 0xFF55
KEY_PAGE_DOWN = 0xFF56

_X11 = None
_XKBCOMMON = None
_LIBC = None


def _xkbcommon():
    global _XKBCOMMON
    if _XKBCOMMON is None:
        try:
            lib = ctypes.CDLL("libxkbcommon.so.0")
        except OSError as exc:
            raise RuntimeError("libxkbcommon is required for keyboard input") from exc
        lib.xkb_keysym_to_utf32.argtypes = [ctypes.c_uint32]
        lib.xkb_keysym_to_utf32.restype = ctypes.c_uint32
        lib.xkb_context_new.argtypes = [ctypes.c_int]
        lib.xkb_context_new.restype = ctypes.c_void_p
        lib.xkb_context_unref.argtypes = [ctypes.c_void_p]
        lib.xkb_keymap_new_from_string.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int
        ]
        lib.xkb_keymap_new_from_string.restype = ctypes.c_void_p
        lib.xkb_keymap_unref.argtypes = [ctypes.c_void_p]
        lib.xkb_state_new.argtypes = [ctypes.c_void_p]
        lib.xkb_state_new.restype = ctypes.c_void_p
        lib.xkb_state_unref.argtypes = [ctypes.c_void_p]
        lib.xkb_state_key_get_one_sym.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.xkb_state_key_get_one_sym.restype = ctypes.c_uint32
        lib.xkb_state_key_get_utf32.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.xkb_state_key_get_utf32.restype = ctypes.c_uint32
        lib.xkb_state_update_mask.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32
        ]
        lib.xkb_state_mod_name_is_active.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
        ]
        lib.xkb_state_mod_name_is_active.restype = ctypes.c_int
        _XKBCOMMON = lib
    return _XKBCOMMON


def _key_text(codepoint):
    if not codepoint or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        return ""
    return chr(codepoint)


class TextBuffer:
    def __init__(self, text="", multiline=False):
        self.text = text
        self.cursor = len(text)
        self.anchor = self.cursor
        self.multiline = multiline

    def set_text(self, text):
        self.text = text
        self.cursor = len(text)
        self.anchor = self.cursor

    def place_cursor(self, x, y, origin_x, baseline_y, line_height, first_line=0, font_size=12):
        lines = self.text.split("\n")
        row = max(0, int((y - (baseline_y - 14)) / line_height))
        line_index = min(first_line + row, len(lines) - 1)
        line = lines[line_index]
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
        context = cairo.Context(surface)
        context.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        context.set_font_size(font_size)
        target_x = max(0, x - origin_x)
        column = len(line)
        advance = 0
        for index in range(len(line)):
            char_advance = context.text_extents(line[index]).x_advance
            if target_x < advance + char_advance / 2:
                column = index
                break
            advance += char_advance
        self.cursor = sum(len(previous) + 1 for previous in lines[:line_index]) + column
        self.anchor = self.cursor

    def draw_cursor(self, context, x, baseline_y, line_height, first_line=0, font_size=12):
        lines = self.text.split("\n")
        before = self.text[:self.cursor]
        line_index = before.count("\n")
        visible_line = line_index - first_line
        if not 0 <= visible_line < len(lines):
            return
        column = self.cursor - (before.rfind("\n") + 1)
        context.save()
        context.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        context.set_font_size(font_size)
        cursor_x = x + context.text_extents(lines[line_index][:column]).x_advance
        cursor_y = baseline_y + visible_line * line_height
        context.set_source_rgb(0.12, 0.36, 0.66)
        context.set_line_width(1)
        context.move_to(cursor_x, cursor_y - font_size)
        context.line_to(cursor_x, cursor_y + 3)
        context.stroke()
        context.restore()

    def _selection(self):
        return min(self.cursor, self.anchor), max(self.cursor, self.anchor)

    def _replace_selection(self, value):
        start, end = self._selection()
        self.text = self.text[:start] + value + self.text[end:]
        self.cursor = start + len(value)
        self.anchor = self.cursor

    def handle_key(self, keysym, text, modifiers=0):
        if modifiers & 4 and text.lower() == "a":
            self.anchor = 0
            self.cursor = len(self.text)
            return True
        start, end = self._selection()
        if keysym == KEY_LEFT:
            if start != end:
                self.cursor = start
            else:
                self.cursor = max(0, self.cursor - 1)
            self.anchor = self.cursor
        elif keysym == KEY_RIGHT:
            if start != end:
                self.cursor = end
            else:
                self.cursor = min(len(self.text), self.cursor + 1)
            self.anchor = self.cursor
        elif keysym in (KEY_UP, KEY_DOWN, KEY_PAGE_UP, KEY_PAGE_DOWN):
            line_start = self.text.rfind("\n", 0, self.cursor) + 1
            column = self.cursor - line_start
            line_end = self.text.find("\n", self.cursor)
            if line_end < 0:
                line_end = len(self.text)
            direction = -1 if keysym in (KEY_UP, KEY_PAGE_UP) else 1
            steps = 10 if keysym in (KEY_PAGE_UP, KEY_PAGE_DOWN) else 1
            target = self.cursor
            for _ in range(steps):
                if direction < 0:
                    previous_end = max(0, line_start - 1)
                    previous_start = self.text.rfind("\n", 0, previous_end) + 1
                    target = min(previous_start + column, previous_end)
                    line_start, line_end = previous_start, previous_end
                elif line_end < len(self.text):
                    next_start = line_end + 1
                    next_end = self.text.find("\n", next_start)
                    if next_end < 0:
                        next_end = len(self.text)
                    target = min(next_start + column, next_end)
                    line_start, line_end = next_start, next_end
                else:
                    break
            self.cursor = target
            self.anchor = target
        elif keysym == KEY_HOME:
            self.cursor = self.text.rfind("\n", 0, self.cursor) + 1
            self.anchor = self.cursor
        elif keysym == KEY_END:
            newline = self.text.find("\n", self.cursor)
            self.cursor = len(self.text) if newline < 0 else newline
            self.anchor = self.cursor
        elif keysym == KEY_BACKSPACE:
            if start != end:
                self._replace_selection("")
            elif self.cursor:
                self.anchor = self.cursor - 1
                self._replace_selection("")
        elif keysym == KEY_DELETE:
            if start != end:
                self._replace_selection("")
            elif self.cursor < len(self.text):
                self.anchor = self.cursor + 1
                self._replace_selection("")
        elif keysym == KEY_RETURN:
            if self.multiline:
                self._replace_selection("\n")
            return True
        elif keysym == KEY_TAB:
            if self.multiline:
                self._replace_selection("\t")
            return True
        elif text and not (modifiers & 4) and text.isprintable():
            self._replace_selection(text)
        else:
            return False
        return True


def draw_text(context, x, y, value, size=14, color=(0.12, 0.13, 0.15), bold=False):
    context.select_font_face(
        "Sans", cairo.FONT_SLANT_NORMAL,
        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL,
    )
    context.set_font_size(size)
    context.set_source_rgb(*color)
    context.move_to(x, y)
    context.show_text(str(value))


def draw_button(context, x, y, width, height, label, active=False, disabled=False):
    if disabled:
        background, foreground = (0.90, 0.91, 0.92), (0.52, 0.53, 0.55)
    elif active:
        background, foreground = (0.20, 0.40, 0.62), (1.0, 1.0, 1.0)
    else:
        background, foreground = (0.88, 0.90, 0.92), (0.12, 0.13, 0.15)
    context.rectangle(x, y, width, height)
    context.set_source_rgb(*background)
    context.fill()
    context.set_line_width(1)
    context.set_source_rgb(0.65, 0.67, 0.69)
    context.rectangle(x + 0.5, y + 0.5, width - 1, height - 1)
    context.stroke()
    context.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
    context.set_font_size(13)
    extents = context.text_extents(label)
    text_x = x + max(8, (width - extents.width) / 2)
    text_y = y + (height + extents.height) / 2
    context.set_source_rgb(*foreground)
    context.move_to(text_x, text_y)
    context.show_text(label)


def scrollbar_thumb(track_y, track_height, total, visible, offset):
    if total <= visible or track_height <= 0:
        return None
    thumb_height = min(track_height, max(20, track_height * visible / total))
    travel = track_height - thumb_height
    max_offset = total - visible
    thumb_y = track_y + travel * min(max(offset, 0), max_offset) / max_offset
    return thumb_y, thumb_height


def draw_scrollbar(context, x, track_y, width, track_height, total, visible, offset):
    thumb = scrollbar_thumb(track_y, track_height, total, visible, offset)
    if thumb is None:
        return
    context.rectangle(x, track_y, width, track_height)
    context.set_source_rgb(0.94, 0.95, 0.96)
    context.fill()
    thumb_y, thumb_height = thumb
    context.rectangle(x + 2, thumb_y, max(1, width - 4), thumb_height)
    context.set_source_rgb(0.55, 0.59, 0.63)
    context.fill()


def scrollbar_offset_at(pointer_y, track_y, track_height, total, visible, grab_offset):
    thumb = scrollbar_thumb(track_y, track_height, total, visible, 0)
    if thumb is None:
        return 0
    _thumb_y, thumb_height = thumb
    travel = track_height - thumb_height
    if travel <= 0:
        return 0
    thumb_y = min(
        max(pointer_y - grab_offset, track_y),
        track_y + travel,
    )
    return round((thumb_y - track_y) * (total - visible) / travel)


def _load_x11():
    global _X11
    if _X11 is None:
        try:
            lib = ctypes.CDLL("libX11.so.6")
        except OSError as exc:
            raise RuntimeError("libX11.so.6 is required for X11 windows") from exc
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
        lib.XDefaultScreen.restype = ctypes.c_int
        lib.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XRootWindow.restype = ctypes.c_ulong
        lib.XDefaultVisual.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XDefaultVisual.restype = ctypes.c_void_p
        lib.XDefaultDepth.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XDefaultDepth.restype = ctypes.c_int
        lib.XCreateGC.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p
        ]
        lib.XCreateGC.restype = ctypes.c_void_p
        lib.XFreeGC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.XCreateImage.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
            ctypes.c_int, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.c_int, ctypes.c_int
        ]
        lib.XCreateImage.restype = ctypes.c_void_p
        lib.XPutImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint
        ]
        lib.XDestroyImage.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.restype = ctypes.c_int
        lib.XFlush.argtypes = [ctypes.c_void_p]
        _X11 = lib
    return _X11


def _libc():
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None)
        _LIBC.malloc.argtypes = [ctypes.c_size_t]
        _LIBC.malloc.restype = ctypes.c_void_p
        _LIBC.free.argtypes = [ctypes.c_void_p]
    return _LIBC


class _Canvas:
    def __init__(self, app, width, height):
        self.app = app
        self.resize(width, height)

    def resize(self, width, height):
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.width, self.height)

    def draw(self, damage=None):
        self.surface.flush()
        context = cairo.Context(self.surface)
        if damage is not None:
            context.rectangle(*damage)
            context.clip()
        self.app.draw(context, self.width, self.height)
        self.surface.flush()
        return bytes(self.surface.get_data())


def _damage_regions(damage, width, height):
    if damage is None or damage is True:
        return [(0, 0, width, height)]
    if damage is False:
        return []
    if isinstance(damage, tuple) and len(damage) == 4:
        regions = [damage]
    else:
        regions = damage
    clipped = []
    for x, y, region_width, region_height in regions:
        left, top = max(0, int(x)), max(0, int(y))
        right = min(width, int(x + region_width))
        bottom = min(height, int(y + region_height))
        if right > left and bottom > top:
            clipped.append((left, top, right - left, bottom - top))
    return clipped


def run_window(app_class, title, width, height):
    """Run an application class implementing draw and pointer/key handlers."""
    app = app_class(width, height)
    if os.environ.get("WAYLAND_DISPLAY"):
        return _run_wayland(app, title, width, height)
    if os.environ.get("DISPLAY"):
        return _run_x11(app, title, width, height)
    raise RuntimeError("No graphical display found ($WAYLAND_DISPLAY or $DISPLAY)")


def _run_x11(app, title, width, height):
    from Xlib import X, display

    xdisplay = display.Display()
    screen = xdisplay.screen()
    visual_obj = next(
        (
            visual
            for depth_info in screen.allowed_depths
            for visual in depth_info.visuals
            if visual.visual_id == screen.root_visual
        ),
        None,
    )
    if visual_obj is None:
        xdisplay.close()
        raise RuntimeError("Could not find the X11 root visual")

    window = screen.root.create_window(
        0, 0, width, height, 0, screen.root_depth, X.InputOutput,
        visual_obj.visual_id,
        background_pixel=screen.black_pixel,
        event_mask=(
            X.ExposureMask | X.ButtonPressMask | X.ButtonReleaseMask
            | X.PointerMotionMask | X.KeyPressMask | X.StructureNotifyMask
        ),
    )
    window.set_wm_name(title)
    wm_delete = xdisplay.intern_atom("WM_DELETE_WINDOW")
    window.set_wm_protocols([wm_delete])
    window.set_wm_class(title.lower().replace(" ", "-"), title.lower().replace(" ", "-"))
    window.map()
    xdisplay.flush()

    native = _load_x11()
    native_display = native.XOpenDisplay(os.environ.get("DISPLAY", "").encode() or None)
    if not native_display:
        xdisplay.close()
        raise RuntimeError("Could not open the X11 display for Cairo rendering")
    screen_number = native.XDefaultScreen(native_display)
    visual = native.XDefaultVisual(native_display, screen_number)
    depth = native.XDefaultDepth(native_display, screen_number)
    gc = native.XCreateGC(native_display, ctypes.c_ulong(window.id), 0, None)
    if not gc:
        native.XCloseDisplay(native_display)
        xdisplay.close()
        raise RuntimeError("Could not create an X11 graphics context")

    canvas = _Canvas(app, width, height)
    image = None
    image_width = 0
    image_height = 0
    image_data = None

    def paint(damage=None):
        nonlocal image, image_width, image_height, image_data
        regions = _damage_regions(damage, canvas.width, canvas.height)
        if not regions:
            return
        needed = canvas.width * canvas.height * 4
        if image is None or (canvas.width, canvas.height) != (image_width, image_height):
            if image:
                native.XDestroyImage(image)
                image = None
            image_data = _libc().malloc(needed)
            if not image_data:
                image = None
                raise MemoryError("Could not allocate the X11 Cairo image")
            image = native.XCreateImage(
                native_display, visual, depth, 2, 0, image_data,
                canvas.width, canvas.height, 32, canvas.width * 4
            )
            if not image:
                _libc().free(image_data)
                image_data = None
                raise RuntimeError("XCreateImage failed")
            image_width, image_height = canvas.width, canvas.height
        for x, y, region_width, region_height in regions:
            data = canvas.draw((x, y, region_width, region_height))
            if (x, y, region_width, region_height) == (0, 0, canvas.width, canvas.height):
                ctypes.memmove(image_data, data, needed)
            else:
                row_bytes = region_width * 4
                for row in range(y, y + region_height):
                    offset = (row * canvas.width + x) * 4
                    ctypes.memmove(image_data + offset, data[offset:offset + row_bytes], row_bytes)
            native.XPutImage(
                native_display, window.id, gc, image, x, y, x, y,
                region_width, region_height
            )
        native.XFlush(native_display)

    def close():
        if image:
            native.XDestroyImage(image)
        native.XFreeGC(native_display, gc)
        native.XCloseDisplay(native_display)
        xdisplay.close()

    try:
        xkb = _xkbcommon()
        paint()
        if getattr(app, "close_requested", False):
            return 0
        while True:
            if not select.select([xdisplay.fileno()], [], [], 0.1)[0]:
                continue
            event = xdisplay.next_event()
            redraw = False
            if event.type == X.Expose:
                redraw = (event.x, event.y, event.width, event.height)
            elif event.type == X.ConfigureNotify:
                if event.width != canvas.width or event.height != canvas.height:
                    canvas.resize(event.width, event.height)
                    if hasattr(app, "resize"):
                        app.resize(event.width, event.height)
                    redraw = True
            elif event.type == X.ButtonPress:
                if event.detail in (4, 5):
                    if hasattr(app, "handle_scroll"):
                        result = app.handle_scroll(
                            -1 if event.detail == 4 else 1,
                            event.event_x,
                            event.event_y,
                        )
                        redraw = True if result is None else result
                    else:
                        redraw = True
                else:
                    result = app.handle_click(event.event_x, event.event_y, event.detail)
                    redraw = True if result is None else result
            elif event.type == X.ButtonRelease:
                if hasattr(app, "handle_button_release"):
                    result = app.handle_button_release(event.detail)
                    redraw = True if result is None else result
                else:
                    redraw = True
            elif event.type == X.MotionNotify:
                if hasattr(app, "handle_motion"):
                    result = app.handle_motion(event.event_x, event.event_y)
                    redraw = True if result is None else result
                else:
                    redraw = True
            elif event.type == X.KeyPress:
                shift = bool(event.state & X.ShiftMask)
                caps = bool(event.state & X.LockMask)
                keysym = xdisplay.keycode_to_keysym(event.detail, int(shift ^ caps))
                text = _key_text(xkb.xkb_keysym_to_utf32(keysym))
                modifiers = (1 if shift else 0) | (4 if event.state & X.ControlMask else 0)
                result = app.handle_key(keysym, text, modifiers)
                redraw = True if result is None else result
            elif event.type == X.ClientMessage:
                if event.client_type == xdisplay.intern_atom("WM_PROTOCOLS"):
                    if event.data[1][0] == wm_delete:
                        return 0
            if redraw:
                paint(None if redraw is True else redraw)
                if getattr(app, "close_requested", False):
                    return 0
    finally:
        close()


def _run_wayland(app, title, width, height):
    try:
        from pywayland.client import Display
        try:
            from pywayland.protocols.wayland import WlCompositor, WlSeat, WlShm
            from pywayland.protocols.xdg_shell import XdgWmBase
        except ImportError:
            from pywayland.protocol.wayland import WlCompositor, WlSeat, WlShm
            from pywayland.protocol.xdg_shell import XdgWmBase
    except ImportError as exc:
        raise RuntimeError("pywayland is required for native Wayland windows") from exc

    xkb = _xkbcommon()
    xkb_context = xkb.xkb_context_new(0)
    if not xkb_context:
        raise RuntimeError("Could not create the XKB context")

    wl_display = Display()
    wl_display.connect()
    registry = wl_display.get_registry()
    state = {
        "compositor": None,
        "shm": None,
        "seat": None,
        "wm_base": None,
        "pointer": None,
        "keyboard": None,
        "xkb_keymap": None,
        "xkb_state": None,
        "modifiers": 0,
        "pointer_pos": [0, 0],
        "closed": False,
    }

    def on_global(reg, name, interface, version):
        if interface == "wl_compositor":
            state["compositor"] = reg.bind(name, WlCompositor, min(version, 4))
        elif interface == "wl_shm":
            state["shm"] = reg.bind(name, WlShm, 1)
        elif interface == "wl_seat":
            state["seat"] = reg.bind(name, WlSeat, min(version, 7))
        elif interface == "xdg_wm_base":
            state["wm_base"] = reg.bind(name, XdgWmBase, min(version, XdgWmBase.version))

    registry.dispatcher["global"] = on_global
    wl_display.roundtrip()
    if not all(state[name] for name in ("compositor", "shm", "seat", "wm_base")):
        wl_display.disconnect()
        xkb.xkb_context_unref(xkb_context)
        raise RuntimeError("Wayland compositor lacks required xdg-shell globals")

    surface = state["compositor"].create_surface()
    xdg_surface = state["wm_base"].get_xdg_surface(surface)
    toplevel = xdg_surface.get_toplevel()
    toplevel.set_title(title)
    toplevel.set_app_id(title.lower().replace(" ", "-"))
    toplevel.set_min_size(width, height)
    toplevel.set_max_size(width, height)

    fd = -1
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("mdeon-cairo-window", os.MFD_CLOEXEC)
    else:
        fd, path = tempfile.mkstemp(prefix="mdeon-cairo-")
        os.unlink(path)
    stride = width * 4
    size = stride * height
    os.ftruncate(fd, size)
    mapping = mmap.mmap(fd, size, access=mmap.ACCESS_WRITE)
    pool = state["shm"].create_pool(fd, size)
    buffer = pool.create_buffer(0, width, height, stride, 1)
    buffer_ready = [True]
    draw_pending = [False]
    pending_full = [False]
    pending_regions = [[]]
    configured = [False]
    canvas = _Canvas(app, width, height)

    def render(damage=None):
        if getattr(app, "close_requested", False):
            state["closed"] = True
            return
        if not configured[0]:
            return
        regions = _damage_regions(damage, width, height)
        if not regions:
            return
        if not buffer_ready[0]:
            draw_pending[0] = True
            if damage is None or damage is True:
                pending_full[0] = True
                pending_regions[0].clear()
            elif not pending_full[0]:
                pending_regions[0].extend(regions)
            return
        for region in regions:
            x, y, region_width, region_height = region
            data = canvas.draw(region)
            row_bytes = region_width * 4
            for row in range(y, y + region_height):
                offset = (row * width + x) * 4
                mapping.seek(offset)
                mapping.write(data[offset:offset + row_bytes])
        mapping.flush()
        surface.attach(buffer, 0, 0)
        for region in regions:
            surface.damage(*region)
        surface.commit()
        wl_display.flush()
        buffer_ready[0] = False
        draw_pending[0] = False
        pending_full[0] = False
        pending_regions[0].clear()

    def on_release(_buffer):
        buffer_ready[0] = True
        if draw_pending[0]:
            render(None if pending_full[0] else pending_regions[0])

    buffer.dispatcher["release"] = on_release

    def on_configure(_xdg_surface, serial):
        xdg_surface.ack_configure(serial)
        if not configured[0]:
            configured[0] = True
            render()

    def on_wm_ping(_wm_base, serial):
        state["wm_base"].pong(serial)
        wl_display.flush()

    def on_close(_toplevel):
        state["closed"] = True

    xdg_surface.dispatcher["configure"] = on_configure
    state["wm_base"].dispatcher["ping"] = on_wm_ping
    toplevel.dispatcher["close"] = on_close

    def on_pointer_enter(_pointer, _serial, _surface, sx, sy):
        state["pointer_pos"][:] = [int(sx), int(sy)]

    def on_pointer_motion(_pointer, _time, sx, sy):
        state["pointer_pos"][:] = [int(sx), int(sy)]
        if hasattr(app, "handle_motion"):
            result = app.handle_motion(*state["pointer_pos"])
            render(None if result is None else result)

    def on_pointer_button(_pointer, _serial, _time, button, button_state):
        if button_state != 1:
            if hasattr(app, "handle_button_release"):
                result = app.handle_button_release(button)
                render(None if result is None else result)
            return
        mapped = {272: 1, 273: 3, 274: 2}.get(button)
        if mapped is not None:
            result = app.handle_click(*state["pointer_pos"], mapped)
            render(None if result is None else result)

    def on_pointer_axis(_pointer, _time, axis, value):
        if axis == 0 and hasattr(app, "handle_scroll"):
            result = app.handle_scroll(
                1 if value > 0 else -1,
                *state["pointer_pos"],
            )
            render(None if result is None else result)

    def on_keymap(_keyboard, format_value, keymap_fd, keymap_size):
        try:
            if format_value != 1:
                return
            with mmap.mmap(keymap_fd, keymap_size, access=mmap.ACCESS_READ) as keymap_file:
                keymap_text = keymap_file.read()
            keymap = xkb.xkb_keymap_new_from_string(xkb_context, keymap_text, 1, 0)
            if not keymap:
                raise RuntimeError("Could not load the compositor XKB keymap")
            key_state = xkb.xkb_state_new(keymap)
            if not key_state:
                xkb.xkb_keymap_unref(keymap)
                raise RuntimeError("Could not create the XKB keyboard state")
            if state["xkb_state"]:
                xkb.xkb_state_unref(state["xkb_state"])
            if state["xkb_keymap"]:
                xkb.xkb_keymap_unref(state["xkb_keymap"])
            state["xkb_keymap"] = keymap
            state["xkb_state"] = key_state
        finally:
            os.close(keymap_fd)

    def on_keyboard_modifiers(_keyboard, _serial, depressed, latched, locked, group):
        if state["xkb_state"]:
            xkb.xkb_state_update_mask(
                state["xkb_state"], depressed, latched, locked, 0, 0, group
            )
            mods = 0
            if xkb.xkb_state_mod_name_is_active(state["xkb_state"], b"Shift", 1):
                mods |= 1
            if xkb.xkb_state_mod_name_is_active(state["xkb_state"], b"Control", 1):
                mods |= 4
            state["modifiers"] = mods

    def on_keyboard_key(_keyboard, _serial, _time, key, key_state):
        if key_state != 1 or not state["xkb_state"]:
            return
        keycode = key + 8
        keysym = xkb.xkb_state_key_get_one_sym(state["xkb_state"], keycode)
        text = _key_text(xkb.xkb_state_key_get_utf32(state["xkb_state"], keycode))
        app.handle_key(keysym, text, state["modifiers"])
        render()

    def on_capabilities(_seat, capabilities):
        if capabilities & 1 and state["pointer"] is None:
            pointer = state["seat"].get_pointer()
            pointer.dispatcher["enter"] = on_pointer_enter
            pointer.dispatcher["motion"] = on_pointer_motion
            pointer.dispatcher["button"] = on_pointer_button
            pointer.dispatcher["axis"] = on_pointer_axis
            state["pointer"] = pointer
        elif not capabilities & 1 and state["pointer"] is not None:
            state["pointer"].release()
            state["pointer"] = None
        if capabilities & 2 and state["keyboard"] is None:
            keyboard = state["seat"].get_keyboard()
            keyboard.dispatcher["keymap"] = on_keymap
            keyboard.dispatcher["modifiers"] = on_keyboard_modifiers
            keyboard.dispatcher["key"] = on_keyboard_key
            state["keyboard"] = keyboard
        elif not capabilities & 2 and state["keyboard"] is not None:
            state["keyboard"].release()
            state["keyboard"] = None

    state["seat"].dispatcher["capabilities"] = on_capabilities
    on_capabilities(state["seat"], 3)
    surface.commit()
    wl_display.flush()

    try:
        while not state["closed"]:
            if select.select([wl_display.get_fd()], [], [], 0.1)[0]:
                wl_display.dispatch(block=True)
    finally:
        if state["pointer"]:
            state["pointer"].release()
        if state["keyboard"]:
            state["keyboard"].release()
        toplevel.destroy()
        xdg_surface.destroy()
        surface.destroy()
        buffer.destroy()
        pool.destroy()
        wl_display.flush()
        wl_display.disconnect()
        mapping.close()
        os.close(fd)
        if state["xkb_state"]:
            xkb.xkb_state_unref(state["xkb_state"])
        if state["xkb_keymap"]:
            xkb.xkb_keymap_unref(state["xkb_keymap"])
        xkb.xkb_context_unref(xkb_context)
    return 0
