#!/usr/bin/env python3
import os, re, shlex, shutil, stat, subprocess, tempfile
from dataclasses import dataclass
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib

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
    for ext in ("", ".png", ".svg", ".xpm", ".ico"):
        if (Path("/usr/share/pixmaps") / f"{icon_name}{ext}").exists():
            return True
    return False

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

class DesktopFileDoctor(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="local.desktopfiledoctor")
    def do_activate(self):
        MainWindow(self).present()

class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app)
        self.set_title("Desktop File Doctor")
        self.set_default_size(1150, 720)
        self.current_path = None
        self.exclude_dirs = load_exclude_dirs()
        self.icon_theme = None
        try:
            d = Gdk.Display.get_default()
            if d:
                self.icon_theme = Gtk.IconTheme.get_for_display(d)
        except Exception:
            pass

        hb = Gtk.HeaderBar()
        self.set_titlebar(hb)
        for label, cb in [("Scan", self.on_scan_clicked), ("Excludes", self.on_excludes_clicked), ("Check Editor", self.on_check_editor_clicked)]:
            b = Gtk.Button(label=label); b.connect("clicked", cb); hb.pack_start(b)
        for label, cb in [("Save", self.on_save_clicked), ("Reload", self.on_reload_clicked)]:
            b = Gtk.Button(label=label); b.connect("clicked", cb); hb.pack_end(b)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(root)
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        root.append(paned)

        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.connect("row-selected", self.on_row_selected)
        ls = Gtk.ScrolledWindow(); ls.set_child(self.listbox); ls.set_min_content_width(360)
        paned.set_start_child(ls)

        self.notebook = Gtk.Notebook()
        paned.set_end_child(self.notebook)

        self.problem_buffer = Gtk.TextBuffer()
        pv = Gtk.TextView(buffer=self.problem_buffer); pv.set_editable(False); pv.set_monospace(True); pv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        ps = Gtk.ScrolledWindow(); ps.set_child(pv)
        self.notebook.append_page(ps, Gtk.Label(label="Problems"))

        self.editor_buffer = Gtk.TextBuffer()
        ev = Gtk.TextView(buffer=self.editor_buffer); ev.set_monospace(True); ev.set_wrap_mode(Gtk.WrapMode.NONE)
        es = Gtk.ScrolledWindow(); es.set_child(ev)
        self.notebook.append_page(es, Gtk.Label(label="Editor"))

        self.notebook.append_page(self.build_creator_page(), Gtk.Label(label="Create"))
        self.problem_buffer.set_text("No scan has been run yet.\n\nClick Scan to check desktop files.\n\nUse Excludes to skip directories from recursive scans.\n\nPrivileged saving uses pkexec only for .desktop files under:\n  /usr/share/applications\n  /usr/local/share/applications")

    def show_message(self, title, body):
        d = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK, text=title)
        d.format_secondary_text(body); d.connect("response", lambda x, r: x.destroy()); d.show()

    def clear_listbox(self):
        c = self.listbox.get_first_child()
        while c:
            n = c.get_next_sibling(); self.listbox.remove(c); c = n

    def scan(self):
        self.clear_listbox()
        results = [validate_desktop_file(p, self.icon_theme) for p in find_desktop_files(self.exclude_dirs)]
        results.sort(key=lambda r: ({"ERROR":0,"WARN":1,"OK":2}.get(r.status,9), str(r.path).lower()))
        for r in results:
            self.add_result_row(r)
        ex = "\n".join(f"  {d}" for d in self.exclude_dirs) or "  None"
        self.problem_buffer.set_text(f"Scan complete.\nFiles checked: {len(results)}\n\nExcluded directories:\n{ex}\n\nSelect a desktop file on the left.")

    def add_result_row(self, result):
        row = Gtk.ListBoxRow(); row.result = result; row.set_tooltip_text(str(result.path))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for m in ("top","bottom","start","end"):
            getattr(box, f"set_margin_{m}")(6 if m in ("top","bottom") else 8)
        color = {"OK":"green","WARN":"orange","ERROR":"red"}.get(result.status, "gray")
        title = Gtk.Label(); title.set_xalign(0)
        title.set_markup(f'<span foreground="{color}"><b>{result.status}</b></span> {GLib.markup_escape_text(result.path.name)}')
        sub = Gtk.Label(label=str(result.path.parent)); sub.set_xalign(0); sub.set_wrap(True); sub.add_css_class("dim-label")
        box.append(title); box.append(sub); row.set_child(box); self.listbox.append(row)

    def on_scan_clicked(self, b): self.scan()

    def on_excludes_clicked(self, b):
        d = Gtk.Dialog(title="Excluded Directories", transient_for=self, modal=True)
        d.add_button("Cancel", Gtk.ResponseType.CANCEL); d.add_button("Save", Gtk.ResponseType.OK)
        c = d.get_content_area(); c.set_spacing(8)
        for m in ("top","bottom","start","end"): getattr(c, f"set_margin_{m}")(10)
        lab = Gtk.Label(); lab.set_xalign(0); lab.set_wrap(True)
        lab.set_text("Enter one directory per line.\n\nAny desktop files inside these directories will not be scanned.\nBlank lines and lines beginning with # are ignored.\n")
        c.append(lab)
        buf = Gtk.TextBuffer(); buf.set_text("\n".join(str(x) for x in self.exclude_dirs))
        tv = Gtk.TextView(buffer=buf); tv.set_monospace(True); tv.set_wrap_mode(Gtk.WrapMode.NONE)
        sw = Gtk.ScrolledWindow(); sw.set_min_content_width(650); sw.set_min_content_height(300); sw.set_child(tv); c.append(sw)
        d.connect("response", self.on_excludes_response, buf); d.show()

    def on_excludes_response(self, dialog, response, buf):
        if response == Gtk.ResponseType.OK:
            s, e = buf.get_bounds()
            self.exclude_dirs = [normalize_path(x.strip()) for x in buf.get_text(s,e,False).splitlines() if x.strip() and not x.strip().startswith("#")]
            save_exclude_dirs(self.exclude_dirs)
            ex = "\n".join(f"  {d}" for d in self.exclude_dirs) or "  None"
            self.problem_buffer.set_text(f"Excluded directories saved.\n\n{ex}\n\nClick Scan to run a new scan.")
        dialog.destroy()

    def on_row_selected(self, lb, row):
        if not row: return
        self.current_path = row.result.path
        self.problem_buffer.set_text(result_summary(row.result))
        try: txt = read_text_file(row.result.path)
        except Exception as e: txt = f"# Could not read file: {e}\n"
        self.editor_buffer.set_text(txt); self.notebook.set_current_page(0)

    def get_buffer_text(self, buf):
        s,e = buf.get_bounds(); return buf.get_text(s,e,False)
    def get_editor_text(self): return self.get_buffer_text(self.editor_buffer)

    def on_check_editor_clicked(self, b):
        if not self.current_path:
            self.show_message("No file selected", "Select a desktop file first."); return
        r = validate_desktop_text(self.current_path, self.get_editor_text(), self.icon_theme)
        self.problem_buffer.set_text(result_summary(r)); self.notebook.set_current_page(0)

    def on_reload_clicked(self, b):
        if not self.current_path: return
        try:
            self.editor_buffer.set_text(read_text_file(self.current_path))
            self.problem_buffer.set_text(result_summary(validate_desktop_file(self.current_path, self.icon_theme)))
        except Exception as e:
            self.show_message("Reload failed", str(e))

    def on_save_clicked(self, b):
        if not self.current_path:
            self.show_message("No file selected", "Select a desktop file first."); return
        p = self.current_path
        mode = stat.S_IMODE(p.stat().st_mode) if p.exists() else 0o644
        try:
            if path_needs_pkexec(p):
                pkexec_install_text(p, self.get_editor_text(), mode)
            else:
                if p.suffix != ".desktop": raise RuntimeError("Refusing to save: destination is not a .desktop file.")
                if p.is_symlink(): raise RuntimeError("Refusing to save: target destination is a symlink.")
                p.write_text(self.get_editor_text(), encoding="utf-8"); os.chmod(p, mode & 0o777)
            self.problem_buffer.set_text(result_summary(validate_desktop_file(p, self.icon_theme)))
            self.show_message("Saved", str(p)); self.scan()
        except Exception as e:
            self.show_message("Save failed", str(e))

    def build_creator_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for m in ("top","bottom","start","end"): getattr(outer, f"set_margin_{m}")(10)
        grid = Gtk.Grid(); grid.set_column_spacing(8); grid.set_row_spacing(8); outer.append(grid)
        self.create_name=Gtk.Entry(); self.create_comment=Gtk.Entry(); self.create_exec=Gtk.Entry()
        self.create_icon=Gtk.Entry(); self.create_categories=Gtk.Entry(); self.create_categories.set_text("Utility;")
        self.create_filename=Gtk.Entry(); self.create_terminal=Gtk.CheckButton(label="Run in terminal")
        self.create_startup_notify=Gtk.CheckButton(label="StartupNotify")
        fields=[("Name",self.create_name),("Comment",self.create_comment),("Exec",self.create_exec),("Icon",self.create_icon),("Categories",self.create_categories),("Filename",self.create_filename)]
        for i,(t,w) in enumerate(fields):
            l=Gtk.Label(label=t); l.set_xalign(0); grid.attach(l,0,i,1,1); grid.attach(w,1,i,1,1)
        grid.attach(self.create_terminal,1,len(fields),1,1); grid.attach(self.create_startup_notify,1,len(fields)+1,1,1)
        buttons=Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8); outer.append(buttons)
        for t,cb in [("Build Preview",self.on_build_preview_clicked),("Validate Preview",self.on_validate_preview_clicked),("Save to User Applications",self.on_save_created_user_clicked),("Save to /usr/share/applications",self.on_save_created_system_clicked)]:
            b=Gtk.Button(label=t); b.connect("clicked",cb); buttons.append(b)
        self.creator_buffer=Gtk.TextBuffer(); self.creator_buffer.set_text(self.build_desktop_text())
        tv=Gtk.TextView(buffer=self.creator_buffer); tv.set_monospace(True); tv.set_wrap_mode(Gtk.WrapMode.NONE)
        sw=Gtk.ScrolledWindow(); sw.set_vexpand(True); sw.set_child(tv); outer.append(sw)
        return outer

    def build_desktop_text(self):
        name=safe_desktop_value(self.create_name.get_text() if hasattr(self,"create_name") else "")
        comment=safe_desktop_value(self.create_comment.get_text() if hasattr(self,"create_comment") else "")
        exe=safe_desktop_value(self.create_exec.get_text() if hasattr(self,"create_exec") else "")
        icon=safe_desktop_value(self.create_icon.get_text() if hasattr(self,"create_icon") else "")
        cats=safe_desktop_value(self.create_categories.get_text() if hasattr(self,"create_categories") else "Utility;")
        term="true" if getattr(self,"create_terminal",None) and self.create_terminal.get_active() else "false"
        sn="true" if getattr(self,"create_startup_notify",None) and self.create_startup_notify.get_active() else "false"
        lines=["[Desktop Entry]","Version=1.0","Type=Application",f"Name={name or 'New Application'}"]
        if comment: lines.append(f"Comment={comment}")
        lines.append(f"Exec={exe}")
        if icon: lines.append(f"Icon={icon}")
        lines += [f"Terminal={term}", f"StartupNotify={sn}"]
        if cats: lines.append(f"Categories={cats}")
        lines.append("")
        return "\n".join(lines)

    def get_creator_text(self): return self.get_buffer_text(self.creator_buffer)

    def creator_filename(self):
        fn = self.create_filename.get_text().strip() or slug_filename(self.create_name.get_text())
        fn = fn.replace("/", "-").replace("\\", "-")
        return fn if fn.endswith(".desktop") else fn + ".desktop"

    def on_build_preview_clicked(self, b):
        self.creator_buffer.set_text(self.build_desktop_text())
        if not self.create_filename.get_text().strip():
            self.create_filename.set_text(slug_filename(self.create_name.get_text()))

    def on_validate_preview_clicked(self, b):
        p = Path.home() / ".local/share/applications" / self.creator_filename()
        r = validate_desktop_text(p, self.get_creator_text(), self.icon_theme)
        self.problem_buffer.set_text(result_summary(r)); self.notebook.set_current_page(0)

    def save_created_to(self, dest):
        try:
            if dest.suffix != ".desktop": raise RuntimeError("Refusing to create: destination is not a .desktop file.")
            if dest.exists() and dest.is_symlink(): raise RuntimeError("Refusing to create: destination is a symlink.")
            if not dest.parent.exists():
                if os.access(dest.parent.parent, os.W_OK): dest.parent.mkdir(parents=True, exist_ok=True)
                else: raise RuntimeError("Destination parent directory does not exist and cannot be created as user.")
            if path_needs_pkexec(dest): pkexec_install_text(dest, self.get_creator_text(), 0o644)
            else:
                dest.write_text(self.get_creator_text(), encoding="utf-8"); os.chmod(dest, 0o644)
            self.show_message("Created", str(dest)); self.scan()
        except Exception as e:
            self.show_message("Create failed", str(e))

    def on_save_created_user_clicked(self, b):
        self.save_created_to(Path.home() / ".local/share/applications" / self.creator_filename())

    def on_save_created_system_clicked(self, b):
        self.save_created_to(Path("/usr/share/applications") / self.creator_filename())

if __name__ == "__main__":
    app = DesktopFileDoctor()
    raise SystemExit(app.run(None))
