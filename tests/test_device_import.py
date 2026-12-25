import builtins
import logging
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import ios_photos.media.scanner as scanner
from ios_photos.device.monitor import READY, Device
from ios_photos.library.importer import run_import
from ios_photos.media.scanner import read_iphone_asset_flags, read_iphone_favorites, scan_dcim
from ios_photos.ui import import_view as import_view_module
from ios_photos.ui.import_view import ImportView
from ios_photos.ui.window import MainWindow


@pytest.mark.parametrize("photo_database", ["missing", "corrupt", "deleted"])
def test_scan_dcim_and_import_never_access_photodata(phone, library, monkeypatch, photo_database):
    photo_data = phone / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    if photo_database == "corrupt":
        database.write_bytes(b"not sqlite")
    elif photo_database == "deleted":
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE ZASSET (ZFILENAME TEXT, ZTRASHEDSTATE INTEGER, ZHIDDEN INTEGER)")
            db.execute("INSERT INTO ZASSET VALUES ('IMG_0001.JPG',1,1)")
    before = {p.name: p.read_bytes() for p in photo_data.iterdir()}
    connect, open_file = sqlite3.connect, builtins.open

    def checked_connect(path, *args, **kwargs):
        assert str(phone) not in str(path), "SQLite must never open the device"
        return connect(path, *args, **kwargs)

    def checked_open(path, *args, **kwargs):
        assert "PhotoData" not in str(path), "PhotoData must not be read"
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", checked_connect)
    monkeypatch.setattr(builtins, "open", checked_open)
    assets = scan_dcim(str(phone))
    assert len(assets) == 4
    result = run_import(library, assets, udid="test-device")
    assert result.imported == 4 and not result.fatal and not result.failed
    for asset in library.query():
        for file in asset.files:
            original = next(f for a in assets for f in a.files if f.name == file.name)
            assert Path(file.path).read_bytes() == Path(original.path).read_bytes()
    again = run_import(library, scan_dcim(str(phone)), udid="test-device")
    assert again.imported == 0 and again.skipped == 4
    assert {p.name: p.read_bytes() for p in photo_data.iterdir()} == before


def test_reads_iphone_favorites_read_only(tmp_path):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET (ZFAVORITE INTEGER, ZDIRECTORY TEXT, ZFILENAME TEXT)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES (1, 'DCIM/100APPLE', 'IMG_0001.JPG'),"
            "(0, 'DCIM/100APPLE', 'IMG_0002.JPG')"
        )
    before = database.read_bytes()

    assert read_iphone_favorites(tmp_path) == {"100apple/img_0001.jpg"}
    assert database.read_bytes() == before


def test_reads_iphone_hidden_flags_read_only(tmp_path):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZFAVORITE INTEGER, ZHIDDEN INTEGER, ZDIRECTORY TEXT, ZFILENAME TEXT)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES "
            "(1, 0, 'DCIM/100APPLE', 'IMG_0001.JPG'),"
            "(0, 1, 'DCIM/100APPLE', 'IMG_0002.JPG')"
        )
    before = database.read_bytes()

    favorites, hidden = read_iphone_asset_flags(tmp_path)
    assert favorites == {"100apple/img_0001.jpg"}
    assert hidden == {"100apple/img_0002.jpg"}
    assert database.read_bytes() == before


def test_reads_mounted_database_read_only_in_transaction(tmp_path, monkeypatch):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES "
            "('DCIM/100APPLE', 'IMG_0001.JPG', 1, 0)"
        )
    connect = sqlite3.connect

    def mounted_read_only_connect(path, *args, **kwargs):
        assert database.name in str(path)
        assert str(path).endswith("?mode=ro")
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", mounted_read_only_connect)
    read_rows = scanner._read_iphone_asset_rows_with_fallback

    def require_transaction(db):
        assert db.in_transaction
        return read_rows(db)

    monkeypatch.setattr(scanner, "_read_iphone_asset_rows_with_fallback", require_transaction)
    assert read_iphone_asset_flags(tmp_path) == (
        set(),
        {"100apple/img_0001.jpg"},
    )


