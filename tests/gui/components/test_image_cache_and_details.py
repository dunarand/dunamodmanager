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
from tests.async_helpers import find_widgets, run_in_background_sync  # noqa: E402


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
def test_picture_retains_pixels_after_cache_eviction(eviction):
    import gc

    from gi.repository import GdkPixbuf

    from dunamodmanager.gui.cache.texture_cache import TextureCache
    from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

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
    expanders = find_widgets(widget, Gtk.Expander)
    assert len(expanders) == 3  # folder1, folder1/subfolder, folder2
    assert all(exp.get_expanded() for exp in expanders)

    widget.collapse_all()
    assert not any(exp.get_expanded() for exp in expanders)

    labels = [
        lbl.get_text() for lbl in find_widgets(widget, Gtk.Label, include_expander_parts=True)
    ]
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
    monkeypatch.setattr(module, "run_in_background", run_in_background_sync)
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

    monkeypatch.setattr(module, "run_in_background", run_in_background_sync)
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
    monkeypatch.setattr(module, "run_in_background", run_in_background_sync)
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


def test_is_valid_image_avoids_temp_files_and_full_res_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    from gi.repository import GdkPixbuf

    from dunamodmanager.core.image_cache import is_valid_image

    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 256, 128)
    src.fill(0x1155AAFF)
    saved, data = src.save_to_bufferv("png", [], [])
    assert saved is True
    img_path = tmp_path / "cover.png"
    img_path.write_bytes(bytes(data))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Should not use temp files or full-resolution decode")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", forbidden)
    monkeypatch.setattr(GdkPixbuf.Pixbuf, "new_from_file", staticmethod(forbidden))

    assert is_valid_image(img_path) is True
    assert is_valid_image(bytes(data)) is True
    assert is_valid_image(bytes(data[:24])) is False


def test_texture_cache_enforces_byte_budget() -> None:
    from gi.repository import GdkPixbuf

    from dunamodmanager.gui.cache.texture_cache import TextureCache
    from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

    # Each 100x100 RGBA texture is ~40,000 bytes; cap at 90,000 bytes (fits at most 2)
    cache = TextureCache(max_items=24, max_bytes=90_000)
    try:
        for idx in range(5):
            pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 100, 100)
            pix.fill(0x102030FF)
            tex = pixbuf_to_texture(pix)
            assert tex is not None
            cache.put(f"k{idx}", tex)
        assert cache.total_bytes <= 90_000
        assert cache.get("k0") is None
        assert cache.get("k4") is not None
    finally:
        cache.close()


def test_texture_cache_load_cover_async_fast_hit_cross_size_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib import import_module

    from dunamodmanager.core.image_cache import invalidate_cover_image, save_cover_image_bytes

    module = import_module("dunamodmanager.gui.cache.texture_cache")
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    uid = "44444444-4444-4444-4444-444444444444"

    dispatched: list[object] = []

    def tracking_run_in_background(task, on_success=None, on_error=None, *args, **kwargs):
        dispatched.append(task)
        return run_in_background_sync(task, on_success, on_error, *args, **kwargs)

    monkeypatch.setattr(module, "run_in_background", tracking_run_in_background)
    cache = module.TextureCache(max_items=16, max_bytes=16 * 1024 * 1024)
    try:
        with patch.object(config, "image_cache_dir", cache_dir):
            save_cover_image_bytes(uid, TINY_PNG, ".png")

            # First load: single background worker hop
            first_results: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: first_results.append((p, t)), 346, 194)
            assert len(dispatched) == 1
            assert len(first_results) == 1 and first_results[0][1] is not None

            # Second load at same size: synchronous fast hit, zero worker hops
            second_results: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: second_results.append((p, t)), 346, 194)
            assert len(dispatched) == 1
            assert second_results[0][1] is first_results[0][1]

            # Smaller thumbnail request (e.g. 80x45 in ModPropertiesWindow): zero worker hops
            thumb_results: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: thumb_results.append((p, t)), 80, 45)
            assert len(dispatched) == 1
            assert thumb_results[0][1] is first_results[0][1]

            # Preview lookup available for larger banner upgrade
            cached = cache.get_cached_cover(uid)
            assert cached is not None and cached[1] is first_results[0][1]

            # Invalidation bumps revision and drops stale in-memory cover hit
            invalidate_cover_image(uid)
            assert cache.get_cached_cover(uid) is None
    finally:
        cache.close()


