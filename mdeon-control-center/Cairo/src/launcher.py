import gi
from gi.repository import Gio, GLib
import os
import subprocess
import shlex
from pathlib import Path


BUNDLED_TOOLS = {
    "desktop-file-doctor": "desktop-file-doctor.py",
    "permctl-gui": "permctl-gui",
    "session-item-editor": "session-item-editor",
}


def resolve_bundled_tool(args):
    """Use a project-local utility when running from a source checkout."""
    if not args or args[0] not in BUNDLED_TOOLS:
        return args

    tool = Path(__file__).resolve().parent.parent / "tools" / BUNDLED_TOOLS[args[0]]
    if tool.is_file() and os.access(tool, os.X_OK):
        args[0] = str(tool)
    return args

def launch(command):
    """Launch a command either as a desktop file ID or shell command."""
    command = command.strip()
    if command.endswith(".desktop"):
        app = Gio.DesktopAppInfo.new(command)
        if app:
            try:
                app.launch(None, None)
                return
            except GLib.Error as error:
                print("Failed to launch {0}: {1}".format(command, error.message))
                return
        print("Failed to launch {0}: desktop entry not found".format(command))
        return

    try:
        args = resolve_bundled_tool(shlex.split(command))
        subprocess.Popen(args,
                         start_new_session=True,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"Failed to launch {command}: {e}")