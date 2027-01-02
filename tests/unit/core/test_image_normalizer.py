"""Unit tests for centralized image normalizer and contain transform."""

from pathlib import Path

import gi
import pytest

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf  # noqa: E402

from dunamodmanager.core.image_normalizer import (  # noqa: E402
    contain_and_pad_pixbuf,
    normalize_and_save_image,
    normalize_image_from_bytes,
    normalize_image_from_file,
)


def _get_pixel_rgba(pixbuf: GdkPixbuf.Pixbuf, x: int, y: int) -> tuple[int, int, int, int]:
    """Helper to inspect an RGBA pixel value in a GdkPixbuf."""
    pixels = pixbuf.get_pixels()
    rowstride = pixbuf.get_rowstride()
    n_channels = pixbuf.get_n_channels()
    offset = y * rowstride + x * n_channels
    if n_channels == 4:
        return (pixels[offset], pixels[offset + 1], pixels[offset + 2], pixels[offset + 3])
    elif n_channels == 3:
        return (pixels[offset], pixels[offset + 1], pixels[offset + 2], 255)
    return (0, 0, 0, 0)


def test_contain_and_pad_pixbuf_square_to_16_9():
    """Verify square artwork is contained in 16:9 canvas with transparent padding."""
    # Create red opaque square image
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 200, 200)
    src.fill(0xFF0000FF)

    norm = contain_and_pad_pixbuf(src, target_w=1600, target_h=900)
    assert norm.get_width() == 1600
    assert norm.get_height() == 900
    assert norm.get_has_alpha() is True

    # Check that left padding is transparent
    r, g, b, a = _get_pixel_rgba(norm, 50, 450)
    assert a == 0, f"Expected transparent alpha on left padding, got {a}"

    # Check that right padding is transparent
    r, g, b, a = _get_pixel_rgba(norm, 1550, 450)
    assert a == 0, f"Expected transparent alpha on right padding, got {a}"

    # Check that center contains the red image
    r, g, b, a = _get_pixel_rgba(norm, 800, 450)
    assert r > 200 and a == 255, f"Expected opaque red at center, got RGBA=({r},{g},{b},{a})"


def test_contain_and_pad_pixbuf_ultrawide_to_16_9():
    """Verify ultrawide artwork is contained inside canvas with letterbox transparent padding."""
    # Create green opaque ultrawide image (3200x1000)
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 3200, 1000)
    src.fill(0x00FF00FF)

    norm = contain_and_pad_pixbuf(src, target_w=1600, target_h=900)
    assert norm.get_width() == 1600
    assert norm.get_height() == 900
    assert norm.get_has_alpha() is True

    # Target scaled height is 1600 * (1000/3200) = 500, offset_y = (900 - 500) // 2 = 200
    # Top padding at y=50 should be transparent
    r, g, b, a = _get_pixel_rgba(norm, 800, 50)
    assert a == 0, f"Expected transparent alpha on top padding, got {a}"

    # Bottom padding at y=850 should be transparent
    r, g, b, a = _get_pixel_rgba(norm, 800, 850)
    assert a == 0, f"Expected transparent alpha on bottom padding, got {a}"

    # Center should be green opaque
    r, g, b, a = _get_pixel_rgba(norm, 800, 450)
    assert g > 200 and a == 255, f"Expected opaque green at center, got RGBA=({r},{g},{b},{a})"


def test_contain_and_pad_pixbuf_invalid_dimensions():
    """Verify ValueError is raised for invalid dimensions."""
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 100, 100)
    with pytest.raises(ValueError):
        contain_and_pad_pixbuf(src, target_w=0, target_h=100)
    with pytest.raises(ValueError):
        contain_and_pad_pixbuf(src, target_w=100, target_h=-50)


def test_normalize_image_from_file(tmp_path: Path):
    """Verify normalize_image_from_file works on real files and handles missing files."""
    img_path = tmp_path / "test.png"
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 100, 100)
    src.fill(0x0000FFFF)
    src.savev(str(img_path), "png", [], [])

    norm = normalize_image_from_file(img_path, 320, 180)
    assert norm is not None
    assert norm.get_width() == 320
    assert norm.get_height() == 180
    assert norm.get_has_alpha() is True

    # Missing file returns None
    assert normalize_image_from_file(tmp_path / "nonexistent.png", 320, 180) is None


