#!/usr/bin/env python3
"""Init-agnostic MDEON X11 and Wayland session manager."""

from __future__ import annotations

import fcntl
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path


DEFAULT_CONFIG = Path("/etc/mdeon/mdeon.conf.default")
CHILD_SHUTDOWN_ORDER = (
    "dock",
    "session-master",
    "settings",
    "autostart",
    "volume",
    "menu",
    "wallpaper",
    "desktop-manager",
    "x11-compositor",
    "temporary-compositor",
    "wayland-compositor",
    "window-manager",
)


class SessionEnded(Exception):
    """Raised when a fallback terminal has closed and the session should end."""


class SessionInterrupted(Exception):
    """Raised by a signal handler to begin orderly session shutdown."""


class SessionStartupError(Exception):
    """Raised when a session backend cannot be started safely."""


def parse_session_mode(args: list[str], env: dict[str, str]) -> tuple[str, bool]:
    mode_arg = args[0] if args else ""
    if mode_arg in ("--logout", "logout"):
        mode = env.get("MDEON_SESSION_TYPE") or env.get("XDG_SESSION_TYPE") or "wayland"
        return (mode if mode in ("x11", "wayland") else "wayland", True)
    if mode_arg in ("x11", "--x11"):
        return "x11", False
    if mode_arg in ("wayland", "--wayland"):
        return "wayland", False
    if mode_arg:
        raise ValueError("Usage: mdeon-session [x11|wayland|--logout]")
    mode = env.get("MDEON_SESSION_TYPE") or env.get("XDG_SESSION_TYPE") or "x11"
    return (mode if mode in ("x11", "wayland") else "x11", False)


