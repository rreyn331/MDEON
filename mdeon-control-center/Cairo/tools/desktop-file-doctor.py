#!/usr/bin/env python3
import os, re, shlex, shutil, stat, subprocess, tempfile
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path

from cairo_native import (
    KEY_DOWN,
    KEY_END,
    KEY_ESCAPE,
    KEY_HOME,
    KEY_PAGE_DOWN,
    KEY_PAGE_UP,
    KEY_TAB,
    KEY_UP,
    TextBuffer,
    draw_button,
    draw_scrollbar,
    draw_text,
    scrollbar_offset_at,
    scrollbar_thumb,
    run_window,
)

VALID_EXEC_FIELD_CODES = set("%fFuUdDnNickvm")
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "desktop-file-doctor"
EXCLUDES_FILE = CONFIG_DIR / "excluded-directories.txt"
MAX_DESKTOP_FILE_BYTES = 2 * 1024 * 1024
PKEXEC_ALLOWED_ROOTS = [Path("/usr/share/applications").resolve(), Path("/usr/local/share/applications").resolve()]
IGNORED_ABSOLUTE_EXEC_PATHS = {"/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom"}

@dataclass
class CheckMessage:
    severity: str
    text: str

@dataclass
class DesktopCheckResult:
    path: Path
    status: str
    messages: list

def normalize_path(path):
    return Path(os.path.expandvars(os.path.expanduser(str(path)))).resolve(strict=False)

def path_is_inside(path: Path, directory: Path):
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False

def path_is_excluded(path: Path, exclude_dirs):
    path = normalize_path(path)
    for excluded in exclude_dirs:
        excluded = normalize_path(excluded)
        if path == excluded or path_is_inside(path, excluded):
            return True
    return False

def load_exclude_dirs():
    if not EXCLUDES_FILE.exists():
        return []
    dirs = []
    try:
        for line in EXCLUDES_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                dirs.append(normalize_path(line))
    except Exception:
        return []
    return dirs

def save_exclude_dirs(dirs):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except Exception:
        pass
    text = "\n".join(str(normalize_path(d)) for d in dirs)
    if text:
        text += "\n"
    EXCLUDES_FILE.write_text(text, encoding="utf-8")
    os.chmod(EXCLUDES_FILE, 0o600)

def read_text_file(path: Path):
    try:
        size = path.stat().st_size
    except Exception:
        size = 0
    if size > MAX_DESKTOP_FILE_BYTES:
        raise RuntimeError(f"File is too large to treat as a desktop file: {size} bytes")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")

def add_msg(messages, severity, text):
    messages.append(CheckMessage(severity, text))

def desktop_dirs():
    home = Path.home()
    xdg_home = Path(os.environ.get("XDG_DATA_HOME", home / ".local/share"))
    dirs = [xdg_home / "applications", home / ".local/share/applications", home / "Desktop"]
    for item in os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":"):
        if item:
            dirs.append(Path(item) / "applications")
    dirs += [Path("/usr/share/applications"), Path("/usr/local/share/applications")]
    seen, out = set(), []
    for d in dirs:
        if not d.exists():
            continue
        try:
            r = d.resolve()
        except Exception:
            r = d
        if r not in seen:
            seen.add(r)
            out.append(d)
    return out

def find_desktop_files(exclude_dirs=None):
    exclude_dirs = exclude_dirs or []
    files = []
    for d in desktop_dirs():
        d = normalize_path(d)
        if path_is_excluded(d, exclude_dirs):
            continue
        try:
            for root, dirnames, filenames in os.walk(d, onerror=lambda e: None, followlinks=False):
                root_path = Path(root)
                dirnames[:] = [x for x in dirnames if not path_is_excluded(root_path / x, exclude_dirs)]
                for fn in filenames:
                    if fn.endswith(".desktop"):
                        p = root_path / fn
                        if not path_is_excluded(p, exclude_dirs):
                            files.append(p)
        except PermissionError:
            pass
    return sorted(set(files), key=lambda p: str(p).lower())

def parse_desktop_text(text: str):
    messages, groups, cur, seen_group = [], {}, None, False
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if lineno == 1 and line.startswith("#!"):
            add_msg(messages, "info", "Leading shebang was found and tolerated.")
            continue
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1].strip()
            seen_group = True
            if cur not in groups:
                groups[cur] = {}
            else:
                add_msg(messages, "warning", f"Duplicate group [{cur}] at line {lineno}.")
            continue
        if not seen_group:
            add_msg(messages, "warning", f"Text before first group at line {lineno}: {raw}")
            continue
        if "=" not in raw:
            add_msg(messages, "warning", f"Invalid line {lineno}: {raw}")
            continue
        if cur is None:
            add_msg(messages, "error", f"Key outside any group at line {lineno}.")
            continue
        k, v = raw.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            add_msg(messages, "warning", f"Empty key at line {lineno}.")
            continue
        if k in groups[cur]:
            add_msg(messages, "warning", f"Duplicate key {k} in [{cur}] at line {lineno}.")
        groups[cur][k] = v
    return groups, messages

