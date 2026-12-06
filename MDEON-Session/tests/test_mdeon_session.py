import importlib.util
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from subprocess import PIPE, STDOUT, Popen, TimeoutExpired
from unittest.mock import DEFAULT, patch


ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_loader(
    "mdeon_session_module",
    SourceFileLoader(
        "mdeon_session_module",
        str(ROOT / "usr/bin/mdeon-session.py"),
    ),
)
SESSION_MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SESSION_MODULE)


class MdeonSessionManagerTests(unittest.TestCase):
    @staticmethod
    def write_executable(path, content):
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    @staticmethod
    def terminate_process(process):
        if process.poll() is not None:
            return
        process.send_signal(signal.SIGTERM)
        try:
            process.communicate(timeout=5)
        except TimeoutExpired:
            process.kill()
            process.communicate()

    def test_session_mode_selection_preserves_defaults_and_logout_mode(self):
        self.assertEqual(SESSION_MODULE.parse_session_mode([], {})[0], "x11")
        self.assertEqual(
            SESSION_MODULE.parse_session_mode([], {"XDG_SESSION_TYPE": "wayland"})[0],
            "wayland",
        )
        self.assertEqual(
            SESSION_MODULE.parse_session_mode(["--logout"], {}),
            ("wayland", True),
        )
        self.assertEqual(
            SESSION_MODULE.parse_session_mode(["logout"], {"XDG_SESSION_TYPE": "x11"}),
            ("x11", True),
        )

    def test_config_parser_reads_settings_format_and_ignores_comments(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = Path(temp_dir) / "mdeon.conf"
            config.write_text(
                '# ignored\n'
                'WINDOW_MANAGER="xfwm4"\n'
                'WINDOW_MANAGER_OPTIONS="--replace"\n'
                'WALLPAPER=""\n',
                encoding="utf-8",
            )

            values = SESSION_MODULE.parse_config(config)

        self.assertEqual(
            values,
            {
                "WINDOW_MANAGER": "xfwm4",
                "WINDOW_MANAGER_OPTIONS": "--replace",
                "WALLPAPER": "",
            },
        )

    def test_backend_resolution_preserves_configured_panel_and_polkit_autostart(self):
        manager = SESSION_MODULE.MdeonSessionManager(
            "wayland",
            env={"HOME": "/tmp", "PATH": os.environ.get("PATH", "")},
        )
        manager.config = {
            "WAYLAND_DOCK_CMD": "mdeon-panel",
            "WAYLAND_DOCK_CMD_OPTIONS": "--session-mode wayland",
            "AUTOSTART_MANAGER": "/usr/bin/mdeon-autostart",
            "AUTOSTART_MANAGER_OPTIONS": "--session",
        }

        manager.resolve_backend_settings()

        self.assertEqual(manager.active_dock, "mdeon-panel")
        self.assertEqual(manager.active_dock_options, "--session-mode wayland")
        self.assertEqual(manager.cfg("AUTOSTART_MANAGER"), "/usr/bin/mdeon-autostart")
        self.assertEqual(manager.cfg("AUTOSTART_MANAGER_OPTIONS"), "--session")

    def test_mutter_keeps_xwayland_and_shell_panel_startup_order(self):
        manager = SESSION_MODULE.MdeonSessionManager("wayland", env={})
        manager.is_mutter = True
        events = []

        def record(name, result=None):
            def callback(*args, **kwargs):
                events.append(name)
                return result

            return callback

        methods = (
            "setup_wayland_environment",
            "launch_wayland_compositor",
            "apply_display_settings",
            "wait_for_xwayland_display",
            "update_session_environment",
            "launch_desktop_manager",
            "setup_wayland_wallpaper",
            "run_wayland_menu_if_needed",
            "sleep",
            "launch_volume",
            "launch_autostart",
            "start_wayland_session_master",
            "run_wayland_session_master",
        )
        with patch.multiple(manager, **{name: DEFAULT for name in methods}) as mocks:
            for name in methods:
                mocks[name].side_effect = record(name)
            mocks["start_wayland_session_master"].side_effect = record(
                "start_wayland_session_master", (True, object())
            )

            manager.run_wayland_session()

        self.assertLess(
            events.index("wait_for_xwayland_display"),
            events.index("launch_desktop_manager"),
        )
        self.assertLess(
            events.index("launch_autostart"),
            events.index("start_wayland_session_master"),
        )
        mocks["launch_desktop_manager"].assert_called_once_with(wait_for_startup=True)

    def test_cleanup_terminates_session_child_and_removes_its_pid_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = {
                "HOME": str(root / "home"),
                "PATH": os.environ.get("PATH", ""),
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_RUNTIME_DIR": str(root / "runtime"),
                "XDG_STATE_HOME": str(root / "state"),
            }
            manager = SESSION_MODULE.MdeonSessionManager("x11", env=env)
            manager.prepare(load_config=False)
            manager.acquire_session_lock()
            manager.write_pid_file(manager.session_pid_file, os.getpid())
            sleep = shutil.which("sleep")
            assert sleep is not None
            proc = manager.spawn("session-master", [sleep, "30"])
            self.assertIsNotNone(proc)

            with patch.object(SESSION_MODULE.signal, "signal"):
                manager.cleanup()

            self.assertIsNotNone(proc.poll())
            self.assertFalse(manager.session_pid_file.exists())
            self.assertFalse(manager.runtime_dir.exists())

    def test_only_one_manager_can_own_a_backend_runtime(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = {
                "HOME": str(root / "home"),
                "PATH": os.environ.get("PATH", ""),
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_RUNTIME_DIR": str(root / "runtime"),
                "XDG_STATE_HOME": str(root / "state"),
            }
            first = SESSION_MODULE.MdeonSessionManager("wayland", env=env)
            second = SESSION_MODULE.MdeonSessionManager("wayland", env=env)
            first.prepare(load_config=False)
            second.prepare(load_config=False)
            first.acquire_session_lock()

            with self.assertRaises(SESSION_MODULE.SessionStartupError):
                second.acquire_session_lock()

            with patch.object(SESSION_MODULE.signal, "signal"):
                second.cleanup()
                first.cleanup()

    def test_logout_signals_the_session_pid_and_records_the_request(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = {
                "HOME": str(root / "home"),
                "PATH": os.environ.get("PATH", ""),
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_RUNTIME_DIR": str(root / "runtime"),
                "XDG_STATE_HOME": str(root / "state"),
            }
            manager = SESSION_MODULE.MdeonSessionManager("x11", env=env)
            manager.prepare(load_config=False)
            manager.session_pid_file.write_text("424242\n", encoding="ascii")

            with patch.object(SESSION_MODULE.os, "kill") as send_signal:
                result = manager.request_logout()

            self.assertEqual(result, 0)
            send_signal.assert_called_once_with(424242, signal.SIGTERM)
            self.assertEqual(manager.logout_request_file.read_text(), "logout\n")
            manager.close_logging()

    def test_x11_session_keeps_panel_and_polkit_autostart_and_avoids_wallpaper_conflict(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            trace = root / "launches.log"
            wallpaper = root / "wallpaper.jpg"
            wallpaper.touch()
            trace_template = (
                "#!/bin/sh\n"
                "printf '%s %s\\n' \"$(basename \"$0\")\" \"$*\" >> \"$MDEON_TEST_TRACE\"\n"
            )
            for name in ("fake-wm", "mdeon-desktop", "mdeon-panel"):
                self.write_executable(
                    fake_bin / name,
                    trace_template + "exec /bin/sleep 30\n",
                )
            for name in ("mdeon-autostart",):
                self.write_executable(fake_bin / name, trace_template)
            self.write_executable(fake_bin / "mdeon-display-settings", "#!/bin/sh\nexit 0\n")
            self.write_executable(fake_bin / "xprop", "#!/bin/sh\nexit 0\n")
            self.write_executable(fake_bin / "systemctl", "#!/bin/sh\nexit 1\n")
            self.write_executable(
                fake_bin / "xwallpaper",
                trace_template + "exit 0\n",
            )
            visibility = fake_bin / "mdeon-session-visibility"
            self.write_executable(visibility, "#!/bin/sh\nexit 0\n")

            config_dir = root / "config/mdeon"
            config_dir.mkdir(parents=True)
            (config_dir / "mdeon.conf").write_text(
                f'WINDOW_MANAGER="fake-wm"\n'
                f'WINDOW_MANAGER_OPTIONS=""\n'
                f'X11_DESKTOP_MANAGER="mdeon-desktop"\n'
                f'X11_USE_DESKTOP_MANAGER="true"\n'
                f'X11_DOCK_CMD="mdeon-panel"\n'
                f'X11_DOCK_CMD_OPTIONS="--panel-flag"\n'
                f'WALLPAPER="{wallpaper}"\n'
                f'AUTOSTART_MANAGER="mdeon-autostart"\n'
                f'AUTOSTART_MANAGER_OPTIONS="--session"\n'
                f'USE_VOLUME="false"\n'
                f'WINDOW_COMPOSITOR=""\n',
                encoding="utf-8",
            )
            env = os.environ.copy()
            env.update(
                {
                    "HOME": str(root / "home"),
                    "PATH": f"{fake_bin}:{env['PATH']}",
                    "XDG_CONFIG_HOME": str(root / "config"),
                    "XDG_RUNTIME_DIR": str(root / "runtime"),
                    "XDG_STATE_HOME": str(root / "state"),
                    "MDEON_SESSION_VISIBILITY": str(visibility),
                    "MDEON_TEST_TRACE": str(trace),
                    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
                }
            )
            session = Popen(
                [str(ROOT / "usr/bin/mdeon-session.py"), "x11"],
                env=env,
                stdout=PIPE,
                stderr=STDOUT,
                text=True,
            )
            self.addCleanup(self.terminate_process, session)
            runtime_dir = Path(env["XDG_RUNTIME_DIR"]) / "session-x11"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if trace.is_file() and "mdeon-panel" in trace.read_text(encoding="utf-8"):
                    break
                if session.poll() is not None:
                    output, _ = session.communicate()
                    self.fail(f"Session exited before launching panel:\n{output}")
                time.sleep(0.05)

            if not trace.is_file():
                session.send_signal(signal.SIGTERM)
                output, _ = session.communicate(timeout=5)
                self.fail(f"Session did not launch its panel:\n{output}")
            self.assertTrue(trace.is_file())
            launches = trace.read_text(encoding="utf-8")
            self.assertIn("mdeon-panel --panel-flag", launches)
            self.assertIn("mdeon-autostart --session", launches)
            self.assertNotIn("xwallpaper", launches)
            self.assertTrue((runtime_dir / "session.pid").is_file())

            session.send_signal(signal.SIGTERM)
            try:
                output, _ = session.communicate(timeout=10)
            except TimeoutExpired:
                session.kill()
                session.communicate()
                self.fail("Session manager did not shut down after SIGTERM")

            self.assertEqual(session.returncode, 0, output)
            self.assertFalse(runtime_dir.exists())

    def test_wayland_session_waits_for_compositor_and_keeps_configured_panel(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            trace = root / "launches.log"
            auth_file = root / "xwayland.auth"
            auth_file.touch()
            self.write_executable(fake_bin / "pgrep", "#!/bin/sh\nexit 1\n")
            self.write_executable(fake_bin / "dbus-update-activation-environment", "#!/bin/sh\nexit 0\n")
            self.write_executable(fake_bin / "mdeon-display-settings", "#!/bin/sh\nexit 0\n")
            self.write_executable(fake_bin / "systemctl", "#!/bin/sh\nexit 1\n")
            self.write_executable(fake_bin / "mdeon-session-visibility", "#!/bin/sh\nexit 0\n")
            self.write_executable(
                fake_bin / "Xwayland",
                "#!/bin/bash\n"
                "exec -a Xwayland /usr/bin/python3 -c 'import time; time.sleep(30)' \"$@\"\n",
            )
            compositor = (
                "#!/usr/bin/env python3\n"
                "import os, socket, subprocess, time\n"
                "path = os.path.join(os.environ['XDG_RUNTIME_DIR'], 'wayland-0')\n"
                "sock = socket.socket(socket.AF_UNIX)\n"
                "sock.bind(path)\n"
                "sock.listen()\n"
                "time.sleep(1.5)\n"
                "subprocess.Popen([os.path.join(os.path.dirname(__file__), 'Xwayland'), "
                "':88', '-auth', os.environ['MDEON_TEST_AUTH']])\n"
                "time.sleep(30)\n"
            )
            self.write_executable(fake_bin / "labwc", compositor)
            trace_template = (
                "#!/bin/sh\n"
                "printf '%s %s\\n' \"$(basename \"$0\")\" \"$*\" >> \"$MDEON_TEST_TRACE\"\n"
            )
            for name in ("mdeon-desktop", "mdeon-panel"):
                self.write_executable(
                    fake_bin / name,
                    trace_template + "exec /bin/sleep 30\n",
                )
            self.write_executable(fake_bin / "mdeon-autostart", trace_template)

            config_dir = root / "config/mdeon"
            config_dir.mkdir(parents=True)
            (config_dir / "mdeon.conf").write_text(
                'WAYLAND_COMPOSITOR="labwc"\n'
                'WAYLAND_COMPOSITOR_OPTIONS=""\n'
                'WAYLAND_DESKTOP_MANAGER="mdeon-desktop"\n'
                'WAYLAND_USE_DESKTOP_MANAGER="true"\n'
                'WAYLAND_DOCK_CMD="mdeon-panel"\n'
                'WAYLAND_DOCK_CMD_OPTIONS="--wayland-panel-flag"\n'
                'AUTOSTART_MANAGER="mdeon-autostart"\n'
                'AUTOSTART_MANAGER_OPTIONS="--session"\n'
                'USE_VOLUME="false"\n',
                encoding="utf-8",
            )
            env = os.environ.copy()
            env.update(
                {
                    "HOME": str(root / "home"),
                    "PATH": f"{fake_bin}:{env['PATH']}",
                    "XDG_CONFIG_HOME": str(root / "config"),
                    "XDG_RUNTIME_DIR": str(root / "runtime"),
                    "XDG_STATE_HOME": str(root / "state"),
                    "MDEON_SESSION_VISIBILITY": str(fake_bin / "mdeon-session-visibility"),
                    "MDEON_TEST_AUTH": str(auth_file),
                    "MDEON_TEST_TRACE": str(trace),
                    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
                }
            )
            session = Popen(
                [str(ROOT / "usr/bin/mdeon-session.py"), "wayland"],
                env=env,
                stdout=PIPE,
                stderr=STDOUT,
                text=True,
            )
            self.addCleanup(self.terminate_process, session)
            runtime_dir = Path(env["XDG_RUNTIME_DIR"]) / "session-wayland"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if trace.is_file():
                    launches = trace.read_text(encoding="utf-8")
                    if "mdeon-panel" in launches and "mdeon-autostart" in launches:
                        break
                if session.poll() is not None:
                    output, _ = session.communicate()
                    self.fail(f"Session exited before launching panel:\n{output}")
                time.sleep(0.05)

            if not trace.is_file():
                session.send_signal(signal.SIGTERM)
                output, _ = session.communicate(timeout=5)
                self.fail(f"Wayland session did not launch its panel:\n{output}")
            self.assertTrue(trace.is_file())
            launches = trace.read_text(encoding="utf-8")
            self.assertIn("mdeon-panel --wayland-panel-flag", launches)
            self.assertIn("mdeon-autostart --session", launches)
            session_log = next((root / "state/mdeon/logs").glob("mdeon-wayland_*.log"))
            log_contents = session_log.read_text(encoding="utf-8")
            self.assertIn("Xwayland ready:", log_contents)
            self.assertLess(
                log_contents.index("Launching dock/panel:"),
                log_contents.index("Xwayland ready:"),
            )
            self.assertTrue((runtime_dir / "session.pid").is_file())
            compositor_pid = int(
                (runtime_dir / "wayland-compositor.pid").read_text(encoding="ascii").strip()
            )
            self.assertGreater(compositor_pid, 1)

            session.send_signal(signal.SIGTERM)
            try:
                output, _ = session.communicate(timeout=10)
            except TimeoutExpired:
                session.kill()
                session.communicate()
                self.fail("Session manager did not shut down after SIGTERM")

            self.assertEqual(session.returncode, 0, output)
            self.assertFalse(runtime_dir.exists())


if __name__ == "__main__":
    unittest.main()