def test_reads_iphone_flags_with_duplicate_schema_index_read_only(tmp_path, caplog):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    duplicate_index = "Z_AdditionalAssetAttributes_byImportedByBundleIdentifierIndex"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES "
            "('DCIM/100APPLE', 'IMG_0001.JPG', 1, 0),"
            "('DCIM/100APPLE', 'IMG_0002.JPG', 0, 1)"
        )
        db.execute(f"CREATE INDEX {duplicate_index} ON ZASSET(ZFILENAME)")
        db.execute("PRAGMA writable_schema=ON")
        db.execute(
            "INSERT INTO sqlite_schema(type,name,tbl_name,rootpage,sql) "
            "VALUES ('index', ?, 'ZASSET', 0, ?)",
            (duplicate_index, f"CREATE INDEX {duplicate_index} ON ZASSET(ZHIDDEN)"),
        )
        db.execute("PRAGMA writable_schema=OFF")
    before = database.read_bytes()
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    favorites, hidden = read_iphone_asset_flags(tmp_path)

    assert favorites == {"100apple/img_0002.jpg"}
    assert hidden == {"100apple/img_0001.jpg"}
    assert "doppelten Schemaeintrag" in caplog.text
    assert database.read_bytes() == before


def test_reads_iphone_flags_with_duplicate_schema_table_read_only(tmp_path, caplog):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES "
            "('DCIM/100APPLE', 'IMG_0001.JPG', 1, 0)"
        )
        db.execute("CREATE TABLE ZOTHER (ID INTEGER)")
        db.execute("PRAGMA writable_schema=ON")
        db.execute(
            "INSERT INTO sqlite_schema(type,name,tbl_name,rootpage,sql) "
            "VALUES ('table', 'ZOTHER', 'ZOTHER', 0, 'CREATE TABLE ZOTHER (ID INTEGER)')"
        )
        db.execute("PRAGMA writable_schema=OFF")
    before = database.read_bytes()
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    favorites, hidden = read_iphone_asset_flags(tmp_path)

    assert favorites == set()
    assert hidden == {"100apple/img_0001.jpg"}
    assert "doppelten Schemaeintrag" in caplog.text
    assert database.read_bytes() == before


def test_reads_iphone_flags_with_orphan_index_read_only(tmp_path, caplog):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES "
            "('DCIM/100APPLE', 'IMG_0001.JPG', 1, 0),"
            "('DCIM/100APPLE', 'IMG_0002.JPG', 0, 1)"
        )
        db.execute("PRAGMA writable_schema=ON")
        db.execute(
            "INSERT INTO sqlite_schema(type,name,tbl_name,rootpage,sql) "
            "VALUES ('index', '61', 'ZASSET', 61, NULL)"
        )
        db.execute("PRAGMA writable_schema=OFF")
    before = database.read_bytes()
    caplog.set_level(logging.INFO, logger="ios_photos.media.scanner")

    favorites, hidden = read_iphone_asset_flags(tmp_path)

    assert favorites == {"100apple/img_0002.jpg"}
    assert hidden == {"100apple/img_0001.jpg"}
    assert "verwaisten Index" in caplog.text
    assert "iPhone-SQLite-Struktur" in caplog.text
    assert database.read_bytes() == before


def test_reads_iphone_flags_from_wal_snapshot_read_only(tmp_path):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        writer.execute(
            "INSERT INTO ZASSET VALUES "
            "('DCIM/100APPLE', 'IMG_0001.JPG', 1, 0),"
            "('DCIM/100APPLE', 'IMG_0002.JPG', 0, 1)"
        )
        writer.commit()
        wal = Path(f"{database}-wal")
        assert wal.exists() and wal.stat().st_size
        database_before = database.read_bytes()
        wal_before = wal.read_bytes()

        favorites, hidden = read_iphone_asset_flags(tmp_path)

        assert favorites == {"100apple/img_0002.jpg"}
        assert hidden == {"100apple/img_0001.jpg"}
        assert database.read_bytes() == database_before
        assert wal.read_bytes() == wal_before
    finally:
        writer.close()