def parse_config(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        value = value.replace('\\"', '"').replace("\\\\", "\\")
        values[key] = value
    return values


class MdeonSessionManager:
    def __init__(
        self,
        mode: str,
        env: dict[str, str] | None = None,
        default_config: Path = DEFAULT_CONFIG,
    ) -> None:
        self.mode = mode
        self.env = dict(os.environ if env is None else env)
        self.home = Path(self.env.get("HOME") or Path.home())
        self.uid = os.getuid()
        self.config_dir = Path(
            self.env.get("XDG_CONFIG_HOME", str(self.home / ".config"))
        ).expanduser() / "mdeon"
        self.config_file = self.config_dir / "mdeon.conf"
        self.default_config = default_config

        self.runtime_base = Path(
            self.env.get("XDG_RUNTIME_DIR") or f"/tmp/mdeon-{self.uid}"
        ).expanduser()
        self.runtime_dir = self.runtime_base / f"session-{self.mode}"
        self.lock_file_path = self.runtime_base / f".session-{self.mode}.lock"
        self.ready_file = self.runtime_dir / "session_ready"
        self.session_pid_file = self.runtime_dir / "session.pid"
        self.wayland_pid_file = self.runtime_dir / "wayland-compositor.pid"
        self.x11_wm_pid_file = self.runtime_dir / "x11-window-manager.pid"
        self.logout_request_file = self.runtime_dir / "logout.request"

        self.log_dir = Path(
            self.env.get("XDG_STATE_HOME", str(self.home / ".local/state"))
        ).expanduser() / "mdeon" / "logs"
        self.log_file = self.log_dir / f"mdeon-{mode}_{int(time.time())}.log"
        self.logger = logging.getLogger(f"mdeon.session.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.config: dict[str, str] = {}
        self.children: dict[str, subprocess.Popen[bytes]] = {}
        self.wallpaper_timers: list[threading.Timer] = []
        self.stopping = False
        self.cleaned = False
        self.is_mutter = False
        self.active_desktop_manager = ""
        self.active_desktop_manager_options = ""
        self.active_use_desktop_manager = "false"
        self.active_dock = ""
        self.active_dock_options = ""
        self.active_volume = ""
        self.active_volume_options = ""
        self.active_use_volume = "false"
        self._file_handler: logging.FileHandler | None = None
        self._stream_handler: logging.StreamHandler | None = None
        self._session_lock = None
        self.owns_runtime = False
        self.cleaned = False

    def log(self, message: str, level: int = logging.INFO) -> None:
        self.logger.log(level, message)

    def prepare(self, load_config: bool = True) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_base.mkdir(mode=0o700, parents=True, exist_ok=True)
        if "XDG_RUNTIME_DIR" not in self.env:
            self.runtime_base.chmod(0o700)
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.runtime_dir.chmod(0o700)
        self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._configure_logging()

        self.log(f"========== MDEON {self.mode} session startup ==========")
        self.log(f"Runtime dir:  {self.runtime_dir}")
        self.log(f"Log file:     {self.log_file}")

        if load_config:
            self.acquire_session_lock()
            if not self.config_file.exists():
                if not self.default_config.is_file():
                    raise SessionStartupError(
                        f"Default config not found at {self.default_config}"
                    )
                shutil.copyfile(self.default_config, self.config_file)
                self.config_file.chmod(0o644)
            self.reload_config()
            self.log(f"Config file: {self.config_file}")

            visibility_value = self.env.get(
                "MDEON_SESSION_VISIBILITY",
                "/usr/bin/mdeon-session-visibility",
            )
            visibility = Path(visibility_value) if visibility_value else None
            if visibility and visibility.is_file() and os.access(visibility, os.X_OK):
                result = self.run_command([str(visibility)], timeout=5)
                if result is None or result.returncode:
                    self.log("WARNING: Could not refresh session visibility.")

    def acquire_session_lock(self) -> None:
        try:
            self._session_lock = self.lock_file_path.open("a+", encoding="ascii")
            os.fchmod(self._session_lock.fileno(), 0o600)
            fcntl.flock(self._session_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if self._session_lock is not None:
                self._session_lock.close()
                self._session_lock = None
            raise SessionStartupError(
                f"A MDEON {self.mode} session is already running."
            ) from exc
        except OSError as exc:
            if self._session_lock is not None:
                self._session_lock.close()
                self._session_lock = None
            raise SessionStartupError(f"Could not lock session runtime: {exc}") from exc
        self.owns_runtime = True

    def _configure_logging(self) -> None:
        self._file_handler = logging.FileHandler(self.log_file, encoding="utf-8")
        self._file_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        self._stream_handler = logging.StreamHandler(sys.stdout)
        self._stream_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        self.logger.addHandler(self._file_handler)
        self.logger.addHandler(self._stream_handler)

    def close_logging(self) -> None:
        for handler in (self._file_handler, self._stream_handler):
            if handler is not None:
                self.logger.removeHandler(handler)
                handler.close()

    def reload_config(self) -> None:
        try:
            self.config = parse_config(self.config_file)
        except OSError as exc:
            raise SessionStartupError(f"Could not read config {self.config_file}: {exc}") from exc
        self.resolve_backend_settings()

    def cfg(self, key: str, fallback: str = "") -> str:
        return self.config.get(key, fallback)

    def resolve_backend_settings(self) -> None:
        prefix = "X11" if self.mode == "x11" else "WAYLAND"
        self.active_desktop_manager = (
            self.cfg(f"{prefix}_DESKTOP_MANAGER")
            or self.cfg("DESKTOP_MANAGER")
        )
        self.active_desktop_manager_options = (
            self.cfg(f"{prefix}_DESKTOP_MANAGER_OPTIONS")
            or self.cfg("DESKTOP_MANAGER_OPTIONS")
        )
        self.active_use_desktop_manager = (
            self.cfg(f"{prefix}_USE_DESKTOP_MANAGER")
            or self.cfg("USE_DESKTOP_MANAGER", "false")
        )
        self.active_dock = self.cfg(f"{prefix}_DOCK_CMD") or self.cfg("DOCK_CMD")
        self.active_dock_options = (
            self.cfg(f"{prefix}_DOCK_CMD_OPTIONS") or self.cfg("DOCK_CMD_OPTIONS")
        )
        self.active_volume = self.cfg(f"{prefix}_VOLUME") or self.cfg("VOLUME")
        self.active_volume_options = (
            self.cfg(f"{prefix}_VOLUME_OPTIONS") or self.cfg("VOLUME_OPTIONS")
        )
        self.active_use_volume = (
            self.cfg(f"{prefix}_USE_VOLUME")
            or self.cfg("USE_VOLUME", "false")
        )
        self.log("Resolved backend settings:")
        self.log(f"  Desktop manager enabled: {self.active_use_desktop_manager}")
        self.log(f"  Desktop manager:         {self.active_desktop_manager or '<none>'}")
        self.log(f"  Dock/panel:              {self.active_dock or '<none>'}")
        self.log(f"  Volume enabled:          {self.active_use_volume}")
        self.log(f"  Volume program:          {self.active_volume or '<none>'}")

    def install_signal_handlers(self) -> None:
        def handle_signal(signum: int, _frame: object) -> None:
            self.stopping = True
            raise SessionInterrupted(signum)

        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            signal.signal(signum, handle_signal)

    def write_pid_file(self, path: Path, pid: int) -> None:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(f"{pid}\n", encoding="ascii")
        temporary.chmod(0o600)
        temporary.replace(path)

    def remove_owned_file(self, path: Path, expected: str | None = None) -> None:
        try:
            if not path.exists():
                return
            if expected is not None and path.read_text(encoding="ascii").strip() != expected:
                return
            path.unlink(missing_ok=True)
        except FileNotFoundError:
            return
        except OSError as exc:
            self.log(f"WARNING: Could not remove {path}: {exc}")

    def request_logout(self) -> int:
        modes = [self.mode]
        if self.mode != "wayland":
            modes.append("wayland")
        if self.mode != "x11":
            modes.append("x11")

        for mode in modes:
            directory = self.runtime_base / f"session-{mode}"
            pid_file = directory / "session.pid"
            request_file = directory / "logout.request"
            try:
                raw_pid = pid_file.read_text(encoding="ascii").strip()
                pid = int(raw_pid)
                if pid <= 1:
                    continue
                request_file.write_text("logout\n", encoding="ascii")
                os.kill(pid, signal.SIGTERM)
                self.log(f"Requesting logout from MDEON session PID {pid}")
                return 0
            except FileNotFoundError:
                continue
            except ValueError:
                self.log(f"WARNING: Invalid session PID in {pid_file}")
            except ProcessLookupError:
                continue
            except OSError as exc:
                self.log(f"WARNING: Could not request logout from {pid_file}: {exc}")

        session_id = self.env.get("XDG_SESSION_ID")
        loginctl = self.resolve_command("loginctl")
        if session_id and loginctl:
            self.log(f"No MDEON PID file found. Terminating loginctl session {session_id}")
            result = self.run_command([loginctl, "terminate-session", session_id], timeout=10)
            return 0 if result is not None and result.returncode == 0 else 1

        print("mdeon-session: no running MDEON session found to logout", file=sys.stderr)
        return 1

    def resolve_command(self, command: str) -> str | None:
        command = command.strip()
        if not command:
            return None
        if "/" in command:
            path = Path(command).expanduser()
            return str(path) if path.is_file() and os.access(path, os.X_OK) else None
        return shutil.which(command, path=self.env.get("PATH"))

    def command_args(self, command: str, options: str = "") -> list[str]:
        executable = self.resolve_command(command)
        if not executable:
            return []
        try:
            return [executable, *shlex.split(options)]
        except ValueError as exc:
            self.log(f"WARNING: Invalid command options for {command}: {exc}")
            return []

    def spawn(self, key: str, argv: list[str]) -> subprocess.Popen[bytes] | None:
        if not argv:
            return None
        try:
            proc = subprocess.Popen(
                argv,
                env=self.env,
                start_new_session=True,
            )
        except OSError as exc:
            self.log(f"ERROR: Could not launch {argv[0]}: {exc}")
            return None
        self.children[key] = proc
        return proc

    def launch(
        self,
        key: str,
        command: str,
        options: str = "",
        label: str | None = None,
    ) -> subprocess.Popen[bytes] | None:
        argv = self.command_args(command, options)
        if not argv:
            self.log(f"WARNING: Command not found or invalid: {command}")
            return None
        self.log(f"Launching {label or key}: {' '.join(shlex.quote(arg) for arg in argv)}")
        return self.spawn(key, argv)

    def run_command(
        self,
        argv: list[str],
        *,
        timeout: float = 10,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                argv,
                env=self.env,
                check=False,
                capture_output=capture_output,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.log(f"WARNING: Command failed ({' '.join(argv)}): {exc}")
            return None

    def sleep(self, seconds: float) -> None:
        if self.stopping:
            raise SessionInterrupted()
        time.sleep(seconds)

    def update_session_environment(self, *variables: str) -> None:
        dbus_update = self.resolve_command("dbus-update-activation-environment")
        if dbus_update:
            result = self.run_command([dbus_update, *variables])
            if result is None or result.returncode:
                self.log("WARNING: Failed to update the D-Bus activation environment.")

        systemctl = self.resolve_command("systemctl")
        if not systemctl:
            return
        available = self.run_command([systemctl, "--user", "show-environment"])
        if available is None or available.returncode:
            return
        result = self.run_command([systemctl, "--user", "import-environment", *variables])
        if result is None or result.returncode:
            self.log("WARNING: Failed to import the session environment into systemd.")

    def start_dbus_session_if_needed(self) -> None:
        if self.env.get("DBUS_SESSION_BUS_ADDRESS"):
            return
        dbus_launch = self.resolve_command("dbus-launch")
        if not dbus_launch:
            return
        result = self.run_command([dbus_launch, "--sh-syntax"])
        if result is None or result.returncode:
            self.log("WARNING: Could not start a standalone D-Bus session.")
            return
        for line in result.stdout.splitlines():
            match = re.match(r"\s*(DBUS_SESSION_BUS_[A-Z_]+)=(.*?)\s*;?\s*$", line)
            if not match:
                continue
            key, raw_value = match.groups()
            try:
                parsed = shlex.split(raw_value)
            except ValueError:
                continue
            if parsed:
                self.env[key] = parsed[0]

    def log_wayland_environment(self, label: str) -> None:
        self.log(f"Wayland environment ({label}):")
        self.log(f"  UID/GID:              {self.uid}/{os.getgid()}")
        for key in (
            "XDG_SESSION_TYPE",
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_DESKTOP",
            "XDG_RUNTIME_DIR",
            "WAYLAND_DISPLAY",
            "DISPLAY",
        ):
            self.log(f"  {key}: {self.env.get(key, '<unset>')}")
        self.log(
            "  XDG_SEAT / XDG_VTNR:  "
            f"{self.env.get('XDG_SEAT', '<unset>')} / {self.env.get('XDG_VTNR', '<unset>')}"
        )
        self.log(
            "  D-Bus session bus:    "
            f"{'set' if self.env.get('DBUS_SESSION_BUS_ADDRESS') else 'unset'}"
        )

    def setup_x11_environment(self) -> None:
        self.log("--- X11 environment setup (Init-Agnostic) ---")
        self.env.update(
            {
                "XDG_SESSION_TYPE": "x11",
                "XDG_CURRENT_DESKTOP": "MDEON",
                "XDG_SESSION_DESKTOP": "MDEON",
                "DESKTOP_SESSION": "mdeon",
                "MDEON_SESSION_COMPOSITOR": "gnome-shell" if self.is_mutter else "",
            }
        )
        self.start_dbus_session_if_needed()
        self.update_session_environment(
            "DISPLAY",
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_TYPE",
            "XDG_SESSION_DESKTOP",
            "DESKTOP_SESSION",
            "MDEON_SESSION_COMPOSITOR",
        )

    def detect_mutter_environment(self) -> bool:
        current = self.env.get("XDG_CURRENT_DESKTOP", "").upper()
        if "GNOME" in current or "PANTHEON" in current:
            return True
        for process in ("gnome-shell", "mutter"):
            pgrep = self.resolve_command("pgrep")
            if pgrep:
                result = self.run_command([pgrep, "-x", process], timeout=2)
                if result is not None and result.returncode == 0:
                    return True
        compositor = self.cfg("WAYLAND_COMPOSITOR")
        return "mutter" in compositor or "gnome-shell" in compositor

    def setup_wayland_environment(self) -> None:
        self.log("--- Wayland environment setup (Init-Agnostic) ---")
        self.log_wayland_environment("inherited")
        self.env["XDG_SESSION_TYPE"] = "wayland"
        if not self.env.get("XDG_RUNTIME_DIR"):
            self.env["XDG_RUNTIME_DIR"] = str(self.runtime_base)
            Path(self.env["XDG_RUNTIME_DIR"]).mkdir(mode=0o700, parents=True, exist_ok=True)
            Path(self.env["XDG_RUNTIME_DIR"]).chmod(0o700)

        self.is_mutter = self.detect_mutter_environment()
        if self.is_mutter:
            self.log("Mutter/GNOME environment detected.")
        self.env.update(
            {
                "MDEON_SESSION_COMPOSITOR": "gnome-shell" if self.is_mutter else "",
                "XDG_CURRENT_DESKTOP": "MDEON",
                "XDG_SESSION_DESKTOP": "MDEON",
                "DESKTOP_SESSION": "mdeon",
                "MOZ_ENABLE_WAYLAND": "1",
                "QT_QPA_PLATFORM": "wayland;xcb",
                "GDK_BACKEND": "wayland,x11",
                "SDL_VIDEODRIVER": "wayland,x11",
                "CLUTTER_BACKEND": "wayland",
            }
        )
        self.start_dbus_session_if_needed()
        self.update_session_environment(
            "WAYLAND_DISPLAY",
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_TYPE",
            "XDG_SESSION_DESKTOP",
            "DESKTOP_SESSION",
            "QT_QPA_PLATFORM",
            "GDK_BACKEND",
        )
        self.env.pop("DISPLAY", None)
        self.log_wayland_environment("configured")
        self.log(
            "  dbus-update-activation-environment: "
            f"{self.resolve_command('dbus-update-activation-environment') or 'unavailable'}"
        )

    def find_terminal(self) -> str | None:
        candidates = [
            self.cfg("FALLBACK_TERM"),
            "foot",
            "alacritty",
            "kitty",
            "x-terminal-emulator",
            "xterm",
        ]
        return next((found for term in candidates if (found := self.resolve_command(term))), None)

    def run_fallback_terminal_master(self, message: str) -> None:
        terminal = self.find_terminal()
        if not terminal:
            self.log("CRITICAL: No fallback terminal found. Sleeping until session termination.")
            while not self.stopping:
                self.sleep(3600)
            return

        self.log(f"Session master: fallback terminal: {terminal}")
        fallback_script = (
            "printf '%s\\n' '------------------------------------------------' \"$1\" "
            "'NOTE: IF THIS TERMINAL CLOSES, THE SESSION ENDS.' "
            "'------------------------------------------------'; exec bash"
        )
        proc = self.spawn(
            "session-master",
            [
                terminal,
                "-e",
                "bash",
                "-c",
                fallback_script,
                "mdeon-fallback",
                message,
            ],
        )
        if proc is None:
            raise SessionEnded()
        while proc.poll() is None:
            self.sleep(0.2)
        raise SessionEnded()

    def autodetect_wallpaper(self) -> str:
        detected = ""
        dbus_send = self.resolve_command("dbus-send")
        if dbus_send:
            result = self.run_command(
                [
                    dbus_send,
                    "--system",
                    "--print-reply",
                    "--dest=org.freedesktop.Accounts",
                    f"/org/freedesktop/Accounts/User{self.uid}",
                    "org.freedesktop.DBus.Properties.Get",
                    "string:org.freedesktop.DisplayManager.AccountsService",
                    "string:BackgroundFile",
                ],
            )
            if result is not None:
                matches = re.findall(r'"([^"]+)"', result.stdout)
                if matches:
                    detected = matches[0]

        if not detected:
            xfconf = self.resolve_command("xfconf-query")
            if xfconf:
                result = self.run_command([xfconf, "-c", "xfce4-desktop", "-l"])
                if result is not None:
                    prop = next(
                        (line for line in result.stdout.splitlines() if "last-image" in line),
                        "",
                    )
                    if prop:
                        value = self.run_command([xfconf, "-c", "xfce4-desktop", "-p", prop])
                        if value is not None:
                            detected = value.stdout.strip()

        if not detected:
            gsettings = self.resolve_command("gsettings")
            if gsettings:
                for schema, key in (
                    ("org.gnome.desktop.background", "picture-uri"),
                    ("org.cinnamon.desktop.background", "picture-uri"),
                    ("org.mate.background", "picture-filename"),
                ):
                    result = self.run_command([gsettings, "get", schema, key])
                    if result is not None:
                        value = result.stdout.strip().strip("'")
                        if value.startswith("file://"):
                            value = value[7:]
                        if value:
                            detected = value
                            break

        greeter = Path("/etc/lightdm/slick-greeter.conf")
        if not detected and greeter.is_file():
            for line in greeter.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("background="):
                    detected = line.split("=", 1)[1]
                    break
        return detected if detected and Path(detected).is_file() else ""

    def wallpaper_value(self) -> str:
        wallpaper = self.cfg("WALLPAPER").strip()
        if wallpaper:
            return str(Path(wallpaper).expanduser())
        self.log("No wallpaper configured. Trying autodetection.")
        wallpaper = self.autodetect_wallpaper()
        if wallpaper:
            self.log(f"Autodetected wallpaper: {wallpaper}")
        else:
            self.log("No wallpaper autodetected.")
        return wallpaper

    def native_desktop_manager_running(self) -> bool:
        manager = self.children.get("desktop-manager")
        return (
            self.active_use_desktop_manager == "true"
            and manager is not None
            and manager.poll() is None
        )

    def launch_desktop_manager(self, wait_for_startup: bool = True) -> None:
        self.log("--- Desktop manager setup ---")
        if self.active_use_desktop_manager != "true":
            self.log("Desktop manager disabled.")
            return
        if not self.active_desktop_manager:
            self.log("Desktop manager enabled but not configured.")
            return
        if not self.resolve_command(self.active_desktop_manager):
            self.log(f"Desktop manager not found: {self.active_desktop_manager}")
            return
        self.wait_for_gnome_shell_extension()
        proc = self.launch(
            "desktop-manager",
            self.active_desktop_manager,
            self.active_desktop_manager_options,
            label="desktop manager",
        )
        if proc:
            if wait_for_startup:
                self.sleep(1)
            if proc.poll() is not None:
                self.log("WARNING: Desktop manager exited during startup.")

    def wait_for_gnome_shell_extension(self) -> None:
        if not self.is_mutter:
            return
        gdbus = self.resolve_command("gdbus")
        if not gdbus:
            self.log("WARNING: gdbus unavailable; cannot wait for the GNOME panel extension.")
            return
        self.log("Waiting for the GNOME panel extension before launching the desktop.")
        for _ in range(100):
            result = self.run_command(
                [
                    gdbus,
                    "call",
                    "--session",
                    "--dest",
                    "org.freedesktop.DBus",
                    "--object-path",
                    "/org/freedesktop/DBus",
                    "--method",
                    "org.freedesktop.DBus.NameHasOwner",
                    "org.mdeon.Panel.WindowManager",
                ],
                timeout=2,
            )
            if result is not None and "(true," in result.stdout:
                self.log("GNOME panel extension is ready.")
                return
            self.sleep(0.1)
        self.log("WARNING: GNOME panel extension did not become ready; continuing desktop startup.")

    def ensure_wallpaper_value(self) -> str:
        return self.wallpaper_value()

    def setup_x11_wallpaper(self) -> None:
        self.log("--- X11 wallpaper setup ---")
        if self.native_desktop_manager_running():
            self.log("Native desktop manager is active. Skipping external wallpaper setup.")
            return
        wallpaper = self.ensure_wallpaper_value()
        xwallpaper = self.resolve_command("xwallpaper")
        if wallpaper and xwallpaper:
            self.log(f"Setting X11 wallpaper: {wallpaper}")
            self.run_command([xwallpaper, "--zoom", wallpaper], timeout=15)
            timer = threading.Timer(
                2,
                self._delayed_x11_wallpaper,
                args=(xwallpaper, wallpaper),
            )
            timer.daemon = True
            timer.start()
            self.wallpaper_timers.append(timer)
            return
        xsetroot = self.resolve_command("xsetroot")
        if xsetroot:
            color = self.cfg("FALLBACK_COLOR") or "#222222"
            self.log(f"Setting X11 fallback color: {color}")
            self.run_command(
                [xsetroot, "-solid", color],
                timeout=5,
            )

    def _delayed_x11_wallpaper(self, xwallpaper: str, wallpaper: str) -> None:
        if not self.stopping and not self.native_desktop_manager_running():
            self.spawn("wallpaper", [xwallpaper, "--zoom", wallpaper])

    def setup_wayland_wallpaper(self) -> None:
        self.log("--- Wayland wallpaper setup ---")
        if self.native_desktop_manager_running():
            self.log("Native desktop manager is active. Skipping external wallpaper setup.")
            return
        swaybg = self.resolve_command("swaybg")
        if not swaybg:
            self.log("swaybg not found. Background left to compositor/default.")
            return
        wallpaper = self.ensure_wallpaper_value()
        if wallpaper:
            self.log(f"Setting Wayland wallpaper: {wallpaper}")
            argv = [swaybg, "-i", wallpaper, "-m", "fill"]
        else:
            color = self.cfg("FALLBACK_COLOR") or "#222222"
            self.log(f"Setting Wayland fallback color: {color}")
            argv = [swaybg, "-c", color, "-m", "solid_color"]
        self.spawn("wallpaper", argv)

    def launch_autostart(self) -> None:
        self.log("--- Autostart setup ---")
        manager = self.cfg("AUTOSTART_MANAGER") or "mdeon-autostart"
        options = self.cfg("AUTOSTART_MANAGER_OPTIONS")
        if self.cfg("AUTOSTART_MODE", "sequential") == "parallel":
            options = "--session-parallel"
        elif not options:
            options = "--session"
        self.launch("autostart", manager, options, label="autostart manager")

    def should_launch_volume(self, volume_exec: str) -> bool:
        base = Path(volume_exec).name
        override = self.home / ".config/autostart" / f"{base}.desktop"
        system_file = Path("/etc/xdg/autostart") / f"{base}.desktop"
        if not system_file.is_file():
            return True
        if override.is_file():
            return not any(
                line.strip() == "Hidden=true"
                for line in override.read_text(encoding="utf-8", errors="replace").splitlines()
            )
        return False

    def launch_volume(self) -> None:
        self.log("--- Volume setup ---")
        if self.active_use_volume != "true":
            self.log("Volume applet disabled.")
            return
        if not self.active_volume:
            self.log("Volume enabled but no volume program configured.")
            return
        if not self.resolve_command(self.active_volume):
            self.log(f"Volume program not found: {self.active_volume}")
            return
        if not self.should_launch_volume(self.active_volume):
            self.log("Volume applet appears managed by XDG autostart. Skipping.")
            return
        self.launch(
            "volume",
            self.active_volume,
            self.active_volume_options,
            label="volume applet",
        )

    def apply_display_settings(self) -> None:
        compositor_name = Path(self.cfg("WAYLAND_COMPOSITOR")).name
        if self.mode == "wayland" and self.is_mutter:
            self.log("Skipping saved display profile: GNOME/Mutter manages display settings.")
            return
        if self.mode == "wayland" and compositor_name == "kwin_wayland":
            self.log("Skipping saved display profile: KWin has no supported display-settings backend.")
            return
        command = self.resolve_command("mdeon-display-settings")
        if not command:
            self.log("mdeon-display-settings not found; skipping display apply")
            return

        args = ["--apply"]
        attempts = 1
        if self.mode == "wayland" and compositor_name == "labwc":
            args = ["--display-backend", "wlr-randr", "--apply"]
            attempts = 5
            self.log("Applying saved display profile with labwc's wlr-randr backend.")
        else:
            self.log("Applying display settings with mdeon-display-settings --apply")
        for attempt in range(1, attempts + 1):
            result = self.run_command([command, *args], timeout=30)
            if result is not None and result.returncode == 0:
                self.log("Display settings applied.")
                return
            status = result.returncode if result is not None else "unavailable"
            self.log(f"WARNING: Display settings attempt {attempt}/{attempts} failed with status {status}.")
            if attempt < attempts:
                self.sleep(1)
        self.log("WARNING: Unable to apply the saved display profile.")

    def wait_for_x11_wm_ready(self, timeout: int = 15) -> bool:
        self.log("Waiting for X11 window manager readiness.")
        xprop = self.resolve_command("xprop")
        manager = self.children.get("window-manager")
        for _ in range(timeout):
            if xprop:
                result = self.run_command(
                    [xprop, "-root", "_NET_SUPPORTING_WM_CHECK"],
                    timeout=2,
                )
                if result is not None and result.returncode == 0:
                    self.ready_file.touch()
                    self.log("X11 window manager is ready.")
                    return True
            if manager is None or manager.poll() is not None:
                return False
            self.sleep(1)
        return False

    def run_settings_and_reload(self) -> bool:
        settings = self.resolve_command("mdeon-settings")
        if not settings:
            return False
        proc = self.spawn("settings", [settings])
        if not proc:
            return False
        while proc.poll() is None:
            self.sleep(0.2)
        self.reload_config()
        return True

    def launch_x11_window_manager(self) -> None:
        while True:
            manager = self.cfg("WINDOW_MANAGER")
            if manager and self.resolve_command(manager):
                break
            self.log(f"ERROR: X11 window manager not found: {manager or '<empty>'}")
            if not self.run_settings_and_reload():
                self.run_fallback_terminal_master("MDEON ERROR: No X11 window manager configured.")
                raise SessionEnded()

        options = self.cfg("WINDOW_MANAGER_OPTIONS")
        self.log(f"Launching X11 WM: {manager} {options}")
        proc = self.launch("window-manager", manager, options, label="X11 window manager")
        if proc is None:
            raise SessionStartupError(f"Could not launch X11 window manager: {manager}")
        self.write_pid_file(self.x11_wm_pid_file, proc.pid)
        if not self.wait_for_x11_wm_ready():
            self.log("WARNING: X11 WM did not signal readiness.")

    def launch_x11_compositor(self) -> None:
        self.log("--- X11 compositor setup ---")
        compositor = self.cfg("WINDOW_COMPOSITOR")
        if not compositor:
            self.log("X11 compositor disabled.")
            return
        if not self.resolve_command(compositor):
            self.log(f"X11 compositor not found: {compositor}")
            return
        self.launch(
            "x11-compositor",
            compositor,
            self.cfg("WINDOW_COMPOSITOR_OPTIONS"),
            label="X11 compositor",
        )
        self.sleep(0.5)

    def run_x11_flwm_menu(self) -> None:
        menu_script = self.cfg("FLWM_MENU_SCRIPT")
        if self.cfg("WINDOW_MANAGER") == "flwm" and menu_script and os.access(menu_script, os.X_OK):
            self.launch("menu", menu_script, label="FLWM menu")

    def run_x11_session_master(self) -> None:
        self.log("--- X11 session master ---")
        if self.active_dock and self.resolve_command(self.active_dock):
            panel = self.launch(
                "dock",
                self.active_dock,
                self.active_dock_options,
                label="dock/panel",
            )
            if not panel:
                return
            while panel.poll() is None:
                manager = self.children.get("window-manager")
                if manager is not None and manager.poll() is not None:
                    self.log("X11 Window Manager died while dock was running.")
                    break
                self.sleep(1)
            self.log("X11 dock/panel exited. Session will continue without the dock/panel.")
            return
        self.run_fallback_terminal_master("MDEON X11 fallback terminal.")

    def run_x11_session(self) -> None:
        self.log("Starting MDEON X11 backend (Init-Agnostic & Stable).")
        self.setup_x11_environment()
        self.apply_display_settings()
        self.launch_x11_compositor()
        self.launch_x11_window_manager()
        self.update_session_environment("DISPLAY")
        self.launch_desktop_manager()
        self.setup_x11_wallpaper()
        self.run_x11_flwm_menu()
        self.sleep(0.2)
        self.launch_volume()
        self.launch_autostart()
        self.run_x11_session_master()

    def wayland_socket_path(self, display: str) -> Path:
        if display.startswith("/"):
            return Path(display)
        runtime = Path(self.env.get("XDG_RUNTIME_DIR") or self.runtime_base)
        return runtime / display

    def wait_for_wayland_ready(self, ticks: int = 50) -> bool:
        self.log("Waiting for Wayland socket.")
        runtime = Path(self.env.get("XDG_RUNTIME_DIR") or self.runtime_base)
        self.log(f"  Runtime directory: {runtime}")
        self.log(f"  Initial WAYLAND_DISPLAY: {self.env.get('WAYLAND_DISPLAY', '<unset>')}")
        for _ in range(ticks + 1):
            display = self.env.get("WAYLAND_DISPLAY")
            if display and self.wayland_socket_path(display).is_socket():
                self.ready_file.touch()
                self.log(f"Wayland ready: WAYLAND_DISPLAY={display}")
                return True
            for candidate in sorted(runtime.glob("wayland-[0-9]*")):
                if candidate.is_socket():
                    self.env["WAYLAND_DISPLAY"] = candidate.name
                    self.ready_file.touch()
                    self.log(f"Wayland ready: WAYLAND_DISPLAY={candidate.name}")
                    return True
            compositor = self.children.get("wayland-compositor")
            if compositor is None or compositor.poll() is not None:
                return False
            self.sleep(0.1)
        return False

    def xwayland_environment(self) -> tuple[str, str] | None:
        compositor = self.children.get("wayland-compositor")
        if compositor is None:
            return None
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                args = cmdline.read_bytes().split(b"\0")
                args = [arg.decode(errors="replace") for arg in args if arg]
            except OSError:
                continue
            if len(args) < 2 or Path(args[0]).name != "Xwayland":
                continue
            display = next((arg for arg in args[1:] if re.fullmatch(r":\d+(?:\.\d+)?", arg)), "")
            authority = ""
            for index, arg in enumerate(args[1:], 1):
                if arg == "-auth" and index + 1 < len(args):
                    authority = args[index + 1]
                    break
            if not display or not authority or not Path(authority).is_file():
                continue
            pid_match = re.search(r"/proc/(\d+)/cmdline$", str(cmdline))
            if not pid_match:
                continue
            ancestor = int(pid_match.group(1))
            while ancestor > 1:
                try:
                    status = Path(f"/proc/{ancestor}/status").read_text(encoding="ascii")
                except OSError:
                    break
                parent_match = re.search(r"^PPid:\s*(\d+)", status, re.MULTILINE)
                if not parent_match:
                    break
                parent = int(parent_match.group(1))
                if parent == compositor.pid:
                    return display, authority
                ancestor = parent
        return None

    def wait_for_xwayland_display(self, ticks: int = 100) -> bool:
        for _ in range(ticks):
            result = self.xwayland_environment()
            if result:
                self.env["DISPLAY"], self.env["XAUTHORITY"] = result
                self.log(f"Xwayland ready: DISPLAY={result[0]}")
                self.log("Xwayland authorization file detected.")
                return True
            compositor = self.children.get("wayland-compositor")
            if compositor is None or compositor.poll() is not None:
                return False
            self.sleep(0.1)
        self.log("WARNING: No new Xwayland display socket appeared.")
        return False

    def ensure_wayland_compositor_config(self, compositor: str) -> None:
        comp_name = Path(compositor).name
        options = self.cfg("WAYLAND_COMPOSITOR_OPTIONS")
        if re.search(r"(?:^|\s)(?:-c|--config)(?:\s|=)", options):
            self.log("Custom compositor config flag detected. Not injecting config.")
            return
        configs: dict[str, tuple[str, tuple[str, ...]]] = {
            "sway": ("config", ("/etc/sway/config", "/usr/local/etc/sway/config")),
            "wayfire": (
                "wayfire.ini",
                (
                    "/usr/share/wayfire/wayfire.ini",
                    "/etc/wayfire/wayfire.ini",
                    "/usr/share/doc/wayfire/wayfire.ini",
                ),
            ),
            "hyprland": (
                "hyprland.conf",
                ("/usr/share/hyprland/hyprland.conf", "/etc/hyprland/hyprland.conf"),
            ),
            "weston": ("weston.ini", ("/etc/xdg/weston/weston.ini",)),
            "river": ("init", ("/usr/share/river/example/init", "/etc/river/init")),
        }
        if comp_name not in configs:
            self.log(f"Compositor '{comp_name}' will use its default config location.")
            return
        filename, defaults = configs[comp_name]
        config_dir = self.config_dir / comp_name
        config_dir.mkdir(parents=True, exist_ok=True)
        conf_file = config_dir / filename
        if not conf_file.exists():
            source = next((Path(item) for item in defaults if Path(item).is_file()), None)
            if source:
                shutil.copyfile(source, conf_file)
                conf_file.chmod(0o644)
                self.log(f"Copied default config for {comp_name} from {source}")
            else:
                conf_file.touch()
                self.log(f"Created empty config for {comp_name} at {conf_file}")
            if comp_name == "river":
                conf_file.chmod(0o755)
        self.config["WAYLAND_COMPOSITOR_OPTIONS"] = (
            f"-c {shlex.quote(str(conf_file))} {options}".strip()
        )

    def log_wayland_startup_failure(self, compositor_path: str) -> None:
        runtime = Path(self.env.get("XDG_RUNTIME_DIR") or self.runtime_base)
        self.log("Wayland startup diagnostics:")
        self.log(f"  Compositor:           {compositor_path}")
        self.log(f"  Compositor options:   {self.cfg('WAYLAND_COMPOSITOR_OPTIONS') or '<none>'}")
        self.log(f"  Runtime directory:    {runtime}")
        try:
            stat = runtime.stat()
            self.log(f"  Runtime permissions:  {stat.st_mode & 0o777:04o}")
            for entry in runtime.iterdir():
                self.log(f"    {entry.name}")
        except OSError as exc:
            self.log(f"  Runtime directory unavailable: {exc}")
        self.log_wayland_environment("at compositor startup failure")
        compositor = self.children.get("wayland-compositor")
        if compositor is not None:
            self.log(f"  Compositor PID:       {compositor.pid}")
            if compositor.poll() is None:
                self.log("  Compositor process is still running.")
            else:
                self.log(f"  Compositor exit status: {compositor.returncode}")

    def launch_wayland_compositor(self) -> None:
        self.log("--- Wayland compositor launch ---")
        compositor = self.cfg("WAYLAND_COMPOSITOR") or "labwc"
        options = self.cfg("WAYLAND_COMPOSITOR_OPTIONS")
        if Path(compositor).name == "kwin_wayland":
            wrapper = self.resolve_command("kwin_wayland_wrapper")
            if wrapper:
                compositor = wrapper
                self.log("Using the KWin session wrapper.")
            try:
                option_args = shlex.split(options)
            except ValueError as exc:
                raise SessionStartupError(f"Invalid Wayland compositor options: {exc}") from exc
            if "--xwayland" not in option_args:
                option_args.append("--xwayland")
            options = " ".join(shlex.quote(arg) for arg in option_args)

        while not self.resolve_command(compositor):
            self.log(f"ERROR: Wayland compositor not found: {compositor or '<empty>'}")
            if not self.run_settings_and_reload():
                self.run_fallback_terminal_master("MDEON ERROR: No Wayland compositor configured.")
                raise SessionEnded()
            compositor = self.cfg("WAYLAND_COMPOSITOR") or "labwc"
            options = self.cfg("WAYLAND_COMPOSITOR_OPTIONS")

        self.ensure_wayland_compositor_config(compositor)
        options = self.cfg("WAYLAND_COMPOSITOR_OPTIONS")
        resolved = self.resolve_command(compositor)
        if not resolved:
            raise SessionStartupError(f"Could not resolve Wayland compositor: {compositor}")
        self.log(f"Launching Wayland compositor: {compositor} {options}")
        self.log(f"Resolved compositor executable: {resolved}")
        proc = self.launch(
            "wayland-compositor",
            compositor,
            options,
            label="Wayland compositor",
        )
        if proc is None:
            raise SessionStartupError(f"Could not launch Wayland compositor: {compositor}")
        self.write_pid_file(self.wayland_pid_file, proc.pid)
        if not self.wait_for_wayland_ready():
            self.log("CRITICAL: Wayland compositor failed to create a socket within 5 seconds.")
            self.log_wayland_startup_failure(compositor)
            raise SessionStartupError("Wayland compositor did not create a socket.")

    def disable_gnome_shell_panels(self) -> None:
        gsettings = self.resolve_command("gsettings")
        if not gsettings:
            return
        values = (
            ("org.gnome.shell", "disabled-extensions", "['dash-to-dock@micahflee.com','ubuntu-dock@ubuntu.com']"),
            ("org.gnome.shell.extensions.dash-to-dock", "dock-fixed", "false"),
            ("org.gnome.shell.extensions.dash-to-dock", "extend-height", "false"),
            ("org.gnome.shell.extensions.dash-to-dock", "show-apps-at-top", "false"),
        )
        for schema, key, value in values:
            self.run_command([gsettings, "set", schema, key, value], timeout=5)
        self.log("Disabled GNOME dock extensions before launching the MDEON panel.")

    def run_wayland_menu_if_needed(self) -> None:
        self.log("--- Wayland menu fallback check ---")
        if self.active_dock and self.resolve_command(self.active_dock):
            self.log("Dock/panel exists. Skipping MENU_SCRIPT.")
            return
        menu_script = self.cfg("MENU_SCRIPT")
        if menu_script and os.access(menu_script, os.X_OK):
            self.launch("menu", menu_script, label="Wayland menu")

    def start_wayland_session_master(
        self,
    ) -> tuple[bool, subprocess.Popen[bytes] | None]:
        self.log("--- Wayland session master ---")
        self.env.pop("DESKTOP_STARTUP_ID", None)
        self.env.pop("GIO_LAUNCHED_DESKTOP_FILE", None)
        self.env.pop("XDG_ACTIVATION_TOKEN", None)
        if self.is_mutter:
            self.disable_gnome_shell_panels()

        if self.active_dock and self.resolve_command(self.active_dock):
            return (
                True,
                self.launch(
                    "dock",
                    self.active_dock,
                    self.active_dock_options,
                    label="dock/panel",
                ),
            )
        return False, None

    def run_wayland_session_master(
        self,
        panel_configured: bool,
        panel: subprocess.Popen[bytes] | None,
    ) -> None:
        if panel_configured:
            if panel is None:
                return
            while True:
                compositor = self.children.get("wayland-compositor")
                if compositor is not None and compositor.poll() is not None:
                    self.log("Wayland compositor exited while dock/panel was running.")
                    return
                if panel.poll() is not None:
                    self.log(f"Wayland dock/panel exited with status: {panel.returncode}")
                    self.run_fallback_terminal_master(
                        "MDEON Wayland panel failed to start. Closing this terminal ends the session."
                    )
                    return
                self.sleep(0.5)
        self.run_fallback_terminal_master("MDEON Wayland fallback terminal.")

    def run_wayland_session(self) -> None:
        self.log("Starting MDEON Wayland backend (Init-Agnostic & Stable).")
        self.setup_wayland_environment()
        self.launch_wayland_compositor()
        self.apply_display_settings()
        activation_vars = [
            "WAYLAND_DISPLAY",
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_TYPE",
            "XDG_SESSION_DESKTOP",
            "DESKTOP_SESSION",
            "QT_QPA_PLATFORM",
            "GDK_BACKEND",
            "MDEON_SESSION_COMPOSITOR",
        ]
        if self.is_mutter:
            self.wait_for_xwayland_display()
        if self.env.get("DISPLAY"):
            activation_vars.append("DISPLAY")
        if self.env.get("XAUTHORITY"):
            activation_vars.append("XAUTHORITY")
        self.update_session_environment(*activation_vars)
        self.launch_desktop_manager(wait_for_startup=self.is_mutter)
        self.setup_wayland_wallpaper()
        self.run_wayland_menu_if_needed()
        if self.is_mutter:
            self.sleep(0.2)
            panel_configured, panel = False, None
        else:
            panel_configured, panel = self.start_wayland_session_master()
        if not self.is_mutter and self.wait_for_xwayland_display():
            self.update_session_environment("DISPLAY", "XAUTHORITY")
        self.launch_volume()
        self.launch_autostart()
        if self.is_mutter:
            panel_configured, panel = self.start_wayland_session_master()
        self.run_wayland_session_master(panel_configured, panel)

    def cleanup_old_logs(self) -> None:
        try:
            keep = max(1, int(self.cfg("DEBUG_LOG_MAX_FILES", "5")))
        except ValueError:
            keep = 5
        logs = sorted(
            self.log_dir.glob(f"mdeon-{self.mode}_*.log"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for path in logs[keep:]:
            try:
                path.unlink()
            except OSError as exc:
                self.log(f"WARNING: Could not remove old log {path}: {exc}")

    def cleanup(self) -> None:
        if self.cleaned:
            return
        self.cleaned = True
        self.stopping = True
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            signal.signal(signum, signal.SIG_IGN)
        for timer in self.wallpaper_timers:
            timer.cancel()
        if self.owns_runtime:
            self.log("=== Cleanup started ===")

        if self.owns_runtime:
            for key in CHILD_SHUTDOWN_ORDER:
                proc = self.children.get(key)
                if proc is None:
                    continue
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    self.log(f"WARNING: Could not stop {key} process group: {exc}")
            time.sleep(0.5)
            for key in CHILD_SHUTDOWN_ORDER:
                proc = self.children.get(key)
                if proc is None:
                    continue
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    self.log(f"WARNING: Could not force-stop {key} process group: {exc}")
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self.log(f"WARNING: {key} process did not exit after SIGKILL.")

            self.remove_owned_file(self.ready_file)
            wayland = self.children.get("wayland-compositor")
            if wayland:
                self.remove_owned_file(self.wayland_pid_file, str(wayland.pid))
            window_manager = self.children.get("window-manager")
            if window_manager:
                self.remove_owned_file(self.x11_wm_pid_file, str(window_manager.pid))
            self.remove_owned_file(self.logout_request_file)
            self.remove_owned_file(self.session_pid_file, str(os.getpid()))
            try:
                self.runtime_dir.rmdir()
            except OSError:
                pass
            self.cleanup_old_logs()
            self.log("=== Session ended ===")

        if self._session_lock is not None:
            self._session_lock.close()
            self._session_lock = None
        self.close_logging()

    def run(self, logout: bool = False) -> int:
        self.prepare(load_config=not logout)
        if logout:
            result = self.request_logout()
            self.close_logging()
            return result
        self.install_signal_handlers()
        self.write_pid_file(self.session_pid_file, os.getpid())
        try:
            if self.mode == "x11":
                self.run_x11_session()
            else:
                self.run_wayland_session()
            self.log("Session master exited.")
            return 0
        except SessionEnded:
            self.log("Session master exited.")
            return 0
        except SessionInterrupted as exc:
            self.log(f"Received shutdown signal {exc}.")
            return 0
        except SessionStartupError as exc:
            self.log(f"ERROR: {exc}", logging.ERROR)
            return 1
        finally:
            self.cleanup()


def main(argv: list[str] | None = None) -> int:
    try:
        mode, logout = parse_session_mode(
            list(sys.argv[1:] if argv is None else argv),
            dict(os.environ),
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    manager = MdeonSessionManager(mode)
    try:
        return manager.run(logout=logout)
    except (OSError, SessionStartupError) as exc:
        manager.log(f"ERROR: {exc}", logging.ERROR)
        manager.cleanup()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
