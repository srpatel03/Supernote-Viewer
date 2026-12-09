"""Supernote `.note` parsing, rendering, caching, text search, and export engine."""

from __future__ import annotations

import base64
import hashlib
import shutil
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

import supernotelib
from PIL import Image
from supernotelib import converter, exceptions, fileformat

from app.fast_renderer import fast_render_page
from app.sources import iter_note_files


_ORIG_IMAGE_CONVERTER = converter.ImageConverter

MAX_NOTEBOOK_CACHE = 8
MAX_PAGE_CACHE = 128
MAX_THUMB_CACHE = 500
DEFAULT_THUMB_WIDTH = 200
MAX_DISK_CACHE_BYTES = 300 * 1024 * 1024  # 300 MB


@dataclass
class _NotebookEntry:
    key: tuple[str, int, int]
    notebook: Any
    lock: threading.RLock = field(default_factory=threading.RLock)
    page_locks: dict[int, threading.RLock] = field(default_factory=dict)
    text_cache: dict[int, str | None] = field(default_factory=dict)

    def get_page_lock(self, page_idx: int) -> threading.RLock:
        with self.lock:
            plock = self.page_locks.get(page_idx)
            if plock is None:
                plock = threading.RLock()
                self.page_locks[page_idx] = plock
            return plock


def _file_signature(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))


def parse_layer_spec(layers_spec: str | None) -> dict[str, bool]:
    """Parse query string like 'MAINLAYER:1,LAYER1:0,BGLAYER:1' into a dict."""
    result: dict[str, bool] = {}
    if not layers_spec:
        return result
    for part in layers_spec.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        name, val = part.split(":", 1)
        name = name.strip()
        if not name:
            continue
        result[name] = val.strip().lower() not in ("0", "false", "no", "off")
    return result


def _build_visibility_overlay(
    layer_visibility: dict[str, bool] | None,
) -> dict[str, converter.VisibilityOverlay] | None:
    if not layer_visibility:
        return None
    overlay: dict[str, converter.VisibilityOverlay] = {}
    for name, visible in layer_visibility.items():
        overlay[name] = (
            converter.VisibilityOverlay.VISIBLE
            if visible
            else converter.VisibilityOverlay.INVISIBLE
        )
    return overlay


def _parse_xywh(raw: str | None) -> list[int] | None:
    if not raw or not isinstance(raw, str):
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        return None
    try:
        return [int(p) for p in parts]
    except ValueError:
        return None


def _safe_b64_decode(raw: str | None) -> str:
    if not raw or not isinstance(raw, str) or raw == "none":
        return ""
    try:
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception:
        return raw


def _make_snippet(text: str, query: str, radius: int = 60) -> str:
    lower = text.lower()
    idx = lower.find(query.lower())
    if idx < 0:
        return text[: radius * 2]
    start = max(0, idx - radius)
    end = min(len(text), idx + len(query) + radius)
    snippet = text[start:end].replace("\n", " ").strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."
    return snippet


