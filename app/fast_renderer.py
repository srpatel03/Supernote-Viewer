"""High-speed C/NumPy renderer for Supernote `.note` pages and Manta custom templates."""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from io import BytesIO
from typing import Any

import numpy as np
from PIL import Image
from supernotelib import color, converter, exceptions, fileformat, utils


SPECIAL_WHITE_STYLE_BLOCK_SIZE = converter.ImageConverter.SPECIAL_WHITE_STYLE_BLOCK_SIZE
_SPECIAL_LENGTH_MARKER = 0xFF
_SPECIAL_LENGTH = 0x4000
_SPECIAL_LENGTH_FOR_BLANK = 0x400

_MAX_BG_TEMPLATE_CACHE = 32
_bg_cache_lock = threading.RLock()
_bg_template_cache: OrderedDict[tuple[str, int, int], tuple[np.ndarray, bool]] = OrderedDict()


def _build_rle_lut(highres_grayscale: bool) -> np.ndarray:
    """Build a 256-entry uint8 lookup table matching supernotelib DEFAULT_COLORPALETTE."""
    palette = color.DEFAULT_COLORPALETTE
    if highres_grayscale:
        lut = np.arange(256, dtype=np.uint8)
        mapping = {
            0x61: palette.black,
            0x62: palette.transparent,
            0x9D: palette.darkgray,
            0xC9: palette.gray,
            0x65: palette.white,
            0x66: palette.black,
            0x9E: palette.darkgray,
            0xCA: palette.gray,
            0x63: palette.darkgray_compat,
            0x64: palette.gray_compat,
        }
    else:
        # Standard RATTA_RLE maps the 8 defined codes; keep identity fallback for safety
        lut = np.arange(256, dtype=np.uint8)
        mapping = {
            0x61: palette.black,
            0x62: palette.transparent,
            0x63: palette.darkgray,
            0x64: palette.gray,
            0x65: palette.white,
            0x66: palette.black,
            0x67: palette.darkgray,
            0x68: palette.gray,
        }
    for code, val in mapping.items():
        lut[code] = int(val) & 0xFF
    return lut


_LUT_STANDARD = _build_rle_lut(highres_grayscale=False)
_LUT_X2 = _build_rle_lut(highres_grayscale=True)


def fast_decode_rle(
    data: bytes,
    page_width: int,
    page_height: int,
    highres_grayscale: bool = False,
    all_blank: bool = False,
    horizontal: bool = False,
) -> np.ndarray:
    """Decode RATTA_RLE / X2 bitmap data into a 2D uint8 NumPy array (H, W).

    Matches `supernotelib.decoder.RattaRleDecoder` and `RattaRleX2Decoder`
    pixel-for-pixel while avoiding per-run `queue.Queue` and `bytearray` allocations.
    """
    if horizontal:
        page_height, page_width = page_width, page_height
    expected_length = page_width * page_height

    codes: list[int] = []
    lengths: list[int] = []
    append_code = codes.append
    append_len = lengths.append

    holder_code = -1
    holder_len = 0
    total_len = 0

    n_pairs = len(data) - (len(data) & 1)
    mv = memoryview(data)
    for i in range(0, n_pairs, 2):
        code = mv[i]
        length = mv[i + 1]
        data_pushed = False

        if holder_code >= 0:
            prev_code = holder_code
            prev_len = holder_len
            holder_code = -1
            if code == prev_code:
                run_len = 1 + length + (((prev_len & 0x7F) + 1) << 7)
                append_code(code)
                append_len(run_len)
                total_len += run_len
                data_pushed = True
            else:
                prev_run_len = ((prev_len & 0x7F) + 1) << 7
                append_code(prev_code)
                append_len(prev_run_len)
                total_len += prev_run_len

        if not data_pushed:
            if length == _SPECIAL_LENGTH_MARKER:
                run_len = _SPECIAL_LENGTH_FOR_BLANK if all_blank else _SPECIAL_LENGTH
                append_code(code)
                append_len(run_len)
                total_len += run_len
            elif length & 0x80:
                holder_code = code
                holder_len = length
            else:
                run_len = length + 1
                append_code(code)
                append_len(run_len)
                total_len += run_len

    if holder_code >= 0:
        gap = expected_length - total_len
        tail_len = 0
        base = (holder_len & 0x7F) + 1
        for shift in range(7, -1, -1):
            candidate = base << shift
            if candidate <= gap:
                tail_len = candidate
                break
        if tail_len > 0:
            append_code(holder_code)
            append_len(tail_len)
            total_len += tail_len

    if total_len != expected_length:
        raise exceptions.DecoderException(
            f"uncompressed bitmap length = {total_len}, expected = {expected_length}"
        )

    lut = _LUT_X2 if highres_grayscale else _LUT_STANDARD
    codes_arr = np.array(codes, dtype=np.uint8)
    lens_arr = np.array(lengths, dtype=np.int64)
    flat = np.repeat(lut[codes_arr], lens_arr)
    return flat.reshape((page_height, page_width))