def test_normalize_image_from_bytes():
    """Verify normalize_image_from_bytes decodes and normalizes raw bytes."""
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 100, 100)
    src.fill(0xFF00FFFF)
    success, data = src.save_to_bufferv("png", [], [])
    assert success is True

    norm = normalize_image_from_bytes(data, 160, 90)
    assert norm is not None
    assert norm.get_width() == 160
    assert norm.get_height() == 90

    # Empty bytes returns None
    assert normalize_image_from_bytes(b"", 160, 90) is None


def test_normalize_and_save_image(tmp_path: Path):
    """Verify normalize_and_save_image saves image with transparency to disk."""
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 200, 200)
    src.fill(0xFFFF00FF)

    out_file = tmp_path / "saved_banner.png"
    success = normalize_and_save_image(src, out_file, 640, 360)
    assert success is True
    assert out_file.exists()

    # Read back and inspect
    loaded = GdkPixbuf.Pixbuf.new_from_file(str(out_file))
    assert loaded.get_width() == 640
    assert loaded.get_height() == 360
    assert loaded.get_has_alpha() is True

    # Transparent padding on side
    r, g, b, a = _get_pixel_rgba(loaded, 10, 180)
    assert a == 0


@pytest.mark.gui
def test_pixbuf_to_texture():
    """Verify pixbuf_to_texture converts RGBA pixbuf into Gdk.MemoryTexture."""
    from gi.repository import Gdk

    from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 80, 45)
    src.fill(0x00000000)

    tex = pixbuf_to_texture(src)
    assert tex is not None
    assert isinstance(tex, Gdk.Texture)
    assert tex.get_width() == 80
    assert tex.get_height() == 45


def test_normalize_image_enforces_byte_dimension_and_pixel_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core import image_normalizer

    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 64, 64)
    src.fill(0x112233FF)
    saved, data = src.save_to_bufferv("png", [], [])
    assert saved is True
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(data)

    monkeypatch.setattr(image_normalizer, "MAX_COVER_BYTES", len(data) - 1)
    assert normalize_image_from_bytes(bytes(data), 32, 32) is None
    assert normalize_image_from_file(img_path, 32, 32) is None

    monkeypatch.setattr(image_normalizer, "MAX_COVER_BYTES", len(data) + 1024)
    monkeypatch.setattr(image_normalizer, "MAX_COVER_DIMENSION", 32)
    assert normalize_image_from_bytes(bytes(data), 32, 32) is None
    assert normalize_image_from_file(img_path, 32, 32) is None

    monkeypatch.setattr(image_normalizer, "MAX_COVER_DIMENSION", 1024)
    monkeypatch.setattr(image_normalizer, "MAX_COVER_PIXELS", 64 * 64 - 1)
    assert normalize_image_from_bytes(bytes(data), 32, 32) is None
    assert normalize_image_from_file(img_path, 32, 32) is None

    monkeypatch.setattr(image_normalizer, "MAX_COVER_PIXELS", 64 * 64)
    assert normalize_image_from_bytes(bytes(data), 32, 32) is not None
    assert normalize_image_from_file(img_path, 32, 32) is not None


def test_normalize_image_from_file_uses_single_pass_scaled_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """File normalization must decode directly at target scale rather than full resolution."""
    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 400, 200)
    src.fill(0x2288CCFF)
    img_path = tmp_path / "large.png"
    src.savev(str(img_path), "png", [], [])

    def forbidden_full_decode(*_args, **_kwargs):
        raise AssertionError("Full-resolution new_from_file should not be called")

    monkeypatch.setattr(GdkPixbuf.Pixbuf, "new_from_file", staticmethod(forbidden_full_decode))

    norm = normalize_image_from_file(img_path, target_w=160, target_h=90)
    assert norm is not None
    assert (norm.get_width(), norm.get_height()) == (160, 90)
    assert norm.get_has_alpha() is True