class NoteEngine:
    """Thread-safe Supernote `.note` reader, renderer, and exporter."""

    def __init__(self, render_cache_dir: Path | None = None) -> None:
        self._cache_lock = threading.RLock()
        self._disk_lock = threading.RLock()
        self._notebooks: OrderedDict[tuple[str, int, int], _NotebookEntry] = OrderedDict()
        self._page_cache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self._thumb_cache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self.render_cache_dir = Path(render_cache_dir).resolve() if render_cache_dir else None
        if self.render_cache_dir is not None:
            self.render_cache_dir.mkdir(parents=True, exist_ok=True)

    def _get_entry(self, path: Path) -> _NotebookEntry:
        resolved = path.resolve()
        key = _file_signature(resolved)
        with self._cache_lock:
            entry = self._notebooks.get(key)
            if entry is not None:
                self._notebooks.move_to_end(key)
                return entry

        # Load outside the global cache lock to avoid blocking other files,
        # then insert atomically.
        try:
            nb = supernotelib.load_notebook(str(resolved), policy="strict")
        except exceptions.UnsupportedFileFormat:
            nb = supernotelib.load_notebook(str(resolved), policy="loose")

        new_entry = _NotebookEntry(key=key, notebook=nb)
        with self._cache_lock:
            existing = self._notebooks.get(key)
            if existing is not None:
                self._notebooks.move_to_end(key)
                return existing
            self._notebooks[key] = new_entry
            while len(self._notebooks) > MAX_NOTEBOOK_CACHE:
                self._notebooks.popitem(last=False)
            return new_entry

    def get_file_etag(self, path: Path, extra: str = "") -> str:
        _, mtime_ns, size = _file_signature(path)
        return f'"{mtime_ns}-{size}-{extra}"'

    def get_notebook_info(self, path: Path) -> dict[str, Any]:
        """Return full structural metadata for a `.note` file."""
        entry = self._get_entry(path)
        with entry.lock:
            nb = entry.notebook
            total_pages = int(nb.get_total_pages())
            width = int(nb.get_width())
            height = int(nb.get_height())
            file_id = nb.get_fileid()
            is_rtr = bool(nb.is_realtime_recognition())

            img_conv = converter.ImageConverter(nb)
            pages_info: list[dict[str, Any]] = []
            page_id_to_index: dict[str, int] = {}

            for idx in range(total_pages):
                page = nb.get_page(idx)
                pid = page.get_pageid()
                if pid:
                    page_id_to_index[str(pid)] = idx
                orientation = (
                    "horizontal"
                    if page.get_orientation() == fileformat.Page.ORIENTATION_HORIZONTAL
                    else "vertical"
                )
                p_width, p_height = (height, width) if orientation == "horizontal" else (width, height)

                layers_info: list[dict[str, Any]] = []
                if page.is_layer_supported():
                    try:
                        vis_map = img_conv._get_layer_visibility(page)
                    except Exception:
                        vis_map = {}
                    layer_map = {l.get_name(): l for l in page.get_layers()}
                    for lname in page.get_layer_order():
                        layer_obj = layer_map.get(lname)
                        has_content = bool(layer_obj is not None and layer_obj.get_content() is not None)
                        layers_info.append(
                            {
                                "name": lname,
                                "visible_default": bool(vis_map.get(lname, True)),
                                "has_content": has_content,
                            }
                        )
                else:
                    layers_info.append(
                        {
                            "name": "MAINLAYER",
                            "visible_default": True,
                            "has_content": page.get_content() is not None,
                        }
                    )

                pages_info.append(
                    {
                        "index": idx,
                        "page_id": pid,
                        "orientation": orientation,
                        "width": p_width,
                        "height": p_height,
                        "style": page.get_style(),
                        "recogn_status": page.get_recogn_status(),
                        "layers": layers_info,
                    }
                )

            titles_info: list[dict[str, Any]] = []
            for t_idx, title in enumerate(nb.get_titles() or []):
                meta = getattr(title, "metadata", {}) or {}
                rect = _parse_xywh(meta.get("TITLERECTORI") or meta.get("TITLERECT"))
                level_raw = meta.get("TITLELEVEL", "1")
                try:
                    level = int(level_raw)
                except (TypeError, ValueError):
                    level = 1
                titles_info.append(
                    {
                        "index": t_idx,
                        "page": int(title.get_page_number()),
                        "level": level,
                        "style": meta.get("TITLESTYLE", ""),
                        "rect": rect,
                    }
                )

            keywords_info: list[dict[str, Any]] = []
            for kw in nb.get_keywords() or []:
                kw_text = kw.get_keyword()
                if not kw_text:
                    continue
                try:
                    rect = list(kw.get_rect())
                except Exception:
                    rect = None
                keywords_info.append(
                    {
                        "keyword": kw_text,
                        "page": int(kw.get_page_number()),
                        "rect": rect,
                    }
                )

            links_info: list[dict[str, Any]] = []
            for link in nb.get_links() or []:
                if link.get_inout() == fileformat.Link.DIRECTION_IN:
                    continue
                ltype = link.get_type()
                try:
                    rect = list(link.get_rect())
                except Exception:
                    rect = None
                pnum = int(link.get_page_number())
                pw = pages_info[pnum]["width"] if 0 <= pnum < len(pages_info) else width
                ph = pages_info[pnum]["height"] if 0 <= pnum < len(pages_info) else height

                link_entry: dict[str, Any] = {
                    "page": pnum,
                    "page_width": pw,
                    "page_height": ph,
                    "rect": rect,
                    "link_type": ltype,
                }
                if ltype == fileformat.Link.TYPE_PAGE_LINK:
                    target_pid = link.get_pageid()
                    is_internal = link.get_fileid() == file_id
                    target_page = page_id_to_index.get(str(target_pid)) if is_internal and target_pid else None
                    link_entry["kind"] = "page" if is_internal else "file_page"
                    link_entry["target_page"] = target_page
                    link_entry["label"] = (
                        f"Page {target_page + 1}" if target_page is not None else "Linked Page"
                    )
                    if not is_internal:
                        link_entry["filepath"] = _safe_b64_decode(link.get_filepath())
                elif ltype == fileformat.Link.TYPE_WEB_LINK:
                    url = _safe_b64_decode(link.get_filepath())
                    link_entry["kind"] = "web"
                    link_entry["url"] = url if url.startswith(("http://", "https://")) else ""
                    link_entry["label"] = url or "Web Link"
                elif ltype == fileformat.Link.TYPE_FILE_LINK:
                    fpath = _safe_b64_decode(link.get_filepath())
                    link_entry["kind"] = "file"
                    link_entry["filepath"] = fpath
                    link_entry["label"] = Path(fpath).name if fpath else "Linked File"
                else:
                    link_entry["kind"] = "other"
                    link_entry["label"] = "Link"

                links_info.append(link_entry)

            return {
                "name": path.name,
                "path": str(path.resolve()),
                "file_id": file_id,
                "signature": nb.get_signature(),
                "total_pages": total_pages,
                "width": width,
                "height": height,
                "is_realtime_recognition": is_rtr,
                "supports_highres_grayscale": bool(nb.supports_highres_grayscale()),
                "pages": pages_info,
                "titles": titles_info,
                "keywords": keywords_info,
                "links": links_info,
            }

    def _convert_page_image(
        self,
        notebook: Any,
        page_idx: int,
        overlay: dict[str, converter.VisibilityOverlay] | None = None,
    ) -> Image.Image:
        if converter.ImageConverter is _ORIG_IMAGE_CONVERTER:
            return fast_render_page(notebook, page_idx, visibility_overlay=overlay)
        return converter.ImageConverter(notebook).convert(page_idx, visibility_overlay=overlay)

    def _disk_note_dir(self, sig: tuple[str, int, int]) -> Path | None:
        if self.render_cache_dir is None:
            return None
        raw = f"{sig[0]}|{sig[1]}|{sig[2]}"
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        return self.render_cache_dir / digest

    def _disk_read(self, sig: tuple[str, int, int], filename: str) -> bytes | None:
        note_dir = self._disk_note_dir(sig)
        if note_dir is None:
            return None
        fpath = note_dir / filename
        try:
            if fpath.is_file():
                return fpath.read_bytes()
        except OSError:
            return None
        return None

    def _disk_write(self, sig: tuple[str, int, int], filename: str, data: bytes) -> None:
        note_dir = self._disk_note_dir(sig)
        if note_dir is None:
            return
        with self._disk_lock:
            try:
                note_dir.mkdir(parents=True, exist_ok=True)
                fpath = note_dir / filename
                tmp = fpath.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(fpath)
                self._prune_disk_cache_locked()
            except OSError:
                pass

    def _prune_disk_cache_locked(self) -> None:
        if self.render_cache_dir is None or not self.render_cache_dir.exists():
            return
        try:
            dirs = [d for d in self.render_cache_dir.iterdir() if d.is_dir()]
        except OSError:
            return
        dir_sizes: list[tuple[float, int, Path]] = []
        total_size = 0
        for d in dirs:
            size = 0
            mtime = 0.0
            try:
                for f in d.iterdir():
                    if f.is_file():
                        st = f.stat()
                        size += st.st_size
                        if st.st_mtime > mtime:
                            mtime = st.st_mtime
            except OSError:
                continue
            total_size += size
            dir_sizes.append((mtime, size, d))

        if total_size <= MAX_DISK_CACHE_BYTES:
            return
        dir_sizes.sort(key=lambda item: item[0])
        for _, size, d in dir_sizes:
            if total_size <= MAX_DISK_CACHE_BYTES * 0.8:
                break
            shutil.rmtree(d, ignore_errors=True)
            total_size -= size

    @staticmethod
    def _encode_png(img: Image.Image) -> bytes:
        buf = BytesIO()
        img.save(buf, format="PNG", compress_level=1, optimize=False)
        return buf.getvalue()

    @staticmethod
    def _make_thumb_bytes(img: Image.Image, thumb_width: int) -> bytes:
        thumb_img = img
        if thumb_width > 0 and img.width > thumb_width:
            ratio = thumb_width / float(img.width)
            new_height = max(1, int(round(img.height * ratio)))
            thumb_img = img.resize((thumb_width, new_height), Image.Resampling.BILINEAR)
        buf = BytesIO()
        thumb_img.save(buf, format="PNG", compress_level=1, optimize=False)
        return buf.getvalue()

    def _store_mem_cache(
        self, cache: OrderedDict[tuple[Any, ...], bytes], max_items: int, key: tuple[Any, ...], data: bytes
    ) -> None:
        with self._cache_lock:
            cache[key] = data
            cache.move_to_end(key)
            while len(cache) > max_items:
                cache.popitem(last=False)

    def render_page_png(
        self,
        path: Path,
        page_idx: int,
        layer_visibility: dict[str, bool] | None = None,
        thumb_width: int | None = None,
    ) -> bytes:
        """Render a notebook page (or thumbnail) as PNG bytes with dual + disk caching."""
        entry = self._get_entry(path)
        layer_key = tuple(sorted((layer_visibility or {}).items()))
        is_thumb = bool(thumb_width and thumb_width > 0)
        target_cache = self._thumb_cache if is_thumb else self._page_cache
        max_items = MAX_THUMB_CACHE if is_thumb else MAX_PAGE_CACHE
        cache_key = (*entry.key, page_idx, layer_key, thumb_width or 0)

        with self._cache_lock:
            cached = target_cache.get(cache_key)
            if cached is not None:
                target_cache.move_to_end(cache_key)
                return cached

        is_default_layers = not layer_key
        disk_name = (
            f"t{page_idx}_{thumb_width}.png"
            if is_thumb and is_default_layers
            else (f"p{page_idx}.png" if not is_thumb and is_default_layers else None)
        )
        if disk_name is not None:
            disk_bytes = self._disk_read(entry.key, disk_name)
            if disk_bytes is not None:
                self._store_mem_cache(target_cache, max_items, cache_key, disk_bytes)
                return disk_bytes

        page_lock = entry.get_page_lock(page_idx)
        with page_lock:
            # Re-check cache in case a parallel request just finished it
            with self._cache_lock:
                cached = target_cache.get(cache_key)
                if cached is not None:
                    target_cache.move_to_end(cache_key)
                    return cached

            nb = entry.notebook
            total = int(nb.get_total_pages())
            if page_idx < 0 or page_idx >= total:
                raise IndexError(f"Page {page_idx} out of range (0..{total - 1}).")

            overlay = _build_visibility_overlay(layer_visibility)
            img = self._convert_page_image(nb, page_idx, overlay)

            if is_default_layers:
                # Single-decode dual population: populate BOTH full-res and 200px thumb!
                full_bytes = self._encode_png(img)
                full_key = (*entry.key, page_idx, (), 0)
                self._store_mem_cache(self._page_cache, MAX_PAGE_CACHE, full_key, full_bytes)
                self._disk_write(entry.key, f"p{page_idx}.png", full_bytes)

                t_w = thumb_width if is_thumb else DEFAULT_THUMB_WIDTH
                thumb_bytes = self._make_thumb_bytes(img, t_w)
                thumb_key = (*entry.key, page_idx, (), t_w)
                self._store_mem_cache(self._thumb_cache, MAX_THUMB_CACHE, thumb_key, thumb_bytes)
                self._disk_write(entry.key, f"t{page_idx}_{t_w}.png", thumb_bytes)

                return thumb_bytes if is_thumb else full_bytes

            if is_thumb:
                out_bytes = self._make_thumb_bytes(img, int(thumb_width))
            else:
                out_bytes = self._encode_png(img)

            self._store_mem_cache(target_cache, max_items, cache_key, out_bytes)
            return out_bytes

    def render_title_preview_png(self, path: Path, title_index: int) -> bytes:
        """Render a cropped PNG preview of a handwritten Supernote Title/Heading."""
        entry = self._get_entry(path)
        cache_key = (*entry.key, "title_preview", title_index)

        with self._cache_lock:
            cached = self._thumb_cache.get(cache_key)
            if cached is not None:
                self._thumb_cache.move_to_end(cache_key)
                return cached

        with entry.lock:
            nb = entry.notebook
            titles = nb.get_titles() or []
            if title_index < 0 or title_index >= len(titles):
                raise IndexError(f"Title index {title_index} out of range.")
            title = titles[title_index]
            page_idx = int(title.get_page_number())
            meta = getattr(title, "metadata", {}) or {}
            rect = _parse_xywh(meta.get("TITLERECTORI") or meta.get("TITLERECT"))

            img = self._convert_page_image(nb, page_idx, None)
            if rect:
                left, top, w, h = rect
                pad = 12
                x0 = max(0, left - pad)
                y0 = max(0, top - pad)
                x1 = min(img.width, left + max(1, w) + pad)
                y1 = min(img.height, top + max(1, h) + pad)
                if x1 > x0 and y1 > y0:
                    img = img.crop((x0, y0, x1, y1))

            max_w = 340
            if img.width > max_w:
                ratio = max_w / float(img.width)
                img = img.resize(
                    (max_w, max(1, int(round(img.height * ratio)))),
                    Image.Resampling.BILINEAR,
                )

            png_bytes = self._encode_png(img)

        self._store_mem_cache(self._thumb_cache, MAX_THUMB_CACHE, cache_key, png_bytes)
        return png_bytes

    def get_page_text(self, path: Path, page_idx: int) -> str | None:
        """Return recognized text for a single page if available."""
        entry = self._get_entry(path)
        with entry.lock:
            if page_idx in entry.text_cache:
                return entry.text_cache[page_idx]
            nb = entry.notebook
            total = int(nb.get_total_pages())
            if page_idx < 0 or page_idx >= total:
                raise IndexError(f"Page {page_idx} out of range.")
            text = converter.TextConverter(nb).convert(page_idx)
            entry.text_cache[page_idx] = text
            return text

    def get_all_text(self, path: Path) -> list[dict[str, Any]]:
        """Return recognized text across all pages of a notebook."""
        entry = self._get_entry(path)
        with entry.lock:
            total = int(entry.notebook.get_total_pages())
            results: list[dict[str, Any]] = []
            for idx in range(total):
                txt = self.get_page_text(path, idx)
                results.append({"page": idx, "text": txt or ""})
            return results

    def search_notebook(self, path: Path, query: str) -> list[dict[str, Any]]:
        """Case-insensitive search across recognized text and keywords inside a notebook."""
        q = (query or "").strip()
        if not q:
            return []
        q_lower = q.lower()
        entry = self._get_entry(path)
        matches: list[dict[str, Any]] = []

        with entry.lock:
            nb = entry.notebook
            for kw in nb.get_keywords() or []:
                kw_text = kw.get_keyword() or ""
                if q_lower in kw_text.lower():
                    matches.append(
                        {
                            "page": int(kw.get_page_number()),
                            "source": "keyword",
                            "snippet": kw_text,
                        }
                    )

            total = int(nb.get_total_pages())
            for idx in range(total):
                txt = self.get_page_text(path, idx)
                if txt and q_lower in txt.lower():
                    matches.append(
                        {
                            "page": idx,
                            "source": "text",
                            "snippet": _make_snippet(txt, q),
                        }
                    )
        return matches

    def search_folder(self, root_path: Path, query: str, limit: int = 50) -> list[dict[str, Any]]:
        """Search filenames, keywords, and recognized text across `.note` files in a folder."""
        q = (query or "").strip()
        if not q:
            return []
        q_lower = q.lower()
        root = root_path.resolve()
        results: list[dict[str, Any]] = []

        for note_path in iter_note_files(root):
            if len(results) >= limit:
                break
            rel_path = note_path.relative_to(root).as_posix()
            if q_lower in note_path.name.lower():
                results.append(
                    {
                        "name": note_path.name,
                        "rel_path": rel_path,
                        "full_path": str(note_path),
                        "page": 0,
                        "source": "filename",
                        "snippet": note_path.name,
                    }
                )
                if len(results) >= limit:
                    break

            try:
                note_matches = self.search_notebook(note_path, q)
            except Exception:
                continue

            for m in note_matches:
                results.append(
                    {
                        "name": note_path.name,
                        "rel_path": rel_path,
                        "full_path": str(note_path),
                        "page": m["page"],
                        "source": m["source"],
                        "snippet": m["snippet"],
                    }
                )
                if len(results) >= limit:
                    break

        return results

    def export_notebook_pdf(self, path: Path) -> bytes:
        """Render all pages in-process (Windows-safe) and export as PDF bytes."""
        entry = self._get_entry(path)
        with entry.lock:
            nb = entry.notebook
            total = int(nb.get_total_pages())
            imglist = []
            for i in range(total):
                im = self._convert_page_image(nb, i, None)
                if im.mode != "RGB":
                    im = im.convert("RGB")
                imglist.append(im)

            pdf_conv = converter.PdfConverter(nb)
            buf = BytesIO()
            pdf_conv._create_pdf(
                buf,
                imglist,
                converter.PdfConverter.ImgPageRenderer,
                True,
                True,
            )
            return buf.getvalue()
