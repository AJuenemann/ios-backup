from types import SimpleNamespace
import threading

import pytest

from ios_photos import app  # noqa: F401
from ios_photos.ui import library_view
from ios_photos.ui import window


def test_trash_requires_confirmation_and_defaults_to_cancel(monkeypatch):
    calls = []
    lib = SimpleNamespace(trash_assets=lambda ids: calls.append(ids))
    dialog = SimpleNamespace(set_default_response=lambda response: calls.append(response))
    monkeypatch.setattr(library_view, "confirm", lambda *args, **kwargs: dialog)
    view = SimpleNamespace(
        _ids=lambda: [1, 2], _trashing=False,
        win=SimpleNamespace(library=lib, is_busy=lambda: False),
    )
    library_view.LibraryView._trash_selected(view)
    assert calls == ["cancel"]


def test_selection_controls_trash_action_and_visible_bar():
    states, visibility = [], []
    view = SimpleNamespace(
        selection_label=SimpleNamespace(set_label=lambda text: None),
        selection_bar=SimpleNamespace(set_reveal_child=visibility.append),
        actions=SimpleNamespace(lookup_action=lambda _name: SimpleNamespace(set_enabled=states.append)),
        win=SimpleNamespace(is_busy=lambda: False), _trashing=False,
    )
    library_view.LibraryView._on_selection(view, [])
    library_view.LibraryView._on_selection(view, [object()])
    view._trashing = True
    library_view.LibraryView._on_selection(view, [object()])
    assert states == [False, True, False]
    assert visibility == [False, True, True]


def test_library_photo_double_click_opens_preview():
    from gi.repository import Gdk, Gtk
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.photogrid import ThumbCell

    loader = SimpleNamespace(
        request=lambda *_args, **_kwargs: None,
        cancel=lambda *_args, **_kwargs: None,
        prioritize=lambda *_args, **_kwargs: None,
    )
    asset = Asset(
        "lib:1",
        [SourceFile("/photo.jpg", "photo.jpg", "photo.jpg", 10, 0, "photo")],
        extra={"id": 1},
    )
    previously_selected = Asset(
        "lib:2",
        [SourceFile("/other.jpg", "other.jpg", "other.jpg", 10, 0, "photo")],
        extra={"id": 2},
    )
    opened = []
    win = SimpleNamespace(
        config=SimpleNamespace(get=lambda _key: None),
        loader=loader,
        zoom=150,
        make_window_controls=Gtk.Box,
        make_zoom_scale=Gtk.Box,
        set_zoom=lambda _size: None,
        is_favorite=lambda _asset: False,
        is_busy=lambda: False,
        library=None,
        library_path="/tmp/library",
        import_views={},
        open_preview=lambda assets, current: opened.append((assets, current)),
    )
    view = library_view.LibraryView(win, "library")
    view.grid.order = [previously_selected, asset]
    view.grid._pos = {a.key: i for i, a in enumerate(view.grid.order)}
    view.grid.selected = {previously_selected.key}
    view.grid.anchor = previously_selected.key
    cell = ThumbCell(view.grid)
    cell.bind(asset, 150)
    view.grid.pick = lambda *_args: cell
    view.grid.compute_point = lambda _target, point: (True, point)
    gesture = SimpleNamespace(
        get_current_button=lambda: Gdk.BUTTON_PRIMARY,
        get_current_event_state=lambda: Gdk.ModifierType(0),
        set_state=lambda _state: None,
    )

    view.grid._on_grid_pressed(gesture, 1, 0, 0)
    cell.unbind()
    cell.bind(asset, 150)
    view.grid._on_grid_pressed(gesture, 2, 0, 0)

    assert opened == [([previously_selected, asset], asset)]
    assert view.grid.selected == {previously_selected.key}
    assert view.grid.anchor == previously_selected.key
    cell.unbind()


