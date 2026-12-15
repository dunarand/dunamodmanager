"""Tests for synthetic cover generation, invalid cache repair, and native decoding.

Covers synthetic cover verification:
- Validates that synthetic covers decode natively via GdkPixbuf and convert to Gdk.Texture.
- Confirms that HTTP 200, PNG magic signature, or filename presence alone is insufficient.
- Verifies healing and replacement of invalid/corrupt covers already present in development caches.
- Verifies HTTP delivery of synthetic covers via ArchiveServer.
- Verifies archive-port fallback when archive server binds to a non-standard port.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import gi
import pytest
import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.archive_server import (
    TINY_PNG,
    ArchiveServer,
)
from dunamodmanager.core.dev.fake_api import _resolve_scenario_picture_url
from dunamodmanager.core.dev.harness import (
    _ensure_catalog_cover_images,
    repair_scenario_cover_caches,
)
from dunamodmanager.core.image_cache import (
    fetch_cover_image_async,
    is_valid_image,
)
from dunamodmanager.core.image_normalizer import (
    normalize_image_from_bytes,
    normalize_image_from_file,
)
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib  # noqa: E402

# Corrupted 69-byte PNG fixture (valid PNG signature, invalid IHDR CRC)
CORRUPTED_69BYTE_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?"
    b"\x00\x05\xfe\x02\xfe\xa76\x814\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _assert_native_decoding(data_or_path: bytes | Path) -> None:
    """Strictly assert native GdkPixbuf and Gdk.Texture decoding with positive dimensions."""
    if isinstance(data_or_path, Path):
        assert data_or_path.is_file(), f"Cover file {data_or_path} does not exist"
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(data_or_path))
        norm_pix = normalize_image_from_file(data_or_path)
    else:
        loader = GdkPixbuf.PixbufLoader()
        loader.write(data_or_path)
        loader.close()
        pixbuf = loader.get_pixbuf()
        norm_pix = normalize_image_from_bytes(data_or_path)

    assert pixbuf is not None, "Native GdkPixbuf decoding returned None"
    assert pixbuf.get_width() > 0, "Native GdkPixbuf has non-positive width"
    assert pixbuf.get_height() > 0, "Native GdkPixbuf has non-positive height"

    assert norm_pix is not None, "Normalized Pixbuf returned None"
    texture = pixbuf_to_texture(norm_pix)
    assert texture is not None, "Native Gdk.Texture conversion returned None"
    assert texture.get_width() > 0, "Native Gdk.Texture has non-positive width"
    assert texture.get_height() > 0, "Native Gdk.Texture has non-positive height"


def test_tiny_png_native_decoding_and_texture_conversion(tmp_path: Path) -> None:
    """TINY_PNG fixture must natively decode via GdkPixbuf and convert to Gdk.Texture."""
    assert is_valid_image(TINY_PNG) is True

    # 1. Byte-level native decode
    _assert_native_decoding(TINY_PNG)

    # 2. File-level native decode
    cover_file = tmp_path / "test_tiny.png"
    cover_file.write_bytes(TINY_PNG)
    assert is_valid_image(cover_file) is True
    _assert_native_decoding(cover_file)


def test_corrupted_png_fails_native_decode_despite_valid_signature(tmp_path: Path) -> None:
    """Confirm that PNG signature alone is insufficient: bad IHDR CRC fails native decoding."""
    # Has standard 8-byte PNG signature
    assert CORRUPTED_69BYTE_PNG[:8] == b"\x89PNG\r\n\x1a\n"

    # But is_valid_image must reject it
    assert is_valid_image(CORRUPTED_69BYTE_PNG) is False

    corrupt_file = tmp_path / "corrupt.png"
    corrupt_file.write_bytes(CORRUPTED_69BYTE_PNG)
    assert is_valid_image(corrupt_file) is False

    # Native GdkPixbuf loader must raise error on corrupt CRC
    loader = GdkPixbuf.PixbufLoader()
    with pytest.raises(GLib.Error) as exc_info:
        loader.write(CORRUPTED_69BYTE_PNG)
        loader.close()
    assert "CRC" in str(exc_info.value) or "error" in str(exc_info.value).lower()

    with pytest.raises(GLib.Error) as exc_info_file:
        GdkPixbuf.Pixbuf.new_from_file(str(corrupt_file))
    assert "CRC" in str(exc_info_file.value) or "error" in str(exc_info_file.value).lower()


def test_archive_server_http_delivered_cover_native_decoding(tmp_path: Path) -> None:
    """ArchiveServer must synthesize valid covers on GET and client must decode natively."""
    server_root = tmp_path / "server_root"
    server = ArchiveServer(root_dir=server_root, host="127.0.0.1", port=0)
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}/images/synthetic_sample.png"
        resp = requests.get(url, timeout=5)
        assert resp.status_code == 200
        assert resp.headers.get("Content-Type") == "image/png"

        # Assert native decoding of HTTP delivered bytes
        _assert_native_decoding(resp.content)

        # Confirm saved file on server disk is also natively decodable
        saved_on_server = server_root / "images" / "synthetic_sample.png"
        assert saved_on_server.is_file()
        _assert_native_decoding(saved_on_server)
    finally:
        server.stop()


def test_archive_server_heals_invalid_cover_on_http_request(tmp_path: Path) -> None:
    """ArchiveServer must replace pre-existing invalid covers on disk when requested via HTTP."""
    server_root = tmp_path / "server_root"
    corrupt_cover = server_root / "images" / "preexisting_corrupt.png"
    corrupt_cover.parent.mkdir(parents=True, exist_ok=True)
    corrupt_cover.write_bytes(CORRUPTED_69BYTE_PNG)
    assert not is_valid_image(corrupt_cover)

    server = ArchiveServer(root_dir=server_root, host="127.0.0.1", port=0)
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}/images/preexisting_corrupt.png"
        resp = requests.get(url, timeout=5)
        assert resp.status_code == 200

        # Response bytes must be repaired, not the corrupted 69-byte file
        assert resp.content != CORRUPTED_69BYTE_PNG
        _assert_native_decoding(resp.content)

        # File on server disk must also have been healed
        assert is_valid_image(corrupt_cover) is True
        _assert_native_decoding(corrupt_cover)
    finally:
        server.stop()


def test_ensure_catalog_cover_images_preseeds_and_repairs(tmp_path: Path) -> None:
    """_ensure_catalog_cover_images must generate missing covers and repair invalid ones."""
    images_dir = tmp_path / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    # 1. Existing corrupted cover
    corrupted_cover = images_dir / "mod_a_cover.png"
    corrupted_cover.write_bytes(CORRUPTED_69BYTE_PNG)

    # 2. Existing orphan corrupted file
    orphan_corrupt = images_dir / "stale_corrupt.png"
    orphan_corrupt.write_bytes(CORRUPTED_69BYTE_PNG)

    # Mock catalog
    mock_catalog = SimpleNamespace(
        scenario="test_scenario",
        mods=[
            SimpleNamespace(
                revisions={
                    1: SimpleNamespace(picture_url="http://127.0.0.1:8765/images/mod_a_cover.png"),
                    2: SimpleNamespace(picture_url="http://127.0.0.1:8765/images/mod_b_cover.png"),
                }
            )
        ],
    )

    _ensure_catalog_cover_images(mock_catalog, images_dir)

    # All covers in images_dir must now be natively decodable
    for filename in ("mod_a_cover.png", "mod_b_cover.png", "stale_corrupt.png"):
        p = images_dir / filename
        assert p.is_file(), f"Expected file {filename} to exist"
        assert is_valid_image(p) is True
        _assert_native_decoding(p)


def test_cached_cover_valid_hit_and_invalid_cache_recovery(tmp_path: Path) -> None:
    """fetch_cover_image_async must return valid cached covers and heal invalid ones."""
    cache_dir = tmp_path / "client_image_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    server_root = tmp_path / "server_root"
    server = ArchiveServer(root_dir=server_root, host="127.0.0.1", port=0)
    server.start()

    f1 = None
    f2 = None
    try:
        with patch.object(config, "image_cache_dir", cache_dir):
            # Case 1: Valid cached cover hit
            valid_uid = str(uuid4())
            valid_target = cache_dir / f"{valid_uid}.png"
            valid_target.write_bytes(TINY_PNG)

            delivered_valid: list[Path | None] = []
            f1 = fetch_cover_image_async(
                valid_uid,
                f"http://127.0.0.1:{server.port}/images/unused.png",
                delivered_valid.append,
                dispatcher=lambda fn, arg: fn(arg),
            )
            f1.result(timeout=3.0)
            assert f1.done()
            assert len(delivered_valid) == 1
            assert delivered_valid[0] == valid_target
            _assert_native_decoding(delivered_valid[0])

            # Case 2: Invalid cached cover recovery
            corrupt_uid = str(uuid4())
            corrupt_target = cache_dir / f"{corrupt_uid}.png"
            corrupt_target.write_bytes(CORRUPTED_69BYTE_PNG)
            assert not is_valid_image(corrupt_target)

            delivered_healed: list[Path | None] = []
            f2 = fetch_cover_image_async(
                corrupt_uid,
                f"http://127.0.0.1:{server.port}/images/healed_cover.png",
                delivered_healed.append,
                dispatcher=lambda fn, arg: fn(arg),
            )
            f2.result(timeout=3.0)
            assert f2.done()
            assert len(delivered_healed) == 1
            healed_path = delivered_healed[0]
            assert healed_path is not None
            assert healed_path.is_file()
            assert healed_path.read_bytes() != CORRUPTED_69BYTE_PNG
            _assert_native_decoding(healed_path)

            # Confirm texture cache synchronously loads the healed cover
            tex = texture_cache.load_scaled_sync(healed_path)
            assert tex is not None
            assert tex.get_width() > 0
    finally:
        texture_cache.clear()
        for f in (f1, f2):
            if f is not None and not f.done():
                try:
                    f.result(timeout=3.0)
                except Exception:
                    f.cancel()
        server.stop()


def test_archive_port_fallback_cover_fetch_and_native_decode(tmp_path: Path) -> None:
    """fetch_cover_image_async must honor archive-port fallback when bound port is not 8765."""
    cache_dir = tmp_path / "client_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    server_root = tmp_path / "server_root"
    # Bind to port 0 (ephemeral port != 8765)
    server = ArchiveServer(root_dir=server_root, host="127.0.0.1", port=0)
    server.start()

    f = None
    try:
        assert server.port != 8765

        # Configure dev harness with the active bound server port
        dev_harness._archive_server = server
        dev_harness._archive_server_port = server.port

        # Test fake_api URL rewriter
        catalog_url = "http://127.0.0.1:8765/images/fallback_test.png"
        rewritten_url = _resolve_scenario_picture_url(catalog_url)
        assert rewritten_url == f"http://127.0.0.1:{server.port}/images/fallback_test.png"

        # Test fetch_cover_image_async with un-rewritten standard port URL
        uid = str(uuid4())
        delivered: list[Path | None] = []

        with patch.object(config, "image_cache_dir", cache_dir):
            f = fetch_cover_image_async(
                uid,
                catalog_url,  # 8765 URL, must fall back to server.port
                delivered.append,
                dispatcher=lambda fn, arg: fn(arg),
            )
            f.result(timeout=3.0)
            assert f.done()

            assert len(delivered) == 1
            saved_cover = delivered[0]
            assert saved_cover is not None
            assert saved_cover.is_file()
            _assert_native_decoding(saved_cover)
    finally:
        if f is not None and not f.done():
            try:
                f.result(timeout=3.0)
            except Exception:
                f.cancel()
        server.stop()
        dev_harness._archive_server = None
        dev_harness._archive_server_port = None


def test_repair_scenario_cover_caches_utility(tmp_path: Path) -> None:
    """repair_scenario_cover_caches must sweep directory hierarchy and fix all corrupt covers."""
    scenarios_root = tmp_path / "scenarios"
    img_dir_1 = scenarios_root / "scenario_1" / "archives" / "images"
    img_dir_2 = scenarios_root / "scenario_2" / "archives" / "images"
    img_dir_1.mkdir(parents=True, exist_ok=True)
    img_dir_2.mkdir(parents=True, exist_ok=True)

    bad_1 = img_dir_1 / "cover1.png"
    bad_2 = img_dir_1 / "cover2.png"
    bad_3 = img_dir_2 / "cover3.png"
    for b in (bad_1, bad_2, bad_3):
        b.write_bytes(CORRUPTED_69BYTE_PNG)

    repaired_count = repair_scenario_cover_caches(scenarios_root)
    assert repaired_count == 3

    for b in (bad_1, bad_2, bad_3):
        assert is_valid_image(b) is True
        _assert_native_decoding(b)
