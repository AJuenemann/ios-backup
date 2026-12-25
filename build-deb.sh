#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
ARCH="$(dpkg --print-architecture)"
DIST_DIR="${ROOT}/dist"
STAGING="$(mktemp -d)"
PACKAGE_ROOT="${STAGING}/package"

cleanup() {
  rm -rf "${STAGING}"
}
trap cleanup EXIT

mkdir -p \
  "${PACKAGE_ROOT}/DEBIAN" \
  "${PACKAGE_ROOT}/opt/ios-photos/app" \
  "${PACKAGE_ROOT}/usr/bin" \
  "${PACKAGE_ROOT}/usr/share/applications" \
  "${PACKAGE_ROOT}/usr/share/icons/hicolor/scalable/apps" \
  "${PACKAGE_ROOT}/usr/share/icons/hicolor/symbolic/apps"

cat > "${PACKAGE_ROOT}/DEBIAN/control" <<EOF
Package: ios-photos
Version: ${VERSION}
Section: graphics
Priority: optional
Architecture: ${ARCH}
Maintainer: A. Jünemann <noreply@example.invalid>
Depends: python3 (>= 3.11), python3-venv, python3-pip, python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, gir1.2-graphene-1.0, ifuse, usbmuxd, libimobiledevice-utils, exiftool, fuse3, gvfs, gvfs-daemons, gvfs-fuse, gvfs-backends, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, gstreamer1.0-libav
Description: iPhone Fotos und Videos importieren
 Modernes GTK4/libadwaita-Programm zum Importieren und Verwalten von
 Fotos und Videos auf angeschlossenen iPhones.
EOF

cat > "${PACKAGE_ROOT}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e

if [ "$1" = "configure" ]; then
  python3 -m venv /opt/ios-photos/venv --system-site-packages
  /opt/ios-photos/venv/bin/pip install --upgrade pip
  /opt/ios-photos/venv/bin/pip install --upgrade /opt/ios-photos/app
  /opt/ios-photos/venv/bin/python -c 'import PIL, av, pillow_heif'
fi

# Alte install.sh-Installation deinstallieren, damit PATH und Desktop-Menü
# nicht weiterhin auf ~/.local/share/ios-photos/venv verweisen.
for home_dir in /home/*; do
  [ -d "$home_dir" ] || continue
  rm -f "$home_dir/.local/bin/ios-photos"
  rm -f "$home_dir/.local/share/applications/io.github.ajuenemann.IosPhotos.desktop"
  rm -f "$home_dir/.local/share/applications/io.github.ajuenemann.IosPhotos.Monitor.desktop"
  rm -f "$home_dir/.config/autostart/io.github.ajuenemann.IosPhotos.Monitor.desktop"
  rm -rf "$home_dir/.local/share/ios-photos/venv"
done

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t -q /usr/share/icons/hicolor || true
fi

exit 0
EOF
chmod 755 "${PACKAGE_ROOT}/DEBIAN/postinst"

cat > "${PACKAGE_ROOT}/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e

if [ "$1" = "purge" ] || [ "$1" = "remove" ]; then
  rm -rf /opt/ios-photos/venv
fi

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t -q /usr/share/icons/hicolor || true
fi

exit 0
EOF
chmod 755 "${PACKAGE_ROOT}/DEBIAN/postrm"

cat > "${PACKAGE_ROOT}/usr/bin/ios-photos" <<'EOF'
#!/usr/bin/env bash
exec /opt/ios-photos/venv/bin/python -m ios_photos "$@"
EOF
chmod 755 "${PACKAGE_ROOT}/usr/bin/ios-photos"

cp -a "${ROOT}/ios_photos" "${PACKAGE_ROOT}/opt/ios-photos/app/"
cp "${ROOT}/pyproject.toml" "${PACKAGE_ROOT}/opt/ios-photos/app/"
cp "${ROOT}/ios_photos/data/io.github.ajuenemann.IosPhotos.desktop" \
  "${PACKAGE_ROOT}/usr/share/applications/"
cp "${ROOT}/ios_photos/data/io.github.ajuenemann.IosPhotos.Monitor.desktop" \
  "${PACKAGE_ROOT}/usr/share/applications/"
cp "${ROOT}/ios_photos/data/icons/hicolor/scalable/apps/io.github.ajuenemann.IosPhotos-rosette.svg" \
  "${PACKAGE_ROOT}/usr/share/icons/hicolor/scalable/apps/"
cp "${ROOT}/ios_photos/data/icons/hicolor/symbolic/apps/ios-photos-live-symbolic.svg" \
  "${PACKAGE_ROOT}/usr/share/icons/hicolor/symbolic/apps/"

mkdir -p "${DIST_DIR}"
PACKAGE="${DIST_DIR}/ios-photos_${VERSION}_${ARCH}.deb"
dpkg-deb --build --root-owner-group "${PACKAGE_ROOT}" "${PACKAGE}" >/dev/null
cp "${ROOT}/INSTALLATION.html" "${DIST_DIR}/INSTALLATION_${VERSION}.html"
cp "${ROOT}/DIAGNOSE-MINIATUREN.html" "${DIST_DIR}/DIAGNOSE-MINIATUREN_${VERSION}.html"

echo "DEB-Paket erstellt: ${PACKAGE}"