def test_reads_iphone_flags_when_secondary_index_is_corrupt(tmp_path, caplog):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.executemany(
            "INSERT INTO ZASSET VALUES (?, ?, ?, ?)",
            (
                (
                    "DCIM/100APPLE",
                    f"IMG_{index:04}.JPG",
                    int(index == 0),
                    int(index == 1),
                )
                for index in range(1000)
            ),
        )
        db.execute("CREATE INDEX ZASSET_hidden_idx ON ZASSET(ZHIDDEN)")
        db.execute("CREATE INDEX ZASSET_favorite_idx ON ZASSET(ZFAVORITE)")
        rootpage = db.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name='ZASSET_hidden_idx'"
        ).fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
    with database.open("r+b") as db_file:
        db_file.seek((rootpage - 1) * page_size)
        db_file.write(b"\x00")
    before = database.read_bytes()
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    favorites, hidden = read_iphone_asset_flags(tmp_path)

    assert favorites == {"100apple/img_0001.jpg"}
    assert hidden == {"100apple/img_0000.jpg"}
    assert "lese ZASSET mit tolerantem Schema und ohne Sekundärindizes" in caplog.text
    assert database.read_bytes() == before


def test_does_not_accept_corrupt_iphone_asset_table(tmp_path, caplog):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.executemany(
            "INSERT INTO ZASSET VALUES (?, ?, ?, ?)",
            (
                ("DCIM/100APPLE", f"IMG_{index:04}.JPG", int(index == 0), 0)
                for index in range(1000)
            ),
        )
        rootpage = db.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name='ZASSET'"
        ).fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
    with database.open("r+b") as db_file:
        db_file.seek((rootpage - 1) * page_size)
        db_file.write(b"\x00")
    before = database.read_bytes()
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    assert read_iphone_asset_flags(tmp_path) == (None, None)

    assert "database disk image is malformed" in caplog.text
    assert "SQLite-Diagnose Schema:" in caplog.text
    assert "SQLite-Diagnose ZASSET integrity_check" in caplog.text
    assert "IMG_" not in caplog.text
    assert str(tmp_path) not in caplog.text
    assert database.read_bytes() == before


def test_database_diagnostics_ignore_apple_only_fts_tokenizer(tmp_path, caplog):
    database = tmp_path / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.execute("PRAGMA writable_schema=ON")
        db.execute(
            "INSERT INTO sqlite_schema(type, name, tbl_name, rootpage, sql) "
            "VALUES ('table', 'ZCUSTOM', 'ZCUSTOM', 0, ?)",
            (
                "CREATE VIRTUAL TABLE ZCUSTOM USING fts5("
                "TEXT, tokenize='_CoreDataTokenizer')",
            ),
        )
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    with sqlite3.connect(database) as db:
        scanner._log_database_diagnostics(db)

    assert "SQLite-Diagnose ZASSET integrity_check: ok" in caplog.text
    assert "no such tokenizer" not in caplog.text


def test_orphan_index_does_not_mask_corrupt_iphone_asset_table(tmp_path, caplog):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        db.executemany(
            "INSERT INTO ZASSET VALUES (?, ?, ?, ?)",
            (
                ("DCIM/100APPLE", f"IMG_{index:04}.JPG", int(index == 0), 0)
                for index in range(1000)
            ),
        )
        rootpage = db.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name='ZASSET'"
        ).fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute("PRAGMA writable_schema=ON")
        db.execute(
            "INSERT INTO sqlite_schema(type,name,tbl_name,rootpage,sql) "
            "VALUES ('index', '61', 'ZASSET', 61, NULL)"
        )
        db.execute("PRAGMA writable_schema=OFF")
    with database.open("r+b") as db_file:
        db_file.seek((rootpage - 1) * page_size)
        db_file.write(b"\x00")
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    assert read_iphone_asset_flags(tmp_path) == (None, None)

    assert "verwaisten Index" in caplog.text
    assert "database disk image is malformed" in caplog.text


