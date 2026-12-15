"""Cover consumers defer storage/metadata and ignore stale selections."""

import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from dunamodmanager.gui.activity_feed import pane as activity
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.mod_details import pane, properties_window

textures = importlib.import_module("dunamodmanager.gui.cache.texture_cache")


def test_detail_cover_ignores_previous_selection_completion(monkeypatch):
    uid = str(uuid4())
    item = SimpleNamespace(mod_uid=uid, picture_url=None)
    artwork = Mock(spec=Artwork)
    view = SimpleNamespace(
        _cleaned_up=False,
        _rebuild_generation=1,
        current_item=item,
        current_cover_path=None,
        _cover=artwork,
    )
    pending = []
    monkeypatch.setattr(pane.texture_cache, "load_cover_async", lambda *args: pending.append(args))
    pane.ModDetailsPane._load_cover_photo(view, item, 1)
    assert view.current_cover_path is None
    callback = pending.pop()[2]
    view.current_item = SimpleNamespace(mod_uid=uid)
    callback(Path("cover.png"), object())
    artwork.complete.assert_not_called()
    view.current_item = item
    texture = object()
    callback(Path("cover.png"), texture)
    artwork.complete.assert_called_once_with(artwork.begin.return_value, texture)
    assert view.current_cover_path == Path("cover.png")


def test_properties_cover_ignores_closed_window_completion(monkeypatch):
    uid = str(uuid4())
    item = SimpleNamespace(mod_uid=uid, picture_url="file:///cover.png")
    artwork = Mock(spec=Artwork)
    view = SimpleNamespace(
        _load_generation=1,
        item=item,
        _banner=artwork,
    )
    pending = []
    monkeypatch.setattr(
        properties_window.texture_cache, "load_cover_async", lambda *args: pending.append(args)
    )
    properties_window.ModPropertiesWindow._load_banner_image(view, item, 1)
    assert pending[0][:2] == (uid, item.picture_url)
    view._load_generation += 1
    pending[0][2](Path("cover.png"), object())
    artwork.complete.assert_not_called()


def test_activity_metadata_is_game_scoped_and_deferred(monkeypatch):
    uid = str(uuid4())
    manager = SimpleNamespace(
        get_mod_identity=Mock(return_value=SimpleNamespace(game_domain="test_game")),
        db=SimpleNamespace(
            mods=SimpleNamespace(
                get_mod_metadata=Mock(
                    return_value={"picture_url": "https://example.invalid/cover.png"}
                )
            )
        ),
    )
    artwork = Mock(spec=Artwork)
    view = SimpleNamespace(
        mod_uid=uid,
        _cover_generation=0,
        _cover=artwork,
        window=SimpleNamespace(manager=manager),
        activity={"game_id": "test_game"},
    )
    pending, covers = [], []
    monkeypatch.setattr(activity, "run_in_background", lambda *args: pending.append(args))
    monkeypatch.setattr(
        activity.texture_cache, "load_cover_async", lambda *args: covers.append(args)
    )
    activity.ActivityFeedCard._load_cover(view, uid)
    manager.get_mod_identity.assert_not_called()
    manager.db.mods.get_mod_metadata.assert_not_called()
    task, success, _ = pending.pop()
    url = task()
    manager.get_mod_identity.assert_called_once_with("test_game", uid)
    manager.db.mods.get_mod_metadata.assert_called_once_with("test_game", uid)
    success(url)
    assert covers[0][:2] == (uid, url)
    texture = object()
    covers[0][2](None, texture)
    artwork.complete.assert_called_once_with(artwork.begin.return_value, texture)


def test_async_texture_does_not_stat_or_decode_on_main_loop(tmp_path, monkeypatch):
    path = tmp_path / "cover.png"
    path.write_bytes(b"first")
    pending, results = [], []
    monkeypatch.setattr(
        textures, "run_in_background", lambda task, **kw: pending.append((task, kw))
    )
    decode = Mock(return_value=object())
    monkeypatch.setattr(textures, "normalize_and_scale_pixbuf", decode)
    monkeypatch.setattr(textures, "pixbuf_to_texture", lambda pixbuf: object())
    cache = textures.texture_cache
    cache.clear()
    original_stat = Path.stat

    def forbidden(*args, **kwargs):
        raise AssertionError("Filesystem access on main loop")

    with monkeypatch.context() as context:
        context.setattr(Path, "stat", forbidden)
        cache.load_scaled_async(path, results.append)
    assert results == []
    while pending:
        task, callbacks = pending.pop(0)
        callbacks["on_success"](task())
    assert len(results) == 1 and results[0] is not None
    old = results[0]
    cache.load_scaled_async(path, results.append)
    while pending:
        task, callbacks = pending.pop(0)
        callbacks["on_success"](task())
    assert results == [old, old]
    assert decode.call_count == 1
    path.write_bytes(b"replacement with different size")
    assert original_stat(path).st_size > 5
    cache.load_scaled_async(path, results.append)
    while pending:
        task, callbacks = pending.pop(0)
        callbacks["on_success"](task())
    assert len(results) == 3 and results[2] is not old
    assert decode.call_count == 2
    cache.clear()
