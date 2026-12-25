import builtins
import io
import os
import threading
from types import SimpleNamespace

import pytest

from ios_photos import app  # noqa: F401
from ios_photos.library import importer
from ios_photos.ui.thumbloader import ThumbLoader


def _take_job(loader, sources=("local",)):
    with loader._cond:
        return loader._take_locked(sources)[0]


def test_thumbnail_loader_uses_parallel_still_and_video_workers(tmp_path):
    loader = ThumbLoader(tmp_path)
    assert len(loader._worker_threads) == 4
    assert all(worker.is_alive() for worker in loader._worker_threads)
    loader.stop()


def test_thumbnail_loader_reports_pending_queue(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(path="photo", ftype="photo")
    snapshot = loader.schedule([file], "device")
    assert loader.progress(snapshot) == {
        "total": 1, "queued": 1, "running": 0, "succeeded": 0, "failed": 0,
    }
    job = _take_job(loader)
    assert job.file is file
    assert loader.progress(snapshot)["running"] == 1
    loader._deliver(job, None, error=OSError("Datei nicht lesbar"))
    assert loader.pending_count() == 0
    assert loader.queued_count() == 0
    assert loader.failed_count() == 1
    assert loader.failed_paths(snapshot) == ("photo",)
    assert loader.failure_reason(file) == "Datei nicht lesbar"
    snapshot = loader.schedule([file], "device")
    assert loader.progress(snapshot)["queued"] == 1
    loader._deliver(_take_job(loader), object())
    assert loader.progress(snapshot)["succeeded"] == 1
    assert loader.failed_count() == 0
    loader.stop()


def test_retry_failed_thumbnails_clears_only_requested_failures(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    failed = SimpleNamespace(path="failed.jpg", ftype="photo")
    unrelated = SimpleNamespace(path="unrelated.jpg", ftype="photo")
    loader.schedule([failed, unrelated], "device")
    first, second = (_take_job(loader), _take_job(loader))
    loader._deliver(first, None, error=OSError("Datei nicht lesbar"))
    loader._deliver(second, None, error=OSError("Datei nicht lesbar"))

    assert loader.retry_failed([failed]) == 1
    assert loader.failure_reason(failed) is None
    assert loader.failure_reason(unrelated) == "Datei nicht lesbar"
    loader.request(failed, lambda _texture: None)
    assert _take_job(loader).file is failed
    loader.stop()


def test_scan_reuses_cached_previews_without_queuing_decode(tmp_path):
    from ios_photos.media.thumbnails import cache_path

    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(
        path=str(tmp_path / "photo.jpg"), ftype="photo", mtime=1.0, size=10,
    )
    cached_path = cache_path(loader.cache_root, file.path, loader.size, file.mtime, file.size)
    os.makedirs(os.path.dirname(cached_path), exist_ok=True)
    with open(cached_path, "wb") as cached:
        cached.write(b"existing cache")

    snapshot = loader.schedule([file], "device")

    assert loader.progress(snapshot)["succeeded"] == 1
    assert loader.queued_count() == 0
    loader.request(file, lambda _texture: None)
    assert _take_job(loader).mode == "hydrate"
    loader.stop()


def test_import_scan_schedules_all_assets_for_background_loading():
    from ios_photos.device.monitor import READY
    from ios_photos.ui.import_view import ImportView

    files = [SimpleNamespace(path=f"/phone/{i}.jpg") for i in range(3)]
    assets = [SimpleNamespace(display=file, date=object()) for file in files]
    scheduled = []

    def schedule(items, owner):
        items = tuple(items)
        scheduled.append((items, owner))
        return tuple(file.path for file in items)

    view = SimpleNamespace(
        assets=None,
        loading=True,
        importing=False,
        device=SimpleNamespace(state=READY),
        win=SimpleNamespace(loader=SimpleNamespace(schedule=schedule)),
        _preview_owner="device:phone",
        _show_content=lambda **kwargs: None,
        _start_preview_status=lambda: None,
    )

    ImportView._loaded(view, assets)

    assert scheduled == [(tuple(files), "device:phone")]
    assert view._preview_snapshot == tuple(file.path for file in files)


def test_import_grid_and_previews_start_before_metadata_finishes(monkeypatch):
    from datetime import datetime

    from ios_photos.device.monitor import READY
    from ios_photos.ui import import_view as import_view_module
    from ios_photos.ui.import_view import ImportView

    file = SimpleNamespace(path="/phone/photo.jpg")
    asset = SimpleNamespace(
        display=file,
        primary=file,
        files=[file],
        date=None,
        duration=None,
        width=None,
        height=None,
        kind="photo",
        key="photo",
        status="new",
        extra={},
    )
    events = []
    work_item = {}
    scheduled = []

    def schedule(files, owner):
        scheduled.append((tuple(files), owner))
        return ("photo",)

    def run_in_thread(work, on_done, on_error=None):
        events.append("metadata")
        work_item.update(work=work, on_done=on_done, on_error=on_error)

    date = datetime(2020, 1, 2)

    def apply_metadata(assets, **_kwargs):
        assert assets[0] is not asset
        assets[0].date = date

    monkeypatch.setattr(import_view_module, "run_in_thread", run_in_thread)
    monkeypatch.setattr(import_view_module, "apply_metadata", apply_metadata)
    view = SimpleNamespace(
        assets=None,
        loading=True,
        importing=False,
        device=SimpleNamespace(state=READY, udid="phone"),
        win=SimpleNamespace(
            loader=SimpleNamespace(schedule=schedule),
            library=None,
            metacache=None,
        ),
        cancel_load=threading.Event(),
        _preview_owner="device:phone",
        _show_content=lambda **_kwargs: events.append("grid"),
        _start_preview_status=lambda: events.append("preview-status"),
        rebuild=lambda: events.append("regroup"),
        _update_preview_status=lambda: None,
    )
    view._start_metadata_load = lambda assets, metadata_assets, cancel: (
        ImportView._start_metadata_load(view, assets, metadata_assets, cancel)
    )

    ImportView._loaded(view, [asset])

    assert events == ["grid", "preview-status", "metadata"]
    assert scheduled == [((file,), "device:phone")]
    assert view.loading is True
    assert asset.date is None

    result = work_item["work"]()
    assert asset.date is None
    work_item["on_done"](result)

    assert asset.date == date
    assert view.loading is False
    assert events[-1] == "regroup"


def test_cancelled_metadata_result_cannot_update_scan_assets(monkeypatch):
    from datetime import datetime

    from ios_photos.device.monitor import READY
    from ios_photos.ui import import_view as import_view_module
    from ios_photos.ui.import_view import ImportView

    file = SimpleNamespace(path="/phone/photo.jpg")
    asset = SimpleNamespace(
        primary=file,
        files=[file],
        date=None,
        duration=None,
        width=None,
        height=None,
        kind="photo",
    )
    cancel = threading.Event()
    pending = {}
    device = SimpleNamespace(state=READY)
    view = SimpleNamespace(
        assets=[asset],
        device=device,
        cancel_load=cancel,
        win=SimpleNamespace(metacache=None),
        _metadata_loading=True,
        rebuild=lambda: pytest.fail("stale metadata must not rebuild the grid"),
        _update_preview_status=lambda: pytest.fail("stale metadata must not update status"),
    )

    monkeypatch.setattr(
        import_view_module,
        "apply_metadata",
        lambda assets, **_kwargs: setattr(assets[0], "date", datetime(2020, 1, 2)),
    )
    monkeypatch.setattr(
        import_view_module,
        "run_in_thread",
        lambda work, done, failed: pending.update(
            result=work(), on_done=done, on_error=failed
        ),
    )

    ImportView._start_metadata_load(view, [asset], [asset], cancel)
    cancel.set()
    device.state = "disconnected"
    pending["on_done"](pending["result"])

    assert asset.date is None


def test_import_waits_for_metadata_completion():
    from ios_photos.device.monitor import READY
    from ios_photos.ui.import_view import ImportView

    view = SimpleNamespace(
        importing=False,
        loading=True,
        win=SimpleNamespace(library=object()),
        device=SimpleNamespace(state=READY),
    )

    ImportView.start_import(view, [])

    assert view.importing is False


def test_background_previews_skip_texture_decode_until_requested(tmp_path, monkeypatch):
    from ios_photos.ui import thumbloader

    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(path="photo.jpg", ftype="photo", mtime=0, size=1)
    snapshot = loader.schedule([file], "device")
    texture = object()
    texture_paths = []
    callbacks = []
    idle_callbacks = []
    cache_validation = []

    def get_thumbnail(*args, **kwargs):
        cache_validation.append(kwargs["validate_cache"])
        return "thumbnail.jpg"

    monkeypatch.setattr(thumbloader, "get_thumbnail", get_thumbnail)
    monkeypatch.setattr(
        thumbloader,
        "Gdk",
        SimpleNamespace(Texture=SimpleNamespace(
            new_from_filename=lambda path: texture_paths.append(path) or texture,
        )),
    )
    monkeypatch.setattr(
        thumbloader,
        "GLib",
        SimpleNamespace(idle_add=lambda callback, *args: idle_callbacks.append((callback, args))),
    )

    loader._process(_take_job(loader))

    assert texture_paths == []
    loader.request(file, callbacks.append)
    callback, args = idle_callbacks.pop()
    callback(*args)
    assert loader.progress(snapshot)["succeeded"] == 1
    assert texture_paths == []
    assert cache_validation == [False]

    loader._process(_take_job(loader))
    callback, args = idle_callbacks.pop()
    callback(*args)

    assert texture_paths == ["thumbnail.jpg"]
    assert cache_validation == [False, True]
    assert callbacks == [texture]
    assert loader.peek(file) is texture
    loader.stop()


def test_thumbnail_loader_routes_video_to_separate_queue(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    still = SimpleNamespace(path="still.jpg", ftype="photo")
    video = SimpleNamespace(path="video.mov", ftype="video")
    loader.schedule([still, video], "device")
    assert loader._jobs[loader.key_for(still)].source == "local"
    assert loader._jobs[loader.key_for(video)].source == "video"
    loader.stop()


def test_thumbnail_loader_starts_with_first_bound_thumbnail(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    top = SimpleNamespace(path="top.jpg", ftype="photo")
    bottom = SimpleNamespace(path="bottom.jpg", ftype="photo")
    loader.schedule([top, bottom], "device")
    loader.request(top, lambda tex: None, owner="device")
    assert _take_job(loader).file is top
    loader.stop()


def test_prefetch_keeps_all_items_queued_when_cells_unbind(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    files = [SimpleNamespace(path=f"{i}.jpg", ftype="photo") for i in range(3)]
    snapshot = loader.schedule(files, "device")
    callback = lambda tex: None
    loader.request(files[1], callback, owner="device")
    assert loader.progress(snapshot)["queued"] == 3
    assert loader._jobs[loader.key_for(files[1])].priority == 0

    loader.cancel(files[1], callback)

    assert loader.progress(snapshot)["queued"] == 3
    assert loader.queued_count() == 3
    loader.stop()


def test_disconnect_cancels_device_queue_and_new_scan_resumes(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    files = [SimpleNamespace(path=f"{i}.jpg", ftype="photo") for i in range(2)]
    loader.schedule(files, "device")

    loader.cancel_owner("device")

    assert loader.queued_count() == 0
    snapshot = loader.schedule(files, "device")
    assert loader.progress(snapshot)["queued"] == len(files)
    loader.stop()


def test_thumbnail_loader_prioritizes_bound_requests_in_order(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    files = [SimpleNamespace(path=f"{name}.jpg", ftype="photo")
             for name in ("top", "middle", "bottom")]
    loader.schedule(files, "device")
    loader.prioritize(visible=[files[2], files[1]])
    assert _take_job(loader).file is files[2]
    assert _take_job(loader).file is files[1]
    loader.stop()


def test_preview_status_counts_queue_once_and_shows_failures(tmp_path):
    from ios_photos.device.monitor import READY
    from ios_photos.ui.import_view import ImportView

    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(path="photo.jpg", ftype="photo")
    snapshot = loader.schedule([file], "device")
    label = SimpleNamespace(text="")
    label.set_label = lambda text: setattr(label, "text", text)
    failures_button = SimpleNamespace(text="", visible=False)
    failures_button.set_label = lambda text: setattr(failures_button, "text", text)
    failures_button.set_visible = lambda visible: setattr(failures_button, "visible", visible)
    failures_button.set_tooltip_text = lambda _text: None
    revealer = SimpleNamespace(visible=False)
    revealer.set_reveal_child = lambda visible: setattr(revealer, "visible", visible)
    spinner = SimpleNamespace(visible=False)
    spinner.set_visible = lambda visible: setattr(spinner, "visible", visible)
    view = SimpleNamespace(
        assets=[SimpleNamespace(display=file)],
        _preview_snapshot=snapshot,
        _showing_failed=False,
        _metadata_loading=False,
        _metadata_progress=None,
        _metadata_error=False,
        device=SimpleNamespace(state=READY),
        win=SimpleNamespace(loader=loader),
        preview_status_label=label,
        preview_failures_button=failures_button,
        preview_status_revealer=revealer,
        preview_spinner=spinner,
    )

    assert ImportView._update_preview_status(view)
    assert label.text == "Vorschauen: 0/1 erstellt · 1 offen"
    assert revealer.visible
    view._metadata_loading = True
    view._metadata_progress = (7, 10)
    assert ImportView._update_preview_status(view)
    assert label.text == (
        "Vorschauen: 0/1 erstellt · 1 offen · Aufnahmedaten: 7 von 10"
    )
    view._metadata_loading = False

    loader._deliver(_take_job(loader), None)
    assert ImportView._update_preview_status(view)
    assert label.text == "0/1 erstellt"
    assert failures_button.text == "1 fehlgeschlagen"
    assert failures_button.visible
    assert ImportView._failed_assets(view) == view.assets
    assert revealer.visible
    assert not spinner.visible

    snapshot = loader.schedule([file], "device")
    view._preview_snapshot = snapshot
    loader._deliver(_take_job(loader), object())
    assert ImportView._update_preview_status(view)
    assert label.text == "Alle 1 Vorschauen erstellt"
    assert not failures_button.visible
    loader.stop()


def test_failed_preview_filter_shows_only_failed_assets(tmp_path):
    from ios_photos.ui.import_view import ImportView

    loader = ThumbLoader(tmp_path, workers=0)
    failed_file = SimpleNamespace(path="failed.jpg", ftype="photo")
    good_file = SimpleNamespace(path="good.jpg", ftype="photo")
    snapshot = loader.schedule([failed_file, good_file], "device")
    for _ in range(2):
        job = _take_job(loader)
        loader._deliver(job, None if job.file is failed_file else object())
    failed_asset = SimpleNamespace(
        key="failed", display=failed_file, status="new", extra={}, size=1,
    )
    good_asset = SimpleNamespace(
        key="good", display=good_file, status="new", extra={}, size=1,
    )
    captured = {}
    view = SimpleNamespace(
        assets=[failed_asset, good_asset],
        _preview_snapshot=snapshot,
        _showing_failed=True,
        filter_dd=SimpleNamespace(
            get_selected=lambda: 0,
            set_sensitive=lambda value: captured.setdefault("filter_enabled", value),
        ),
        win=SimpleNamespace(
            loader=loader,
            config=SimpleNamespace(get=lambda _key: False),
        ),
        grid=SimpleNamespace(
            set_sections=lambda sections, scroll=None:
                captured.update(sections=sections, scroll=scroll),
        ),
        window_title=SimpleNamespace(set_subtitle=lambda _value: None),
        _update_buttons=lambda: None,
    )
    view._failed_assets = lambda: ImportView._failed_assets(view)

    ImportView.rebuild(view, scroll="top")

    assert captured["filter_enabled"] is False
    assert captured["scroll"] == "top"
    assert captured["sections"][0].items == [failed_asset]
    loader.stop()


def test_scrolling_cancels_queued_offscreen_thumbnails(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    offscreen = SimpleNamespace(path="offscreen.jpg", ftype="photo")
    offscreen_cb = lambda tex: None
    loader.request(offscreen, offscreen_cb)
    loader.cancel(offscreen, offscreen_cb)
    assert loader.queued_count() == 0
    loader.stop()


def test_thumbnail_failure_is_written_to_diagnostics(tmp_path, monkeypatch, caplog):
    import logging
    from ios_photos.ui import thumbloader

    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(path="/device/IMG_0001.HEIC", mtime=0, size=1, ftype="photo")
    job = loader._new_job(file, None, 0, False, "thumbnail")

    def fail(*_args, **_kwargs):
        raise OSError("decoder failed")

    monkeypatch.setattr(thumbloader, "get_thumbnail", fail)
    monkeypatch.setattr(thumbloader.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(thumbloader.GLib, "idle_add", lambda *_args: None)
    caplog.set_level(logging.ERROR, logger=thumbloader.__name__)

    loader._process(job)
    loader.stop()

    assert "Vorschau fehlgeschlagen für IMG_0001.HEIC" in caplog.text
    assert "decoder failed" in caplog.text


def test_scrolling_prioritizes_latest_ifuse_thumbnail(tmp_path, monkeypatch):
    from ios_photos.ui import thumbloader

    monkeypatch.setattr(thumbloader, "is_ifuse_path", lambda path: True)
    loader = ThumbLoader(tmp_path, workers=2)
    first = SimpleNamespace(path="first.jpg", ftype="photo")
    offscreen = SimpleNamespace(path="offscreen.jpg", ftype="photo")
    visible = SimpleNamespace(path="visible.jpg", ftype="photo")
    started, release, visible_done = threading.Event(), threading.Event(), threading.Event()
    processed = []

    def process(job):
        processed.append(job.file.path)
        if job.file is first:
            started.set()
            assert release.wait(3)
        elif job.file is visible:
            visible_done.set()
        loader._deliver(job, object())

    loader._process = process
    loader.schedule([first, offscreen, visible], "device")
    assert started.wait(3)
    loader.prioritize(visible=[visible])
    release.set()
    assert visible_done.wait(3)
    assert processed[:2] == ["first.jpg", "visible.jpg"]
    loader.cancel_owner("device")
    loader.stop()


def test_iphone_favorite_is_read_only_in_the_app(tmp_path):
    from ios_photos.config import Config
    from ios_photos.ui.window import MainWindow

    config = Config(tmp_path / "config.json")
    asset = SimpleNamespace(
        key="100APPLE/IMG_1",
        extra={"source_udid": "read-only-test-phone", "id": 7, "favorite": False},
    )
    library_calls = []
    win = SimpleNamespace(
        config=config,
        library=SimpleNamespace(
            set_favorite=lambda asset_id, favorite: library_calls.append((asset_id, favorite)),
        ),
        rebuild_sidebar=lambda: None,
        library_changed=lambda: None,
        is_favorite=lambda item: MainWindow.is_favorite(win, item),
        can_edit_favorite=lambda item: MainWindow.can_edit_favorite(win, item),
    )

    assert not MainWindow.is_favorite(win, asset)
    assert not MainWindow.can_edit_favorite(win, asset)
    assert MainWindow.toggle_favorite(win, asset) is False
    assert not MainWindow.is_favorite(win, asset)
    assert config.device("read-only-test-phone").get("favorites", []) == []
    assert library_calls == []


def test_library_favorite_filter_and_toggle(tmp_path):
    from ios_photos.library.db import Library
    from ios_photos.media.scanner import Asset, SourceFile

    root = tmp_path / "library"
    root.mkdir()
    library = Library(root)
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"photo")
    source = SourceFile(str(photo), "photo.jpg", "photo.jpg", 5, 1.0, "photo")
    asset = Asset("source/photo", [source])
    asset_id = library.add_asset(asset, {source: "photo.jpg"}, commit=True)

    library.set_favorite(asset_id, True)
    favorites = library.query(favorite=True)

    assert len(favorites) == 1
    assert favorites[0].extra["favorite"] is True
    assert library.counts()["favorites"] == 1
    device_asset = Asset(
        "source/photo",
        [SourceFile(str(photo), "photo.jpg", "photo.jpg", 5, 1.0, "photo")],
    )
    library.mark_status([device_asset])
    assert device_asset.status == "imported"
    library.close()


def test_recycled_cell_ignores_outdated_thumbnail_callback():
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.photogrid import PhotoGrid, ThumbCell

    callbacks = []
    loader = SimpleNamespace(
        request=lambda f, cb, owner=None: callbacks.append(cb),
        cancel=lambda f, cb: None,
        prioritize=lambda *args: None,
    )
    grid = PhotoGrid(loader)
    cell = ThumbCell(grid)
    assets = [
        Asset(str(i), [SourceFile(f"/photo{i}.jpg", f"photo{i}.jpg", f"photo{i}.jpg",
                                 10, 0, "photo")])
        for i in range(2)
    ]
    cell.bind(assets[0], 100)
    cell.bind(assets[1], 100)
    current_request = cell._texture_cb
    callbacks[0](None)
    assert cell._texture_cb is current_request
    callbacks[1](None)
    assert cell._texture_cb is None
    cell.unbind()


def test_read_only_device_favorite_has_visible_noninteractive_heart():
    from gi.repository import Gtk
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.photogrid import PhotoGrid, ThumbCell

    loader = SimpleNamespace(
        request=lambda *_args, **_kwargs: None,
        cancel=lambda *_args, **_kwargs: None,
        prioritize=lambda *_args, **_kwargs: None,
    )
    asset = Asset(
        "100APPLE/IMG_0001",
        [SourceFile("/photo.jpg", "100APPLE/IMG_0001.JPG", "IMG_0001.JPG", 10, 0, "photo")],
        extra={"favorite": True},
    )
    grid = PhotoGrid(
        loader,
        favorite_callback=lambda _asset: True,
    )
    cell = ThumbCell(grid)
    cell.bind(asset, 150)

    assert isinstance(cell.favorite_icon, Gtk.Image)
    assert cell.favorite_icon.get_icon_name() == "heart-filled-symbolic"
    assert cell.favorite_icon.get_visible()
    cell.unbind()


def test_hidden_device_thumbnail_uses_placeholder_without_loading():
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.photogrid import PhotoGrid, ThumbCell

    requests = []
    loader = SimpleNamespace(
        request=lambda f, cb, owner=None: requests.append(f),
        cancel=lambda *_args: None,
        prioritize=lambda *_args: None,
    )
    asset = Asset(
        "100APPLE/IMG_0003",
        [SourceFile("/hidden.jpg", "100APPLE/IMG_0003.JPG", "IMG_0003.JPG", 10, 0, "photo")],
        extra={"hidden": True},
    )
    cell = ThumbCell(PhotoGrid(loader, hide_hidden_thumbnails=True))

    cell.bind(asset, 150)

    assert requests == []
    assert cell.picture.get_paintable() is None
    assert cell.placeholder.get_visible()
    assert cell.placeholder.get_icon_name() == "system-lock-screen-symbolic"
    cell.unbind()


def test_nonfavorite_thumbnail_has_no_heart():
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.photogrid import PhotoGrid, ThumbCell

    loader = SimpleNamespace(
        request=lambda *_args, **_kwargs: None,
        cancel=lambda *_args, **_kwargs: None,
        prioritize=lambda *_args, **_kwargs: None,
    )
    asset = Asset(
        "100APPLE/IMG_0002",
        [SourceFile("/photo.jpg", "100APPLE/IMG_0002.JPG", "IMG_0002.JPG", 10, 0, "photo")],
    )
    cell = ThumbCell(PhotoGrid(loader, favorite_callback=lambda _asset: False))
    cell.bind(asset, 150)

    assert not cell.favorite_icon.get_visible()
    cell.unbind()


def test_preview_only_changes_favorite_after_user_toggle(monkeypatch, tmp_path):
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.preview import PreviewDialog

    asset = Asset(
        "lib:1",
        [SourceFile("/photo.jpg", "photo.jpg", "photo.jpg", 10, 0, "photo")],
        extra={"id": 1, "favorite": True},
    )
    favorite = True
    changes = []

    def toggle_favorite(_asset):
        nonlocal favorite
        favorite = not favorite
        changes.append(_asset)

    win = SimpleNamespace(
        get_width=lambda: 1200,
        get_height=lambda: 800,
        loader=SimpleNamespace(peek=lambda _file: None),
        cache_root=tmp_path,
        is_favorite=lambda _asset: favorite,
        can_edit_favorite=lambda _asset: True,
        toggle_favorite=toggle_favorite,
    )
    monkeypatch.setattr("ios_photos.ui.preview.load_preview", lambda *_args: None)

    dialog = PreviewDialog(win, [asset], asset)

    assert dialog.favorite_btn.get_active()
    assert changes == []
    dialog.favorite_btn.set_active(False)
    assert changes == [asset]
    dialog._stop_video()


def test_hidden_preview_requires_button_and_rearms_when_browsing(monkeypatch, tmp_path):
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.preview import PreviewDialog

    first = Asset(
        "hidden:1",
        [SourceFile("/hidden-1.jpg", "hidden-1.jpg", "hidden-1.jpg", 10, 0, "photo")],
        extra={"hidden": True},
    )
    second = Asset(
        "hidden:2",
        [SourceFile("/hidden-2.jpg", "hidden-2.jpg", "hidden-2.jpg", 10, 0, "photo")],
        extra={"hidden": True},
    )
    requested = []
    win = SimpleNamespace(
        get_width=lambda: 1200,
        get_height=lambda: 800,
        loader=SimpleNamespace(peek=lambda _file: None),
        cache_root=tmp_path,
        is_favorite=lambda _asset: False,
        can_edit_favorite=lambda _asset: False,
    )
    monkeypatch.setattr(
        "ios_photos.ui.preview.load_preview",
        lambda _root, file, _callback: requested.append(file),
    )

    dialog = PreviewDialog(win, [first, second], first)

    assert requested == []
    assert dialog.hidden_reveal_btn.get_visible()
    assert not dialog.ext_btn.get_visible()
    dialog.hidden_reveal_btn.emit("clicked")
    assert requested == [first.display]
    assert not dialog.hidden_reveal_btn.get_visible()

    dialog.step(1)
    assert requested == [first.display]
    assert dialog.hidden_reveal_btn.get_visible()
    dialog.hidden_reveal_btn.emit("clicked")
    assert requested == [first.display, second.display]
    dialog._stop_video()


@pytest.mark.parametrize(("answer", "auto_show"), [("yes", True), ("no", False)])
def test_three_consecutive_hidden_reveals_offer_temporary_auto_show(
    monkeypatch, tmp_path, answer, auto_show
):
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui import preview

    class AlertDialog:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.responses = []

        def add_response(self, response, label):
            self.responses.append((response, label))

        def set_response_appearance(self, *_args):
            pass

        def set_default_response(self, *_args):
            pass

        def set_close_response(self, *_args):
            pass

        def connect(self, _signal, callback):
            self.callback = callback

        def present(self, parent):
            self.parent = parent
            prompts.append(self)

    assets = [
        Asset(
            f"hidden:{index}",
            [SourceFile(f"/hidden-{index}.jpg", f"hidden-{index}.jpg",
                        f"hidden-{index}.jpg", 10, 0, "photo")],
            extra={"hidden": True},
        )
        for index in range(4)
    ]
    requested = []
    prompts = []
    monkeypatch.setattr(preview.Adw, "AlertDialog", AlertDialog)
    win = SimpleNamespace(
        get_width=lambda: 1200,
        get_height=lambda: 800,
        loader=SimpleNamespace(peek=lambda _file: None),
        cache_root=tmp_path,
        is_favorite=lambda _asset: False,
        can_edit_favorite=lambda _asset: False,
    )
    monkeypatch.setattr(
        "ios_photos.ui.preview.load_preview",
        lambda _root, file, _callback: requested.append(file),
    )

    dialog = preview.PreviewDialog(win, assets, assets[0])
    for index in range(3):
        dialog.hidden_reveal_btn.emit("clicked")
        if index < 2:
            dialog.step(1)
        assert len(prompts) == (1 if index == 2 else 0)
    prompt = prompts[0]
    assert prompt.options["heading"] == "Ausgeblendete Objekte automatisch anzeigen?"
    assert "bis zum Schließen der Vorschau" in prompt.options["body"]
    assert prompt.responses == [
        ("no", "Nein, einzeln anzeigen"),
        ("yes", "Ja, automatisch anzeigen"),
    ]
    assert prompt.parent is dialog
    prompt.callback(prompt, answer)
    dialog.step(1)

    assert len(requested) == (4 if auto_show else 3)
    assert dialog.hidden_reveal_btn.get_visible() is not auto_show
    if not auto_show:
        dialog.hidden_reveal_btn.emit("clicked")
        assert len(requested) == 4
        assert len(prompts) == 1
    dialog._stop_video()


def test_skipping_hidden_item_breaks_reveal_streak(monkeypatch, tmp_path):
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.preview import PreviewDialog

    assets = [
        Asset(
            f"hidden:{index}",
            [SourceFile(f"/hidden-{index}.jpg", f"hidden-{index}.jpg",
                        f"hidden-{index}.jpg", 10, 0, "photo")],
            extra={"hidden": True},
        )
        for index in range(5)
    ]
    prompts = []
    win = SimpleNamespace(
        get_width=lambda: 1200,
        get_height=lambda: 800,
        loader=SimpleNamespace(peek=lambda _file: None),
        cache_root=tmp_path,
        is_favorite=lambda _asset: False,
        can_edit_favorite=lambda _asset: False,
    )
    monkeypatch.setattr("ios_photos.ui.preview.load_preview", lambda *_args: None)

    dialog = PreviewDialog(win, assets, assets[0])

    def ask_auto_reveal():
        dialog._hidden_reveal_prompted = True
        prompts.append(True)

    monkeypatch.setattr(dialog, "_ask_auto_reveal_hidden", ask_auto_reveal)
    dialog.hidden_reveal_btn.emit("clicked")
    dialog.step(1)
    dialog.step(1)
    dialog.hidden_reveal_btn.emit("clicked")
    dialog.step(1)
    dialog.hidden_reveal_btn.emit("clicked")
    assert prompts == []
    dialog.step(1)
    dialog.hidden_reveal_btn.emit("clicked")

    assert prompts == [True]
    dialog._stop_video()


def test_preview_can_favorite_imported_library_asset(monkeypatch, tmp_path):
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.preview import PreviewDialog
    from ios_photos.ui.window import MainWindow

    asset = Asset(
        "lib:7",
        [SourceFile("/photo.jpg", "photo.jpg", "photo.jpg", 10, 0, "photo")],
        extra={"id": 7, "favorite": False, "source_udid": "test-phone"},
    )
    saved = []
    win = SimpleNamespace(
        get_width=lambda: 1200,
        get_height=lambda: 800,
        loader=SimpleNamespace(peek=lambda _file: None),
        cache_root=tmp_path,
        library=SimpleNamespace(set_favorite=lambda *args: saved.append(args)),
        library_changed=lambda: None,
        rebuild_sidebar=lambda: None,
    )
    win.is_favorite = lambda item: MainWindow.is_favorite(win, item)
    win.can_edit_favorite = lambda item: MainWindow.can_edit_favorite(win, item)
    win.toggle_favorite = lambda item: MainWindow.toggle_favorite(win, item)
    monkeypatch.setattr("ios_photos.ui.preview.load_preview", lambda *_args: None)

    dialog = PreviewDialog(win, [asset], asset)

    assert dialog.favorite_btn.get_sensitive()
    dialog.favorite_btn.set_active(True)

    assert asset.extra["favorite"] is True
    assert saved == [(7, True)]
    dialog._stop_video()


def test_inflight_thumbnail_is_not_queued_twice_after_cancel(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(path="photo", ftype="photo")
    first, second = [], []
    loader.request(file, first.append)
    job = _take_job(loader)
    assert job.file is file
    loader.cancel(file, first.append)
    loader.request(file, second.append)
    texture = object()
    loader._deliver(job, texture)
    assert first == [] and second == [texture]
    assert loader.request(file, first.append) is texture
    loader.stop()


def test_thumbnail_failure_can_retry_immediately(tmp_path):
    loader = ThumbLoader(tmp_path, workers=0)
    file = SimpleNamespace(path="photo", ftype="photo")
    results = []
    loader.request(file, results.append)
    loader._deliver(_take_job(loader), None)
    assert results == [None]
    loader.request(file, results.append)
    assert loader.queued_count() == 0
    snapshot = loader.schedule([file], "device")
    assert loader.progress(snapshot)["queued"] == 1
    loader._deliver(_take_job(loader), object())
    assert loader.progress(snapshot)["succeeded"] == 1
    loader.stop()


@pytest.mark.parametrize("permanent", [False, True])
def test_premature_eof_is_retried_without_accepting_truncated_file(tmp_path, monkeypatch, permanent):
    src, dst = tmp_path / "source", tmp_path / "destination"
    src.write_bytes(b"abcdef")
    original_open = builtins.open
    reads, progress, waits = [], [], []

    def open_file(path, mode):
        if path == str(src):
            reads.append(path)
            if permanent or len(reads) == 1:
                return io.BytesIO(b"abc")
        return original_open(path, mode)

    monkeypatch.setattr(importer, "open", open_file, raising=False)
    cancel = threading.Event()
    monkeypatch.setattr(cancel, "wait", lambda seconds: False)
    if permanent:
        with pytest.raises(importer.IncompleteSourceError, match="3 Bytes kopiert"):
            importer.copy_file(str(src), str(dst), cancel, progress.append,
                               source_waiting=waits.append)
        assert len(reads) == 3 and not dst.exists()
        assert sum(progress) == 0
    else:
        importer.copy_file(str(src), str(dst), cancel, progress.append,
                           source_waiting=waits.append)
        assert len(reads) == 2 and dst.read_bytes() == b"abcdef"
        assert sum(progress) == 6
    assert not (tmp_path / "destination.part").exists()