def has_localized_key(group, key):
    return key in group or any(k.startswith(key + "[") for k in group)

def strip_exec_field_codes(exec_line, messages):
    for m in re.finditer(r"%(.)", exec_line):
        if m.group(1) not in VALID_EXEC_FIELD_CODES:
            add_msg(messages, "warning", f"Unknown desktop Exec field code %{m.group(1)}.")
    return re.sub(r"%(?:%|[fFuUdDnNickvm])", "", exec_line)

def command_exists(command):
    if not command or command.startswith("~"):
        return False, None
    if "/" in command:
        p = Path(command)
        return p.exists() and os.access(p, os.X_OK), str(p)
    f = shutil.which(command)
    return (True, f) if f else (False, None)

def unwrap_env_command(tokens):
    if not tokens:
        return None
    if os.path.basename(tokens[0]) != "env":
        return tokens[0]
    i = 1
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            i += 1
            break
        if t.startswith("-"):
            i += 2 if t in ("-u", "--unset") else 1
            continue
        if "=" in t and not t.startswith("="):
            i += 1
            continue
        break
    return tokens[i] if i < len(tokens) else tokens[0]

def validate_appimage_references(exec_line, tokens, messages):
    cands = [t for t in tokens if ".appimage" in t.lower()]
    cands += [m.group(1) for m in re.finditer(r"(/[^\s'\";]{1,500}\.AppImage)", exec_line, re.I)]
    for c in sorted(set(x.strip() for x in cands)):
        if not c.startswith("/"):
            add_msg(messages, "warning", f"AppImage reference is not an absolute path: {c}")
            continue
        p = Path(c)
        if not p.exists():
            add_msg(messages, "error", f"AppImage does not exist: {c}")
        elif not os.access(p, os.X_OK):
            add_msg(messages, "warning", f"AppImage exists but is not executable: {c}")

def validate_absolute_paths_in_exec(exec_line, messages):
    cands = set()
    for m in re.finditer(r"(?<![\w.-])(/[A-Za-z0-9._~+%:@,/=-]{1,500})", exec_line):
        c = m.group(1).rstrip(".,;:)")
        if c and c != "/" and not c.startswith("//") and c not in IGNORED_ABSOLUTE_EXEC_PATHS:
            cands.add(c)
    for c in sorted(cands):
        p = Path(c)
        if not p.exists():
            add_msg(messages, "error", f"Referenced absolute path does not exist: {c}")
        elif p.is_file() and not os.access(p, os.X_OK):
            add_msg(messages, "warning", f"Referenced absolute file exists but is not executable: {c}")

def validate_suspicious_shell_fragments(exec_line, messages):
    if re.search(r'command\s+-v\s+["\']term["\']', exec_line):
        add_msg(messages, "warning", 'Suspicious shell snippet: command -v "term" probably should be command -v "$term".')
    if re.search(r'exec\s+["\']term["\']', exec_line):
        add_msg(messages, "warning", 'Suspicious shell snippet: exec "term" probably should be exec "$term".')

def validate_exec(exec_line, path, messages):
    if not exec_line.strip():
        add_msg(messages, "error", "Exec is empty.")
        return
    cleaned = strip_exec_field_codes(exec_line, messages)
    try:
        tokens = shlex.split(cleaned, posix=True)
    except ValueError as e:
        add_msg(messages, "error", f"Exec has invalid quoting: {e}")
        return
    if not tokens:
        add_msg(messages, "error", "Exec does not contain a command.")
        return
    cmd = unwrap_env_command(tokens)
    if not cmd:
        add_msg(messages, "error", "Could not determine command in Exec.")
        return
    ok, resolved = command_exists(cmd)
    add_msg(messages, "info" if ok else "error", f"Executable resolved: {resolved}" if ok else f"Executable was not found or is not executable: {cmd}")
    if os.path.basename(cmd) in ("sh", "bash", "dash", "zsh", "fish"):
        add_msg(messages, "info", "Shell Exec command detected. Absolute paths inside the shell snippet are checked, but this is not a full shell parser.")
    validate_appimage_references(exec_line, tokens, messages)
    validate_absolute_paths_in_exec(exec_line, messages)
    validate_suspicious_shell_fragments(exec_line, messages)

def icon_known(icon_name, desktop_path, icon_theme):
    if not icon_name:
        return True
    if icon_name.startswith("/") or "/" in icon_name:
        return Path(icon_name).exists()
    for ext in ("", ".png", ".svg", ".xpm", ".ico"):
        if (desktop_path.parent / f"{icon_name}{ext}").exists():
            return True
    if icon_theme:
        try:
            if icon_theme.has_icon(icon_name) or icon_theme.has_icon(Path(icon_name).stem):
                return True
        except Exception:
            pass
    available_icons = installed_icon_names()
    if icon_name in available_icons or Path(icon_name).stem in available_icons:
        return True
    for ext in ("", ".png", ".svg", ".xpm", ".ico"):
        if (Path("/usr/share/pixmaps") / f"{icon_name}{ext}").exists():
            return True
    return False

