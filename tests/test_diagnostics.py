import logging

from ios_photos import diagnostics
from ios_photos.media.scanner import read_iphone_asset_flags


def test_configure_diagnostics_creates_a_single_log(tmp_path, monkeypatch):
    logger = logging.getLogger("ios_photos")
    old_handlers = logger.handlers[:]
    old_level = logger.level
    for handler in old_handlers:
        logger.removeHandler(handler)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(diagnostics, "_system_packages", lambda: "ifuse=test")
    monkeypatch.setattr(
        diagnostics, "version", lambda name: f"{name}-test"
    )

    try:
        path = diagnostics.configure_diagnostics()
        assert path == tmp_path / "ios-photos" / "diagnostics.log"
        assert read_iphone_asset_flags(tmp_path) == (None, None)
        for handler in logger.handlers:
            handler.flush()
        contents = path.read_text()
        assert "app=" in contents
        assert "Python=" in contents
        assert "SQLite=" in contents
        assert "Systempakete: ifuse=test" in contents
        assert "Bilddecoder: Pillow=Pillow-test PyAV=av-test pillow-heif=pillow-heif-test" in contents
        assert "OperationalError" in contents
        assert "unable to open database file" in contents
        assert str(tmp_path) not in contents
    finally:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
        for handler in old_handlers:
            logger.addHandler(handler)
        logger.setLevel(old_level)
