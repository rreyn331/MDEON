import unittest

from window import ControlCenterWindow, get_window_backend


class WindowBackendTests(unittest.TestCase):
    def test_selects_gtk_for_wayland_even_when_xwayland_is_available(self):
        self.assertEqual(
            get_window_backend({
                "XDG_SESSION_TYPE": "wayland",
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
            }),
            "gtk",
        )

    def test_selects_gtk_when_wayland_is_the_only_available_display(self):
        self.assertEqual(
            get_window_backend({"WAYLAND_DISPLAY": "wayland-0"}),
            "gtk",
        )

    def test_preserves_x11_backend(self):
        self.assertEqual(
            get_window_backend({
                "XDG_SESSION_TYPE": "x11",
                "DISPLAY": ":0",
                "WAYLAND_DISPLAY": "wayland-0",
            }),
            "x11",
        )

    def test_wayland_fractional_pointer_selects_integer_category(self):
        window = ControlCenterWindow.__new__(ControlCenterWindow)
        window.width = 800
        window.height = 500
        window.sidebar_width = 200
        window.categories = [{"items": []}, {"items": []}]
        window.selected_category = 0
        window.search_query = "old query"
        window.scroll_offset = 100
        window.redraw = lambda: None

        window._on_button_press(100.5, 55.25, 1)

        self.assertEqual(window.selected_category, 1)
        self.assertIsInstance(window.selected_category, int)
        self.assertEqual(window.search_query, "")
        self.assertEqual(window.scroll_offset, 0)


if __name__ == "__main__":
    unittest.main()