def fast_decode_png_bg(
    data: bytes,
    expected_w: int,
    expected_h: int,
) -> tuple[np.ndarray, bool]:
    """Decode and whiten a custom PNG `BGLAYER` using Pillow C + template cache.

    Returns `(array, is_rgb)` where `array` is `(H, W)` uint8 if grayscale
    or `(H, W, 3)` uint8 if colored.
    """
    digest = hashlib.sha1(data).hexdigest()
    cache_key = (digest, expected_w, expected_h)
    with _bg_cache_lock:
        cached = _bg_template_cache.get(cache_key)
        if cached is not None:
            _bg_template_cache.move_to_end(cache_key)
            return cached

    with Image.open(BytesIO(data)) as raw_img:
        if raw_img.size != (expected_w, expected_h):
            raise exceptions.DecoderException(
                f"invalid size = {raw_img.size}, expected = ({expected_w}, {expected_h})"
            )
        rgba = raw_img.convert("RGBA")

    # Match supernotelib ImageConverter._whiten_transparent behavior in C
    whitened = Image.new("RGBA", rgba.size, color.RGB_WHITE)
    whitened.paste(rgba, mask=rgba)
    rgb_img = whitened.convert("RGB")
    arr = np.asarray(rgb_img, dtype=np.uint8)

    # Check if all channels are identical (grayscale template) for faster compositing
    if np.array_equal(arr[:, :, 0], arr[:, :, 1]) and np.array_equal(
        arr[:, :, 0], arr[:, :, 2]
    ):
        result: tuple[np.ndarray, bool] = (np.ascontiguousarray(arr[:, :, 0]), False)
    else:
        result = (np.ascontiguousarray(arr), True)

    with _bg_cache_lock:
        _bg_template_cache[cache_key] = result
        while len(_bg_template_cache) > _MAX_BG_TEMPLATE_CACHE:
            _bg_template_cache.popitem(last=False)
    return result


def fast_render_page(
    notebook: Any,
    page_idx: int,
    visibility_overlay: dict[str, converter.VisibilityOverlay] | None = None,
) -> Image.Image:
    """Render a Supernote page using Pillow C + NumPy, with safe fallback to supernotelib."""
    raw_page = notebook.get_page(page_idx)
    if not raw_page.is_layer_supported():
        return converter.ImageConverter(notebook).convert(
            page_idx, visibility_overlay=visibility_overlay
        )
    page = utils.WorkaroundPageWrapper.from_page(raw_page)

    img_conv = converter.ImageConverter(notebook)
    visibility = img_conv._get_layer_visibility(page)
    horizontal = page.get_orientation() == fileformat.Page.ORIENTATION_HORIZONTAL
    page_width = int(notebook.get_width())
    page_height = int(notebook.get_height())
    if horizontal:
        page_width, page_height = page_height, page_width

    highres_grayscale = bool(notebook.supports_highres_grayscale())
    page_style = page.get_style()
    layer_map = {layer.get_name(): layer for layer in page.get_layers()}
    layer_order = list(reversed(page.get_layer_order()))

    # Determine visible layers first — skip decoding invisible layers completely!
    visible_layers: list[tuple[str, Any]] = []
    for name in layer_order:
        is_visible = visibility.get(name)
        if visibility_overlay is not None:
            overlay = visibility_overlay.get(name)
            if overlay == converter.VisibilityOverlay.INVISIBLE or (
                overlay == converter.VisibilityOverlay.DEFAULT and not is_visible
            ):
                continue
        elif not is_visible:
            continue
        layer_obj = layer_map.get(name)
        if layer_obj is not None and layer_obj.get_content() is not None:
            visible_layers.append((name, layer_obj))

    # Decode visible layers into NumPy arrays
    canvas_rgb: np.ndarray | None = None
    canvas_gray = np.full((page_height, page_width), 255, dtype=np.uint8)

    try:
        for name, layer_obj in visible_layers:
            binary = layer_obj.get_content()
            custom_bg = (
                name == "BGLAYER"
                and page_style is not None
                and page_style.startswith("user_")
            )
            if custom_bg:
                bg_arr, is_rgb = fast_decode_png_bg(binary, page_width, page_height)
                if is_rgb:
                    canvas_rgb = bg_arr.copy()
                else:
                    canvas_gray = bg_arr.copy()
                continue

            protocol = layer_obj.get_protocol()
            if protocol != "RATTA_RLE":
                return img_conv.convert(page_idx, visibility_overlay=visibility_overlay)

            all_blank = (
                name == "BGLAYER"
                and page_style == "style_white"
                and len(binary) == SPECIAL_WHITE_STYLE_BLOCK_SIZE
            )
            if all_blank:
                # Blank white background is already 255
                continue

            layer_arr = fast_decode_rle(
                binary,
                int(notebook.get_width()),
                int(notebook.get_height()),
                highres_grayscale=highres_grayscale,
                all_blank=False,
                horizontal=horizontal,
            )
            mask = layer_arr != 255
            if canvas_rgb is not None:
                canvas_rgb[mask] = layer_arr[mask, None]
            else:
                canvas_gray[mask] = layer_arr[mask]

    except Exception:
        return img_conv.convert(page_idx, visibility_overlay=visibility_overlay)

    if canvas_rgb is not None:
        out_img = Image.fromarray(canvas_rgb, mode="RGB")
    else:
        out_img = Image.fromarray(canvas_gray, mode="L")

    if (
        visibility_overlay is not None
        and visibility_overlay.get("BGLAYER") == converter.VisibilityOverlay.INVISIBLE
    ):
        out_img = img_conv._make_transparent(out_img)

    return out_img