def test_shared_grid_double_click_preserves_selection():
    from gi.repository import Gdk
    from ios_photos.media.scanner import Asset, SourceFile
    from ios_photos.ui.photogrid import PhotoGrid, ThumbCell

    loader = SimpleNamespace(
        request=lambda *_args, **_kwargs: None,
        cancel=lambda *_args, **_kwargs: None,
        prioritize=lambda *_args, **_kwargs: None,
    )
    asset = Asset(
        "100APPLE/IMG_0001",
        [SourceFile("/photo.jpg", "IMG_0001.JPG", "IMG_0001.JPG", 10, 0, "photo")],
    )
    previously_selected = Asset(
        "100APPLE/IMG_0002",
        [SourceFile("/other.jpg", "IMG_0002.JPG", "IMG_0002.JPG", 10, 0, "photo")],
    )
    grid = PhotoGrid(loader)
    grid.order = [previously_selected, asset]
    grid._pos = {a.key: i for i, a in enumerate(grid.order)}
    grid.selected = {previously_selected.key}
    grid.anchor = previously_selected.key
    opened = []
    grid.on_activate = opened.append
    cell = ThumbCell(grid)
    cell.bind(asset, 150)
    grid.pick = lambda *_args: cell
    grid.compute_point = lambda _target, point: (True, point)
    gesture = SimpleNamespace(
        get_current_button=lambda: Gdk.BUTTON_PRIMARY,
        get_current_event_state=lambda: Gdk.ModifierType(0),
        set_state=lambda _state: None,
    )

    grid._on_grid_pressed(gesture, 1, 0, 0)
    cell.unbind()
    cell.bind(asset, 150)
    grid._on_grid_pressed(gesture, 2, 0, 0)

    assert grid.selected == {previously_selected.key}
    assert grid.anchor == previously_selected.key
    assert opened == [asset]
    cell.unbind()


def test_closing_preview_preserves_grid_selection(monkeypatch):
    preview_asset = object()
    selected = {"first", "second"}
    calls = []
    dialogs = []

    class PreviewDialog:
        def __init__(self, _win, _assets, asset):
            self.asset = asset
            dialogs.append(self)

        def connect(self, _signal, callback):
            self.closed = callback

        def present(self, _win):
            pass

    monkeypatch.setattr(window, "PreviewDialog", PreviewDialog)
    grid = SimpleNamespace(
        selected=selected,
        refresh_states=lambda: calls.append("refresh"),
        select_only=lambda _asset: pytest.fail("preview must not replace the selection"),
        scroll_to_asset=lambda asset: calls.append(("scroll", asset)),
        grab_focus=lambda: calls.append("focus"),
    )
    page = SimpleNamespace(grid=grid)
    win = SimpleNamespace(split=SimpleNamespace(get_content=lambda: page))

    window.MainWindow.open_preview(win, [preview_asset], preview_asset)
    dialogs[0].closed(dialogs[0])

    assert grid.selected == selected
    assert calls == ["refresh", ("scroll", preview_asset), "focus"]


def test_library_view_retries_failed_thumbnails_before_rebuilding():
    retries, rebuilt = [], []
    view = SimpleNamespace(
        assets=[SimpleNamespace(display="photo")],
        win=SimpleNamespace(loader=SimpleNamespace(
            retry_failed=lambda files: retries.append(list(files)) or 1,
        )),
        rebuild=lambda: rebuilt.append(True),
    )

    library_view.LibraryView.retry_failed_thumbnails(view)

    assert retries == [["photo"]]
    assert rebuilt == [True]


def test_library_reload_clears_failed_thumbnails_before_rebuilding(monkeypatch):
    asset = SimpleNamespace(display="photo")
    calls = []
    view = SimpleNamespace(
        win=SimpleNamespace(
            library=SimpleNamespace(query=lambda **_kwargs: [asset]),
            loader=SimpleNamespace(
                retry_failed=lambda files: calls.append(("retry", list(files))),
            ),
        ),
        album_id=None,
        _loaded_once=False,
        query={},
        source_id="library",
        assets=[],
        _focus_import=None,
        stack=SimpleNamespace(set_visible_child_name=lambda _name: None),
        rebuild=lambda **_kwargs: calls.append(("rebuild", None)),
    )
    monkeypatch.setattr(library_view, "run_in_thread", lambda work, done: done(work()))

    library_view.LibraryView.reload(view, scroll=None)

    assert calls == [("retry", ["photo"]), ("rebuild", None)]


