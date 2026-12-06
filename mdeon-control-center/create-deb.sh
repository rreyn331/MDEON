#!/bin/bash
set -e

# Package name and version
APPNAME="mdeon-control-center"
VERSION="0.1.0"
ARCH="all"
DEB_NAME="${APPNAME}_${VERSION}_${ARCH}.deb"

# Create temporary directory
PKG_DIR="pkg/${APPNAME}_${VERSION}_${ARCH}"

# Clean previous
rm -rf pkg
mkdir -p "${PKG_DIR}"/usr/bin
mkdir -p "${PKG_DIR}"/usr/share/mdeon-control-center/src
mkdir -p "${PKG_DIR}"/usr/share/applications

# Copy application
cp src/*.py "${PKG_DIR}"/usr/share/mdeon-control-center/src/
cp data/catalog.json "${PKG_DIR}"/usr/share/mdeon-control-center/
cp data/io.mdeon.ControlCenter.desktop "${PKG_DIR}"/usr/share/applications/
cp tools/desktop-file-doctor.py "${PKG_DIR}"/usr/bin/desktop-file-doctor
cp tools/permctl-gui "${PKG_DIR}"/usr/bin/permctl-gui
cp tools/session-item-editor "${PKG_DIR}"/usr/bin/session-item-editor
chmod 755 "${PKG_DIR}"/usr/bin/desktop-file-doctor \
    "${PKG_DIR}"/usr/bin/permctl-gui \
    "${PKG_DIR}"/usr/bin/session-item-editor

# Create launcher script in /usr/bin
cat > "${PKG_DIR}"/usr/bin/mdeon-control-center << 'EOF'
#!/bin/sh
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/mdeon-control-center"
if ! mkdir -p "$state_dir"; then
    printf 'Could not create log directory: %s\n' "$state_dir" >&2
    exit 1
fi

nohup python3 /usr/share/mdeon-control-center/src "$@" \
    >> "$state_dir/control-center.log" 2>&1 </dev/null &
printf 'MDEON Control Center started (PID %s). Log: %s/control-center.log\n' \
    "$!" "$state_dir"
EOF
chmod 755 "${PKG_DIR}"/usr/bin/mdeon-control-center

# Create DEBIAN control file
mkdir -p "${PKG_DIR}"/DEBIAN
cat > "${PKG_DIR}"/DEBIAN/control << EOF
Package: ${APPNAME}
Version: ${VERSION}
Architecture: ${ARCH}
Maintainer: MDEON Team <you@example.com>
Depends: python3, python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1
Description: MDEON Control Center
 A GTK4 based settings launcher that organizes
 MDEON and system administrative utilities.
EOF

# Build deb
dpkg-deb --build "${PKG_DIR}" "${DEB_NAME}"

echo "Package created: ${DEB_NAME}"