# MDEON Control Center

A modern, GTK4/libadwaita settings launcher for the MDEON desktop.  
It organises both MDEON‑specific tools and every system settings utility (auto‑discovered from `.desktop` files) in one clean, adaptive interface — much like the MATE Control Center or Cinnamon System Settings.

![Screenshot](screenshot.png) <!-- add your own screenshot later -->

---

## Features

- **Auto‑discovery** – Automatically finds and lists all installed system settings tools (e.g. GNOME Control Center, PulseAudio Volume Control, CUPS, nm-connection-editor) without any manual configuration.
- **Static catalog** – Define MDEON‑specific tools in a simple `catalog.json`.
- **Included utilities** – Desktop File Doctor, Permissions, and Session Item Editor are
  installed as control-center items and command-line launchers.
- **Adaptive sidebar** – Sidebar with categories, switches a grid of large icon‑buttons.
- **Zero learning curve** – Click an icon, the utility launches. No heavy dependencies.
- **Debian package** – `create-deb.sh` builds an installable `.deb` for easy testing and distribution.
- **Pure Python + GTK4** – Fast, lightweight, easy to modify.

---

## Requirements

- Python 3.8+
- PyGObject (`python3-gi`)
- GTK4 (`gir1.2-gtk-4.0`)
- libadwaita (`gir1.2-adw-1`)

Optional for packaging:
- `dpkg-dev` (for building the `.deb`)

Install them on Debian/Ubuntu/Mint:

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 dpkg-dev
```

## Build, install, and launch

Build and install the Debian package:

```bash
./create-deb.sh
sudo apt install ./mdeon-control-center_0.1.0_all.deb
```

For source-checkout testing, run `./test.sh`; the included utilities are
launched from `tools/` and do not need to be installed separately.

After installation, run `mdeon-control-center` from a terminal. The command
starts the control center in the background and returns to the shell so you
can keep working. Startup output is saved to
`$XDG_STATE_HOME/mdeon-control-center/control-center.log` (or
`~/.local/state/mdeon-control-center/control-center.log` when
`XDG_STATE_HOME` is not set). The desktop-menu launcher continues to work as
well.