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

    def forbidden_loader(*_args, **_kwargs):
        raise AssertionError("PixbufLoader should not be invoked for oversized headers")

    monkeypatch.setattr(GdkPixbuf, "PixbufLoader", forbidden_loader)

    assert is_valid_image(bomb_header) is False
    assert normalize_image_from_bytes(bomb_header, 160, 90) is None
