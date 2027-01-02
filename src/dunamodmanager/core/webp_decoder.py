"""Native libwebp streaming scaled decoder to avoid full-resolution intermediate buffers.

Modern gdk-pixbuf (>= 2.44) delegates WebP decoding to sandboxed glycin loaders that
decode the entire full-resolution image into shared memory before scaling down. Using
system ``libwebp`` directly with ``WebPDecoderOptions.use_scaling`` decodes and scales
in a single streaming pass with ~100x lower peak RSS and ~10x faster latency on 4K-6K
WebP covers, falling back transparently to GdkPixbuf when ``libwebp`` is unavailable or
when encountering animated WebP images.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import threading
from typing import Literal

logger = logging.getLogger(__name__)

_WEBP_DECODER_ABI_VERSION = 0x0209
_MODE_RGBA = 1
_VP8_STATUS_OK = 0


class _WebPBitstreamFeatures(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("has_alpha", ctypes.c_int),
        ("has_animation", ctypes.c_int),
        ("format", ctypes.c_int),
        ("pad", ctypes.c_uint32 * 5),
    ]


class _WebPRGBABuffer(ctypes.Structure):
    _fields_ = [
        ("rgba", ctypes.POINTER(ctypes.c_uint8)),
        ("stride", ctypes.c_int),
        ("size", ctypes.c_size_t),
    ]


class _WebPYUVABuffer(ctypes.Structure):
    _fields_ = [
        ("y", ctypes.c_void_p),
        ("u", ctypes.c_void_p),
        ("v", ctypes.c_void_p),
        ("a", ctypes.c_void_p),
        ("y_stride", ctypes.c_int),
        ("u_stride", ctypes.c_int),
        ("v_stride", ctypes.c_int),
        ("a_stride", ctypes.c_int),
        ("y_size", ctypes.c_size_t),
        ("u_size", ctypes.c_size_t),
        ("v_size", ctypes.c_size_t),
        ("a_size", ctypes.c_size_t),
    ]


class _WebPBufferUnion(ctypes.Union):
    _fields_ = [("RGBA", _WebPRGBABuffer), ("YUVA", _WebPYUVABuffer)]


class _WebPDecBuffer(ctypes.Structure):
    _fields_ = [
        ("colorspace", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("is_external_memory", ctypes.c_int),
        ("u", _WebPBufferUnion),
        ("pad", ctypes.c_uint32 * 4),
        ("private_memory", ctypes.c_void_p),
    ]


class _WebPDecoderOptions(ctypes.Structure):
    _fields_ = [
        ("bypass_filtering", ctypes.c_int),
        ("no_fancy_upsampling", ctypes.c_int),
        ("use_cropping", ctypes.c_int),
        ("crop_left", ctypes.c_int),
        ("crop_top", ctypes.c_int),
        ("crop_width", ctypes.c_int),
        ("crop_height", ctypes.c_int),
        ("use_scaling", ctypes.c_int),
        ("scaled_width", ctypes.c_int),
        ("scaled_height", ctypes.c_int),
        ("use_threads", ctypes.c_int),
        ("dithering_strength", ctypes.c_int),
        ("flip", ctypes.c_int),
        ("alpha_dithering_strength", ctypes.c_int),
        ("pad", ctypes.c_uint32 * 5),
    ]


class _WebPDecoderConfig(ctypes.Structure):
    _fields_ = [
        ("input", _WebPBitstreamFeatures),
        ("output", _WebPDecBuffer),
        ("options", _WebPDecoderOptions),
    ]


_lib_lock = threading.Lock()
_lib_loaded = False
_libwebp: ctypes.CDLL | None = None


def _get_libwebp() -> ctypes.CDLL | None:
    """Lazily load and configure system ``libwebp`` once."""
    global _lib_loaded, _libwebp
    if _lib_loaded:
        return _libwebp
    with _lib_lock:
        if _lib_loaded:
            return _libwebp
        try:
            lib: ctypes.CDLL | None = None
            # Try soname directly first so LD_LIBRARY_PATH / AppImage libs work without ldconfig.
            try:
                lib = ctypes.CDLL("libwebp.so.7")
            except OSError:
                lib_name = ctypes.util.find_library("webp")
                if lib_name:
                    lib = ctypes.CDLL(lib_name)
            if lib is not None:
                lib.WebPInitDecoderConfigInternal.argtypes = [
                    ctypes.POINTER(_WebPDecoderConfig),
                    ctypes.c_int,
                ]
                lib.WebPInitDecoderConfigInternal.restype = ctypes.c_int
                lib.WebPGetFeaturesInternal.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.POINTER(_WebPBitstreamFeatures),
                    ctypes.c_int,
                ]
                lib.WebPGetFeaturesInternal.restype = ctypes.c_int
                lib.WebPDecode.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.POINTER(_WebPDecoderConfig),
                ]
                lib.WebPDecode.restype = ctypes.c_int
                lib.WebPFreeDecBuffer.argtypes = [ctypes.POINTER(_WebPDecBuffer)]
                lib.WebPFreeDecBuffer.restype = None

                probe = _WebPDecoderConfig()
                if (
                    lib.WebPInitDecoderConfigInternal(
                        ctypes.byref(probe), _WEBP_DECODER_ABI_VERSION
                    )
                    == 1
                ):
                    _libwebp = lib
        except (OSError, AttributeError) as err:
            logger.debug("Native libwebp unavailable, falling back to GdkPixbuf: %s", err)
            _libwebp = None
        _lib_loaded = True
        return _libwebp


def is_webp_bytes(data: bytes) -> bool:
    """Return True if data starts with a RIFF/WEBP container header."""
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _init_config(lib: ctypes.CDLL) -> _WebPDecoderConfig | None:
    cfg = _WebPDecoderConfig()
    if lib.WebPInitDecoderConfigInternal(ctypes.byref(cfg), _WEBP_DECODER_ABI_VERSION) != 1:
        return None
    return cfg


def decode_webp_rgba_scaled(
    data: bytes,
    target_w: int,
    target_h: int,
    *,
    max_dimension: int,
    max_pixels: int,
    fit: Literal["contain", "cover"] = "contain",
) -> tuple[int, int, bytes] | Literal[False] | None:
    """Decode still WebP bytes directly to a normalized RGBA ``(target_w, target_h, bytes)``.

    Returns:
        - ``(target_w, target_h, rgba_bytes)`` on success.
        - ``False`` when the still WebP is corrupt, oversized, or target bounds exceed limits
          (caller should reject without falling back to GdkPixbuf).
        - ``None`` when ``libwebp`` is unavailable or the image is animated (caller should fall
          back to GdkPixbuf).
    """
    if not is_webp_bytes(data):
        return None
    if (
        target_w <= 0
        or target_h <= 0
        or target_w > max_dimension
        or target_h > max_dimension
        or target_w * target_h > max_pixels
    ):
        return False
    lib = _get_libwebp()
    if lib is None:
        return None

    cfg = _init_config(lib)
    if cfg is None:
        return None

    if (
        lib.WebPGetFeaturesInternal(
            data, len(data), ctypes.byref(cfg.input), _WEBP_DECODER_ABI_VERSION
        )
        != _VP8_STATUS_OK
    ):
        return False

    sw = cfg.input.width
    sh = cfg.input.height
    if sw <= 0 or sh <= 0 or sw > max_dimension or sh > max_dimension or sw * sh > max_pixels:
        return False
    if cfg.input.has_animation:
        return None

    if fit == "cover":
        scale = max(target_w / sw, target_h / sh)
        scaled_w = max(target_w, int(round(sw * scale)))
        scaled_h = max(target_h, int(round(sh * scale)))
        if scaled_w > max_dimension or scaled_h > max_dimension or scaled_w * scaled_h > max_pixels:
            return False

        crop_w = min(sw, max(1, int(round(sw * target_w / scaled_w))))
        crop_h = min(sh, max(1, int(round(sh * target_h / scaled_h))))
        crop_left = max(0, ((sw - crop_w) // 2) & ~1)
        crop_top = max(0, ((sh - crop_h) // 2) & ~1)
        crop_w = min(crop_w, sw - crop_left)
        crop_h = min(crop_h, sh - crop_top)
        if crop_w <= 0 or crop_h <= 0:
            return False

        out_size = target_w * target_h * 4
        out_arr = (ctypes.c_uint8 * out_size)()
        cfg.output.colorspace = _MODE_RGBA
        cfg.output.is_external_memory = 1
        cfg.output.u.RGBA.rgba = out_arr
        cfg.output.u.RGBA.stride = target_w * 4
        cfg.output.u.RGBA.size = out_size
        cfg.options.use_cropping = 1
        cfg.options.crop_left = crop_left
        cfg.options.crop_top = crop_top
        cfg.options.crop_width = crop_w
        cfg.options.crop_height = crop_h
        cfg.options.use_scaling = 1
        cfg.options.scaled_width = target_w
        cfg.options.scaled_height = target_h
        cfg.options.use_threads = 1

        try:
            status = lib.WebPDecode(data, len(data), ctypes.byref(cfg))
        finally:
            lib.WebPFreeDecBuffer(ctypes.byref(cfg.output))
        if status != _VP8_STATUS_OK:
            return False
        return target_w, target_h, bytes(out_arr)

    # Contain mode: decode directly at scaled dimensions, then center on transparent canvas.
    scale = min(target_w / sw, target_h / sh)
    scaled_w = min(target_w, max(1, int(round(sw * scale))))
    scaled_h = min(target_h, max(1, int(round(sh * scale))))

    scaled_stride = scaled_w * 4
    scaled_size = scaled_stride * scaled_h
    scaled_arr = (ctypes.c_uint8 * scaled_size)()

    cfg.output.colorspace = _MODE_RGBA
    cfg.output.is_external_memory = 1
    cfg.output.u.RGBA.rgba = scaled_arr
    cfg.output.u.RGBA.stride = scaled_stride
    cfg.output.u.RGBA.size = scaled_size
    cfg.options.use_scaling = 1
    cfg.options.scaled_width = scaled_w
    cfg.options.scaled_height = scaled_h
    cfg.options.use_threads = 1

    try:
        status = lib.WebPDecode(data, len(data), ctypes.byref(cfg))
    finally:
        lib.WebPFreeDecBuffer(ctypes.byref(cfg.output))
    if status != _VP8_STATUS_OK:
        return False

    if scaled_w == target_w and scaled_h == target_h:
        return target_w, target_h, bytes(scaled_arr)

    canvas = bytearray(target_w * target_h * 4)
    ox = max(0, (target_w - scaled_w) // 2)
    oy = max(0, (target_h - scaled_h) // 2)
    dst_stride = target_w * 4
    raw_view = memoryview(scaled_arr).cast("B")
    for row in range(scaled_h):
        dst_off = (oy + row) * dst_stride + ox * 4
        src_off = row * scaled_stride
        canvas[dst_off : dst_off + scaled_stride] = raw_view[src_off : src_off + scaled_stride]
    return target_w, target_h, bytes(canvas)


def validate_webp_bytes(
    data: bytes,
    *,
    max_dimension: int,
    max_pixels: int,
    max_validate_dim: int = 64,
) -> bool | None:
    """Validate still WebP bytes via native scaled decode without allocating full pixels.

    Returns ``True`` if valid, ``False`` if invalid/corrupt/oversized, or ``None`` if
    ``libwebp`` is unavailable or the image is animated (caller should fall back).
    """
    if not is_webp_bytes(data):
        return None
    lib = _get_libwebp()
    if lib is None:
        return None

    cfg = _init_config(lib)
    if cfg is None:
        return None

    if (
        lib.WebPGetFeaturesInternal(
            data, len(data), ctypes.byref(cfg.input), _WEBP_DECODER_ABI_VERSION
        )
        != _VP8_STATUS_OK
    ):
        return False

    sw = cfg.input.width
    sh = cfg.input.height
    if sw <= 0 or sh <= 0 or sw > max_dimension or sh > max_dimension or sw * sh > max_pixels:
        return False
    if cfg.input.has_animation:
        return None

    dw = min(sw, max_validate_dim)
    dh = min(sh, max_validate_dim)
    out_size = dw * dh * 4
    out_arr = (ctypes.c_uint8 * out_size)()
    cfg.output.colorspace = _MODE_RGBA
    cfg.output.is_external_memory = 1
    cfg.output.u.RGBA.rgba = out_arr
    cfg.output.u.RGBA.stride = dw * 4
    cfg.output.u.RGBA.size = out_size
    cfg.options.use_scaling = 1
    cfg.options.scaled_width = dw
    cfg.options.scaled_height = dh
    cfg.options.use_threads = 1

    try:
        status = lib.WebPDecode(data, len(data), ctypes.byref(cfg))
    finally:
        lib.WebPFreeDecBuffer(ctypes.byref(cfg.output))
    return status == _VP8_STATUS_OK