@lru_cache(maxsize=1)
def installed_icon_names():
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    roots = (
        Path.home() / ".icons",
        data_home / "icons",
        Path("/usr/local/share/icons"),
        Path("/usr/share/icons"),
    )
    names = set()
    for root in roots:
        if not root.is_dir():
            continue
        for _directory, _subdirs, filenames in os.walk(root, followlinks=False):
            for filename in filenames:
                path = Path(filename)
                if path.suffix.lower() in ("", ".png", ".svg", ".xpm", ".ico"):
                    names.add(path.stem if path.suffix else path.name)
    return frozenset(names)

def validate_desktop_text(path, text, icon_theme=None):
    groups, messages = parse_desktop_text(text)
    if "Desktop Entry" not in groups:
        add_msg(messages, "error", "Missing [Desktop Entry] group.")
        return finalize_result(path, messages)
    e = groups["Desktop Entry"]
    if not has_localized_key(e, "Name"):
        add_msg(messages, "error", "Missing Name key.")
    typ = e.get("Type", "").strip()
    if not typ:
        add_msg(messages, "error", "Missing Type key.")
    elif typ not in ("Application", "Link", "Directory"):
        add_msg(messages, "warning", f"Unusual Type value: {typ}")
    if typ == "Application":
        if "Exec" not in e and e.get("DBusActivatable", "").lower() != "true":
            add_msg(messages, "error", "Application desktop file is missing Exec.")
        elif "Exec" in e:
            validate_exec(e["Exec"], path, messages)
        if "Terminal" in e and e["Terminal"].lower() not in ("true", "false"):
            add_msg(messages, "warning", "Terminal should be true or false.")
    elif typ == "Link" and "URL" not in e:
        add_msg(messages, "error", "Link desktop file is missing URL.")
    if "Icon" in e and e["Icon"].strip() and not icon_known(e["Icon"].strip(), path, icon_theme):
        add_msg(messages, "warning", f"Icon was not found in current theme or as a file: {e['Icon'].strip()}")
    if "Categories" in e and e["Categories"].strip() and not e["Categories"].strip().endswith(";"):
        add_msg(messages, "warning", "Categories usually should end with a semicolon.")
    if "Actions" in e:
        for a in [x for x in e["Actions"].split(";") if x]:
            gname = f"Desktop Action {a}"
            if gname not in groups:
                add_msg(messages, "warning", f"Action listed but group is missing: [{gname}]")
            else:
                g = groups[gname]
                if not has_localized_key(g, "Name"):
                    add_msg(messages, "warning", f"{gname} is missing Name.")
                if "Exec" not in g:
                    add_msg(messages, "warning", f"{gname} is missing Exec.")
                else:
                    validate_exec(g["Exec"], path, messages)
    return finalize_result(path, messages)

def validate_desktop_file(path, icon_theme=None):
    try:
        return validate_desktop_text(path, read_text_file(path), icon_theme)
    except Exception as e:
        m = []
        add_msg(m, "error", f"Could not read file: {e}")
        return finalize_result(path, m)

def finalize_result(path, messages):
    return DesktopCheckResult(path, "ERROR" if any(m.severity == "error" for m in messages) else "WARN" if any(m.severity == "warning" for m in messages) else "OK", messages)

def result_summary(result):
    lines = [f"File: {result.path}", f"Status: {result.status}", ""]
    lines += [f"{m.severity.upper()}: {m.text}" for m in result.messages] if result.messages else ["No problems found."]
    return "\n".join(lines)

def path_needs_pkexec(path):
    return not os.access(path if path.exists() else path.parent, os.W_OK)

def secure_validate_pkexec_destination(destination):
    orig = Path(destination)
    if orig.suffix != ".desktop":
        raise RuntimeError("Refusing privileged write: destination is not a .desktop file.")
    if orig.exists() and orig.is_symlink():
        raise RuntimeError("Refusing privileged write: destination file is a symlink.")
    parent = orig.parent
    if not parent.exists():
        raise RuntimeError("Refusing privileged write: destination parent directory does not exist.")
    if parent.is_symlink():
        raise RuntimeError("Refusing privileged write: destination parent directory is a symlink.")
    resolved = parent.resolve(strict=True) / orig.name
    if not any(resolved == root or path_is_inside(resolved, root) for root in PKEXEC_ALLOWED_ROOTS):
        roots = "\n".join(f"  {r}" for r in PKEXEC_ALLOWED_ROOTS)
        raise RuntimeError(f"Refusing privileged write outside allowed system applications directories.\n\nAllowed roots:\n{roots}")
    return resolved