def test_reads_iphone_flags_from_one_wal_snapshot(tmp_path, monkeypatch):
    photo_data = tmp_path / "PhotoData"
    photo_data.mkdir()
    database = photo_data / "Photos.sqlite"
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "CREATE TABLE ZASSET "
            "(ZDIRECTORY TEXT, ZFILENAME TEXT, ZHIDDEN INTEGER, ZFAVORITE INTEGER)"
        )
        writer.execute(
            "INSERT INTO ZASSET VALUES "
            "('DCIM/100APPLE', 'IMG_0001.JPG', 1, 0)"
        )
        writer.commit()
        read_rows = scanner._read_iphone_asset_rows_with_fallback

        def write_after_schema_read(db):
            assert db.in_transaction
            db.execute("PRAGMA table_info(ZASSET)").fetchall()
            writer.execute(
                "INSERT INTO ZASSET VALUES "
                "('DCIM/100APPLE', 'IMG_0002.JPG', 1, 0)"
            )
            writer.commit()
            return read_rows(db)

        monkeypatch.setattr(
            scanner, "_read_iphone_asset_rows_with_fallback", write_after_schema_read
        )

        assert read_iphone_asset_flags(tmp_path) == (
            set(),
            {"100apple/img_0001.jpg"},
        )
        assert writer.execute("SELECT COUNT(*) FROM ZASSET").fetchone()[0] == 2
    finally:
        writer.close()


@pytest.mark.parametrize("database_state", ["missing", "corrupt", "incompatible"])
def test_unavailable_iphone_favorites_fall_back(tmp_path, database_state):
    database = tmp_path / "PhotoData" / "Photos.sqlite"
    if database_state != "missing":
        database.parent.mkdir()
        if database_state == "corrupt":
            database.write_bytes(b"not sqlite")
        else:
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE ZASSET (ZFILENAME TEXT)")

    assert read_iphone_favorites(tmp_path) is None


def test_unreadable_iphone_database_logs_cause_without_mount_path(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    assert read_iphone_asset_flags(tmp_path) == (None, None)

    assert "OperationalError" in caplog.text
    assert "unable to open database file" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_missing_hidden_column_logs_available_schema(tmp_path, caplog):
    (tmp_path / "PhotoData").mkdir()
    with sqlite3.connect(tmp_path / "PhotoData" / "Photos.sqlite") as db:
        db.execute(
            "CREATE TABLE ZASSET (ZFAVORITE INTEGER, ZDIRECTORY TEXT, ZFILENAME TEXT)"
        )
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    _, hidden = read_iphone_asset_flags(tmp_path)

    assert hidden is None
    assert "keine ZHIDDEN-Spalte" in caplog.text
    assert "ZASSET-Spalten: ZDIRECTORY, ZFAVORITE, ZFILENAME" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_missing_status_columns_logs_available_schema(tmp_path, caplog):
    (tmp_path / "PhotoData").mkdir()
    with sqlite3.connect(tmp_path / "PhotoData" / "Photos.sqlite") as db:
        db.execute("CREATE TABLE ZASSET (ZDIRECTORY TEXT, ZFILENAME TEXT)")
    caplog.set_level(logging.WARNING, logger="ios_photos.media.scanner")

    assert read_iphone_asset_flags(tmp_path) == (None, None)

    assert "keine Statusspalten" in caplog.text
    assert "vorhanden: ZDIRECTORY, ZFILENAME" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_scan_and_loaded_sync_live_photo_favorite(phone, library, tmp_path):
    device = Device("favorite-sync-phone", state=READY, mountpoint=str(phone), fake=False)
    originals = scan_dcim(str(phone))
    result = run_import(library, originals, udid=device.udid)
    assert result.imported == 4
    (phone / "PhotoData").mkdir()
    with sqlite3.connect(phone / "PhotoData" / "Photos.sqlite") as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZFAVORITE INTEGER, ZHIDDEN INTEGER, ZDIRECTORY TEXT, ZFILENAME TEXT)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES (1, 0, 'DCIM/100APPLE', 'IMG_0001.MOV')"
        )
    database_before = (phone / "PhotoData" / "Photos.sqlite").read_bytes()

    scanned = ImportView._scan(
        SimpleNamespace(
            device=device,
            win=SimpleNamespace(library=library, metacache=None),
        ),
        threading.Event(),
    )
    for asset in scanned:
        asset.date = asset.sort_date
    live = next(asset for asset in scanned if asset.kind == "live")
    assert live.extra["favorite"] is True
    assert live.extra["favorite_source"] == "iphone"
    stale = next(asset for asset in library.query() if asset.kind == "photo")
    library.set_favorite(stale.extra["id"], True)

    from ios_photos.config import Config

    config = Config(tmp_path / "config.json")
    config.set_device(device.udid, favorites=["stale/item.jpg"])
    win = SimpleNamespace(
        config=config,
        library=library,
        loader=SimpleNamespace(schedule=lambda *_: ()),
        is_favorite=lambda asset: MainWindow.is_favorite(win, asset),
        rebuild_sidebar=lambda: None,
    )
    view = SimpleNamespace(
        device=device,
        importing=False,
        loading=True,
        win=win,
        _preview_owner="device",
        _show_content=lambda **_: None,
        _start_preview_status=lambda: None,
    )
    ImportView._loaded(view, scanned)

    assert config.device(device.udid)["favorites"] == [live.key]
    favorites = library.query(favorite=True)
    assert len(favorites) == 1
    assert favorites[0].kind == "live"
    assert favorites[0].extra["source_udid"] == device.udid
    assert MainWindow.can_edit_favorite(win, favorites[0])
    assert (phone / "PhotoData" / "Photos.sqlite").read_bytes() == database_before


