#!/usr/bin/env python3
import sys
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gio, Adw
from window import ControlCenterWindow

class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id="io.mdeon.ControlCenter",
                         flags=Gio.ApplicationFlags.FLAGS_NONE)

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = ControlCenterWindow(application=self)
        win.present()

if __name__ == "__main__":
    app = Application()
    app.run(sys.argv)