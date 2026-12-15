from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.plugins.assets import (  # noqa: E402
    get_game_cover_path,
    normalize_and_save_cover_image,
    reset_game_cover,
    set_custom_game_cover,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin  # noqa: E402
from dunamodmanager.core.steam import find_steam_app_artwork  # noqa: E402


def _create_dummy_image(path: Path, width: int = 400, height: int = 300) -> Path:
    """Helper to generate a valid test image file via GdkPixbuf."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, height)
    pix.fill(0x336699FF)
    pix.savev(str(path), "jpeg", ["quality"], ["90"])
    return path


def _streamed_response(*chunks: bytes) -> MagicMock:
    response = MagicMock(status_code=200)
    response.__enter__.return_value = response
    response.iter_content.return_value = iter(chunks)
    return response


def test_find_steam_app_artwork(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steam_root = tmp_path / "steam_root"
    librarycache = steam_root / "appcache" / "librarycache"
    librarycache.mkdir(parents=True)

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_roots",
        lambda: [steam_root],
    )

    # 1. No artwork present
    assert find_steam_app_artwork("1086940") is None

    # 2. Header directly under appid dir
    app_dir = librarycache / "1086940"
    app_dir.mkdir(parents=True)
    header_art = app_dir / "header.jpg"
    header_art.write_text("dummy", encoding="utf-8")

    found = find_steam_app_artwork("1086940")
    assert found == header_art

    # 3. Prefer header over hero if both exist in same dir
    hero_art = app_dir / "library_hero.jpg"
    hero_art.write_text("hero", encoding="utf-8")
    assert find_steam_app_artwork("1086940") == header_art

    # 4. Flat file naming <appid>_header.jpg
    flat_app_header = librarycache / "2077_header.jpg"
    flat_app_header.write_text("flat_header", encoding="utf-8")
    assert find_steam_app_artwork("2077") == flat_app_header


def test_find_steam_app_artwork_subfolders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steam_root = tmp_path / "steam_root"
    subfolder = steam_root / "appcache" / "librarycache" / "12345" / "hashabc"
    subfolder.mkdir(parents=True)
    art = subfolder / "hero.png"
    art.write_text("img", encoding="utf-8")

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_roots",
        lambda: [steam_root],
    )

    assert find_steam_app_artwork("12345") == art


def test_find_steam_app_artwork_prefers_horizontal_over_capsule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steam_root = tmp_path / "steam_root"
    app_dir = steam_root / "appcache" / "librarycache" / "99999"

    # Subdir 1 has vertical capsule
    sub1 = app_dir / "hash1"
    sub1.mkdir(parents=True)
    capsule = sub1 / "library_capsule.jpg"
    capsule.write_text("capsule", encoding="utf-8")

    # Subdir 2 has horizontal header
    sub2 = app_dir / "hash2"
    sub2.mkdir(parents=True)
    header = sub2 / "library_header.jpg"
    header.write_text("header", encoding="utf-8")

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_roots",
        lambda: [steam_root],
    )

    # Even if hash1 exists, library_header.jpg must be picked over capsule
    assert find_steam_app_artwork("99999") == header


def test_normalize_and_save_cover_image(tmp_path: Path) -> None:
    src_img = tmp_path / "source.jpg"
    dest_img = tmp_path / "normalized.jpg"

    # Create 800x400 (2:1 aspect ratio)
    _create_dummy_image(src_img, width=800, height=400)

    success = normalize_and_save_cover_image(src_img, dest_img, max_w=760, max_h=340)
    assert success is True
    assert dest_img.exists()

    # Verify output dimensions adhere to target ratio and max bounds
    pix = GdkPixbuf.Pixbuf.new_from_file(str(dest_img))
    w, h = pix.get_width(), pix.get_height()
    assert w <= 760
    assert h <= 340
    ratio = w / h
    assert pytest.approx(ratio, rel=1e-2) == 760 / 340


def test_normalize_and_save_cover_image_invalid_file(tmp_path: Path) -> None:
    bad_file = tmp_path / "corrupt.jpg"
    bad_file.write_text("not an image", encoding="utf-8")
    dest_img = tmp_path / "out.jpg"

    success = normalize_and_save_cover_image(bad_file, dest_img)
    assert success is False
    assert not dest_img.exists()


def test_get_game_cover_path_hierarchy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dunamodmanager.core.plugins import assets

    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(config, "image_cache_dir", cache_dir)

    custom_art = tmp_path / "custom.jpg"
    _create_dummy_image(custom_art)

    steam_art = tmp_path / "steam_header.jpg"
    _create_dummy_image(steam_art)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="123456",
        custom_cover_path=str(custom_art),
    )

    # 1. Tier 1: Custom cover path exists
    cov1 = get_game_cover_path(plugin)
    assert cov1 is not None
    assert cov1.exists()
    assert cov1.name == "thumbnail.png"

    # 2. Tier 1 missing fallback -> Tier 2: Steam appcache
    plugin.custom_cover_path = str(tmp_path / "nonexistent.jpg")
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.assets.find_steam_app_artwork",
        lambda app_id, **_kwargs: steam_art if app_id == "123456" else None,
    )
    cov2 = get_game_cover_path(plugin)
    assert cov2 is not None
    assert cov2.exists()
    assert cov2.name == "thumbnail.png"

    # 3. Tier 2 missing -> Tier 3: CDN cover
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.assets.find_steam_app_artwork",
        lambda app_id, **_kwargs: None,
    )
    plugin.custom_cover_path = str(tmp_path / "nonexistent2.jpg")

    cdn_art = _create_dummy_image(tmp_path / "cdn.jpg", 640, 360).read_bytes()
    get_cover = MagicMock(return_value=_streamed_response(cdn_art[:64], cdn_art[64:]))
    monkeypatch.setattr(assets._CoverSession, "get", get_cover)
    plugin.cover_url = "https://example.test/cover.jpg"
    cov3 = get_game_cover_path(plugin, download_if_missing=True)
    assert cov3 is not None
    assert cov3.exists()
    assert cov3.name == "thumbnail.png"
    assert cov3 != cov2
    original = get_game_cover_path(plugin, original=True, download_if_missing=False)
    assert original is not None and original.read_bytes() == cdn_art
    get_cover.assert_called_once()
    assert get_cover.call_args.args == (plugin.cover_url,)


def test_set_and_reset_custom_game_cover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(config, "image_cache_dir", cache_dir)

    saved_plugins = []
    mock_registry = MagicMock()
    mock_registry.save_plugin.side_effect = lambda p: saved_plugins.append(p)
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.registry.plugin_registry",
        mock_registry,
    )

    src_img = tmp_path / "my_art.png"
    _create_dummy_image(src_img, 600, 600)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
    )

    # Test setting custom cover
    res = set_custom_game_cover(plugin, src_img)
    assert res is not None
    assert res.exists()
    assert plugin.custom_cover_path == str(src_img.resolve())
    assert mock_registry.save_plugin.called

    # Test resetting custom cover
    reset_game_cover(plugin)
    assert plugin.custom_cover_path is None
    assert not (cache_dir / "games" / "test_game.png").exists()


@pytest.fixture
def artwork_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep artwork operations independent of host Steam files and network access."""
    from dunamodmanager.core.plugins import assets

    monkeypatch.setattr(config, "image_cache_dir", tmp_path / "cache")
    monkeypatch.setattr(assets, "find_steam_app_artwork", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("dunamodmanager.core.plugins.registry.plugin_registry", MagicMock())
    monkeypatch.setattr(
        assets._CoverSession, "get", MagicMock(side_effect=assets.requests.ConnectionError)
    )
    return BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")


def test_original_bytes_and_small_derivative_survive_deleted_custom_source(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
) -> None:
    source = _create_dummy_image(tmp_path / "wide.jpg", 2400, 1200)
    data = source.read_bytes()
    thumbnail = set_custom_game_cover(artwork_cache, source)
    assert thumbnail is not None
    original = get_game_cover_path(artwork_cache, original=True)
    assert original is not None and original.read_bytes() == data
    image = GdkPixbuf.Pixbuf.new_from_file(str(thumbnail))
    assert image.get_width() < 1000 and image.get_height() < 1000
    full = GdkPixbuf.Pixbuf.new_from_file(str(original))
    assert (full.get_width(), full.get_height()) == (2400, 1200)
    source.unlink()
    assert get_game_cover_path(artwork_cache, original=True) == original
    thumbnail.unlink()
    rebuilt = get_game_cover_path(artwork_cache)
    assert rebuilt is not None and rebuilt.is_file()
    assert original.read_bytes() == data


@pytest.mark.parametrize("failure", ["corrupt", "disk_full", "permission"])
def test_failed_replacement_preserves_previous_pair(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import errno

    from dunamodmanager.core.plugins import assets

    source = _create_dummy_image(tmp_path / "old.jpg")
    thumbnail = set_custom_game_cover(artwork_cache, source)
    original = get_game_cover_path(artwork_cache, original=True)
    assert thumbnail is not None and original is not None
    old_bytes = original.read_bytes(), thumbnail.read_bytes()
    replacement = _create_dummy_image(tmp_path / "replacement.jpg", 1200, 800)
    if failure == "corrupt":
        replacement.write_bytes(b"not an image")
    else:

        def fail_commit(*_args, **_kwargs):
            raise OSError(errno.ENOSPC if failure == "disk_full" else errno.EACCES, failure)

        monkeypatch.setattr(assets, "atomic_write_json", fail_commit)
    assert set_custom_game_cover(artwork_cache, replacement) is None
    assert artwork_cache.custom_cover_path == str(source.resolve())
    assert get_game_cover_path(artwork_cache) == thumbnail
    assert get_game_cover_path(artwork_cache, original=True) == original
    assert (original.read_bytes(), thumbnail.read_bytes()) == old_bytes
    assert len(list(original.parent.parent.iterdir())) == 2  # One pair and its manifest


def test_custom_replacement_and_reset_notify_and_remove_both_variants(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
) -> None:
    from dunamodmanager.core.events import GameCoverArtUpdated, event_bus

    updates = []
    unsubscribe = event_bus.subscribe(GameCoverArtUpdated, updates.append)
    try:
        old_source = _create_dummy_image(tmp_path / "first.jpg")
        old_thumb = set_custom_game_cover(artwork_cache, old_source)
        old_original = get_game_cover_path(artwork_cache, original=True)
        assert old_thumb is not None and old_original is not None
        new_source = _create_dummy_image(tmp_path / "second.jpg", 1600, 900)
        new_thumb = set_custom_game_cover(artwork_cache, new_source)
        new_original = get_game_cover_path(artwork_cache, original=True)
        assert new_thumb is not None and new_original is not None
        assert new_original.read_bytes() == new_source.read_bytes()
        assert not old_thumb.exists() and not old_original.exists()
        reset_game_cover(artwork_cache)
        assert artwork_cache.custom_cover_path is None
        assert not new_original.exists() and not new_thumb.exists()
        assert get_game_cover_path(artwork_cache, download_if_missing=False) is None
        assert len(updates) >= 3 and all(
            e.domain_name == artwork_cache.domain_name for e in updates
        )
    finally:
        unsubscribe()


def test_download_prefers_hero_and_rejects_corrupt_response(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.core.plugins import assets

    artwork_cache.steam_app_id = "99999"
    artwork_cache.cover_url = "https://example.test/invalid.jpg"
    source = _create_dummy_image(tmp_path / "hero.jpg", 2400, 1200)
    requested = []

    def download(_session, url, **_kwargs):
        requested.append(url)
        return _streamed_response(b"corrupt" if len(requested) == 1 else source.read_bytes())

    monkeypatch.setattr(assets._CoverSession, "get", download)
    original = get_game_cover_path(artwork_cache, original=True)
    assert original is not None and original.read_bytes() == source.read_bytes()
    assert requested[0] == artwork_cache.cover_url
    assert requested[1].endswith("/library_hero.jpg")


def test_remote_cover_stops_reading_when_stream_exceeds_limit(
    artwork_cache: BaseGamePlugin, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.plugins import assets

    artwork_cache.cover_url = "https://example.test/cover.jpg"
    monkeypatch.setattr(assets, "MAX_COVER_BYTES", 8)
    response = _streamed_response()

    def body():
        yield b"12345"
        yield b"67890"
        pytest.fail("Oversized response continued streaming")

    response.iter_content.return_value = body()
    monkeypatch.setattr(assets._CoverSession, "get", lambda *_a, **_kw: response)
    assert get_game_cover_path(artwork_cache) is None
    response.__exit__.assert_called_once()


def test_oversized_cover_is_reported_once_and_can_be_retried_explicitly(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from dunamodmanager.core.plugins import assets
    from dunamodmanager.core.plugins.registry import plugin_registry

    old_image = _create_dummy_image(tmp_path / "old.jpg")
    assert set_custom_game_cover(artwork_cache, old_image) is not None
    plugin_registry.save_plugin.reset_mock()
    candidate = replace(
        artwork_cache, custom_cover_path=None, cover_url="https://example.test/new.jpg"
    )
    response = _streamed_response()
    response.headers = {"Content-Length": str(assets.MAX_COVER_BYTES + 1)}
    fetch = MagicMock(return_value=response)
    monkeypatch.setattr(assets._CoverSession, "get", fetch)

    with pytest.raises(assets.CoverTooLargeError):
        assets.save_remote_game_cover(candidate)
    assert assets.get_game_cover_bytes(candidate) is None
    assert assets.get_game_cover_bytes(candidate, original=True) is None
    fetch.assert_called_once()
    response.iter_content.assert_not_called()
    plugin_registry.save_plugin.assert_not_called()
    assert assets.get_game_cover_bytes(artwork_cache, original=True) == old_image.read_bytes()
    warnings = [record.message for record in caplog.records if "download limit" in record.message]
    assert len(warnings) == 1
    assert f"{assets.MAX_COVER_BYTES + 1:,} bytes" in warnings[0]
    assert f"{assets.MAX_COVER_BYTES:,} bytes" in warnings[0]

    new_image = _create_dummy_image(tmp_path / "new.jpg", 850, 400).read_bytes()
    fetch.return_value = _streamed_response(new_image)
    assets.save_remote_game_cover(candidate)
    assert fetch.call_count == 2
    plugin_registry.save_plugin.assert_called_once_with(candidate)
    assert assets.get_game_cover_bytes(candidate, original=True) == new_image
    assert assets.get_game_cover_bytes(candidate) is not None


def test_https_cover_rejects_a_downgrade_without_reading_the_redirect(
    artwork_cache: BaseGamePlugin, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.plugins import assets

    artwork_cache.cover_url = "https://127.0.0.1/cover.jpg"
    response = assets.requests.Response()
    response.status_code = 302
    response.headers["Location"] = "http://127.0.0.1/cover.jpg"
    response.raw = MagicMock()
    response.raw.stream.side_effect = AssertionError("Redirect body was read")
    send = MagicMock(return_value=response)
    monkeypatch.setattr(assets.requests.adapters.HTTPAdapter, "send", send)
    # Use the real Session.get, exercising requests' redirect preparation.
    monkeypatch.setattr(assets._CoverSession, "get", assets.requests.Session.get)

    assert get_game_cover_path(artwork_cache) is None
    assert send.call_count == 1
    assert send.call_args.args[0].url == artwork_cache.cover_url
    response.raw.stream.assert_not_called()
    response.raw.close.assert_called_once()


def test_high_resolution_local_lookup_prefers_hero_across_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "steam"
    app = root / "appcache" / "librarycache" / "99999"
    _create_dummy_image(app / "first" / "header.jpg", 460, 215)
    hero = _create_dummy_image(app / "second" / "library_hero.jpg", 2400, 1200)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [root])
    assert find_steam_app_artwork("99999", prefer_high_resolution=True) == hero


def test_steam_card_prefers_capsule_without_replacing_the_original(
    tmp_path: Path, artwork_cache: BaseGamePlugin, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.plugins import assets

    artwork_cache.steam_app_id = "12345"
    steam_root = tmp_path / "steam"
    app = steam_root / "appcache" / "librarycache" / artwork_cache.steam_app_id
    hero = _create_dummy_image(app / "library_hero.jpg", 1920, 620).read_bytes()
    _create_dummy_image(app / "library_header.jpg", 460, 215)
    capsule = _create_dummy_image(tmp_path / "capsule.jpg", 616, 353).read_bytes()
    monkeypatch.setattr(assets, "find_steam_app_artwork", find_steam_app_artwork)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [steam_root])
    get = MagicMock(return_value=_streamed_response(capsule))
    monkeypatch.setattr(assets._CoverSession, "get", get)

    assert assets.get_game_cover_bytes(artwork_cache, original=True) == hero
    assert assets.get_steam_card_artwork(artwork_cache) == capsule
    assert get.call_args.args[0].endswith(f"/{artwork_cache.steam_app_id}/capsule_616x353.jpg")
    assert assets.get_steam_card_artwork(artwork_cache) == capsule
    assert assets.get_game_cover_bytes(artwork_cache, original=True) == hero
    get.assert_called_once()

    override = _create_dummy_image(tmp_path / "override.jpg", 1600, 900)
    assert set_custom_game_cover(artwork_cache, override)
    assert assets.get_steam_card_artwork(artwork_cache) is None
    assert assets.get_game_cover_bytes(artwork_cache, original=True) == override.read_bytes()


def test_steam_card_uses_local_header_when_capsule_is_unreachable(
    tmp_path: Path, artwork_cache: BaseGamePlugin, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.plugins import assets

    artwork_cache.steam_app_id = "12345"
    steam_root = tmp_path / "steam"
    app = steam_root / "appcache" / "librarycache" / artwork_cache.steam_app_id
    hero = _create_dummy_image(app / "library_hero.jpg", 1920, 620).read_bytes()
    header = _create_dummy_image(app / "library_header.jpg", 460, 215)
    monkeypatch.setattr(assets, "find_steam_app_artwork", find_steam_app_artwork)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [steam_root])

    assert assets.get_steam_card_artwork(artwork_cache) == header.read_bytes()
    header.unlink()
    assert assets.get_steam_card_artwork(artwork_cache) is None
    assert assets.get_game_cover_bytes(artwork_cache, original=True) == hero


def test_changed_url_retains_old_pair_offline_then_replaces_both(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.core.plugins import assets

    first = _create_dummy_image(tmp_path / "first.jpg")
    second = _create_dummy_image(tmp_path / "second.jpg", 2400, 1200)
    artwork_cache.cover_url = "https://example.test/first.jpg"
    monkeypatch.setattr(
        assets._CoverSession,
        "get",
        lambda *_args, **_kwargs: _streamed_response(first.read_bytes()),
    )
    old_thumb = get_game_cover_path(artwork_cache)
    old_original = get_game_cover_path(artwork_cache, original=True)
    assert old_thumb is not None and old_original is not None
    artwork_cache.cover_url = "https://example.test/second.jpg"
    monkeypatch.setattr(
        assets._CoverSession, "get", MagicMock(side_effect=assets.requests.ConnectionError)
    )
    assert assets.refresh_game_cover(artwork_cache) == old_thumb
    assert old_original.read_bytes() == first.read_bytes()
    monkeypatch.setattr(
        assets._CoverSession,
        "get",
        lambda *_args, **_kwargs: _streamed_response(second.read_bytes()),
    )
    new_thumb = assets.refresh_game_cover(artwork_cache)
    new_original = get_game_cover_path(artwork_cache, original=True)
    assert new_original is not None and new_original.read_bytes() == second.read_bytes()
    assert new_thumb is not None and new_thumb != old_thumb
    assert not old_thumb.exists() and not old_original.exists()


@pytest.mark.parametrize("operation", ["replace", "reset"])
def test_settings_write_failure_preserves_custom_cover(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    from dunamodmanager.core.plugins.registry import plugin_registry

    first = _create_dummy_image(tmp_path / "first.jpg")
    second = _create_dummy_image(tmp_path / "second.jpg", 1600, 900)
    thumbnail = set_custom_game_cover(artwork_cache, first)
    original = get_game_cover_path(artwork_cache, original=True)
    assert thumbnail is not None and original is not None
    before = original.read_bytes(), thumbnail.read_bytes()
    monkeypatch.setattr(
        plugin_registry, "save_plugin", MagicMock(side_effect=PermissionError("settings denied"))
    )
    if operation == "replace":
        assert set_custom_game_cover(artwork_cache, second) is None
    else:
        with pytest.raises(PermissionError):
            reset_game_cover(artwork_cache)
    assert artwork_cache.custom_cover_path == str(first.resolve())
    assert get_game_cover_path(artwork_cache, original=True) == original
    assert get_game_cover_path(artwork_cache) == thumbnail
    assert (original.read_bytes(), thumbnail.read_bytes()) == before


def test_corrupt_thumbnail_rebuilt_and_truncated_original_recopied(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
) -> None:
    source = _create_dummy_image(tmp_path / "source.jpg", 1600, 900)
    thumbnail = set_custom_game_cover(artwork_cache, source)
    original = get_game_cover_path(artwork_cache, original=True)
    assert thumbnail is not None and original is not None
    thumbnail.write_bytes(b"truncated")
    rebuilt = get_game_cover_path(artwork_cache)
    assert rebuilt is not None
    assert GdkPixbuf.Pixbuf.new_from_file(str(rebuilt)).get_width() > 0
    original.write_bytes(b"truncated original")
    restored = get_game_cover_path(artwork_cache, original=True)
    assert restored is not None and restored.read_bytes() == source.read_bytes()


def test_cover_bytes_remain_usable_after_reset(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
) -> None:
    from dunamodmanager.core.plugins.assets import get_game_cover_bytes

    source = _create_dummy_image(tmp_path / "hero.jpg", 2000, 1000)
    assert set_custom_game_cover(artwork_cache, source) is not None
    data = get_game_cover_bytes(artwork_cache, original=True)
    assert data == source.read_bytes()
    reset_game_cover(artwork_cache)
    loader = GdkPixbuf.PixbufLoader()
    loader.write(data)
    loader.close()
    assert loader.get_pixbuf().get_width() == 2000


def test_high_resolution_artwork_priority_spans_steam_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = tmp_path / "steam1"
    second = tmp_path / "steam2"
    _create_dummy_image(first / "appcache/librarycache/99999/header.jpg")
    hero = _create_dummy_image(second / "appcache/librarycache/99999/library_hero.jpg", 2400, 1200)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [first, second])
    assert find_steam_app_artwork("99999", prefer_high_resolution=True) == hero


def test_original_remains_available_when_thumbnail_cannot_be_regenerated(
    tmp_path: Path,
    artwork_cache: BaseGamePlugin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dunamodmanager.core.plugins import assets

    source = _create_dummy_image(tmp_path / "source.jpg", 1600, 900)
    thumbnail = set_custom_game_cover(artwork_cache, source)
    original = get_game_cover_path(artwork_cache, original=True)
    assert thumbnail is not None and original is not None
    thumbnail.unlink()
    source.unlink()
    monkeypatch.setattr(assets, "normalize_and_save_cover_image", lambda *_args, **_kwargs: False)
    assert get_game_cover_path(artwork_cache, original=True) == original
    assert assets.get_game_cover_bytes(artwork_cache, original=True) == original.read_bytes()
