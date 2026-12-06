#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PACKAGE_ROOT="$SCRIPT_DIR"
OUTPUT_DIR="${1:-$SCRIPT_DIR/dist}"
CONTROL_FILE="$PACKAGE_ROOT/DEBIAN/control"

if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "dpkg-deb is required to build the package." >&2
    exit 1
fi

for path in "$CONTROL_FILE" "$PACKAGE_ROOT/src" "$PACKAGE_ROOT/data" "$PACKAGE_ROOT/tools"; do
    if [[ ! -e "$path" ]]; then
        echo "Required package file or directory is missing: $path" >&2
        exit 1
    fi
done

PACKAGE="$(awk -F ': ' '$1 == "Package" { print $2; exit }' "$CONTROL_FILE")"
VERSION="$(date '+%Y.%m.%d.%H%M')"
ARCHITECTURE="$(awk -F ': ' '$1 == "Architecture" { print $2; exit }' "$CONTROL_FILE")"

if [[ ! "$PACKAGE" =~ ^[a-z0-9][a-z0-9+.-]*$ ||
      ! "$VERSION" =~ ^[0-9][a-zA-Z0-9.+:~_-]*$ ||
      ! "$ARCHITECTURE" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    echo "Package, Version, or Architecture is missing or invalid in $CONTROL_FILE" >&2
    exit 1
fi

mkdir -p "$OUTPUT_DIR"
STAGING_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGING_DIR"' EXIT
PKG_DIR="$STAGING_DIR"
mkdir -p "${PKG_DIR}"/DEBIAN \
    "${PKG_DIR}"/usr/bin \
    "${PKG_DIR}"/usr/share/mdeon-control-center/src \
    "${PKG_DIR}"/usr/share/applications

# Copy application
cp src/*.py "${PKG_DIR}"/usr/share/mdeon-control-center/src/
cp data/catalog.json "${PKG_DIR}"/usr/share/mdeon-control-center/
cp data/io.mdeon.ControlCenter.desktop "${PKG_DIR}"/usr/share/applications/
cp tools/desktop-file-doctor.py "${PKG_DIR}"/usr/bin/desktop-file-doctor
cp tools/permctl-gui "${PKG_DIR}"/usr/bin/permctl-gui
cp tools/session-item-editor "${PKG_DIR}"/usr/bin/session-item-editor
cp tools/cairo_native.py "${PKG_DIR}"/usr/bin/cairo_native.py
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

# Build deb
sed "s/^Version: .*/Version: $VERSION/" "$CONTROL_FILE" > "${PKG_DIR}/DEBIAN/control"
chmod 755 "${PKG_DIR}/DEBIAN"
chmod 644 "${PKG_DIR}/DEBIAN/control"

DEB_PATH="$OUTPUT_DIR/${PACKAGE}_${VERSION}_${ARCHITECTURE}.deb"
dpkg-deb --build --root-owner-group "${PKG_DIR}" "$DEB_PATH"

printf 'Built package: %s\n' "$DEB_PATH"