from pathlib import Path
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.dev.archive_server import TINY_PNG  # noqa: E402
from dunamodmanager.core.image_cache import (  # noqa: E402
    fetch_cover_image_async,
    get_cached_cover_path,
)
from dunamodmanager.gui.mod_details import ModDetailsPane  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402


def test_image_cache_hit_and_miss(tmp_path: Path):
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()

    with patch.object(config, "image_cache_dir", cache_dir):
        # Cache miss
        assert get_cached_cover_path("2f0abcc2-fde1-5c63-9702-ba12f8faa684") is None

        # Write cached file
        f = cache_dir / "2f0abcc2-fde1-5c63-9702-ba12f8faa684.jpg"
        f.write_bytes(b"image bytes")

        # Cache hit
        assert get_cached_cover_path("2f0abcc2-fde1-5c63-9702-ba12f8faa684") == f


def test_fetch_cover_image_async_network(tmp_path: Path):
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()

    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.status_code = 200
    mock_resp.iter_content.return_value = [TINY_PNG]
    mock_resp.headers = {}

    with patch.object(config, "image_cache_dir", cache_dir):
        with patch("requests.get", return_value=mock_resp):
            cb = MagicMock()
            with patch(
                "gi.repository.GLib.idle_add",
                side_effect=lambda f, *args: f(*args),
            ):
                t = fetch_cover_image_async(
                    "0fbb0881-cea8-5141-975e-0ee6b586a0a0", "https://example.com/cover.jpg", cb
                )
                if t:
                    t.result(timeout=10.0)
                assert cb.called
                saved = cache_dir / "0fbb0881-cea8-5141-975e-0ee6b586a0a0.png"
                assert saved.exists()
                assert saved.read_bytes() == TINY_PNG


def test_fetch_cover_image_async_custom_dispatcher(tmp_path: Path):
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()

    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.status_code = 200
    mock_resp.iter_content.return_value = [TINY_PNG]
    mock_resp.headers = {}

    dispatched = []

    def custom_dispatcher(fn, arg):
        dispatched.append(arg)
        fn(arg)

    with patch.object(config, "image_cache_dir", cache_dir):
        with patch("requests.get", return_value=mock_resp):
            cb = MagicMock()
            t = fetch_cover_image_async(
                "2cb3faeb-4285-52df-90ad-0687a99d247d",
                "https://example.com/test.jpg",
                cb,
                dispatcher=custom_dispatcher,
            )
            if t:
                t.result(timeout=10.0)
            assert cb.called
            assert len(dispatched) == 1
            assert dispatched[0] == cache_dir / "2cb3faeb-4285-52df-90ad-0687a99d247d.png"


def test_fetch_cover_image_async_missing_url_dispatches_once():
    cb = MagicMock()
    pending = []
    thread = fetch_cover_image_async(
        "2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        None,
        cb,
        dispatcher=lambda callback, result: pending.append((callback, result)),
    )
    thread.result(timeout=10.0)
    assert thread.done() and not cb.called
    callback, result = pending.pop()
    assert callback(result) is False
    cb.assert_called_once_with(None)


def test_texture_cache_game_cover_art_updated_clears(monkeypatch):
    from gi.repository import GLib

    from dunamodmanager.core.events import GameCoverArtUpdated, event_bus
    from dunamodmanager.gui.cache.texture_cache import TextureCache

    pending = []
    monkeypatch.setattr(GLib, "idle_add", lambda callback, *args: pending.append((callback, args)))
    cache = TextureCache()
    try:
        cache.put("dummy_key", MagicMock())
        event_bus.publish(GameCoverArtUpdated(domain_name="other_game"))
        assert cache.get("dummy_key") is not None
        for callback, args in pending:
            assert callback(*args) is False
        assert cache.get("dummy_key") is None
    finally:
        cache.close()