def test_normalize_image_from_bytes_decodes_in_memory_without_temp_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-memory byte normalization must decode via PixbufLoader without temporary files."""
    import tempfile

    src = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 300, 150)
    src.fill(0x44AA66FF)
    saved, data = src.save_to_bufferv("png", [], [])
    assert saved is True

    def forbidden_tempfile(*_args, **_kwargs):
        raise AssertionError("NamedTemporaryFile should not be used for byte decoding")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", forbidden_tempfile)

    contained = normalize_image_from_bytes(bytes(data), 160, 90, fit="contain")
    assert contained is not None
    assert (contained.get_width(), contained.get_height()) == (160, 90)

    covered = normalize_image_from_bytes(bytes(data), 160, 90, fit="cover")
    assert covered is not None
    assert (covered.get_width(), covered.get_height()) == (160, 90)

    # Corrupted payload must still be rejected cleanly
    assert normalize_image_from_bytes(bytes(data[:24]), 160, 90) is None


def test_oversized_png_header_rejected_before_pixbuf_loader_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decompression-bomb headers must be rejected before invoking GdkPixbuf.PixbufLoader."""
    import struct

    from dunamodmanager.core.image_cache import is_valid_image

    # Craft a PNG header claiming 15000x15000 pixels
    bomb_header = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">IIBBBBB", 15000, 15000, 8, 2, 0, 0, 0)
        + b"\x00\x00\x00\x00"
    )

    loader_calls = 0

    def forbidden_loader(*_args, **_kwargs):
        nonlocal loader_calls
        loader_calls += 1
        raise AssertionError("PixbufLoader should not be invoked for oversized headers")

    monkeypatch.setattr(GdkPixbuf, "PixbufLoader", forbidden_loader)

    assert is_valid_image(bomb_header) is False
    assert loader_calls == 0
    assert normalize_image_from_bytes(bomb_header, 160, 90) is None
    assert loader_calls == 0


# Synthetic 16x8 opaque lossless WebP (RGBA #CC2244FF)
_SYNTHETIC_WEBP_16X8 = (
    b"RIFF\x1e\x00\x00\x00WEBPVP8L\x11\x00\x00\x00"
    b"/\x0f\xc0\x01\x00\x07P\x912\x97\xa8\xff\x81\x88\xe8\x7f\x00\x00"
)