def test_import_scan_marks_hidden_live_photo(phone, library):
    (phone / "PhotoData").mkdir()
    with sqlite3.connect(phone / "PhotoData" / "Photos.sqlite") as db:
        db.execute(
            "CREATE TABLE ZASSET "
            "(ZHIDDEN INTEGER, ZDIRECTORY TEXT, ZFILENAME TEXT)"
        )
        db.execute(
            "INSERT INTO ZASSET VALUES (1, 'DCIM/100APPLE', 'IMG_0001.MOV')"
        )
    device = Device("hidden-phone", state=READY, mountpoint=str(phone), fake=False)

    scanned = ImportView._scan(
        SimpleNamespace(
            device=device,
            win=SimpleNamespace(library=library, metacache=None),
        ),
        threading.Event(),
    )

    live = next(asset for asset in scanned if asset.kind == "live")
    other = next(asset for asset in scanned if asset.primary.name == "IMG_0002.JPG")
    assert live.extra["hidden"] is True
    assert other.extra["hidden"] is False
    assert scanned.device_hidden == {"100apple/img_0001.mov"}


def test_import_scan_returns_without_waiting_for_metadata(phone, library, monkeypatch):
    device = Device("metadata-phone", state=READY, mountpoint=str(phone), fake=True)

    def metadata_must_be_deferred(*_args, **_kwargs):
        pytest.fail("metadata extraction must run after the grid is shown")

    monkeypatch.setattr(import_view_module, "apply_metadata", metadata_must_be_deferred)
    scanned = ImportView._scan(
        SimpleNamespace(
            device=device,
            win=SimpleNamespace(library=library, metacache=None),
        ),
        threading.Event(),
    )

    assert scanned
    assert all(asset.date is None for asset in scanned)


def test_import_scan_blocks_when_hidden_status_is_unavailable(phone, library):
    (phone / "PhotoData").mkdir()
    with sqlite3.connect(phone / "PhotoData" / "Photos.sqlite") as db:
        db.execute(
            "CREATE TABLE ZASSET (ZFAVORITE INTEGER, ZDIRECTORY TEXT, ZFILENAME TEXT)"
        )
    device = Device("unknown-hidden-phone", state=READY, mountpoint=str(phone), fake=False)

    with pytest.raises(RuntimeError, match="Status ausgeblendeter"):
        ImportView._scan(
            SimpleNamespace(
                device=device,
                win=SimpleNamespace(library=library, metacache=None),
            ),
            threading.Event(),
        )


