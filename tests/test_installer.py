from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_linux_mint_uses_apt_packages():
    installer = (ROOT / "install.sh").read_text()

    assert "*linuxmint*|*mint*|*debian*|*ubuntu*)" in installer
    assert 'package_manager="apt-get"' in installer
    assert "gir1.2-gtk-4.0" in installer
    assert "gir1.2-adw-1" in installer
    assert "ifuse" in installer
    assert "libimobiledevice-utils" in installer
    assert "exiftool" in installer


def test_readme_lists_linux_mint_22_3():
    readme = (ROOT / "README.md").read_text()

    assert "Linux Mint" in readme
    assert "22.3" in readme


def test_debian_apt_list_covers_runtime_subsystems():
    installer = (ROOT / "install.sh").read_text()

    for package in (
        "python3-pip",
        "gir1.2-gstreamer-1.0",
        "gir1.2-gst-plugins-base-1.0",
        "gir1.2-graphene-1.0",
        "usbmuxd",
        "fuse3",
        "gvfs-daemons",
        "gvfs-fuse",
        "gstreamer1.0-libav",
    ):
        assert package in installer


def test_installer_verifies_python_dependencies():
    installer = (ROOT / "install.sh").read_text()

    assert 'import PIL, av, pillow_heif' in installer
    assert "Kopplung, USB-Zugriff, ifuse-Mount" in installer


def test_deb_build_script_has_system_install_layout():
    script = (ROOT / "build-deb.sh").read_text()

    assert "dpkg-deb --build" in script
    assert "Package: ios-photos" in script
    assert "/opt/ios-photos/venv" in script
    assert "/usr/bin/ios-photos" in script
    assert "/opt/ios-photos/app" in script


def test_build_package_only_builds_deb():
    script = (ROOT / "build-package.sh").read_text()

    assert "build-deb.sh" in script
    assert "tar -czf" not in script
    assert "linux.tar.gz" not in script


def test_app_version_is_visible_and_central():
    config = (ROOT / "ios_photos/config.py").read_text()
    app = (ROOT / "ios_photos/app.py").read_text()
    window = (ROOT / "ios_photos/ui/window.py").read_text()

    assert "def app_version()" in config
    assert "APP_NAME} {app_version()}" in app or 'f"{APP_NAME} {app_version()}"' in app
    assert "Gtk.Label(label=f\"Version {app_version()}\")" in window
    assert "side_header.set_title_widget(_app_title_widget())" in window


def test_app_title_places_version_in_a_separate_label():
    from ios_photos import app  # noqa: F401
    from ios_photos.config import APP_NAME, app_version
    from ios_photos.ui.window import _app_title_widget

    title = _app_title_widget()
    name = title.get_first_child()
    version = name.get_next_sibling()

    assert name.get_label() == APP_NAME
    assert version.get_label() == f"Version {app_version()}"


def test_user_installer_rewrites_absolute_desktop_launchers():
    installer = (ROOT / "install.sh").read_text()

    assert "s|^Exec=/usr/bin/ios-photos|Exec=${BIN_DIR}/ios-photos|" in installer


def test_deb_postinst_removes_old_local_install():
    script = (ROOT / "build-deb.sh").read_text()

    assert ".local/bin/ios-photos" in script
    assert ".local/share/applications/io.github.ajuenemann.IosPhotos.desktop" in script
    assert ".local/share/ios-photos/venv" in script
    assert ".config/autostart/io.github.ajuenemann.IosPhotos.Monitor.desktop" in script
