#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${HOME}/.local/share/ios-photos/venv"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor"

usage() {
  cat <<'EOF'
Verwendung: bash install.sh [--check | --install-deps | --help]

  --check         Voraussetzungen prüfen, nichts installieren
  --install-deps  Fehlende Systempakete installieren und die App einrichten
  --help          Diese Hilfe anzeigen

Ohne Option wird die App eingerichtet, Systempakete werden nicht verändert.
EOF
}

mode="${1:-}"
case "${mode}" in
  ""|--check|--install-deps|--help) ;;
  *) usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  usage >&2
  exit 2
fi
if [[ "${mode}" == "--help" ]]; then
  usage
  exit 0
fi

check_requirements() {
  missing=()
  if ! command -v python3 >/dev/null 2>&1; then
    missing+=("python3")
  else
    if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' 2>/dev/null; then
      missing+=("Python 3.11 or newer")
    fi
    if ! python3 -c 'import venv' >/dev/null 2>&1; then
      missing+=("python3 venv")
    fi
    if ! python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); gi.require_version("Gdk", "4.0"); gi.require_version("Gst", "1.0"); gi.require_version("Graphene", "1.0"); from gi.repository import Adw, Gdk, Graphene, Gst, Gtk' >/dev/null 2>&1; then
      missing+=("GTK 4, libadwaita, PyGObject, GStreamer, or Graphene")
    fi
  fi
  for command_name in ifuse idevice_id idevicepair ideviceinfo exiftool; do
    command -v "${command_name}" >/dev/null 2>&1 || missing+=("${command_name}")
  done
  if ! command -v fusermount3 >/dev/null 2>&1 && ! command -v fusermount >/dev/null 2>&1; then
    missing+=("FUSE-Freigabewerkzeug (fusermount3/fusermount)")
  fi
  if [[ "${mode}" == "--check" && -x "${VENV}/bin/python" ]] &&
     ! "${VENV}/bin/python" -c 'import PIL, av, pillow_heif' >/dev/null 2>&1; then
    missing+=("Python-Pakete (Pillow, PyAV, pillow-heif)")
  fi
}
check_requirements

os_id=""
os_like=""
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  os_id="${ID:-}"
  os_like="${ID_LIKE:-}"
fi
packages=()
package_manager=""
case "${os_id} ${os_like}" in
  *linuxmint*|*mint*|*debian*|*ubuntu*)
    package_manager="apt-get"
    packages=(python3 python3-venv python3-pip python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
      gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gir1.2-graphene-1.0
      ifuse usbmuxd libimobiledevice-utils exiftool fuse3 gvfs gvfs-daemons gvfs-fuse gvfs-backends
      gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-libav)
    ;;
  *fedora*|*rhel*|*centos*)
    package_manager="dnf"
    packages=(python3 python3-gobject gtk4 libadwaita ifuse libimobiledevice-utils perl-Image-ExifTool)
    ;;
  *arch*|*manjaro*)
    package_manager="pacman"
    packages=(python python-gobject gtk4 libadwaita ifuse libimobiledevice perl-image-exiftool)
    ;;
  *opensuse*|*suse*)
    package_manager="zypper"
    packages=(python3 python3-gobject-Gdk4 typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 ifuse libimobiledevice-tools perl-Image-ExifTool)
    ;;
esac

show_missing() {
  printf 'Fehlende Voraussetzungen:\n' >&2
  printf '  - %s\n' "${missing[@]}" >&2
  if [[ -n "${package_manager}" ]] && command -v "${package_manager}" >/dev/null 2>&1; then
    printf '\nInstallieren mit:\n  sudo %s install' "${package_manager}" >&2
    if [[ "${package_manager}" == "pacman" ]]; then
      printf ' --needed' >&2
    fi
    printf ' %s\n' "${packages[*]}" >&2
    printf 'Oder bash install.sh --install-deps ausführen.\n' >&2
  else
    printf '\nBitte installiere die fehlenden Laufzeitpakete mit dem Paketmanager deiner Distribution.\n' >&2
  fi
}

