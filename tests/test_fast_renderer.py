"""Equivalence tests and dual-cache verification for the fast C/NumPy renderer."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw
from supernotelib import converter, decoder

from app.fast_renderer import fast_decode_png_bg, fast_decode_rle
from app.note_engine import NoteEngine


def _encode_rle_pairs(runs: list[tuple[int, int]]) -> bytes:
    """Encode (color_code, length_byte) pairs directly for RLE testing."""
    buf = bytearray()
    for code, length_byte in runs:
        buf.append(code & 0xFF)
        buf.append(length_byte & 0xFF)
    return bytes(buf)


@pytest.mark.parametrize("highres", [False, True])
@pytest.mark.parametrize("horizontal", [False, True])
def test_fast_decode_rle_matches_supernotelib_pixel_for_pixel(
    highres: bool, horizontal: bool
) -> None:
    w, h = 120, 80
    total = w * h  # 9600 pixels

    # Build a tricky stream using:
    # - single runs (length < 0x80 -> len+1)
    # - 2-byte extended runs with same color (holder merges)
    # - 2-byte extended run followed by different color (holder flushes)
    # - 0xFF special marker (16384 or 1024 with all_blank)
    # Wait: let's make total = 9600 using extended + normal + tail holder!
    # Extended same color: (0x62, 0x80), (0x62, 10) => 1 + 10 + (1 << 7) = 139
    # Extended diff color: (0x61, 0x81) followed by (0x63, 4) => (2 << 7)=256 of 0x61, then 5 of 0x63
    # Remaining: 9600 - 139 - 256 - 5 = 9200
    # Use 71 * 128 = 9088 via (0x65, 0x80 | 70), then (0x62, 111) => 112 => wait: 0x80|70 is extended:
    # If followed by different color (0x62, 0x80): (71 << 7) = 9088 of 0x65, then holder (0x62, 0x80) at EOF!
    # At EOF, gap = 9600 - (139 + 256 + 5 + 9088) = 112.
    # Let's leave gap = 128 so tail holder (0x62, 0x80) flushes exactly ((0 & 0x7f)+1)<<7 = 128!
    # So we want 9600 - 128 = 9472 before tail holder:
    # 139 + 256 + 5 = 400 -> need 9072 more -> 70 * 128 = 8960, plus 112 via (0x64, 111).
    dark_code = 0x9D if highres else 0x63
    gray_code = 0xC9 if highres else 0x64
    runs = [
        (0x62, 0x80),
        (0x62, 10),         # 139 pixels of transparent (255)
        (0x61, 0x81),       # 256 pixels of black (0) when flushed by next color
        (dark_code, 4),     # 5 pixels of dark gray
        (0x65, 0x80 | 69),  # (70 << 7) = 8960 pixels of white (254) when flushed
        (gray_code, 111),   # 112 pixels of gray
        (0x62, 0x80),       # tail holder -> 128 pixels at EOF -> total 9600!
    ]
    data = _encode_rle_pairs(runs)

    ref_decoder = decoder.RattaRleX2Decoder() if highres else decoder.RattaRleDecoder()
    ref_bytes, ref_size, ref_bpp = ref_decoder.decode(
        data, w, h, all_blank=False, horizontal=horizontal
    )
    assert ref_bpp == 8
    ref_arr = np.frombuffer(ref_bytes, dtype=np.uint8).reshape((ref_size[1], ref_size[0]))

    fast_arr = fast_decode_rle(
        data, w, h, highres_grayscale=highres, all_blank=False, horizontal=horizontal
    )
    assert fast_arr.shape == ref_arr.shape
    assert np.array_equal(fast_arr, ref_arr)


def test_fast_decode_rle_all_blank_special_marker() -> None:
    # 1024 pixels = 32 x 32 -> 1 pair with SPECIAL_LENGTH_MARKER (0xFF) & all_blank=True
    data = _encode_rle_pairs([(0x62, 0xFF)])
    ref_bytes, ref_size, _ = decoder.RattaRleDecoder().decode(data, 32, 32, all_blank=True)
    ref_arr = np.frombuffer(ref_bytes, dtype=np.uint8).reshape((ref_size[1], ref_size[0]))
    fast_arr = fast_decode_rle(data, 32, 32, highres_grayscale=False, all_blank=True)
    assert np.array_equal(fast_arr, ref_arr)


def test_fast_decode_png_bg_matches_supernotelib_whitening() -> None:
    w, h = 64, 48
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([4, 4, 30, 30], fill=(120, 120, 120, 255))
    draw.line([0, 0, 63, 47], fill=(20, 160, 220, 180), width=3)

    buf = BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    # Reference supernotelib PngDecoder + _whiten_transparent
    ref_raw, ref_size, _ = decoder.PngDecoder().decode(png_bytes, w, h)
    ref_rgba = Image.frombytes("RGBA", ref_size, ref_raw)
    ref_whitened = converter.ImageConverter(None)._whiten_transparent(ref_rgba).convert("RGB")
    ref_arr = np.asarray(ref_whitened, dtype=np.uint8)

    fast_arr, is_rgb = fast_decode_png_bg(png_bytes, w, h)
    assert is_rgb is True
    assert np.array_equal(fast_arr, ref_arr)


def test_note_engine_dual_cache_and_disk_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import supernotelib

    render_calls = 0

    class _FakeNb:
        def get_total_pages(self) -> int:
            return 2

        def get_width(self) -> int:
            return 200

        def get_height(self) -> int:
            return 300

    class _CountingConverter:
        def __init__(self, notebook, palette=None) -> None:
            self.note = notebook

        def convert(self, page_number: int, visibility_overlay=None) -> Image.Image:
            nonlocal render_calls
            render_calls += 1
            return Image.new("L", (200, 300), 255)

    monkeypatch.setattr(supernotelib, "load_notebook", lambda path, policy="strict": _FakeNb())
    monkeypatch.setattr(converter, "ImageConverter", _CountingConverter)

    note_file = tmp_path / "Planner.note"
    note_file.write_bytes(b"fake-note")
    cache_dir = tmp_path / "render_cache"

    engine = NoteEngine(render_cache_dir=cache_dir)

    # 1. Requesting thumbnail populates BOTH thumbnail and full-res memory + disk cache!
    thumb_bytes = engine.render_page_png(note_file, 0, thumb_width=100)
    assert thumb_bytes.startswith(b"\x89PNG")
    assert render_calls == 1

    # 2. Requesting full-res page 0 immediately hits memory cache (0 extra convert calls!)
    full_bytes = engine.render_page_png(note_file, 0)
    assert full_bytes.startswith(b"\x89PNG")
    assert render_calls == 1

    # 3. A fresh NoteEngine instance pointing at the same disk cache serves page 0 from disk (0 convert calls!)
    engine2 = NoteEngine(render_cache_dir=cache_dir)
    full_bytes_2 = engine2.render_page_png(note_file, 0)
    assert full_bytes_2 == full_bytes
    assert render_calls == 1