def test_native_webp_decoder_contain_cover_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still WebP files and bytes decode via native libwebp without invoking GdkPixbuf loaders."""
    from dunamodmanager.core.image_cache import is_valid_image
    from dunamodmanager.core.webp_decoder import (
        _get_libwebp,
        decode_webp_rgba_scaled,
        validate_webp_bytes,
    )

    if _get_libwebp() is None:
        pytest.skip("native libwebp is unavailable")

    assert (
        validate_webp_bytes(_SYNTHETIC_WEBP_16X8, max_dimension=8192, max_pixels=32 * 1024 * 1024)
        is True
    )
    assert (
        validate_webp_bytes(
            _SYNTHETIC_WEBP_16X8[:20], max_dimension=8192, max_pixels=32 * 1024 * 1024
        )
        is False
    )
    assert (
        validate_webp_bytes(_SYNTHETIC_WEBP_16X8, max_dimension=8, max_pixels=32 * 1024 * 1024)
        is False
    )
    assert validate_webp_bytes(b"not a webp", max_dimension=8192, max_pixels=1024) is None

    # Contain mode: 16x8 (2:1) inside 32x32 -> scaled to 32x16 centered vertically with alpha=0 bars
    contained = decode_webp_rgba_scaled(
        _SYNTHETIC_WEBP_16X8,
        32,
        32,
        max_dimension=8192,
        max_pixels=32 * 1024 * 1024,
        fit="contain",
    )
    assert contained is not None
    cw, ch, cbytes = contained
    assert (cw, ch) == (32, 32)
    assert len(cbytes) == 32 * 32 * 4
    # Top padding row must be transparent
    assert cbytes[3] == 0
    # Center pixel must be opaque red-ish (#CC2244FF)
    center_off = (16 * 32 + 16) * 4
    assert cbytes[center_off] > 180 and cbytes[center_off + 3] == 255

    # Cover mode: 16x8 inside 32x32 -> center-cropped with no transparent padding
    covered = decode_webp_rgba_scaled(
        _SYNTHETIC_WEBP_16X8,
        32,
        32,
        max_dimension=8192,
        max_pixels=32 * 1024 * 1024,
        fit="cover",
    )
    assert covered is not None
    assert covered[:2] == (32, 32)
    assert covered[2][3] == 255

    # Verify normalize_image_from_file / bytes / is_valid_image bypass GdkPixbuf loaders for WebP
    webp_file = tmp_path / "cover.webp"
    webp_file.write_bytes(_SYNTHETIC_WEBP_16X8)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GdkPixbuf file/loader decode should be bypassed for still WebP")

    monkeypatch.setattr(GdkPixbuf.Pixbuf, "get_file_info", staticmethod(forbidden))
    monkeypatch.setattr(GdkPixbuf.Pixbuf, "new_from_file_at_scale", staticmethod(forbidden))
    monkeypatch.setattr(GdkPixbuf, "PixbufLoader", forbidden)

    assert is_valid_image(webp_file) is True
    assert is_valid_image(_SYNTHETIC_WEBP_16X8) is True
    pix_file = normalize_image_from_file(webp_file, target_w=32, target_h=32)
    assert pix_file is not None and (pix_file.get_width(), pix_file.get_height()) == (32, 32)
    pix_bytes = normalize_image_from_bytes(_SYNTHETIC_WEBP_16X8, target_w=32, target_h=32)
    assert pix_bytes is not None and (pix_bytes.get_width(), pix_bytes.get_height()) == (32, 32)

    # Corrupt still WebP must be rejected directly without falling through to GdkPixbuf
    corrupt_webp = _SYNTHETIC_WEBP_16X8[:20]
    corrupt_file = tmp_path / "corrupt.webp"
    corrupt_file.write_bytes(corrupt_webp)
    assert is_valid_image(corrupt_file) is False
    assert is_valid_image(corrupt_webp) is False
    assert normalize_image_from_file(corrupt_file, target_w=32, target_h=32) is None
    assert normalize_image_from_bytes(corrupt_webp, target_w=32, target_h=32) is None

    # Target dimensions outside bounds are rejected cleanly
    assert (
        decode_webp_rgba_scaled(
            _SYNTHETIC_WEBP_16X8,
            10000,
            10000,
            max_dimension=8192,
            max_pixels=32 * 1024 * 1024,
            fit="contain",
        )
        is False
    )


def test_webp_fallback_when_libwebp_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When native libwebp is unavailable, WebP validation and decoding fall back to GdkPixbuf."""
    from dunamodmanager.core import webp_decoder
    from dunamodmanager.core.image_cache import is_valid_image

    monkeypatch.setattr(webp_decoder, "_get_libwebp", lambda: None)

    webp_file = tmp_path / "fallback.webp"
    webp_file.write_bytes(_SYNTHETIC_WEBP_16X8)

    gdk_supports_webp = any(fmt.get_name() == "webp" for fmt in GdkPixbuf.Pixbuf.get_formats())
    if gdk_supports_webp:
        assert is_valid_image(webp_file) is True
        assert is_valid_image(_SYNTHETIC_WEBP_16X8) is True
        pix_file = normalize_image_from_file(webp_file, target_w=32, target_h=32)
        assert pix_file is not None and (pix_file.get_width(), pix_file.get_height()) == (32, 32)
        pix_bytes = normalize_image_from_bytes(_SYNTHETIC_WEBP_16X8, target_w=32, target_h=32)
        assert pix_bytes is not None and (pix_bytes.get_width(), pix_bytes.get_height()) == (32, 32)
    else:
        # Minimal CI environments without webp-pixbuf-loader must fall back to GdkPixbuf cleanly.
        orig_get_file_info = GdkPixbuf.Pixbuf.get_file_info
        file_info_calls: list[str] = []

        def spy_get_file_info(filename: str):
            file_info_calls.append(filename)
            return orig_get_file_info(filename)

        monkeypatch.setattr(GdkPixbuf.Pixbuf, "get_file_info", staticmethod(spy_get_file_info))
        assert is_valid_image(webp_file) is False
        assert is_valid_image(_SYNTHETIC_WEBP_16X8) is False
        assert normalize_image_from_file(webp_file, target_w=32, target_h=32) is None
        assert normalize_image_from_bytes(_SYNTHETIC_WEBP_16X8, target_w=32, target_h=32) is None
        assert len(file_info_calls) == 2


def test_trim_native_heap_handles_missing_libc_without_repeated_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    from dunamodmanager.core import config as config_mod

    calls = 0

    def missing_cdll(_name: str):
        nonlocal calls
        calls += 1
        raise OSError("libc unavailable")

    monkeypatch.setattr(config_mod, "_libc_loaded", False)
    monkeypatch.setattr(config_mod, "_malloc_trim_fn", None)
    monkeypatch.setattr(ctypes, "CDLL", missing_cdll)

    config_mod.trim_native_heap()
    config_mod.trim_native_heap()
    assert calls == 1


def test_get_effective_scale_factor_uses_transient_parent_when_unrealized() -> None:
    from types import SimpleNamespace

    from dunamodmanager.gui.mod_details.utils import get_effective_scale_factor

    parent = SimpleNamespace(get_scale_factor=lambda: 2)
    unrealized_win = SimpleNamespace(
        get_scale_factor=lambda: 1,
        get_realized=lambda: False,
        get_transient_for=lambda: parent,
        get_root=lambda: None,
    )
    assert get_effective_scale_factor(unrealized_win) == 2

    realized_1x = SimpleNamespace(
        get_scale_factor=lambda: 1,
        get_realized=lambda: True,
        get_transient_for=lambda: parent,
    )
    assert get_effective_scale_factor(realized_1x) == 1