@pytest.mark.parametrize("eviction", ["lru", "clear", "aggressive"])
def test_picture_retains_pixels_after_cache_eviction(eviction, monkeypatch):
    import gc

    from gi.repository import GdkPixbuf

    from dunamodmanager.gui.cache.texture_cache import TextureCache
    from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

    monkeypatch.setattr(config, "aggressive_cache_eviction", False)
    cache = TextureCache(max_items=150 if eviction == "aggressive" else 1)
    picture = Gtk.Picture()
    try:
        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
        pixbuf.fill(0x28A060FF)
        texture = pixbuf_to_texture(pixbuf)
        assert texture is not None
        cache.put("displayed", texture)
        picture.set_paintable(texture)
        # Leave the widget as sole owner after eviction, including pixel storage.
        del pixbuf, texture
        if eviction == "clear":
            cache.clear()
        else:
            for index in range(16):
                replacement = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
                replacement.fill(0xFF0000FF)
                cache.put(str(index), pixbuf_to_texture(replacement))
            if eviction == "aggressive":
                cache.evict_aggressive()
        assert cache.get("displayed") is None
        gc.collect()

        retained = picture.get_paintable()
        assert retained is not None
        loader = GdkPixbuf.PixbufLoader.new_with_type("png")
        loader.write(retained.save_to_png_bytes().get_data())
        loader.close()
        pixels = loader.get_pixbuf().get_pixels()
        assert pixels[:4] == bytes((40, 160, 96, 255))
    finally:
        picture.set_paintable(None)
        cache.close()


def test_mod_details_pane_binding(tmp_path: Path, monkeypatch):
    Adw.init()
    pane = ModDetailsPane()

    item = ModItem(
        mod_uid="2cb3faeb-4285-52df-90ad-0687a99d247d",
        source="nexus",
        provider_mod_id="789",
        title="Sample Mod",
        author="AuthorX",
        categories="Visual",
        url="https://nexusmods.com/test_game/mods/789",
        picture_url="",
        active_file_name="sample.zip",
    )

    from dunamodmanager.gui.cache.texture_cache import texture_cache

    pending = []
    monkeypatch.setattr(
        texture_cache,
        "load_cover_async",
        lambda uid, url, callback, *size: pending.append(callback),
    )
    pane.bind_item(item)
    assert pane.title_label.get_text() == "Sample Mod"
    assert "AuthorX" in pane.subtitle_label.get_text()
    assert pane.cover_frame.get_visible()
    assert pane.cover_stack.get_visible_child_name() == "picture"
    assert pane.cover_picture.get_paintable() is None
    pending.pop()(None, None)
    assert pane.cover_stack.get_visible_child_name() == "placeholder"

    # Test with cached cover (valid 1x1 PNG)
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    f = cache_dir / "2cb3faeb-4285-52df-90ad-0687a99d247d.png"
    f.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00"
        b"\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc"
        b"\xf9\xcf\xc0\xf0\x1f\x00\x05\x14\x02\x03\xe2R\xb0{\x00\x00\x00"
        b"\x00IEND\xaeB`\x82"
    )

    from gi.repository import Gdk

    texture = Gdk.Texture.new_from_filename(str(f))
    monkeypatch.setattr(
        texture_cache, "load_cover_async", lambda uid, url, callback, *size: callback(f, texture)
    )
    with patch.object(config, "image_cache_dir", cache_dir):
        pane.bind_item(item, force_rebuild=True)
        assert pane.cover_frame.get_visible()
        assert pane.cover_stack.get_visible_child_name() == "picture"


def test_file_structure_widget_expand_collapse():
    from dunamodmanager.gui.mod_details import FileStructureWidget

    paths = [
        "folder1/file1.txt",
        "folder1/subfolder/file2.txt",
        "folder2/file3.txt",
    ]
    widget = FileStructureWidget(paths)

    # Verify all nested folders are expanded by default
    expanders = []

    def _collect(w):
        if isinstance(w, Gtk.Expander):
            expanders.append(w)
        child = w.get_first_child()
        while child:
            _collect(child)
            child = child.get_next_sibling()

    _collect(widget)
    assert len(expanders) == 3  # folder1, folder1/subfolder, folder2
    assert all(exp.get_expanded() for exp in expanders)

    widget.collapse_all()
    assert not any(exp.get_expanded() for exp in expanders)

    labels = []

    def _collect_labels(w):
        if isinstance(w, Gtk.Label):
            labels.append(w.get_text())
        if isinstance(w, Gtk.Expander):
            lbl = w.get_label_widget()
            if lbl:
                _collect_labels(lbl)
            ch = w.get_child()
            if ch:
                _collect_labels(ch)
        child = w.get_first_child()
        while child:
            _collect_labels(child)
            child = child.get_next_sibling()

    _collect_labels(widget)
    # Check that widget tree retains files
    assert any("file1.txt" in txt for txt in labels)

    widget.expand_all()
    assert all(exp.get_expanded() for exp in expanders)
    assert any("file2.txt" in txt for txt in labels)


