#!/bin/bash
set -e

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR"

cd src
if ! python3 - <<'PY'
import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Rsvg", "2.0")
from gi.repository import Gdk, Gtk, Rsvg
import cairo
import Xlib.display
PY
then
    echo "Cairo runtime dependencies are missing. Install them with:" >&2
    echo "  sudo apt install python3 python3-gi gir1.2-gtk-4.0 python3-cairo python3-xlib gir1.2-rsvg-2.0 libx11-6" >&2
    exit 1
fi

exec python3 .