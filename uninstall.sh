#!/usr/bin/env bash
set -euo pipefail

VENV="${HOME}/.local/share/ios-photos/venv"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}"
AUTOSTART="${CONFIG_DIR}/autostart/io.github.ajuenemann.IosPhotos.Monitor.desktop"

rm -f "${BIN_DIR}/ios-photos"
rm -f "${APP_DIR}/io.github.ajuenemann.IosPhotos.desktop" \
  "${APP_DIR}/io.github.ajuenemann.IosPhotos.Monitor.desktop"
rm -f "${ICON_DIR}/scalable/apps/io.github.ajuenemann.IosPhotos-rosette.svg" \
  "${ICON_DIR}/symbolic/apps/ios-photos-live-symbolic.svg"
rm -f "${AUTOSTART}"
rm -rf "${VENV}"

if command -v update-desktop-database >/dev/null 2>&1 && [[ -d "${APP_DIR}" ]]; then
  update-desktop-database "${APP_DIR}" || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -d "${HOME}/.local/share/icons/hicolor" ]]; then
  gtk-update-icon-cache -f -t -q "${HOME}/.local/share/icons/hicolor" || true
fi

echo "iPhone Fotos wurde entfernt."
echo "Mediathek und Konfiguration unter ${CONFIG_DIR}/ios-photos bleiben erhalten."