def test_mod_item_archive_and_staged_cache_separation():
    item = ModItem(
        mod_uid="754326aa-a551-5976-98b0-08a43427954f",
        source="nexus",
        provider_mod_id="12041",
        title="Test Outfit",
        active_file_name="outfit.rar",
        files=[{"file_name": "outfit.rar", "status": "Downloaded"}],
    )
    assert item.cached_archive_entries is None
    assert item.cached_staged_entries is None
    assert item.cached_file_entries is None

    item.cached_archive_entries = ["Tops/EBB/test.archive", "codes.txt"]
    item.cached_staged_entries = ["archive/pc/mod/test.archive"]
    assert item.cached_archive_entries != item.cached_staged_entries

    item.invalidate_staging_cache()
    assert item.cached_staged_entries is None
    assert item.cached_archive_entries is not None

    item.cached_staged_entries = ["archive/pc/mod/test.archive"]
    item.update_file_status("outfit.rar", "Enabled")
    assert item.cached_staged_entries is None
    assert item.cached_archive_entries is None


def test_build_nested_file_tree_preserves_directory_contents():
    """
    Explicit directory entries (e.g. archive/pc/mod/Palette_Colors/) in archive
    listing must not overwrite nested file nodes into file nodes.
    """
    from dunamodmanager.gui.mod_details import build_nested_file_tree

    paths = [
        "archive/pc/mod/Palette_Colors/blue.archive",
        "archive/pc/mod/Palette_Colors/red.archive",
        "archive/pc/mod/Palette_Colors/",
        "archive/pc/mod/Wheel_Colors/rim.archive",
        "archive/pc/mod/Wheel_Colors/",
    ]

    tree = build_nested_file_tree(paths)
    assert "archive" in tree
    assert "pc" in tree["archive"]
    assert "mod" in tree["archive"]["pc"]

    palette_colors = tree["archive"]["pc"]["mod"]["Palette_Colors"]
    assert isinstance(palette_colors, dict)
    assert "blue.archive" in palette_colors
    assert "red.archive" in palette_colors
    assert palette_colors["blue.archive"] is None
    assert palette_colors["red.archive"] is None

    wheel_colors = tree["archive"]["pc"]["mod"]["Wheel_Colors"]
    assert isinstance(wheel_colors, dict)
    assert "rim.archive" in wheel_colors
    assert wheel_colors["rim.archive"] is None


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_game_config_cover_refresh_ignores_previous_decode(monkeypatch):
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.game_switcher import game_config_view
    from dunamodmanager.gui.game_switcher.game_config_view import GameConfigView
    from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

    decoded = []
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda plugin, callback, *args: decoded.append(callback),
    )
    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view._load_plugin_cover_preview(plugin)
        view._load_plugin_cover_preview(plugin)
        old = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
        new = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
        old.fill(0xFF0000FF)
        new.fill(0x00FF00FF)
        old_texture = pixbuf_to_texture(old)
        new_texture = pixbuf_to_texture(new)
        assert old_texture is not None and new_texture is not None
        decoded[1](new_texture)
        decoded[0](old_texture)
        picture = view.cover_preview_box.get_first_child()
        assert isinstance(picture, Gtk.Picture)
        assert picture.get_paintable() is new_texture
        view._load_plugin_cover_preview(plugin)
        decoded[2](None)
        placeholder = view.cover_preview_box.get_first_child()
        assert isinstance(placeholder, Gtk.Image)
        assert not isinstance(placeholder, Gtk.Picture)
    finally:
        view.dispose()