if ((${#missing[@]})) && [[ "${mode}" == "--install-deps" ]]; then
  if [[ -z "${package_manager}" ]] || ! command -v "${package_manager}" >/dev/null 2>&1; then
    show_missing
    echo "Distribution oder Paketmanager nicht unterstützt; bitte installiere die fehlenden Pakete manuell." >&2
    exit 1
  fi
  if ! command -v sudo >/dev/null 2>&1; then
    echo "sudo wurde nicht gefunden. Bitte installiere die Systempakete manuell:" >&2
    show_missing
    exit 1
  fi
  echo "→ Installiere Systemvoraussetzungen mit ${package_manager}"
  if [[ "${package_manager}" == "pacman" ]]; then
    sudo "${package_manager}" -S --needed "${packages[@]}"
  elif [[ "${package_manager}" == "apt-get" ]]; then
    sudo "${package_manager}" update
    sudo "${package_manager}" install "${packages[@]}"
  else
    sudo "${package_manager}" install "${packages[@]}"
  fi
  check_requirements
fi

if ((${#missing[@]})); then
  show_missing
  exit 1
fi

if [[ "${mode}" == "--check" ]]; then
  echo "Alle Softwarevoraussetzungen sind vorhanden."
  echo "Kopplung, USB-Zugriff, ifuse-Mount und Zugriff auf Photos.sqlite werden hier nicht geprüft."
  exit 0
fi

echo "→ Erstelle/aktualisiere Python-Umgebung: ${VENV}"
python3 -m venv "${VENV}" --system-site-packages
"${VENV}/bin/pip" install --upgrade pip
"${VENV}/bin/pip" install "${ROOT}"
if ! "${VENV}/bin/python" -c 'import PIL, av, pillow_heif' >/dev/null 2>&1; then
  echo "Die Python-Laufzeitpakete konnten nicht geladen werden." >&2
  exit 1
fi

mkdir -p "${BIN_DIR}" "${APP_DIR}" \
  "${ICON_DIR}/scalable/apps" "${ICON_DIR}/symbolic/apps"

echo "→ Installiere Starterskript: ${BIN_DIR}/ios-photos"
cat > "${BIN_DIR}/ios-photos" <<EOF
#!/usr/bin/env bash
exec "${VENV}/bin/python" -m ios_photos "\$@"
EOF
chmod +x "${BIN_DIR}/ios-photos"

echo "→ Installiere Desktop-Dateien und Icons"
# Absoluter Pfad: ~/.local/bin fehlt oft im PATH der GNOME-Sitzung, sonst wird der Eintrag ignoriert
for f in io.github.ajuenemann.IosPhotos.desktop io.github.ajuenemann.IosPhotos.Monitor.desktop; do
  sed "s|^Exec=/usr/bin/ios-photos|Exec=${BIN_DIR}/ios-photos|; s|^Exec=ios-photos|Exec=${BIN_DIR}/ios-photos|" \
    "${ROOT}/ios_photos/data/${f}" > "${APP_DIR}/${f}"
done
cp "${ROOT}/ios_photos/data/icons/hicolor/scalable/apps/io.github.ajuenemann.IosPhotos-rosette.svg" \
  "${ICON_DIR}/scalable/apps/"
cp "${ROOT}/ios_photos/data/icons/hicolor/symbolic/apps/ios-photos-live-symbolic.svg" \
  "${ICON_DIR}/symbolic/apps/"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "${APP_DIR}" || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t -q "${HOME}/.local/share/icons/hicolor"
fi

echo
echo "Fertig. Starte die App mit:"
echo "  ios-photos"
echo
echo "Hinweis (optional für integrierte Video-Vorschau):"
echo "  sudo apt install gstreamer1.0-libav"
