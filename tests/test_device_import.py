import builtins
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from ios_photos.device.monitor import READY, Device
from ios_photos.library.importer import run_import
from ios_photos.media.scanner import read_iphone_asset_flags, read_iphone_favorites, scan_dcim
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