def test_game_texture_decode_survives_cover_reset(tmp_path, monkeypatch):
    from importlib import import_module

    from gi.repository import GdkPixbuf

    from dunamodmanager.core.plugins import assets
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    module = import_module("dunamodmanager.gui.cache.texture_cache")

    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "cache")
    monkeypatch.setattr("dunamodmanager.core.plugins.registry.plugin_registry", MagicMock())
    monkeypatch.setattr(assets, "find_steam_app_artwork", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "run_in_background", lambda task, done, fail: done(task()))
    source = tmp_path / "source.png"
    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 800, 400)
    pix.fill(0x336699FF)
    pix.savev(str(source), "png", [], [])
    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    assert assets.set_custom_game_cover(plugin, source) is not None

    def read_then_reset(current_plugin):
        data = assets.get_game_cover_bytes(current_plugin)
        assets.reset_game_cover(current_plugin)
        return data

    monkeypatch.setattr(module, "get_game_cover_bytes", read_then_reset)
    cache = module.TextureCache()
    results = []
    try:
        cache.load_game_cover_async(plugin, results.append)
        assert len(results) == 1 and results[0] is not None
        assert plugin.custom_cover_path is None
        assert assets.get_game_cover_bytes(plugin) is None
    finally:
        cache.close()


def test_game_texture_read_failure_reports_absence(monkeypatch):
    from importlib import import_module

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    module = import_module("dunamodmanager.gui.cache.texture_cache")

    def dispatch(task, done, fail):
        try:
            done(task())
        except PermissionError as error:
            fail(error)

    monkeypatch.setattr(module, "run_in_background", dispatch)
    monkeypatch.setattr(
        module, "get_game_cover_bytes", MagicMock(side_effect=PermissionError("denied"))
    )
    cache = module.TextureCache()
    results = []
    try:
        plugin = BaseGamePlugin(
            game_id="test_game", domain_name="test_game", display_name="Test Game"
        )
        cache.load_game_cover_async(plugin, results.append)
        assert results == [None]
    finally:
        cache.close()


def test_steam_header_fills_the_game_card(monkeypatch):
    from importlib import import_module

    from gi.repository import GdkPixbuf

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    module = import_module("dunamodmanager.gui.cache.texture_cache")
    header = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 460, 215)
    header.fill(0x336699FF)
    saved, data = header.save_to_bufferv("png", [], [])
    assert saved
    monkeypatch.setattr(module, "get_steam_card_artwork", lambda _plugin: data)
    monkeypatch.setattr(module, "run_in_background", lambda task, done, fail: done(task()))
    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    cache = module.TextureCache()
    results = []
    try:
        cache.load_game_cover_async(plugin, results.append, 160, 90)
        (texture,) = results
        assert (texture.get_width(), texture.get_height()) == (320, 180)
        loader = GdkPixbuf.PixbufLoader()
        loader.write(texture.save_to_png_bytes().get_data())
        loader.close()
        pixels = loader.get_pixbuf().get_pixels()
        assert pixels[:3] == bytes((0x33, 0x66, 0x99))
    finally:
        cache.close()