def test_background_task_handle_cancellation_suppresses_callback() -> None:
    import threading

    from gi.repository import GLib

    from dunamodmanager.gui.utils.async_helpers import run_in_background

    gate = threading.Event()
    finished = threading.Event()
    called: list[object] = []

    def _task() -> str:
        gate.wait(timeout=2.0)
        finished.set()
        return "done"

    handle = run_in_background(_task, on_success=called.append)
    assert handle.cancel() is True
    assert handle.cancelled is True
    gate.set()
    # Wait for worker completion (or confirm queued task never ran), then drain main context
    if handle._future is not None:
        try:
            handle._future.result(timeout=2.0)
        except Exception:
            pass
    ctx = GLib.MainContext.default()
    while ctx.iteration(False):
        pass
    assert called == []


def test_mod_details_bind_item_keeps_cover_task_alive_until_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initial bind_item must not cancel its own cover task inside update_status_and_sizes."""
    from dunamodmanager.gui.mod_details import pane as pane_mod
    from dunamodmanager.gui.utils.async_helpers import BackgroundTaskHandle

    Adw.init()
    pane = ModDetailsPane(is_popup=True)
    handles: list[BackgroundTaskHandle] = []

    def fake_load_cover(*_args, **_kwargs) -> BackgroundTaskHandle:
        h = BackgroundTaskHandle()
        handles.append(h)
        return h

    try:
        monkeypatch.setattr(pane_mod.texture_cache, "load_cover_async", fake_load_cover)
        item_a = ModItem(
            mod_uid="77777777-7777-7777-7777-777777777777",
            source="nexus",
            provider_mod_id="300",
            title="Mod Alpha",
            author="Author",
            active_file_name="alpha.zip",
        )
        item_b = ModItem(
            mod_uid="88888888-8888-8888-8888-888888888888",
            source="nexus",
            provider_mod_id="301",
            title="Mod Beta",
            author="Author",
            active_file_name="beta.zip",
        )

        pane.bind_item(item_a)
        assert len(handles) == 1
        assert handles[0].cancelled is False

        # Re-binding to another mod cancels the superseded cover task
        pane.bind_item(item_b)
        assert handles[0].cancelled is True
        assert len(handles) == 2
        assert handles[1].cancelled is False
    finally:
        pane.cleanup()
        assert handles[-1].cancelled is True


def test_texture_cache_load_cover_async_heals_corrupt_cache_and_rejects_stale_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib import import_module

    from dunamodmanager.core.image_cache import invalidate_cover_image

    module = import_module("dunamodmanager.gui.cache.texture_cache")
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    uid = "99999999-9999-9999-9999-999999999999"
    corrupt = cache_dir / f"{uid}.png"
    corrupt.write_bytes(b"\x89PNG\r\n\x1a\n" + b"corrupt")

    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.status_code = 200
    mock_resp.iter_content.return_value = [TINY_PNG]
    mock_resp.headers = {}

    monkeypatch.setattr(module, "run_in_background", run_in_background_sync)
    cache = module.TextureCache(max_items=8, max_bytes=8 * 1024 * 1024)
    try:
        with patch.object(config, "image_cache_dir", cache_dir):
            with patch("requests.get", return_value=mock_resp):
                healed_results: list[tuple[Path | None, object]] = []
                cache.load_cover_async(
                    uid,
                    "https://example.com/healed.png",
                    lambda p, t: healed_results.append((p, t)),
                    346,
                    194,
                )
                assert len(healed_results) == 1
                assert healed_results[0][0] == corrupt
                assert healed_results[0][1] is not None

            # Stale revision in flight must not deliver invalidated artwork
            cache.clear()
            pending: list[tuple[object, object]] = []
            monkeypatch.setattr(
                module,
                "run_in_background",
                lambda task, on_success=None, on_error=None, **_kwargs: pending.append(
                    (task, on_success)
                ),
            )
            stale_results: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: stale_results.append((p, t)), 346, 194)
            task, on_success = pending.pop()
            worker_result = task()
            invalidate_cover_image(uid)
            on_success(worker_result)
            assert stale_results == [(None, None)]
    finally:
        cache.close()


def test_mod_details_pane_reuses_tag_chips_and_caches_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.core.events import DependenciesUpdated
    from dunamodmanager.core.models import ModTier
    from dunamodmanager.gui.mod_details import pane as pane_mod

    Adw.init()
    manager = MagicMock()
    manager.classify_mod_tiers.return_value = {
        "55555555-5555-5555-5555-555555555555": ModTier.UTILITY
    }
    pane = ModDetailsPane(manager=manager, is_popup=True)
    try:
        monkeypatch.setattr(pane_mod.config, "get_active_game_id", lambda: "test_game")
        monkeypatch.setattr(pane_mod, "run_in_background", run_in_background_sync)
        monkeypatch.setattr(pane_mod.texture_cache, "load_cover_async", lambda *a, **kw: None)
        monkeypatch.setattr(pane, "update_status_and_sizes", lambda _item: None)
        monkeypatch.setattr(pane.reqs_section, "bind_item", lambda *_a, **_kw: None)

        item_a = ModItem(
            mod_uid="55555555-5555-5555-5555-555555555555",
            source="nexus",
            provider_mod_id="100",
            title="Mod A",
            author="Author",
            description="Shared summary text",
            user_tags=[{"tag_id": "t1", "name": "Tag One", "color": "#3584e4"}],
        )
        item_b = ModItem(
            mod_uid="66666666-6666-6666-6666-666666666666",
            source="nexus",
            provider_mod_id="200",
            title="Mod B",
            author="Author",
            description="Shared summary text",
            user_tags=[{"tag_id": "t2", "name": "Tag Two", "color": "#26a269"}],
        )

        desc_calls = 0
        orig_set_rich = pane._desc_preview_view.set_rich_text

        def count_set_rich(text: str, *, markdown: bool = False) -> None:
            nonlocal desc_calls
            desc_calls += 1
            orig_set_rich(text, markdown=markdown)

        monkeypatch.setattr(pane._desc_preview_view, "set_rich_text", count_set_rich)

        pane.bind_item(item_a)
        flow_a = pane._tags_cell_row.get_child()
        chip_a = flow_a.get_first_child()
        assert desc_calls == 1
        assert manager.classify_mod_tiers.call_count == 1

        # Switching to item_b reuses CompactWrapBox and pooled TagChip, and skips identical text
        pane.bind_item(item_b)
        assert pane._tags_cell_row.get_child() is flow_a
        assert flow_a.get_first_child() is chip_a
        assert chip_a.tag_name == "Tag Two"
        assert desc_calls == 1
        assert manager.classify_mod_tiers.call_count == 2

        # Switching back to item_a hits tier cache instead of re-querying manager
        pane.bind_item(item_a)
        assert manager.classify_mod_tiers.call_count == 2

        # DependenciesUpdated clears tier cache
        pane._on_dependencies_updated_event(
            DependenciesUpdated(game_id=config.get_active_game_id())
        )
        assert manager.classify_mod_tiers.call_count == 3
    finally:
        pane.cleanup()


def test_get_cover_revision_does_not_wait_on_image_cache_io_lock() -> None:
    import threading

    from dunamodmanager.core import image_cache

    uid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_io_lock() -> None:
        with image_cache._lock:
            lock_acquired.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=hold_io_lock, daemon=True)
    holder.start()
    try:
        assert lock_acquired.wait(timeout=5.0)
        revision_result: list[int] = []
        reader = threading.Thread(
            target=lambda: revision_result.append(image_cache.get_cover_revision(uid)),
            daemon=True,
        )
        reader.start()
        reader.join(timeout=2.0)
        assert not reader.is_alive()
        assert revision_result == [0]
    finally:
        release_lock.set()
        holder.join(timeout=5.0)


def test_texture_cache_load_cover_async_uses_dedicated_cover_executor_and_drains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from importlib import import_module

    from dunamodmanager.core.image_cache import save_cover_image_bytes
    from dunamodmanager.gui.utils import async_helpers

    module = import_module("dunamodmanager.gui.cache.texture_cache")
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    uid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    shared_submissions = 0
    cover_submissions = 0
    shared_pool = ThreadPoolExecutor(max_workers=1)
    cover_pool = ThreadPoolExecutor(max_workers=1)
    cover_shutdown_called = False

    class _SpyExecutor:
        def __init__(self, inner: ThreadPoolExecutor, is_cover: bool) -> None:
            self._inner = inner
            self._is_cover = is_cover

        def submit(self, fn, *args, **kwargs):
            nonlocal shared_submissions, cover_submissions
            if self._is_cover:
                cover_submissions += 1
            else:
                shared_submissions += 1
            return self._inner.submit(fn, *args, **kwargs)

        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            nonlocal cover_shutdown_called
            if self._is_cover:
                cover_shutdown_called = True
            self._inner.shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(async_helpers, "_executor", _SpyExecutor(shared_pool, False))
    monkeypatch.setattr(async_helpers, "_heavy_executor", _SpyExecutor(shared_pool, False))
    monkeypatch.setattr(async_helpers, "_cover_executor", _SpyExecutor(cover_pool, True))
    monkeypatch.setattr(async_helpers, "_accepting_tasks", True)

    cache = module.TextureCache(max_items=8, max_bytes=8 * 1024 * 1024)
    try:
        with patch.object(config, "image_cache_dir", cache_dir):
            save_cover_image_bytes(uid, TINY_PNG, ".png")
            handle = cache.load_cover_async(uid, None, lambda _p, _t: None, 346, 194)
            assert handle is not None
            assert cover_submissions == 1
            assert shared_submissions == 0
            assert handle.cancel() is True
            assert handle.cancelled is True
            assert async_helpers.shutdown_background_tasks(timeout=5.0) is True
            assert cover_shutdown_called is True
    finally:
        cache.close()
        shared_pool.shutdown(wait=True)
        cover_pool.shutdown(wait=True)


def test_texture_cache_loaders_retain_strong_reference_across_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib import import_module

    from dunamodmanager.core.image_cache import invalidate_cover_image, save_cover_image_bytes

    module = import_module("dunamodmanager.gui.cache.texture_cache")
    cache_dir = tmp_path / "images"
    cache_dir.mkdir()
    uid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(TINY_PNG)

    pending: list[tuple[object, object]] = []
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, on_success=None, on_error=None, **_kwargs: pending.append((task, on_success)),
    )
    monkeypatch.setattr(module, "get_steam_card_artwork", lambda _plugin: None)
    monkeypatch.setattr(module, "get_game_cover_bytes", lambda _plugin, original=False: TINY_PNG)

    cache = module.TextureCache(max_items=8, max_bytes=8 * 1024 * 1024)
    try:
        # 1. load_scaled_async: prime cache, then hit in worker and clear cache before completion
        primed_scaled: list[object] = []
        cache.load_scaled_async(img_path, primed_scaled.append, 80, 45)
        task, on_success = pending.pop()
        on_success(task())
        assert len(primed_scaled) == 1 and primed_scaled[0] is not None

        evicted_scaled: list[object] = []
        cache.load_scaled_async(img_path, evicted_scaled.append, 80, 45)
        task, on_success = pending.pop()
        worker_res = task()
        cache.clear()
        on_success(worker_res)
        assert evicted_scaled == [primed_scaled[0]]

        # 2. load_game_cover_async: prime cache, hit in worker, clear before completion
        plugin = MagicMock()
        primed_game: list[object] = []
        cache.load_game_cover_async(plugin, primed_game.append, 80, 45)
        task, on_success = pending.pop()
        on_success(task())
        assert len(primed_game) == 1 and primed_game[0] is not None

        evicted_game: list[object] = []
        cache.load_game_cover_async(plugin, evicted_game.append, 80, 45)
        task, on_success = pending.pop()
        worker_res = task()
        cache.clear()
        on_success(worker_res)
        assert evicted_game == [primed_game[0]]

        # 3. load_cover_async: hit in worker, clear cache before completion -> delivers texture
        with patch.object(config, "image_cache_dir", cache_dir):
            save_cover_image_bytes(uid, TINY_PNG, ".png")
            primed_cover: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: primed_cover.append((p, t)), 346, 194)
            task, on_success = pending.pop()
            on_success(task())
            assert len(primed_cover) == 1 and primed_cover[0][1] is not None

            # Drop cover index so load_cover_async enters the worker cache-hit path
            with cache._lock:
                cache._cover_index.clear()
                cache._key_to_uids.clear()
            evicted_cover: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: evicted_cover.append((p, t)), 346, 194)
            task, on_success = pending.pop()
            worker_res = task()
            cache.clear()
            on_success(worker_res)
            assert len(evicted_cover) == 1 and evicted_cover[0][1] is primed_cover[0][1]

            # Revision invalidation still rejects the resolved cover texture
            invalidate_cover_image(uid)
            stale_cover: list[tuple[Path | None, object]] = []
            cache.load_cover_async(uid, None, lambda p, t: stale_cover.append((p, t)), 346, 194)
            task, on_success = pending.pop()
            # Re-run previous worker result against the invalidated revision
            on_success(worker_res)
            assert stale_cover == [(None, None)]
    finally:
        cache.close()


def test_mod_details_pane_retries_tier_classification_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.core.models import ModTier
    from dunamodmanager.gui.mod_details import pane as pane_mod

    Adw.init()
    uid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    attempts = 0

    def flaky_classify(_game, *, local_mods):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient tier lookup failure")
        return {local_mods[0]["mod_uid"]: ModTier.ENGINE}

    manager = MagicMock()
    manager.classify_mod_tiers.side_effect = flaky_classify
    pane = ModDetailsPane(manager=manager, is_popup=True)
    try:
        monkeypatch.setattr(pane_mod.config, "get_active_game_id", lambda: "test_game")
        monkeypatch.setattr(pane_mod, "run_in_background", run_in_background_sync)
        monkeypatch.setattr(pane_mod.texture_cache, "load_cover_async", lambda *a, **kw: None)
        monkeypatch.setattr(pane, "update_status_and_sizes", lambda _item: None)
        monkeypatch.setattr(pane.reqs_section, "bind_item", lambda *_a, **_kw: None)

        item = ModItem(
            mod_uid=uid,
            source="nexus",
            provider_mod_id="400",
            title="Flaky Tier Mod",
            author="Author",
        )
        pane.bind_item(item)
        assert attempts == 1
        assert pane._lbl_tier.get_text() == "Unknown"

        # Rebinding the item retries classification and recovers the real tier display
        pane.bind_item(item, force_rebuild=True)
        assert attempts == 2
        assert pane._lbl_tier.get_text() == "Core / Engine Mod"
    finally:
        pane.cleanup()


def test_properties_window_banner_preview_survives_failed_upgrade_and_clears_on_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gi.repository import Gdk, GLib

    from dunamodmanager.core.image_cache import invalidate_cover_image
    from dunamodmanager.gui.mod_details import properties_window as pw_mod
    from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow

    Adw.init()
    uid_a = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    uid_b = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    preview_tex = Gdk.MemoryTexture.new(
        1, 1, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(bytes([10, 20, 30, 255])), 4
    )
    preview_path = tmp_path / f"{uid_a}.png"
    preview_path.write_bytes(TINY_PNG)

    pending_callbacks: list[object] = []

    def fake_get_cached_cover(mod_uid: str):
        if mod_uid == uid_a:
            return preview_path, preview_tex, 80, 45
        return None

    def fake_load_cover_async(_uid, _url, callback, max_w=346, max_h=194):
        if max_w >= 240:
            pending_callbacks.append(callback)
        return None

    monkeypatch.setattr(pw_mod.texture_cache, "get_cached_cover", fake_get_cached_cover)
    monkeypatch.setattr(pw_mod.texture_cache, "load_cover_async", fake_load_cover_async)
    monkeypatch.setattr(pw_mod, "run_in_background", lambda *a, **kw: None)

    item_a = ModItem(mod_uid=uid_a, title="Preview Mod", author="Author")
    item_b = ModItem(mod_uid=uid_b, title="Other Mod", author="Author")
    manager = MagicMock()
    manager.get_mod_requirements.return_value = ([], [])
    win = ModPropertiesWindow(item=item_a, manager=manager)
    try:
        # 1. Failed upgrade with unchanged revision keeps cached preview and settles request
        assert win._banner.picture.get_paintable() is preview_tex
        assert win._banner.stack.get_visible_child_name() == "picture"
        banner_cb = pending_callbacks[-1]
        banner_cb(None, None)
        assert win._banner.picture.get_paintable() is preview_tex
        assert win._banner.stack.get_visible_child_name() == "picture"
        assert win._banner._pending is False

        # 2. Failed upgrade after cover invalidation clears the stale preview to placeholder
        pending_callbacks.clear()
        win.set_item(item_a)
        assert win._banner.picture.get_paintable() is preview_tex
        invalidate_cover_image(uid_a)
        pending_callbacks[-1](None, None)
        assert win._banner.picture.get_paintable() is None
        assert win._banner.stack.get_visible_child_name() == "placeholder"

        # 3. Switching to another item ignores stale callback and clears banner
        pending_callbacks.clear()
        win.set_item(item_a)
        stale_cb = pending_callbacks[-1]
        win.set_item(item_b)
        stale_cb(None, None)
        assert win._banner.picture.get_paintable() is None

        # 4. Explicit request invalidation via reset() ignores stale callback
        pending_callbacks.clear()
        win.set_item(item_a)
        reset_cb = pending_callbacks[-1]
        win._banner.reset()
        reset_cb(None, None)
        assert win._banner.picture.get_paintable() is None
        assert win._banner.stack.get_visible_child_name() == "placeholder"
    finally:
        win.close()
        win.destroy()
