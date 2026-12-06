import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
AUTOSTART_PATH = ROOT / "usr/bin/mdeon-autostart"
sys.dont_write_bytecode = True
sys.path.insert(0, str(AUTOSTART_PATH.parent))
try:
    SPEC = importlib.util.spec_from_loader(
        "mdeon_autostart_module",
        SourceFileLoader("mdeon_autostart_module", str(AUTOSTART_PATH)),
    )
    AUTOSTART_MODULE = importlib.util.module_from_spec(SPEC)
    with patch("ctypes.CDLL", side_effect=OSError):
        SPEC.loader.exec_module(AUTOSTART_MODULE)
finally:
    sys.path.remove(str(AUTOSTART_PATH.parent))


class MdeonAutostartTests(unittest.TestCase):
    def test_no_process_check_skips_probes_and_reports_unchecked_status(self):
        desktop_file = unittest.mock.Mock()
        desktop_file.get.side_effect = lambda key, default="": {
            "Exec": "demo",
            "Name": "Demo",
        }.get(key, default)
        desktop_file.enabled.return_value = True
        output = io.StringIO()

        with (
            patch.object(AUTOSTART_MODULE, "CHECK_PROCESS_STATUS", True),
            patch.object(AUTOSTART_MODULE, "collect_entries"),
            patch.object(
                AUTOSTART_MODULE,
                "ENTRY_FILE",
                {"demo.desktop": "/tmp/demo.desktop"},
            ),
            patch.object(AUTOSTART_MODULE, "DesktopFile", return_value=desktop_file),
            patch.object(AUTOSTART_MODULE, "command_exists") as command_exists,
            patch.object(
                sys,
                "argv",
                ["mdeon-autostart", "--list", "--no-process-check"],
            ),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(AUTOSTART_MODULE.main(), 0)

        command_exists.assert_not_called()
        self.assertIn("demo.desktop\tenabled\tnot checked", output.getvalue())

    def test_session_mode_remains_one_shot(self):
        with (
            patch.object(AUTOSTART_MODULE, "CHECK_PROCESS_STATUS", True),
            patch.object(AUTOSTART_MODULE, "execute_entries") as execute_entries,
            patch.object(AUTOSTART_MODULE, "run_process_monitor") as run_monitor,
            patch.object(sys, "argv", ["mdeon-autostart", "--session"]),
        ):
            self.assertEqual(AUTOSTART_MODULE.main(), 0)

        execute_entries.assert_called_once_with()
        run_monitor.assert_not_called()

    def test_monitor_rejects_disabled_process_checks(self):
        with (
            patch.object(AUTOSTART_MODULE, "run_process_monitor") as run_monitor,
            patch.object(AUTOSTART_MODULE.logger, "error"),
            patch.object(
                sys,
                "argv",
                ["mdeon-autostart", "--monitor", "--no-process-check"],
            ),
        ):
            self.assertEqual(AUTOSTART_MODULE.main(), 2)

        run_monitor.assert_not_called()

    def test_monitor_selection_requires_enabled_entry_opt_in(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            system_dir = Path(temp_dir) / "system"
            user_dir = Path(temp_dir) / "user"
            system_dir.mkdir()
            user_dir.mkdir()
            (user_dir / "watched.desktop").write_text(
                "[Desktop Entry]\n"
                "Name=Watched\n"
                "Exec=/bin/sleep 30\n"
                "X-MDEON-Autostart-Monitor=true\n",
                encoding="utf-8",
            )
            (user_dir / "unmarked.desktop").write_text(
                "[Desktop Entry]\nName=Unmarked\nExec=/bin/sleep 30\n",
                encoding="utf-8",
            )
            (user_dir / "disabled.desktop").write_text(
                "[Desktop Entry]\n"
                "Name=Disabled\n"
                "Exec=/bin/sleep 30\n"
                "Hidden=true\n"
                "X-MDEON-Autostart-Monitor=true\n",
                encoding="utf-8",
            )

            with (
                patch.object(AUTOSTART_MODULE, "SYSTEM_DIR", str(system_dir)),
                patch.object(AUTOSTART_MODULE, "USER_DIR", str(user_dir)),
                patch.object(AUTOSTART_MODULE, "get_active_profile", return_value="default"),
                patch.object(AUTOSTART_MODULE, "load_profile_disabled_entries", return_value=set()),
            ):
                entries = AUTOSTART_MODULE.collect_monitored_entries()

        self.assertEqual(set(entries), {"watched.desktop"})

    def test_monitor_keeps_the_profile_selected_when_it_started(self):
        class StopAfterOnePoll:
            def __init__(self):
                self.checks = 0

            def is_set(self):
                self.checks += 1
                return self.checks > 1

            def wait(self, _seconds):
                return False

        with (
            patch.object(
                AUTOSTART_MODULE,
                "get_active_profile",
                return_value="gaming",
            ) as active_profile,
            patch.object(
                AUTOSTART_MODULE,
                "collect_monitored_entries",
                return_value={},
            ) as collect,
            patch.object(AUTOSTART_MODULE.time, "monotonic", return_value=0.0),
        ):
            AUTOSTART_MODULE.monitor_autostart_entries(StopAfterOnePoll())

        active_profile.assert_called_once_with()
        collect.assert_called_once_with("gaming")

    def test_monitor_matches_exact_executable_and_arguments(self):
        with (
            patch.object(AUTOSTART_MODULE, "command_exists", return_value=True),
            patch.object(
                AUTOSTART_MODULE.subprocess,
                "check_output",
                return_value=(
                    "99999999 /usr/bin/demolition --service\n"
                    "99999998 /usr/bin/demo --service\n"
                ),
            ),
        ):
            self.assertTrue(
                AUTOSTART_MODULE.is_managed_process_running(
                    "/usr/bin/demo --service",
                    "demo.desktop",
                )
            )

        with (
            patch.object(AUTOSTART_MODULE, "command_exists", return_value=True),
            patch.object(
                AUTOSTART_MODULE.subprocess,
                "check_output",
                return_value="99999999 /usr/bin/demolition --service\n",
            ),
        ):
            self.assertFalse(
                AUTOSTART_MODULE.is_managed_process_running(
                    "/usr/bin/demo --service",
                    "demo.desktop",
                )
            )

    def test_monitor_restarts_are_bounded(self):
        class StopAfterIterations:
            def __init__(self):
                self.iterations = 0
                self.now = 0.0

            def is_set(self):
                return self.iterations >= 7

            def wait(self, timeout):
                self.iterations += 1
                self.now += timeout
                return self.is_set()

        stop_event = StopAfterIterations()
        with (
            patch.object(
                AUTOSTART_MODULE,
                "collect_monitored_entries",
                return_value={"watched.desktop": {"exec": "/bin/sleep 30"}},
            ),
            patch.object(
                AUTOSTART_MODULE,
                "is_managed_process_running",
                side_effect=[True] + [False] * 8,
            ),
            patch.object(AUTOSTART_MODULE, "detached_exec", return_value="") as launch,
            patch.object(AUTOSTART_MODULE, "MONITOR_RESTART_LIMIT", 2),
            patch.object(AUTOSTART_MODULE, "MONITOR_RESTART_BASE_SECONDS", 0),
            patch.object(AUTOSTART_MODULE, "MONITOR_START_GRACE_SECONDS", 0),
            patch.object(AUTOSTART_MODULE, "MONITOR_POLL_SECONDS", 1),
            patch.object(AUTOSTART_MODULE.time, "monotonic", side_effect=lambda: stop_event.now),
        ):
            AUTOSTART_MODULE.monitor_autostart_entries(stop_event)

        self.assertEqual(launch.call_count, 2)

    def test_monitor_does_not_launch_apps_before_observing_them_running(self):
        class StopAfterOneCycle:
            stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _timeout):
                self.stopped = True

        with (
            patch.object(
                AUTOSTART_MODULE,
                "collect_monitored_entries",
                return_value={"watched.desktop": {"exec": "/bin/sleep 30"}},
            ),
            patch.object(AUTOSTART_MODULE, "is_managed_process_running", return_value=False),
            patch.object(AUTOSTART_MODULE, "detached_exec") as launch,
        ):
            AUTOSTART_MODULE.monitor_autostart_entries(StopAfterOneCycle())

        launch.assert_not_called()

    def test_monitor_lock_identifies_its_owner_and_prevents_duplicates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "monitor.lock"
            with (
                patch.object(AUTOSTART_MODULE, "STATE_DIR", temp_dir),
                patch.object(AUTOSTART_MODULE, "MONITOR_LOCK_FILE", str(lock_path)),
            ):
                with AUTOSTART_MODULE.ProcessMonitorLock(str(lock_path)) as acquired:
                    self.assertTrue(acquired)
                    self.assertEqual(
                        AUTOSTART_MODULE.get_process_monitor_pid(),
                        AUTOSTART_MODULE.os.getpid(),
                    )
                    with AUTOSTART_MODULE.ProcessMonitorLock(str(lock_path)) as duplicate:
                        self.assertFalse(duplicate)

                self.assertIsNone(AUTOSTART_MODULE.get_process_monitor_pid())

    def test_monitor_mode_action_starts_or_stops_the_monitor(self):
        manager = object.__new__(AUTOSTART_MODULE.CairoAutostartManager)
        manager._show_info = Mock()

        with (
            patch.object(AUTOSTART_MODULE, "get_process_monitor_pid", return_value=None),
            patch.object(AUTOSTART_MODULE, "start_process_monitor", return_value=4242) as start,
            patch.object(AUTOSTART_MODULE, "stop_process_monitor") as stop,
        ):
            manager._toggle_monitor_mode()
        start.assert_called_once_with()
        stop.assert_not_called()
        manager._show_info.assert_called_once_with(
            "Monitor Mode",
            "Monitor mode is running (PID 4242).",
        )

        manager._show_info.reset_mock()
        with (
            patch.object(AUTOSTART_MODULE, "get_process_monitor_pid", return_value=4242),
            patch.object(AUTOSTART_MODULE, "start_process_monitor") as start,
            patch.object(AUTOSTART_MODULE, "stop_process_monitor") as stop,
        ):
            manager._toggle_monitor_mode()
        start.assert_not_called()
        stop.assert_called_once_with()
        manager._show_info.assert_called_once_with(
            "Monitor Mode",
            "Monitored entries will no longer be restarted.",
        )

    @unittest.skipUnless(shutil.which("pgrep"), "pgrep is required by the monitor")
    def test_monitor_cli_stays_running_until_stopped(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            autostart_dir = Path(temp_dir) / ".config/autostart"
            autostart_dir.mkdir(parents=True)
            (autostart_dir / "watched.desktop").write_text(
                "[Desktop Entry]\n"
                "Name=Watched\n"
                "Exec=/bin/false\n"
                "X-MDEON-Autostart-Monitor=true\n",
                encoding="utf-8",
            )
            log_path = Path(temp_dir) / "monitor.log"
            env = os.environ.copy()
            env["HOME"] = temp_dir
            process = None

            try:
                with log_path.open("w", encoding="utf-8") as log_file:
                    process = subprocess.Popen(
                        [sys.executable, str(AUTOSTART_PATH), "--monitor"],
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        env=env,
                    )
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if process.poll() is not None:
                            break
                        if "Process monitor started." in log_path.read_text(encoding="utf-8"):
                            break
                        time.sleep(0.05)

                    self.assertIsNone(process.poll())
                    self.assertIn(
                        "Process monitor started.",
                        log_path.read_text(encoding="utf-8"),
                    )
                    monitor_lock_path = (
                        Path(temp_dir)
                        / ".local/share/mdeon-autostart/process-monitor.lock"
                    )
                    with patch.object(
                        AUTOSTART_MODULE,
                        "MONITOR_LOCK_FILE",
                        str(monitor_lock_path),
                    ):
                        self.assertTrue(AUTOSTART_MODULE.stop_process_monitor())
                    self.assertEqual(process.wait(timeout=5), 0)
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)

            self.assertIn(
                "Process monitor stopped.",
                log_path.read_text(encoding="utf-8"),
            )

    def test_profiles_persist_suppression_and_active_selection(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir) / "config"
            state_dir = Path(temp_dir) / "state"
            profiles_dir = config_dir / "profiles"
            active_file = state_dir / "active_profile"
            with (
                patch.object(AUTOSTART_MODULE, "PROFILES_DIR", str(profiles_dir)),
                patch.object(AUTOSTART_MODULE, "ACTIVE_PROFILE_FILE", str(active_file)),
            ):
                self.assertEqual(AUTOSTART_MODULE.list_profiles(), ["default"])
                AUTOSTART_MODULE.create_profile("Developer Setup")
                AUTOSTART_MODULE.set_profile_entry_allowed(
                    "Developer Setup", "NextCloud.desktop", False
                )
                AUTOSTART_MODULE.save_active_profile("Developer Setup")

                self.assertEqual(
                    AUTOSTART_MODULE.get_active_profile(),
                    "Developer Setup",
                )
                self.assertEqual(
                    AUTOSTART_MODULE.load_profile_disabled_entries("Developer Setup"),
                    {"NextCloud.desktop"},
                )

                AUTOSTART_MODULE.set_profile_entry_allowed(
                    "Developer Setup", "NextCloud.desktop", True
                )
                self.assertEqual(
                    AUTOSTART_MODULE.load_profile_disabled_entries("Developer Setup"),
                    set(),
                )
                self.assertEqual(
                    (profiles_dir / "Developer Setup.conf").stat().st_mode & 0o777,
                    0o600,
                )
                AUTOSTART_MODULE.delete_profile("Developer Setup")
                self.assertEqual(AUTOSTART_MODULE.get_active_profile(), "default")
                with self.assertRaises(ValueError):
                    AUTOSTART_MODULE.create_profile("../outside")

    def test_smart_profile_uses_template_keywords_without_overwriting_profiles(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            profiles_dir = root / "profiles"
            entries_dir = root / "entries"
            entries_dir.mkdir()
            entries = {}
            for name, display_name, command in (
                ("sync.desktop", "Cloud Sync", "/usr/bin/nextcloud"),
                ("voice.desktop", "Voice Chat", "/usr/bin/discord"),
                ("editor.desktop", "Text Editor", "/usr/bin/editor"),
            ):
                path = entries_dir / name
                path.write_text(
                    "[Desktop Entry]\n"
                    f"Name={display_name}\n"
                    f"Exec={command}\n"
                    "Type=Application\n",
                    encoding="utf-8",
                )
                entries[name] = str(path)

            with patch.object(AUTOSTART_MODULE, "PROFILES_DIR", str(profiles_dir)):
                blocked = AUTOSTART_MODULE.generate_smart_profile(
                    "Gaming Setup",
                    "gaming",
                    entries,
                )
                self.assertEqual(
                    blocked,
                    {"sync.desktop", "voice.desktop"},
                )
                with self.assertRaises(FileExistsError):
                    AUTOSTART_MODULE.generate_smart_profile(
                        "Gaming Setup",
                        "gaming",
                        entries,
                    )

    def test_profile_suppression_is_applied_in_session_dry_run(self):
        entries = {
            "blocked.desktop": Mock(),
            "allowed.desktop": Mock(),
            "xdg-disabled.desktop": Mock(),
        }
        for base, desktop_file in entries.items():
            desktop_file.get.side_effect = lambda key, default="": {
                "Exec": "/usr/bin/app",
                "X-GNOME-Autostart-Phase": "Application",
                "X-GNOME-Autostart-Delay": "0",
            }.get(key, default)
            desktop_file.enabled.return_value = base != "xdg-disabled.desktop"

        with (
            patch.object(AUTOSTART_MODULE, "DRY_RUN", True),
            patch.object(AUTOSTART_MODULE, "USE_PARALLEL", False),
            patch.object(AUTOSTART_MODULE, "collect_entries"),
            patch.object(AUTOSTART_MODULE, "ENTRY_FILE", {
                "blocked.desktop": "/tmp/blocked.desktop",
                "allowed.desktop": "/tmp/allowed.desktop",
                "xdg-disabled.desktop": "/tmp/xdg-disabled.desktop",
            }),
            patch.object(
                AUTOSTART_MODULE,
                "DesktopFile",
                side_effect=lambda path: entries[Path(path).name],
            ),
            patch.object(AUTOSTART_MODULE, "should_skip_entry", return_value=False),
            patch.object(AUTOSTART_MODULE, "get_active_profile", return_value="gaming"),
            patch.object(
                AUTOSTART_MODULE,
                "load_profile_disabled_entries",
                return_value={"blocked.desktop"},
            ),
            patch.object(AUTOSTART_MODULE, "load_external_dependencies", return_value={}),
            patch.object(AUTOSTART_MODULE, "ensure_one_polkit_started"),
        ):
            output = AUTOSTART_MODULE.execute_entries()

        self.assertIn(
            "[SKIP][Profile] blocked.desktop: Disabled in active profile 'gaming'.",
            output,
        )
        self.assertIn("allowed.desktop -> /usr/bin/app", output)
        self.assertNotIn("blocked.desktop -> /usr/bin/app", output)
        self.assertNotIn("xdg-disabled.desktop -> /usr/bin/app", output)

    def test_profile_entry_toggle_updates_profile_not_desktop_file(self):
        manager = object.__new__(AUTOSTART_MODULE.CairoAutostartManager)
        manager.editing_profile = "Work"
        manager.entries = [{"base": "sync.desktop", "profile_allowed": False}]
        manager.refresh = Mock()
        manager._show_info = Mock()

        with patch.object(
            AUTOSTART_MODULE,
            "set_profile_entry_allowed",
        ) as update_profile:
            manager._toggle_entry("sync.desktop")

        update_profile.assert_called_once_with("Work", "sync.desktop", True)
        manager.refresh.assert_called_once_with(select_base="sync.desktop")
        manager._show_info.assert_not_called()

    def test_cairo_ui_draws_all_persistent_navigation_pages(self):
        manager = None
        with (
            patch.object(AUTOSTART_MODULE, "ENTRY_FILE", {}),
            patch.object(AUTOSTART_MODULE, "collect_entries"),
            patch.object(AUTOSTART_MODULE, "current_session_events", return_value=[]),
            patch.object(AUTOSTART_MODULE, "load_external_dependencies", return_value={}),
            patch.object(AUTOSTART_MODULE, "is_process_running", return_value=None),
            patch.object(AUTOSTART_MODULE, "should_skip_entry", return_value=False),
            patch.object(AUTOSTART_MODULE, "get_active_profile", return_value="default"),
            patch.object(AUTOSTART_MODULE, "list_profiles", return_value=["default"]),
            patch.object(AUTOSTART_MODULE, "load_profile_disabled_entries", return_value=set()),
            patch.object(AUTOSTART_MODULE, "get_process_monitor_pid", return_value=None),
            patch.object(AUTOSTART_MODULE, "diagnose_session", return_value="Diagnostics"),
            patch.object(AUTOSTART_MODULE, "read_session_log_tail", return_value="Session log"),
            patch.object(
                AUTOSTART_MODULE,
                "get_running_polkit_name",
                return_value="polkit-gnome-authentication-agent-1",
            ),
        ):
            manager = AUTOSTART_MODULE.CairoAutostartManager(860, 580, Mock())
            for page in ("MAIN", "MANAGE", "PROFILES", "LOGS", "SETTINGS"):
                manager.page = page
                if page == "LOGS":
                    manager._refresh_logs(redraw=False)
                manager.redraw()

        self.assertEqual(
            [page for _, _, _, _, page in manager.nav_rects],
            ["MAIN", "MANAGE", "PROFILES", "LOGS", "SETTINGS"],
        )
        self.assertIsNotNone(manager.profile_pill_rect)
        self.assertEqual(manager.polkit_name, "GNOME")
        manager.page = "MANAGE"
        manager.redraw()
        self.assertEqual(manager.search_rect[1], 140)
        self.assertEqual(manager.scrollbar_rect[1], 208)

    def test_header_status_shortens_polkit_and_includes_session_and_startup_order(self):
        self.assertEqual(
            AUTOSTART_MODULE.shorten_polkit_name(
                "/usr/lib/polkit-gnome-authentication-agent-1"
            ),
            "GNOME",
        )
        self.assertEqual(
            AUTOSTART_MODULE.gui_session_status(
                "GNOME",
                session_type="x11",
                parallel=False,
            ),
            "Session: X11  |  Startup: Sequential  |  Polkit: GNOME",
        )
        self.assertEqual(
            AUTOSTART_MODULE.gui_session_status(
                "KDE",
                session_type="wayland",
                parallel=True,
            ),
            "Session: Wayland  |  Startup: Parallel  |  Polkit: KDE",
        )

    def test_ui_process_status_uses_one_process_snapshot_and_batched_services(self):
        entries = [
            {"base": "editor.desktop", "exec": "/usr/bin/editor"},
            {"base": "sync.desktop", "exec": "/usr/bin/sync-app"},
            {"base": "idle.desktop", "exec": "/usr/bin/idle-app"},
        ]
        results = [
            subprocess.CompletedProcess(
                args=[], returncode=0,
                stdout=(
                    "101 editor /usr/bin/editor --wait\n"
                    "102 python python helper.py\n"
                ),
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=[], returncode=0,
                stdout="app-sync@autostart.service loaded active running Sync\n",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=[], returncode=0,
                stdout="editor\nidle\nsync\n",
                stderr="",
            ),
        ]
        with (
            patch.object(AUTOSTART_MODULE, "CHECK_PROCESS_STATUS", True),
            patch.object(AUTOSTART_MODULE, "command_exists", return_value=True),
            patch.object(AUTOSTART_MODULE.subprocess, "run", side_effect=results) as run,
        ):
            statuses = AUTOSTART_MODULE.process_status_snapshot(entries)

        self.assertEqual(
            statuses,
            {"editor.desktop": True, "sync.desktop": True, "idle.desktop": False},
        )
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args_list[2].args[0], ["systemd-escape", "--stdin"])

    def test_ui_process_status_check_can_skip_all_process_work(self):
        entries = [{"base": "demo.desktop", "exec": "/usr/bin/demo"}]
        with (
            patch.object(AUTOSTART_MODULE, "CHECK_PROCESS_STATUS", False),
            patch.object(AUTOSTART_MODULE.subprocess, "run") as run,
        ):
            statuses = AUTOSTART_MODULE.process_status_snapshot(entries)

        self.assertEqual(statuses, {"demo.desktop": None})
        run.assert_not_called()

    def test_live_status_refresh_is_rate_limited_and_avoids_entry_rescan(self):
        manager = object.__new__(AUTOSTART_MODULE.CairoAutostartManager)
        manager.next_live_refresh = 20.0
        manager.entries = [{"base": "demo.desktop", "running": False, "error": None,
                            "skipped": False}]
        manager.page = "MAIN"
        manager.polkit_name = "GNOME"
        manager.refresh = Mock()
        manager.redraw = Mock()
        manager._filter_entries = Mock()
        with (
            patch.object(AUTOSTART_MODULE.time, "monotonic", return_value=19.0),
            patch.object(AUTOSTART_MODULE, "process_status_snapshot") as snapshot,
        ):
            manager.refresh_live_status_if_due()
        snapshot.assert_not_called()
        manager.refresh.assert_not_called()

        with (
            patch.object(AUTOSTART_MODULE.time, "monotonic", return_value=20.0),
            patch.object(
                AUTOSTART_MODULE,
                "process_status_snapshot",
                return_value={"demo.desktop": False},
            ) as snapshot,
            patch.object(AUTOSTART_MODULE, "current_session_events", return_value=[]),
            patch.object(
                AUTOSTART_MODULE,
                "get_running_polkit_name",
                return_value="polkit-gnome-authentication-agent-1",
            ),
        ):
            manager.refresh_live_status_if_due()
        snapshot.assert_called_once_with(manager.entries)
        manager.refresh.assert_not_called()
        manager.redraw.assert_not_called()

    def test_manage_search_filters_entries_and_sort_modes(self):
        manager = object.__new__(AUTOSTART_MODULE.CairoAutostartManager)
        manager.entries = [
            {"base": "discord.desktop", "name": "Discord", "exec": "discord",
             "phase": "Application", "is_user": True, "running": True,
             "skipped": False, "error": None},
            {"base": "backup.desktop", "name": "Backup", "exec": "backup",
             "phase": "Desktop", "is_user": False, "running": False,
             "skipped": True, "error": {"event": "launch_error"}},
        ]
        manager.height = 580
        manager.row_height = 48
        manager.search_text = "disc"
        manager.entry_filter = "All"
        manager.entry_sort = "Name"
        manager.scroll_offset = 0
        manager._filter_entries()
        self.assertEqual([entry["base"] for entry in manager.visible_entries], ["discord.desktop"])

        manager.search_text = ""
        manager.entry_filter = "Errors"
        manager._filter_entries()
        self.assertEqual([entry["base"] for entry in manager.visible_entries], ["backup.desktop"])

    def test_right_clicking_entry_opens_context_actions(self):
        manager = object.__new__(AUTOSTART_MODULE.CairoAutostartManager)
        manager.modal_type = None
        manager.profile_pill_rect = None
        manager.nav_rects = []
        manager.page = "MANAGE"
        manager.width = 860
        manager.content_left = 188
        manager.row_height = 48
        manager.manage_row_rects = [
            (0, 200, 700, 213, 46, 22, 610, {"base": "demo.desktop"}),
        ]
        manager.entries = [{"base": "demo.desktop", "name": "Demo"}]
        manager.redraw = Mock()

        manager.handle_click(260, 220, 3)

        self.assertEqual(manager.modal_type, "SELECT")
        self.assertEqual(manager.context_entry, "demo.desktop")
        self.assertIn("Run Now", manager.modal_items)
        manager.redraw.assert_called_once_with()

    def test_clipboard_helper_reports_missing_backend_explicitly(self):
        with (
            patch.object(AUTOSTART_MODULE.os, "environ", {}),
            patch.object(AUTOSTART_MODULE.shutil, "which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "requires xclip or xsel"),
        ):
            AUTOSTART_MODULE.copy_text_to_clipboard("diagnostics")

    def test_clipboard_helper_sends_text_to_xclip(self):
        process = Mock(returncode=0)
        with (
            patch.object(AUTOSTART_MODULE.os, "environ", {}),
            patch.object(AUTOSTART_MODULE.shutil, "which", return_value="/usr/bin/xclip"),
            patch.object(AUTOSTART_MODULE.subprocess, "Popen", return_value=process) as popen,
        ):
            AUTOSTART_MODULE.copy_text_to_clipboard("diagnostic report")

        self.assertEqual(
            popen.call_args.args[0],
            ["/usr/bin/xclip", "-selection", "clipboard"],
        )
        process.communicate.assert_called_once_with("diagnostic report", timeout=5.0)

    def test_set_profile_cli_selects_for_next_login(self):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["mdeon-autostart", "--set-profile", "Work"]),
            patch.object(AUTOSTART_MODULE, "save_active_profile") as save_profile,
            contextlib.redirect_stdout(output),
        ):
            result = AUTOSTART_MODULE.main()

        self.assertEqual(result, 0)
        save_profile.assert_called_once_with("Work")
        self.assertIn("for the next login", output.getvalue())

    def test_dependency_config_loads_dbus_process_and_timeout_rules(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "dependencies.conf"
            config_path.write_text(
                "[nextcloud.desktop]\n"
                "wait_for_dbus = org.freedesktop.secrets\n"
                "timeout = 12.5\n"
                "\n"
                "[dock.desktop]\n"
                "wait_for_process = /usr/bin/mutter\n"
                "timeout = 20\n"
                "\n"
                "[sync.desktop]\n"
                "require_network = true\n"
                "require_online = url:https://api.example.test/health\n"
                "require_connection = ethernet\n",
                encoding="utf-8",
            )

            rules = AUTOSTART_MODULE.load_external_dependencies(config_path)

        self.assertEqual(
            rules,
            {
                "nextcloud.desktop": {
                    "wait_for_dbus": ("session", "org.freedesktop.secrets"),
                    "timeout": 12.5,
                },
                "dock.desktop": {
                    "wait_for_process": "mutter",
                    "timeout": 20.0,
                },
                "sync.desktop": {
                    "timeout": 15.0,
                    "network": {
                        "require_network": True,
                        "require_online": (
                            "url",
                            "https://api.example.test/health",
                        ),
                        "require_connection": "ethernet",
                    },
                },
            },
        )

    def test_network_conditions_require_all_configured_checks(self):
        rules = {
            "require_network": True,
            "require_online": ("ping", "1.1.1.1"),
            "require_connection": "ethernet",
        }
        with (
            patch.object(
                AUTOSTART_MODULE,
                "active_network_interfaces",
                return_value={"enp0s3"},
            ),
            patch.object(AUTOSTART_MODULE, "online_condition_is_met", return_value=True),
            patch.object(
                AUTOSTART_MODULE,
                "network_interface_type",
                return_value="ethernet",
            ),
        ):
            self.assertTrue(AUTOSTART_MODULE.network_conditions_met(rules))

        with (
            patch.object(
                AUTOSTART_MODULE,
                "active_network_interfaces",
                return_value={"wlan0"},
            ),
            patch.object(AUTOSTART_MODULE, "online_condition_is_met", return_value=True),
            patch.object(
                AUTOSTART_MODULE,
                "network_interface_type",
                return_value="wifi",
            ),
        ):
            self.assertFalse(AUTOSTART_MODULE.network_conditions_met(rules))

    def test_active_network_interface_detection_includes_ipv4_and_ipv6_routes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            route_path = root / "route"
            ipv6_route_path = root / "ipv6_route"
            sys_class_net = root / "net"
            ethernet = sys_class_net / "enp0s3"
            wifi = sys_class_net / "wlan0"
            ethernet.mkdir(parents=True)
            (ethernet / "device").mkdir()
            wifi.mkdir()
            (wifi / "wireless").mkdir()
            for interface in (ethernet, wifi):
                (interface / "operstate").write_text("up\n", encoding="ascii")
                (interface / "carrier").write_text("1\n", encoding="ascii")
            (ethernet / "type").write_text("1\n", encoding="ascii")
            route_path.write_text(
                "Iface Destination Gateway Flags RefCnt Use Metric Mask\n"
                "enp0s3 00000000 0101A8C0 0003 0 0 100 00000000\n",
                encoding="ascii",
            )
            ipv6_route_path.write_text(
                "0" * 32
                + " 00 "
                + "0" * 32
                + " 00 "
                + "0" * 32
                + " 00000000 00000000 00000000 00000001 wlan0\n",
                encoding="ascii",
            )

            with (
                patch.object(AUTOSTART_MODULE, "NETWORK_ROUTE_FILE", str(route_path)),
                patch.object(
                    AUTOSTART_MODULE,
                    "IPV6_NETWORK_ROUTE_FILE",
                    str(ipv6_route_path),
                ),
                patch.object(
                    AUTOSTART_MODULE,
                    "SYS_CLASS_NET_DIR",
                    str(sys_class_net),
                ),
            ):
                interfaces = AUTOSTART_MODULE.active_network_interfaces()
                types = {
                    interface: AUTOSTART_MODULE.network_interface_type(interface)
                    for interface in interfaces
                }

        self.assertEqual(interfaces, {"enp0s3", "wlan0"})
        self.assertEqual(types, {"enp0s3": "ethernet", "wlan0": "wifi"})

    def test_sequential_startup_skips_entry_when_network_rule_fails(self):
        desktop_file = Mock()
        desktop_file.get.side_effect = lambda key, default="": {
            "Exec": "/usr/bin/app",
            "X-GNOME-Autostart-Phase": "Application",
            "X-GNOME-Autostart-Delay": "0",
        }.get(key, default)
        desktop_file.enabled.return_value = True

        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = Path(temp_dir) / "session.log"
            with (
                patch.object(AUTOSTART_MODULE, "DRY_RUN", False),
                patch.object(AUTOSTART_MODULE, "USE_PARALLEL", False),
                patch.object(AUTOSTART_MODULE, "LOG_FILE", str(log_path)),
                patch.object(
                    AUTOSTART_MODULE,
                    "EVENTS_FILE",
                    str(Path(temp_dir) / "events.jsonl"),
                ),
                patch.object(AUTOSTART_MODULE, "STATE_DIR", temp_dir),
                patch.object(AUTOSTART_MODULE, "ensure_directory_secure"),
                patch.object(AUTOSTART_MODULE, "collect_entries"),
                patch.object(
                    AUTOSTART_MODULE,
                    "ENTRY_FILE",
                    {"app.desktop": "/tmp/app.desktop"},
                ),
                patch.object(AUTOSTART_MODULE, "DesktopFile", return_value=desktop_file),
                patch.object(AUTOSTART_MODULE, "should_skip_entry", return_value=False),
                patch.object(AUTOSTART_MODULE, "get_active_profile", return_value="default"),
                patch.object(AUTOSTART_MODULE, "load_profile_disabled_entries", return_value=set()),
                patch.object(
                    AUTOSTART_MODULE,
                    "load_external_dependencies",
                    return_value={
                        "app.desktop": {
                            "network": {"require_network": True},
                        }
                    },
                ),
                patch.object(AUTOSTART_MODULE, "ensure_one_polkit_started"),
                patch.object(AUTOSTART_MODULE, "network_conditions_met", return_value=False),
                patch.object(AUTOSTART_MODULE, "tracked_detached_exec") as launch,
                patch.object(AUTOSTART_MODULE.time, "sleep"),
            ):
                AUTOSTART_MODULE.execute_entries()

            self.assertIn(
                "[SKIP][Application] app.desktop: Network condition not met",
                log_path.read_text(encoding="utf-8"),
            )
        launch.assert_not_called()

    def test_exit_watcher_records_nonzero_exit_and_debug_stderr(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            events_path = root / "events.jsonl"
            log_path = root / "session.log"
            app_log_dir = root / "logs"
            with (
                patch.object(AUTOSTART_MODULE, "STATE_DIR", temp_dir),
                patch.object(AUTOSTART_MODULE, "EVENTS_FILE", str(events_path)),
                patch.object(AUTOSTART_MODULE, "LOG_FILE", str(log_path)),
                patch.object(AUTOSTART_MODULE, "APP_LOG_DIR", str(app_log_dir)),
                patch.object(AUTOSTART_MODULE, "SESSION_ID", "test-session"),
                patch.dict(os.environ, {"MDEON_DEBUG": "1"}),
            ):
                error = AUTOSTART_MODULE.tracked_detached_exec(
                    "/bin/sh -c 'echo diagnostic >&2; exit 7'",
                    "sample.desktop",
                    "Application",
                )
                self.assertEqual(error, "")

                deadline = time.monotonic() + 5
                events = []
                while time.monotonic() < deadline:
                    events = AUTOSTART_MODULE.read_structured_events()
                    if any(event.get("event") == "app_crash" for event in events):
                        break
                    time.sleep(0.02)

                AUTOSTART_MODULE.reap_exit_watchers()
                crash = next(
                    event for event in events if event.get("event") == "app_crash"
                )
                self.assertEqual(crash["exit_code"], 7)
                self.assertIn("diagnostic", " ".join(crash["stderr_tail"]))
                self.assertTrue((app_log_dir / "sample.desktop.err").is_file())
                self.assertIn("[CRASH][Application]", log_path.read_text(encoding="utf-8"))

    def test_diagnostics_export_includes_logs_without_dumping_environment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            app_log_dir = root / "logs"
            app_log_dir.mkdir()
            (root / "session.log").write_text("session entry\n", encoding="utf-8")
            (root / "events.jsonl").write_text("{}\n", encoding="utf-8")
            (app_log_dir / "app.desktop.err").write_text(
                "application error\n",
                encoding="utf-8",
            )
            archive_path = root / "diagnostics.tar.gz"
            with (
                patch.object(AUTOSTART_MODULE, "STATE_DIR", temp_dir),
                patch.object(AUTOSTART_MODULE, "LOG_FILE", str(root / "session.log")),
                patch.object(AUTOSTART_MODULE, "EVENTS_FILE", str(root / "events.jsonl")),
                patch.object(AUTOSTART_MODULE, "APP_LOG_DIR", str(app_log_dir)),
                patch.object(AUTOSTART_MODULE, "SESSION_ID", "test-session"),
                patch.dict(os.environ, {"SECRET_TOKEN": "should-not-export"}),
            ):
                result = AUTOSTART_MODULE.export_diagnostics(str(archive_path))

            self.assertEqual(result, str(archive_path))
            with tarfile.open(archive_path, "r:gz") as archive:
                self.assertEqual(
                    set(archive.getnames()),
                    {
                        "report.txt",
                        "session.log",
                        "events.jsonl",
                        "app-logs/app.desktop.err",
                    },
                )
                report = archive.extractfile("report.txt").read().decode("utf-8")
                self.assertIn("Running process state", report)
                self.assertNotIn("should-not-export", report)

    def test_postmortem_process_state_is_limited_to_current_user(self):
        process_result = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="1234 app\n",
            stderr="",
        )
        with (
            patch.object(AUTOSTART_MODULE, "diagnose_session", return_value=""),
            patch.object(AUTOSTART_MODULE.subprocess, "run", return_value=process_result) as run,
        ):
            AUTOSTART_MODULE.build_postmortem_report()

        self.assertEqual(
            run.call_args.args[0],
            ["ps", "-u", str(os.getuid()), "-o", "pid=,comm="],
        )

    def test_exit_watcher_pipe_failure_falls_back_without_leaking_pipe(self):
        with (
            patch.object(AUTOSTART_MODULE.os, "pipe", side_effect=[(10, 11), OSError("pipe full")]),
            patch.object(AUTOSTART_MODULE.os, "close") as close,
            patch.object(AUTOSTART_MODULE, "append_session_message") as log,
            patch.object(AUTOSTART_MODULE, "detached_exec", return_value="") as launch,
        ):
            result = AUTOSTART_MODULE.tracked_detached_exec(
                "/usr/bin/app",
                "app.desktop",
                "Application",
            )

        self.assertEqual(result, "")
        self.assertEqual([call.args[0] for call in close.call_args_list], [10, 11])
        log.assert_called_once()
        launch.assert_called_once()

    def test_dependency_config_validates_fields_and_timeout(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "dependencies.conf"
            config_path.write_text(
                "[app.desktop]\nwait_for_process = pipewire\ntimeout = -1\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "must be greater than 0"):
                AUTOSTART_MODULE.load_external_dependencies(config_path)

    def test_dependency_wait_launches_after_timeout(self):
        with (
            patch.object(AUTOSTART_MODULE.shutil, "which", return_value="/usr/bin/pgrep"),
            patch.object(AUTOSTART_MODULE, "command_exists", return_value=True),
            patch.object(AUTOSTART_MODULE, "process_name_is_running", return_value=False),
            patch.object(AUTOSTART_MODULE.time, "monotonic", side_effect=[0.0, 2.0]),
            patch.object(AUTOSTART_MODULE.time, "sleep"),
        ):
            emit = Mock()
            ready = AUTOSTART_MODULE.wait_for_dependencies(
                {"wait_for_process": "pipewire", "timeout": 1.0},
                emit,
            )

        self.assertFalse(ready)
        self.assertIn(
            "launching anyway as configured",
            " ".join(call.args[0] for call in emit.call_args_list),
        )

    def test_sequential_startup_waits_for_dependencies_before_launch(self):
        events = []
        desktop_file = Mock()
        desktop_file.get.side_effect = lambda key, default="": {
            "Exec": "/usr/bin/app",
            "X-GNOME-Autostart-Phase": "Application",
            "X-GNOME-Autostart-Delay": "0",
        }.get(key, default)
        desktop_file.enabled.return_value = True

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(AUTOSTART_MODULE, "DRY_RUN", False),
                patch.object(AUTOSTART_MODULE, "USE_PARALLEL", False),
                patch.object(AUTOSTART_MODULE, "LOG_FILE", str(Path(temp_dir) / "session.log")),
                patch.object(
                    AUTOSTART_MODULE,
                    "EVENTS_FILE",
                    str(Path(temp_dir) / "events.jsonl"),
                ),
                patch.object(AUTOSTART_MODULE, "STATE_DIR", temp_dir),
                patch.object(AUTOSTART_MODULE, "ensure_directory_secure"),
                patch.object(AUTOSTART_MODULE, "collect_entries"),
                patch.object(
                    AUTOSTART_MODULE,
                    "ENTRY_FILE",
                    {"app.desktop": "/tmp/app.desktop"},
                ),
                patch.object(AUTOSTART_MODULE, "DesktopFile", return_value=desktop_file),
                patch.object(AUTOSTART_MODULE, "should_skip_entry", return_value=False),
                patch.object(AUTOSTART_MODULE, "get_active_profile", return_value="default"),
                patch.object(AUTOSTART_MODULE, "load_profile_disabled_entries", return_value=set()),
                patch.object(AUTOSTART_MODULE, "load_external_dependencies", return_value={
                    "app.desktop": {
                        "wait_for_process": "pipewire",
                        "timeout": 15.0,
                    }
                }),
                patch.object(AUTOSTART_MODULE, "ensure_one_polkit_started"),
                patch.object(
                    AUTOSTART_MODULE,
                    "wait_for_dependencies",
                    side_effect=lambda *_args: events.append("wait"),
                ),
                patch.object(
                    AUTOSTART_MODULE,
                    "tracked_detached_exec",
                    side_effect=lambda *_args: events.append("launch") or "",
                ),
                patch.object(AUTOSTART_MODULE.time, "sleep"),
            ):
                AUTOSTART_MODULE.execute_entries()

        self.assertEqual(events, ["wait", "launch"])

    def test_dry_run_shows_dependency_rules_without_waiting(self):
        desktop_file = Mock()
        desktop_file.get.side_effect = lambda key, default="": {
            "Exec": "/usr/bin/app",
            "X-GNOME-Autostart-Phase": "Application",
            "X-GNOME-Autostart-Delay": "0",
        }.get(key, default)
        desktop_file.enabled.return_value = True

        with (
            patch.object(AUTOSTART_MODULE, "DRY_RUN", True),
            patch.object(AUTOSTART_MODULE, "USE_PARALLEL", False),
            patch.object(AUTOSTART_MODULE, "collect_entries"),
            patch.object(
                AUTOSTART_MODULE,
                "ENTRY_FILE",
                {"app.desktop": "/tmp/app.desktop"},
            ),
            patch.object(AUTOSTART_MODULE, "DesktopFile", return_value=desktop_file),
            patch.object(AUTOSTART_MODULE, "should_skip_entry", return_value=False),
            patch.object(AUTOSTART_MODULE, "get_active_profile", return_value="default"),
            patch.object(AUTOSTART_MODULE, "load_profile_disabled_entries", return_value=set()),
            patch.object(AUTOSTART_MODULE, "load_external_dependencies", return_value={
                "app.desktop": {
                    "wait_for_dbus": ("session", "org.freedesktop.secrets"),
                    "timeout": 15.0,
                }
            }),
            patch.object(AUTOSTART_MODULE, "ensure_one_polkit_started"),
            patch.object(AUTOSTART_MODULE, "wait_for_dependencies") as wait,
        ):
            output = AUTOSTART_MODULE.execute_entries()

        wait.assert_not_called()
        self.assertIn("Wait:session D-Bus name org.freedesktop.secrets", output)
        self.assertIn("timeout:15s; launch anyway", output)

    def test_editing_entry_persists_monitor_opt_in(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            desktop_path = Path(temp_dir) / "watched.desktop"
            desktop_path.write_text(
                "[Desktop Entry]\nName=Watched\nExec=/bin/sleep 30\n",
                encoding="utf-8",
            )
            manager = object.__new__(AUTOSTART_MODULE.CairoAutostartManager)
            manager.modal_fields = {
                "filename": str(desktop_path),
                "base": "watched.desktop",
                "enabled": True,
                "monitor": True,
                "name": "Watched",
                "exec": "/bin/sleep 30",
                "tryexec": "",
                "onlyshow": "",
                "notshow": "",
                "phase": "Application",
                "delay": "0",
            }
            manager._show_info = Mock()
            manager._close_modal = Mock()
            manager.refresh = Mock()

            manager._save_edit_modal()

            saved_entry = AUTOSTART_MODULE.DesktopFile(str(desktop_path))
            self.assertEqual(
                saved_entry.get("X-MDEON-Autostart-Monitor"),
                "true",
            )
            manager._close_modal.assert_called_once_with()
            manager.refresh.assert_called_once_with(select_base="watched.desktop")


if __name__ == "__main__":
    unittest.main()
