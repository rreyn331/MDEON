# MDEON Control Center

A Cairo settings launcher for the MDEON desktop, using X11 in X11 sessions
and a GTK4 host window in Wayland sessions.
It organises both MDEON‑specific tools and every system settings utility (auto‑discovered from `.desktop` files) in one clean, adaptive interface — much like the MATE Control Center or Cinnamon System Settings.

![Screenshot](screenshot.png) <!-- add your own screenshot later -->

---

## Features

- **Auto‑discovery** – Automatically finds and lists all installed system settings tools (e.g. GNOME Control Center, PulseAudio Volume Control, CUPS, nm-connection-editor) without any manual configuration.
- **Static catalog** – Define MDEON‑specific tools in a simple `catalog.json`.
- **Included utilities** – Desktop File Doctor, Permissions, and Session Item Editor use
  Cairo with native X11 or Wayland windows; their interfaces do not use GTK widgets.
- **Adaptive sidebar** – Sidebar with categories, switches a grid of large icon‑buttons.
- **Relevance-ranked search** – Search names, descriptions, commands, executables, and categories with multi-term and fuzzy name matching.
- **Zero learning curve** – Click an icon, the utility launches. No heavy dependencies.
- **Debian package** – `create-deb.sh` builds an installable `.deb` for easy testing and distribution.
- **Cairo interface** – Uses GTK4's active icon theme for application and category icons.

---

## Runtime requirements

The control-center launcher uses Python Xlib and Pycairo in X11 sessions,
and GTK4 with Pycairo in Wayland sessions. GTK4 also provides icon-theme
integration, and librsvg renders SVG icons. The included tools render with
Pycairo and use native X11 or xdg-shell Wayland windows (Wayland requires
PyWayland). Install the runtime packages on Debian/Ubuntu/Mint with:

```sh
sudo apt install python3 python3-gi gir1.2-gtk-4.0 python3-cairo python3-xlib python3-pywayland gir1.2-rsvg-2.0 libx11-6 libxkbcommon0
```

The Debian package declares these runtime dependencies so `apt` installs them
when the package is installed.

The three utility windows select native Wayland when `WAYLAND_DISPLAY` is set;
otherwise they use X11 when `DISPLAY` is available. The session editor's
`--helper` mode remains a non-graphical privileged-action interface.

The Permissions window provides native Cairo-drawn file and folder pickers,
supports multi-selection, and also accepts paths in its Path field or as
command-line arguments. Its Owner and Group Pick controls open scrollable
account lists that support mouse-wheel, thumb-drag, Up/Down, Page Up/Down,
Home/End, and Enter/Escape.
Session Item Editor provides All, X11, and Wayland filters. In both text
editors, selecting an item opens its editable text with
a visible caret; click in the text to position it, then use Apply Changes or
Save to write edits. The Desktop File Doctor and Session Item Editor lists can
be navigated with the scrollbar, mouse wheel, and Up/Down, Page Up/Down, Home,
and End keys; press Tab to switch between the list and editor. The
control-center launcher uses GTK4 for Wayland window hosting and icon-theme
access; the three utility windows do not import GTK.

## Build and launch

Install the package builder and runtime packages:

```sh
sudo apt install dpkg-dev python3 python3-gi gir1.2-gtk-4.0 python3-cairo python3-xlib python3-pywayland gir1.2-rsvg-2.0 libx11-6 libxkbcommon0
```

Build the Debian package from any working directory:

```sh
./create-deb.sh
```

Packages use the MDEON version format `YYYY.MM.DD.HHMM` and are written to
`dist/`, for example `dist/mdeon-control-center_2026.11.29.1608_all.deb`.
An alternate output directory can be passed as the first argument.

Install it with `apt` so package dependencies are resolved automatically:

```sh
sudo apt install ./dist/mdeon-control-center_*.deb
```

For source-checkout testing, run `./test.sh` from the Cairo project directory.
The script checks the required Python/GI modules before starting the control
center.

After installation, run `mdeon-control-center` from a terminal. The command
starts the control center in the background and returns to the shell so you
can keep working. Startup output is saved to
`$XDG_STATE_HOME/mdeon-control-center/control-center.log` (or
`~/.local/state/mdeon-control-center/control-center.log` when
`XDG_STATE_HOME` is not set). The desktop-menu launcher continues to work as
well.