def test_managed_game_cover_uniform_measurement_and_cover_crop(monkeypatch):
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.image_normalizer import cover_and_crop_pixbuf
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.game_switcher import game_config_view
    from dunamodmanager.gui.game_switcher.game_config_view import GameConfigView
    from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

    # Wide hero banner (3.1:1) center-crops to exact 16:9 without transparent bars
    wide = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 310, 100)
    wide.fill(0x224466FF)
    cropped = cover_and_crop_pixbuf(wide, target_w=160, target_h=90)
    assert cropped.get_width() == 160
    assert cropped.get_height() == 90
    pixels = cropped.get_pixels()
    # Top-left pixel must be opaque (alpha == 255), confirming no transparent letterboxing
    assert pixels[3] == 0xFF

    with pytest.raises(ValueError):
        cover_and_crop_pixbuf(wide, target_w=0, target_h=90)

    # GameConfigView cover preview measures identically with 2x cover vs missing cover
    callbacks = []
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda plugin, callback, *args, **kwargs: callbacks.append((plugin, callback, args)),
    )
    plugin_with_cover = BaseGamePlugin(
        game_id="test_game_a", domain_name="test_game_a", display_name="Test Game A"
    )
    plugin_missing_cover = BaseGamePlugin(
        game_id="test_game_b", domain_name="test_game_b", display_name="Test Game B"
    )

    view_with = GameConfigView(window=MagicMock(), manager=MagicMock())
    view_missing = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view_with._load_plugin_cover_preview(plugin_with_cover)
        view_missing._load_plugin_cover_preview(plugin_missing_cover)

        tex = pixbuf_to_texture(cropped)
        assert tex is not None
        callbacks[0][1](tex)
        callbacks[1][1](None)

        assert callbacks[0][2] == (
            game_config_view.COVER_PREVIEW_WIDTH,
            game_config_view.COVER_PREVIEW_HEIGHT,
            "cover",
        )

        with_w = view_with.cover_preview_box.measure(Gtk.Orientation.HORIZONTAL, -1)[:2]
        missing_w = view_missing.cover_preview_box.measure(Gtk.Orientation.HORIZONTAL, -1)[:2]
        with_h = view_with.cover_preview_box.measure(Gtk.Orientation.VERTICAL, -1)[:2]
        missing_h = view_missing.cover_preview_box.measure(Gtk.Orientation.VERTICAL, -1)[:2]

        expected_w = (game_config_view.COVER_PREVIEW_WIDTH, game_config_view.COVER_PREVIEW_WIDTH)
        expected_h = (game_config_view.COVER_PREVIEW_HEIGHT, game_config_view.COVER_PREVIEW_HEIGHT)
        assert with_w == expected_w
        assert missing_w == expected_w
        assert with_h == expected_h
        assert missing_h == expected_h
        assert isinstance(view_with.cover_preview_box.get_first_child(), Gtk.Picture)
        assert isinstance(view_missing.cover_preview_box.get_first_child(), Gtk.Image)
    finally:
        view_with.dispose()
        view_missing.dispose()


def test_save_cover_image_bytes_normalizes_extension_to_detected_format(tmp_path: Path) -> None:
    from dunamodmanager.core.image_cache import save_cover_image_bytes

    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    mod_uid = "22222222-2222-2222-2222-222222222222"

    with patch.object(config, "image_cache_dir", cache_dir):
        saved = save_cover_image_bytes(mod_uid, TINY_PNG, ".jpg")
        assert saved == cache_dir / f"{mod_uid}.png"
        assert saved.read_bytes() == TINY_PNG
        assert not (cache_dir / f"{mod_uid}.jpg").exists()


def test_abrupt_exit_cover_backup_is_swept_by_cleanup(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    db_path = tmp_path / "covers.db"
    mod_uid = "33333333-3333-3333-3333-333333333333"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("intact", encoding="utf-8")

    crash_script = """
import os
import sys
from pathlib import Path
from dunamodmanager.core import image_cache
from dunamodmanager.core.config import config
from dunamodmanager.core.dev.archive_server import TINY_PNG

config.image_cache_dir = Path(sys.argv[1])
uid = sys.argv[2]
image_cache.save_cover_image_bytes(uid, TINY_PNG, ".png")

def crash_write(_path, _data):
    os._exit(42)

image_cache.atomic_write_bytes = crash_write
image_cache.save_cover_image_bytes(uid, TINY_PNG, ".jpg")
"""
    proc = subprocess.run(
        [sys.executable, "-c", crash_script, str(cache_dir), mod_uid],
        check=False,
    )
    assert proc.returncode == 42

    backups = [p for p in cache_dir.iterdir() if p.name.startswith(".cover_backup_")]
    assert len(backups) == 1

    # Add a symlink named like a backup dir to verify cleanup never follows symlinks.
    (cache_dir / ".cover_backup_symlink").symlink_to(outside_dir, target_is_directory=True)

    from dunamodmanager.core.cleanup import cleanup_orphaned_image_cache
    from dunamodmanager.core.db.manager import DatabaseManager

    db = DatabaseManager(db_path)
    try:
        with patch.object(config, "image_cache_dir", cache_dir):
            # Recent backup directories are kept to avoid racing active replacements.
            cleanup_orphaned_image_cache(db)
            assert backups[0].exists()

            old_time = backups[0].stat().st_mtime - 3600
            os.utime(backups[0], (old_time, old_time))
            cleanup_orphaned_image_cache(db)
            assert not backups[0].exists()
            assert outside_file.read_text(encoding="utf-8") == "intact"
    finally:
        db.close()