def test_import_scan_shows_corrupt_database_error(phone, library):
    photo_data = phone / "PhotoData"
    photo_data.mkdir()
    (photo_data / "Photos.sqlite").write_bytes(b"not a database")
    device = Device("corrupt-hidden-phone", state=READY, mountpoint=str(phone), fake=False)

    with pytest.raises(RuntimeError) as error:
        ImportView._scan(
            SimpleNamespace(
                device=device,
                win=SimpleNamespace(library=library, metacache=None),
            ),
            threading.Event(),
        )

    assert "Status ausgeblendeter iPhone-Objekte ist nicht lesbar" in str(error.value)
    assert "file is not a database" in str(error.value)


def test_partial_scan_warning_points_to_diagnostic_log(monkeypatch):
    shown = []
    monkeypatch.setattr(
        import_view_module,
        "alert",
        lambda parent, heading, body: shown.append((parent, heading, body)),
    )
    view = SimpleNamespace(
        win=SimpleNamespace(
            app=SimpleNamespace(diagnostics_path="/tmp/diagnostics.log")
        )
    )

    ImportView._show_partial_scan_warning(view, 2)

    assert shown[0][1] == "Scan unvollständig"
    assert "2 Datei- oder Verzeichniszugriffen" in shown[0][2]
    assert "/tmp/diagnostics.log" in shown[0][2]


def test_hidden_items_are_included_in_bulk_import_and_selection(phone):
    assets = scan_dcim(str(phone))
    hidden = next(asset for asset in assets if asset.primary.name == "IMG_0002.JPG")
    hidden.extra["hidden"] = True
    selected = []
    grid = SimpleNamespace(
        order=assets,
        selected=set(),
        anchor=None,
        selection_updated=lambda: None,
        select_all=lambda: setattr(grid, "selected", {asset.key for asset in assets}),
        selected_assets=lambda: [asset for asset in assets if asset.key in grid.selected],
    )
    view = SimpleNamespace(
        assets=assets,
        grid=grid,
        start_import=lambda items: selected.append(items),
    )

    ImportView.select_all(view)
    assert hidden.key in grid.selected
    ImportView.import_all(view)
    assert selected == [assets]
    selected.clear()
    grid.selected = {hidden.key}
    ImportView.import_selected(view)
    assert selected == [[hidden]]


def test_import_view_lists_hidden_items_with_normal_new_items(phone):
    assets = scan_dcim(str(phone))
    hidden = next(asset for asset in assets if asset.primary.name == "IMG_0002.JPG")
    hidden.extra["hidden"] = True
    sections = []
    view = SimpleNamespace(
        assets=assets,
        _showing_failed=False,
        filter_dd=SimpleNamespace(set_sensitive=lambda _: None, get_selected=lambda: 0),
        win=SimpleNamespace(config=SimpleNamespace(get=lambda _: False)),
        grid=SimpleNamespace(set_sections=lambda items, scroll=None: sections.extend(items)),
        window_title=SimpleNamespace(set_subtitle=lambda _: None),
        _update_buttons=lambda: None,
    )

    ImportView.rebuild(view)

    titles = [section.title for section in sections]
    new_section = next(section for section in sections if section.key == "new")
    assert "Neue Objekte" in titles
    assert not any("Ausgeblendet" in title for title in titles)
    assert hidden in new_section.selection_scope
    assert all(asset in new_section.selection_scope for asset in assets)


def test_existing_deleted_flag_does_not_hide_local_files(phone, library):
    result = run_import(library, scan_dcim(str(phone)), udid="test-device")
    album = library.create_album("Existing")
    library.add_to_album(album, result.asset_ids)
    library.db.execute("ALTER TABLE assets ADD COLUMN iphone_deleted INTEGER DEFAULT 1")
    library.commit()
    assert len(library.query()) == library.counts()["all"] == 4
    assert library.albums()[0]["count"] == 4