def test_trash_dialog_receives_file_progress_and_cancel_event(monkeypatch):
    confirmations, updates, messages = [], [], []
    expected_cancel = threading.Event()
    progress = SimpleNamespace(
        cancel_event=expected_cancel,
        cancel_button=SimpleNamespace(set_tooltip_text=lambda text: None),
        present=lambda win: None, finish=lambda: None,
        update=lambda **kwargs: updates.append(kwargs),
    )
    monkeypatch.setattr(library_view, "ProgressDialog", lambda *args, **kwargs: progress)
    monkeypatch.setattr(library_view, "confirm",
                        lambda *args, **kwargs: (
                            confirmations.append(args[4]) or
                            SimpleNamespace(set_default_response=lambda response: None)))
    monkeypatch.setattr(library_view, "idle", lambda func, *args: func(*args))
    monkeypatch.setattr(library_view, "run_in_thread", lambda work, done, failed: done(work()))

    def trash(ids, progress, cancel):
        assert ids == [1] and cancel is expected_cancel
        progress(0, 2, "photo.jpg")
        progress(1, 2, "photo.jpg")
        progress(2, 2, "video.mov")
        return 1, []

    view = SimpleNamespace(
        _ids=lambda: [1], _trashing=False,
        _on_selection=lambda selected: None,
        grid=SimpleNamespace(selected={1}, clear_selection=lambda: None),
        win=SimpleNamespace(
            library=SimpleNamespace(trash_assets=trash), is_busy=lambda: False,
            library_changed=lambda: None, import_views={}, toast=messages.append,
        ),
    )
    library_view.LibraryView._trash_selected(view)
    confirmations[0](False)
    assert [update["fraction"] for update in updates] == [0, 0.5, 1]
    assert updates[1]["text"] == "1 von 2 Dateien bearbeitet"
    assert "video.mov" in updates[-1]["detail"]
    assert messages == ["1 Objekt in den Papierkorb verschoben"]
    assert view._trashing is False


@pytest.mark.parametrize("mode", ["days", "all", "years", "months"])
def test_select_all_without_existing_selection(mode):
    from ios_photos.ui.photogrid import PhotoGrid, Section

    grid = PhotoGrid(SimpleNamespace())
    assets = [SimpleNamespace(key=i) for i in range(3)]
    grid.set_sections([Section(items=assets)])
    modes = []
    view = SimpleNamespace(assets=assets, mode=mode, grid=grid,
                           _set_mode=modes.append)
    assert not grid.selected
    library_view.LibraryView.select_all(view)
    assert grid.selected == {0, 1, 2}
    assert modes == (["all"] if mode in ("years", "months") else [])


@pytest.mark.parametrize("ctrl", [False, True])
def test_click_toggles_individual_assets_without_clearing_selection(ctrl):
    from ios_photos.ui.photogrid import PhotoGrid, Section

    grid = PhotoGrid(SimpleNamespace())
    assets = [SimpleNamespace(key=i) for i in range(4)]
    grid.set_sections([Section(items=assets)])
    grid.click(assets[0], ctrl=ctrl)
    grid.click(assets[2], ctrl=ctrl)
    assert grid.selected == {0, 2}
    grid.click(assets[0], ctrl=ctrl)
    assert grid.selected == {2}
    grid.click(assets[2], ctrl=ctrl)
    assert grid.selected == set()


def test_click_preserves_shift_ranges_and_explicit_single_selection():
    from ios_photos.ui.photogrid import PhotoGrid, Section

    grid = PhotoGrid(SimpleNamespace())
    assets = [SimpleNamespace(key=i) for i in range(5)]
    grid.set_sections([Section(items=assets)])
    grid.click(assets[1])
    grid.click(assets[3], shift=True)
    assert grid.selected == {1, 2, 3}
    grid.click(assets[0], ctrl=True, shift=True)
    assert grid.selected == {0, 1, 2, 3}
    grid.select_only(assets[4])
    assert grid.selected == {4}
    grid.clear_selection()
    assert grid.selected == set()


def test_window_select_all_accelerator_does_not_need_grid_focus(monkeypatch):
    from gi.repository import Gio

    selected, accelerators = [], {}
    page = SimpleNamespace(select_all=lambda: selected.append(True))
    monkeypatch.setattr(window, "LibraryView", SimpleNamespace)
    actions = Gio.SimpleActionGroup()
    win = SimpleNamespace(
        split=SimpleNamespace(get_content=lambda: page),
        app=SimpleNamespace(set_accels_for_action=accelerators.__setitem__),
        add_action=actions.add_action,
    )
    win._select_all = lambda: window.MainWindow._select_all(win)
    window.MainWindow._install_actions(win)
    assert accelerators["win.select-all"] == ["<Control>a"]
    actions.lookup_action("select-all").activate(None)
    assert selected == [True]


@pytest.mark.parametrize("visible", ["grid", "state", "loading"])
def test_window_select_all_only_selects_ready_import_grid(monkeypatch, visible):
    selected = []
    page = SimpleNamespace(
        select_all=lambda: selected.append(True),
        stack=SimpleNamespace(get_visible_child_name=lambda: visible),
    )
    monkeypatch.setattr(window, "LibraryView", type("OtherPage", (), {}))
    monkeypatch.setattr(window, "ImportView", SimpleNamespace)
    win = SimpleNamespace(split=SimpleNamespace(get_content=lambda: page))
    window.MainWindow._select_all(win)
    assert selected == ([True] if visible == "grid" else [])
