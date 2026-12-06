import importlib.util
import os
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "usr/bin"))
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_loader(
    "mdeon_appearance_module",
    SourceFileLoader(
        "mdeon_appearance_module",
        str(ROOT / "usr/bin/mdeon-appearance"),
    ),
)
APPEARANCE_MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APPEARANCE_MODULE)


class AppearanceWaylandTests(unittest.TestCase):
    def test_wayland_session_uses_native_gtk_window_without_xwayland(self):
        with (
            patch.dict(
                os.environ,
                {
                    "XDG_SESSION_TYPE": "wayland",
                    "WAYLAND_DISPLAY": "wayland-0",
                },
                clear=True,
            ),
            patch.object(APPEARANCE_MODULE, "detach_from_terminal"),
            patch.object(APPEARANCE_MODULE, "run_cairo_gtk") as run_gtk,
            patch.object(APPEARANCE_MODULE, "run_x11") as run_x11,
        ):
            result = APPEARANCE_MODULE.main()

        self.assertEqual(result, 0)
        run_gtk.assert_called_once_with(
            APPEARANCE_MODULE.MdeonAppearanceCore,
            "MDEON Appearance",
            780,
            760,
            600,
            500,
        )
        run_x11.assert_not_called()

    def test_wayland_session_falls_back_to_xwayland_if_gtk_startup_fails(self):
        with (
            patch.dict(
                os.environ,
                {
                    "XDG_SESSION_TYPE": "wayland",
                    "WAYLAND_DISPLAY": "wayland-0",
                    "DISPLAY": ":1",
                },
                clear=True,
            ),
            patch.object(APPEARANCE_MODULE, "detach_from_terminal"),
            patch.object(
                APPEARANCE_MODULE,
                "run_cairo_gtk",
                side_effect=RuntimeError("GTK unavailable"),
            ),
            patch.object(APPEARANCE_MODULE, "run_x11", return_value=7) as run_x11,
        ):
            result = APPEARANCE_MODULE.main()

        self.assertEqual(result, 7)
        run_x11.assert_called_once_with()

    def test_gtk_input_callbacks_match_appearance_handlers(self):
        app = object.__new__(APPEARANCE_MODULE.MdeonAppearanceCore)
        app.scrollbar_dragging = True
        app.active_dropdown = None
        app.modal_active = False
        app.redraw = lambda: None

        app.handle_button_release(1)
        app.handle_key(0xff1b, "")

        self.assertFalse(app.scrollbar_dragging)


if __name__ == "__main__":
    unittest.main()