def pkexec_install_text(destination, text, mode=0o644):
    if shutil.which("pkexec") is None:
        raise RuntimeError("pkexec was not found. Install policykit-1.")
    destination = secure_validate_pkexec_destination(destination)
    safe_mode = mode & 0o777
    if safe_mode & 0o111:
        safe_mode = 0o644
    with tempfile.TemporaryDirectory(prefix="desktop-doctor-") as td:
        tmp = Path(td) / "temp.desktop"
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o600)
        cp = subprocess.run(["pkexec", "/usr/bin/install", "-T", "-m", oct(safe_mode)[2:], "--", str(tmp), str(destination)], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if cp.returncode != 0:
            raise RuntimeError(cp.stderr.strip() or "pkexec install failed.")

def safe_desktop_value(v):
    return v.replace("\n", " ").strip()

def slug_filename(name):
    s = re.sub(r"[^a-z0-9._-]+", "-", name.lower().strip()).strip("-._") or "new-application"
    return s if s.endswith(".desktop") else s + ".desktop"

class DesktopFileDoctor:
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.current_path = None
        self.exclude_dirs = load_exclude_dirs()
        self.results = []
        self.selected_index = -1
        self.list_offset = 0
        self.text_offset = 0
        self.tab = "problems"
        self.focus = "list"
        self.scroll_drag = None
        self.scroll_drag_offset = 0
        self.status = "Click Scan to inspect installed desktop files."
        self.close_requested = False
        self.modal_excludes = False
        self.problem_buffer = TextBuffer(
            "No scan has been run yet.\n\nClick Scan to check desktop files.\n\n"
            "Use Excludes to skip directories from recursive scans.\n\n"
            "Privileged saving uses pkexec only for .desktop files under:\n"
            "  /usr/share/applications\n  /usr/local/share/applications",
            multiline=True,
        )
        self.editor_buffer = TextBuffer(multiline=True)
        self.exclude_buffer = TextBuffer("\n".join(str(x) for x in self.exclude_dirs), True)
        self.create_name = TextBuffer()
        self.create_comment = TextBuffer()
        self.create_exec = TextBuffer()
        self.create_icon = TextBuffer()
        self.create_categories = TextBuffer("Utility;")
        self.create_filename = TextBuffer()
        self.create_terminal = False
        self.create_startup_notify = False
        self.creator_buffer = TextBuffer(self.build_desktop_text(), True)

    def resize(self, width, height):
        self.width, self.height = width, height

    def _list_geometry(self):
        list_width = int(min(360, self.width * 0.33))
        return 12, 122, list_width, max(1, self.height - 148)

    def _list_visible(self):
        return max(1, int((self.height - 150) / 54))

    def _list_damage(self):
        return self._list_geometry()

    def _editor_damage(self):
        _x, _y, list_width, _height = self._list_geometry()
        right_x = list_width + 24
        return right_x, 96, self.width - right_x - 12, max(1, self.height - 122)

    def _list_scrollbar(self):
        _x, _y, list_width, _height = self._list_geometry()
        return 12 + list_width - 12, 124, 10, max(1, self.height - 152)

    def _set_list_offset_from_pointer(self, y):
        _x, track_y, _width, track_height = self._list_scrollbar()
        self.list_offset = scrollbar_offset_at(
            y, track_y, track_height, len(self.results), self._list_visible(),
            self.scroll_drag_offset,
        )

    def draw(self, cr, width, height):
        cr.set_source_rgb(0.96, 0.965, 0.97)
        cr.paint()
        draw_text(cr, 16, 29, "Desktop File Doctor", 20, bold=True)
        top_buttons = [
            (16, "Scan", 72), (96, "Excludes", 92), (196, "Check Editor", 112),
            (316, "Save", 68), (392, "Reload", 78),
        ]
        for x, label, button_width in top_buttons:
            draw_button(cr, x, 42, button_width, 32, label)
        for x, label, button_width, tab in (
            (16, "Problems", 92, "problems"), (116, "Editor", 76, "editor"),
            (200, "Create", 76, "create"),
        ):
            draw_button(cr, x, 82, button_width, 30, label, active=self.tab == tab)

        if self.tab == "create":
            self._draw_create(cr, width, height)
        else:
            self._draw_results(cr, width, height)
        if self.status:
            draw_text(cr, 16, height - 12, self.status[:150], 11, (0.32, 0.28, 0.18))
        if self.modal_excludes:
            self._draw_excludes_modal(cr, width, height)

    def _draw_results(self, cr, width, height):
        list_width = int(min(360, width * 0.33))
        cr.rectangle(12, 122, list_width, height - 148)
        cr.set_source_rgb(1, 1, 1)
        cr.fill()
        row_height = 54
        visible = self._list_visible()
        cr.save()
        cr.rectangle(14, 122, max(1, list_width - 18), height - 148)
        cr.clip()
        for row, result in enumerate(self.results[self.list_offset:self.list_offset + visible]):
            index = row + self.list_offset
            y = 124 + row * row_height
            if index == self.selected_index:
                cr.rectangle(13, y, list_width - 2, row_height - 1)
                cr.set_source_rgb(0.85, 0.90, 0.96)
                cr.fill()
            color = {"OK": (0.12, 0.52, 0.25), "WARN": (0.72, 0.43, 0.08), "ERROR": (0.72, 0.18, 0.16)}.get(result.status, (0.3, 0.3, 0.3))
            draw_text(cr, 22, y + 21, f"{result.status}  {result.path.name}"[:44], 13, color, True)
            draw_text(cr, 22, y + 41, str(result.path.parent)[:52], 11, (0.39, 0.41, 0.43))
        cr.restore()
        scrollbar_x, track_y, scrollbar_width, track_height = self._list_scrollbar()
        draw_scrollbar(
            cr, scrollbar_x, track_y, scrollbar_width, track_height,
            len(self.results), visible, self.list_offset,
        )
        right_x = int(list_width) + 24
        right_width = width - right_x - 12
        cr.rectangle(right_x, 122, right_width, height - 148)
        cr.set_source_rgb(1, 1, 1)
        cr.fill()
        cr.set_source_rgb(0.68, 0.70, 0.72)
        cr.rectangle(right_x + 0.5, 122.5, right_width - 1, height - 149)
        cr.stroke()
        buffer = self.editor_buffer if self.tab == "editor" else self.problem_buffer
        self._draw_buffer(
            cr, buffer, right_x + 10, 136, right_width - 20, height - 174,
            self.text_offset, 17,
            cursor_active=self.tab == "editor" and self.focus == "editor",
        )

    def _draw_create(self, cr, width, height):
        fields = [
            ("Name", self.create_name), ("Comment", self.create_comment),
            ("Exec", self.create_exec), ("Icon", self.create_icon),
            ("Categories", self.create_categories), ("Filename", self.create_filename),
        ]
        x0, y0, label_width, field_width = 24, 132, 112, min(520, width - 190)
        for index, (label, field) in enumerate(fields):
            y = y0 + index * 36
            draw_text(cr, x0, y + 21, label, 13)
            self._draw_field(cr, x0 + label_width, y, field_width, 28, field, f"create_{index}")
        self._draw_check(cr, x0 + label_width, y0 + 224, "Run in terminal", self.create_terminal)
        self._draw_check(cr, x0 + label_width + 170, y0 + 224, "StartupNotify", self.create_startup_notify)
        buttons = [
            (24, "Build Preview", 110), (142, "Validate", 82),
            (232, "Save User", 88), (328, "Save System", 98),
        ]
        for x, label, button_width in buttons:
            draw_button(cr, x, y0 + 260, button_width, 30, label)
        draw_text(cr, 24, y0 + 316, "Generated desktop entry (editable)", 12)
        cr.rectangle(24, y0 + 324, width - 48, height - (y0 + 366))
        cr.set_source_rgb(1, 1, 1)
        cr.fill()
        cr.set_source_rgb(0.68, 0.70, 0.72)
        cr.rectangle(24.5, y0 + 324.5, width - 49, height - y0 - 367)
        cr.stroke()
        self._draw_buffer(
            cr, self.creator_buffer, 32, y0 + 338, width - 64,
            height - y0 - 390, self.text_offset, 17,
            cursor_active=self.focus == "creator",
        )

    def _draw_field(self, cr, x, y, width, height, field, name):
        cr.rectangle(x, y, width, height)
        cr.set_source_rgb(1, 1, 1)
        cr.fill_preserve()
        cr.set_source_rgb(0.2, 0.42, 0.68) if self.focus == name else cr.set_source_rgb(0.68, 0.70, 0.72)
        cr.stroke()
        shown = field.text[-max(1, int(width / 8)):]
        draw_text(cr, x + 7, y + 19, shown, 12)
        if self.focus == name:
            field.draw_cursor(cr, x + 7, y + 19, 17, 0, 12)

    def _draw_check(self, cr, x, y, label, active):
        cr.rectangle(x, y, 16, 16)
        cr.set_source_rgb(1, 1, 1)
        cr.fill_preserve()
        cr.set_source_rgb(0.4, 0.42, 0.44)
        cr.stroke()
        if active:
            draw_text(cr, x + 2, y + 14, "x", 13, (0.18, 0.4, 0.64), True)
        draw_text(cr, x + 23, y + 13, label, 12)

    def _draw_buffer(self, cr, buffer, x, y, width, height, offset, line_height, cursor_active=False):
        cr.save()
        cr.rectangle(x, y, width, height)
        cr.clip()
        lines = buffer.text.split("\n")
        visible = max(1, int(height / line_height))
        for index, line in enumerate(lines[offset:offset + visible]):
            draw_text(cr, x, y + 14 + index * line_height, line, 12)
        if cursor_active:
            buffer.draw_cursor(cr, x, y + 14, line_height, offset, 12)
        cr.restore()

    def _draw_excludes_modal(self, cr, width, height):
        cr.set_source_rgba(0.05, 0.06, 0.08, 0.55)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        x, y, w, h = width * 0.16, height * 0.18, width * 0.68, height * 0.64
        cr.rectangle(x, y, w, h)
        cr.set_source_rgb(1, 1, 1)
        cr.fill()
        draw_text(cr, x + 18, y + 30, "Excluded Directories", 17, bold=True)
        draw_text(cr, x + 18, y + 54, "One directory per line; blank lines and # comments are ignored.", 12)
        self._draw_buffer(cr, self.exclude_buffer, x + 18, y + 66, w - 36, h - 126, 0, 17)
        draw_button(cr, x + w - 202, y + h - 48, 82, 32, "Cancel")
        draw_button(cr, x + w - 108, y + h - 48, 90, 32, "Save", active=True)

    def scan(self):
        self.results = [validate_desktop_file(path, None) for path in find_desktop_files(self.exclude_dirs)]
        self.results.sort(key=lambda result: ({"ERROR": 0, "WARN": 1, "OK": 2}.get(result.status, 9), str(result.path).lower()))
        self.selected_index = -1
        self.list_offset = 0
        self.scroll_drag = None
        self.focus = "list"
        excluded = "\n".join(f"  {path}" for path in self.exclude_dirs) or "  None"
        self.problem_buffer.set_text(
            f"Scan complete.\nFiles checked: {len(self.results)}\n\nExcluded directories:\n{excluded}\n\nSelect a desktop file on the left."
        )
        self.tab = "problems"
        self.status = f"Scan complete: {len(self.results)} file(s)."

    def select_result(self, index):
        if not 0 <= index < len(self.results):
            return
        self.selected_index = index
        result = self.results[index]
        self.current_path = result.path
        self.problem_buffer.set_text(result_summary(result))
        self.tab = "editor"
        self.focus = "editor"
        self.text_offset = 0
        try:
            self.editor_buffer.set_text(read_text_file(result.path))
            self.editor_buffer.cursor = 0
            self.editor_buffer.anchor = 0
            self.status = str(result.path)
        except (OSError, RuntimeError) as exc:
            self.editor_buffer.set_text("")
            self.status = f"Could not read file: {exc}"

    def check_editor(self):
        if not self.current_path:
            self.status = "Select a desktop file before checking the editor."
            return
        result = validate_desktop_text(self.current_path, self.editor_buffer.text, None)
        self.problem_buffer.set_text(result_summary(result))
        self.tab = "problems"
        self.status = f"Editor check: {result.status}."

    def reload_current(self):
        if not self.current_path:
            self.status = "Select a desktop file before reloading."
            return
        try:
            self.editor_buffer.set_text(read_text_file(self.current_path))
            self.editor_buffer.cursor = 0
            self.editor_buffer.anchor = 0
            self.text_offset = 0
            self.problem_buffer.set_text(result_summary(validate_desktop_file(self.current_path, None)))
            self.status = "File reloaded."
        except (OSError, RuntimeError) as exc:
            self.status = f"Reload failed: {exc}"

    def save_current(self):
        if not self.current_path:
            self.status = "Select a desktop file before saving."
            return
        path = self.current_path
        try:
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
            if path_needs_pkexec(path):
                pkexec_install_text(path, self.editor_buffer.text, mode)
            else:
                if path.suffix != ".desktop":
                    raise RuntimeError("Refusing to save: destination is not a .desktop file.")
                if path.is_symlink():
                    raise RuntimeError("Refusing to save: target destination is a symlink.")
                path.write_text(self.editor_buffer.text, encoding="utf-8")
                os.chmod(path, mode & 0o777)
            self.problem_buffer.set_text(result_summary(validate_desktop_file(path, None)))
            self.status = f"Saved {path}"
            self.scan()
        except (OSError, RuntimeError) as exc:
            self.status = f"Save failed: {exc}"

    def build_desktop_text(self):
        name = safe_desktop_value(self.create_name.text)
        comment = safe_desktop_value(self.create_comment.text)
        exe = safe_desktop_value(self.create_exec.text)
        icon = safe_desktop_value(self.create_icon.text)
        categories = safe_desktop_value(self.create_categories.text)
        lines = ["[Desktop Entry]", "Version=1.0", "Type=Application", f"Name={name or 'New Application'}"]
        if comment:
            lines.append(f"Comment={comment}")
        lines.append(f"Exec={exe}")
        if icon:
            lines.append(f"Icon={icon}")
        lines += [f"Terminal={'true' if self.create_terminal else 'false'}", f"StartupNotify={'true' if self.create_startup_notify else 'false'}"]
        if categories:
            lines.append(f"Categories={categories}")
        lines.append("")
        return "\n".join(lines)

    def creator_filename(self):
        filename = self.create_filename.text.strip() or slug_filename(self.create_name.text)
        filename = filename.replace("/", "-").replace("\\", "-")
        return filename if filename.endswith(".desktop") else filename + ".desktop"

    def save_created_to(self, destination):
        try:
            if destination.suffix != ".desktop":
                raise RuntimeError("Refusing to create: destination is not a .desktop file.")
            if destination.exists() and destination.is_symlink():
                raise RuntimeError("Refusing to create: destination is a symlink.")
            if not destination.parent.exists():
                if os.access(destination.parent.parent, os.W_OK):
                    destination.parent.mkdir(parents=True, exist_ok=True)
                else:
                    raise RuntimeError("Destination parent directory does not exist and cannot be created as user.")
            if path_needs_pkexec(destination):
                pkexec_install_text(destination, self.creator_buffer.text, 0o644)
            else:
                destination.write_text(self.creator_buffer.text, encoding="utf-8")
                os.chmod(destination, 0o644)
            self.status = f"Created {destination}"
            self.scan()
        except (OSError, RuntimeError) as exc:
            self.status = f"Create failed: {exc}"

    def handle_click(self, x, y, button):
        if button != 1:
            return
        if self.modal_excludes:
            modal_x, modal_y = self.width * 0.16, self.height * 0.18
            modal_w, modal_h = self.width * 0.68, self.height * 0.64
            if y >= modal_y + modal_h - 55 and x >= modal_x + modal_w - 120:
                try:
                    self.exclude_dirs = [normalize_path(line.strip()) for line in self.exclude_buffer.text.splitlines() if line.strip() and not line.strip().startswith("#")]
                    save_exclude_dirs(self.exclude_dirs)
                    self.status = "Excluded directories saved. Scan again to apply changes."
                except OSError as exc:
                    self.status = f"Could not save exclusions: {exc}"
                self.modal_excludes = False
            elif y >= modal_y + modal_h - 55 and x >= modal_x + modal_w - 220:
                self.modal_excludes = False
            else:
                self.focus = "excludes"
            return
        if 42 <= y <= 74:
            if x < 92:
                self.scan()
            elif x < 192:
                self.modal_excludes = True
            elif x < 312:
                self.check_editor()
            elif x < 384:
                if self.tab == "create":
                    self.creator_buffer.set_text(self.build_desktop_text())
                else:
                    self.save_current()
            elif x < 480:
                if self.tab == "create":
                    self.creator_buffer.set_text(self.build_desktop_text())
                    if not self.create_filename.text.strip():
                        self.create_filename.set_text(slug_filename(self.create_name.text))
                    self.status = "Preview rebuilt."
                else:
                    self.reload_current()
            return
        if 82 <= y <= 112:
            self.tab = "problems" if x < 110 else "editor" if x < 194 else "create" if x < 284 else self.tab
            return
        if self.tab == "create":
            self._handle_create_click(x, y)
            return
        list_x, list_y, list_width, list_height = self._list_geometry()
        scrollbar_x, track_y, scrollbar_width, track_height = self._list_scrollbar()
        if (
            self.tab in ("problems", "editor")
            and scrollbar_x <= x <= scrollbar_x + scrollbar_width
            and track_y <= y < track_y + track_height
        ):
            thumb = scrollbar_thumb(
                track_y, track_height, len(self.results),
                self._list_visible(), self.list_offset,
            )
            if thumb is not None:
                thumb_y, thumb_height = thumb
                self.scroll_drag = "list"
                if thumb_y <= y <= thumb_y + thumb_height:
                    self.scroll_drag_offset = y - thumb_y
                else:
                    self.scroll_drag_offset = thumb_height / 2
                    old_offset = self.list_offset
                    self._set_list_offset_from_pointer(y)
                    if self.list_offset != old_offset:
                        return self._list_damage()
            return []
        if list_x <= x <= list_x + list_width and list_y <= y < list_y + list_height:
            row = int((y - 124) // 54)
            visible_count = self._list_visible()
            index = self.list_offset + row
            if 0 <= row < visible_count:
                self.select_result(index)
                self.focus = "list"
            return
        if x > list_width + 24 and y >= 122:
            self.focus = "editor" if self.tab == "editor" else "problems"
            if self.tab == "editor" and y < self.height - 26:
                right_x = int(list_width) + 24
                self.editor_buffer.place_cursor(
                    x, y, right_x + 10, 150, 17, self.text_offset, 12
                )
            return
    def _handle_create_click(self, x, y):
        x0, y0, label_width = 24, 132, 112
        if 132 <= y < 132 + 6 * 36:
            index = int((y - y0) // 36)
            self.focus = f"create_{index}"
            fields = (
                self.create_name, self.create_comment, self.create_exec,
                self.create_icon, self.create_categories, self.create_filename,
            )
            fields[index].place_cursor(
                x, y, x0 + label_width + 7, y0 + index * 36 + 19, 17, 0, 12
            )
            return
        if 132 + 224 <= y <= 132 + 242:
            if x < 320:
                self.create_terminal = not self.create_terminal
            else:
                self.create_startup_notify = not self.create_startup_notify
            return
        if 132 + 260 <= y <= 132 + 292:
            if x < 136:
                self.creator_buffer.set_text(self.build_desktop_text())
                if not self.create_filename.text.strip():
                    self.create_filename.set_text(slug_filename(self.create_name.text))
            elif x < 228:
                path = Path.home() / ".local/share/applications" / self.creator_filename()
                result = validate_desktop_text(path, self.creator_buffer.text, None)
                self.problem_buffer.set_text(result_summary(result))
                self.tab = "problems"
            elif x < 326:
                self.save_created_to(Path.home() / ".local/share/applications" / self.creator_filename())
            else:
                self.save_created_to(Path("/usr/share/applications") / self.creator_filename())
            return
        if y >= 132 + 324:
            self.focus = "creator"
            self.creator_buffer.place_cursor(
                x, y, 32, 132 + 338 + 14, 17, self.text_offset, 12
            )

    def handle_scroll(self, direction, x=None, y=None):
        list_x, list_y, list_width, list_height = self._list_geometry()
        over_list = (
            x is not None and list_x <= x <= list_x + list_width
            and y is not None and list_y <= y < list_y + list_height
        )
        if self.tab in ("problems", "editor") and (
            over_list or (x is None and self.focus == "list")
        ):
            old_offset = self.list_offset
            self.list_offset = max(
                0,
                min(max(0, len(self.results) - self._list_visible()), self.list_offset + direction),
            )
            return self._list_damage() if self.list_offset != old_offset else []
        else:
            buffer = self.editor_buffer if self.tab == "editor" else self.problem_buffer
            visible = max(1, int((self.height - 174) / 17))
            old_offset = self.text_offset
            self.text_offset = max(
                0,
                min(max(0, len(buffer.text.splitlines()) - visible), self.text_offset + direction),
            )
            return self._editor_damage() if self.text_offset != old_offset else []

    def handle_motion(self, _x, y):
        if self.scroll_drag != "list":
            return []
        old_offset = self.list_offset
        self._set_list_offset_from_pointer(y)
        return self._list_damage() if self.list_offset != old_offset else []

    def handle_button_release(self, _button):
        self.scroll_drag = None
        return []

    def handle_key(self, keysym, text, modifiers=0):
        if keysym == KEY_ESCAPE:
            if self.modal_excludes:
                self.modal_excludes = False
            else:
                self.close_requested = True
            return
        if keysym == KEY_TAB and self.tab in ("problems", "editor"):
            self.focus = "editor" if self.focus == "list" else "list"
            return [self._list_damage(), self._editor_damage()]
        if self.focus == "list" and self.tab in ("problems", "editor") and keysym in (
            KEY_UP, KEY_DOWN, KEY_PAGE_UP, KEY_PAGE_DOWN, KEY_HOME, KEY_END,
        ):
            if not self.results:
                return []
            step = self._list_visible() if keysym in (KEY_PAGE_UP, KEY_PAGE_DOWN) else 1
            if keysym == KEY_HOME:
                index = 0
            elif keysym == KEY_END:
                index = len(self.results) - 1
            else:
                current = self.selected_index if self.selected_index >= 0 else (
                    -1 if keysym in (KEY_DOWN, KEY_PAGE_DOWN) else len(self.results)
                )
                index = current + (step if keysym in (KEY_DOWN, KEY_PAGE_DOWN) else -step)
                index = min(max(index, 0), len(self.results) - 1)
            visible = self._list_visible()
            if index < self.list_offset:
                self.list_offset = index
            elif index >= self.list_offset + visible:
                self.list_offset = index - visible + 1
            self.select_result(index)
            self.focus = "list"
            return [
                self._list_damage(), self._editor_damage(),
                (0, self.height - 25, self.width, 25),
            ]
        if self.modal_excludes:
            self.exclude_buffer.handle_key(keysym, text, modifiers)
            return
        if (
            self.tab == "editor" and self.focus == "editor"
            and modifiers & 4 and text.lower() == "s"
        ):
            self.save_current()
            return
        if self.tab == "editor" and self.focus == "editor":
            self.editor_buffer.handle_key(keysym, text, modifiers)
            return
        if self.tab == "create":
            fields = [self.create_name, self.create_comment, self.create_exec, self.create_icon, self.create_categories, self.create_filename]
            if self.focus and self.focus.startswith("create_"):
                index = int(self.focus.removeprefix("create_"))
                fields[index].handle_key(keysym, text, modifiers)
            elif self.focus == "creator":
                self.creator_buffer.handle_key(keysym, text, modifiers)

if __name__ == "__main__":
    raise SystemExit(run_window(DesktopFileDoctor, "Desktop File Doctor", 1150, 720))
