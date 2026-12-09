"""End-to-end API tests using synthetic supernotelib Notebook/Converter objects."""

from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from supernotelib import fileformat

from app.config import ConfigManager
from app.note_engine import NoteEngine
from app.server import create_app


class _FakeLayer:
    def __init__(self, name: str, content: bytes | None = b"layer-bytes") -> None:
        self._name = name
        self._content = content

    def get_name(self) -> str:
        return self._name

    def get_content(self) -> bytes | None:
        return self._content


class _FakePage:
    def __init__(self, idx: int, page_id: str, width: int, height: int) -> None:
        self.idx = idx
        self._page_id = page_id
        self._width = width
        self._height = height
        self._layers = [
            _FakeLayer("MAINLAYER", b"ink"),
            _FakeLayer("LAYER1", b"highlight"),
            _FakeLayer("BGLAYER", b"bg"),
        ]

    def get_pageid(self) -> str:
        return self._page_id

    def get_orientation(self) -> str:
        return fileformat.Page.ORIENTATION_VERTICAL

    def is_layer_supported(self) -> bool:
        return True

    def get_layer_order(self) -> list[str]:
        return ["MAINLAYER", "LAYER1", "BGLAYER"]

    def get_layers(self) -> list[_FakeLayer]:
        return self._layers

    def get_style(self) -> str:
        return "style_white"

    def get_recogn_status(self) -> int:
        return fileformat.Page.RECOGNSTATUS_DONE

    def get_content(self) -> bytes:
        return b"page"


class _FakeNotebook:
    def __init__(self) -> None:
        self._width = 400
        self._height = 600
        self._file_id = "FILE_123"
        self._pages = [
            _FakePage(0, "P0", self._width, self._height),
            _FakePage(1, "P1", self._width, self._height),
        ]
        title0 = fileformat.Title({"TITLERECTORI": "20,30,180,50", "TITLELEVEL": "1", "TITLESTYLE": "100"})
        title0.set_page_number(0)
        self._titles = [title0]

        kw0 = fileformat.Keyword({"KEYWORD": "architecture", "KEYWORDPAGE": "2", "KEYWORDRECT": "10,10,50,20", "KEYWORDRECTORI": "10,10,50,20"})
        self._keywords = [kw0]

        lnk_page = fileformat.Link(
            {
                "LINKTYPE": str(fileformat.Link.TYPE_PAGE_LINK),
                "LINKINOUT": str(fileformat.Link.DIRECTION_OUT),
                "LINKRECT": "40,100,140,40",
                "LINKTIMESTAMP": "1",
                "LINKFILE": "none",
                "LINKFILEID": "FILE_123",
                "PAGEID": "P1",
            }
        )
        lnk_page.set_page_number(0)

        web_b64 = base64.b64encode(b"https://supernote.com").decode("ascii")
        lnk_web = fileformat.Link(
            {
                "LINKTYPE": str(fileformat.Link.TYPE_WEB_LINK),
                "LINKINOUT": str(fileformat.Link.DIRECTION_OUT),
                "LINKRECT": "40,160,140,40",
                "LINKTIMESTAMP": "2",
                "LINKFILE": web_b64,
                "LINKFILEID": "none",
                "PAGEID": "none",
            }
        )
        lnk_web.set_page_number(1)
        self._links = [lnk_page, lnk_web]

    def get_total_pages(self) -> int:
        return len(self._pages)

    def get_width(self) -> int:
        return self._width

    def get_height(self) -> int:
        return self._height

    def get_fileid(self) -> str:
        return self._file_id

    def get_signature(self) -> str:
        return "SN_FILE_VER_20230015"

    def is_realtime_recognition(self) -> bool:
        return True

    def supports_highres_grayscale(self) -> bool:
        return True

    def get_page(self, idx: int) -> _FakePage:
        return self._pages[idx]

    def get_titles(self):
        return self._titles

    def get_keywords(self):
        return self._keywords

    def get_links(self):
        return self._links


class _FakeImageConverter:
    def __init__(self, notebook, palette=None) -> None:
        self.note = notebook

    def _get_layer_visibility(self, page) -> dict[str, bool]:
        return {"MAINLAYER": True, "LAYER1": True, "BGLAYER": True}

    def convert(self, page_number: int, visibility_overlay=None) -> Image.Image:
        bg = (255, 255, 255)
        if visibility_overlay and str(visibility_overlay.get("BGLAYER")).endswith("INVISIBLE"):
            bg = (240, 240, 240)
        img = Image.new("RGB", (self.note.get_width(), self.note.get_height()), bg)
        draw = ImageDraw.Draw(img)
        draw.rectangle([20, 30, 200, 80], outline=(0, 0, 0), width=2)
        if page_number == 0:
            draw.line([10, 10, 100, 100], fill=(0, 0, 255), width=3)
        return img


class _FakeTextConverter:
    def __init__(self, notebook, palette=None) -> None:
        self.note = notebook

    def convert(self, page_number: int) -> str:
        if page_number == 0:
            return "Meeting notes about Supernote Manta viewer."
        return "Follow up on local AI summarization pipeline."


@pytest.fixture()
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supernotelib
    from supernotelib import converter

    monkeypatch.setattr(supernotelib, "load_notebook", lambda path, policy="strict": _FakeNotebook())
    monkeypatch.setattr(converter, "ImageConverter", _FakeImageConverter)
    monkeypatch.setattr(converter, "TextConverter", _FakeTextConverter)

    proj = tmp_path / "proj"
    proj.mkdir()
    notes_dir = tmp_path / "Notes"
    notes_dir.mkdir()
    sample_note = notes_dir / "SampleManta.note"
    sample_note.write_bytes(b"synthetic-note-data")

    cfg = ConfigManager(proj)
    cfg.add_saved_folder(str(notes_dir))
    app = create_app(project_root=proj, config_mgr=cfg, note_engine=NoteEngine())
    return app.test_client(), notes_dir, sample_note


def test_health_config_tree_and_upload(api_client) -> None:
    client, notes_dir, _ = api_client

    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.get_json()["status"] == "ok"

    r = client.get("/api/config")
    assert r.status_code == 200
    assert len(r.get_json()["saved_folders"]) == 1

    r = client.get(f"/api/sources/local/tree?path={notes_dir}")
    assert r.status_code == 200
    tree = r.get_json()
    assert tree["note_count"] == 1
    assert tree["files"][0]["name"] == "SampleManta.note"

    # Drag-and-drop upload
    r = client.post(
        "/api/uploads",
        data={"file": (BytesIO(b"uploaded-note-bytes"), "Dropped.note")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 200
    assert r.get_json()["name"] == "Dropped.note"


def test_note_endpoints_rendering_search_export_and_ai(api_client) -> None:
    client, notes_dir, sample_note = api_client

    # Info
    r = client.get(f"/api/notes/info?path={sample_note}")
    assert r.status_code == 200
    info = r.get_json()
    assert info["total_pages"] == 2
    assert info["is_realtime_recognition"] is True
    assert len(info["titles"]) == 1
    assert info["keywords"][0]["keyword"] == "architecture"
    assert info["links"][0]["kind"] == "page"
    assert info["links"][0]["target_page"] == 1
    assert info["links"][1]["kind"] == "web"
    assert info["links"][1]["url"] == "https://supernote.com"

    # Full page + layer toggle + thumbnail
    r_page = client.get(f"/api/notes/page?path={sample_note}&page=0&layers=BGLAYER:0")
    assert r_page.status_code == 200
    assert r_page.mimetype == "image/png"
    img = Image.open(BytesIO(r_page.data))
    assert img.size == (400, 600)

    r_thumb = client.get(f"/api/notes/page?path={sample_note}&page=1&thumb=200")
    assert r_thumb.status_code == 200
    thumb_img = Image.open(BytesIO(r_thumb.data))
    assert thumb_img.width == 200

    # Title preview crop
    r_title = client.get(f"/api/notes/title-preview?path={sample_note}&title_index=0")
    assert r_title.status_code == 200
    assert r_title.mimetype == "image/png"

    # Recognized text & searches
    r_txt = client.get(f"/api/notes/text?path={sample_note}&page=0")
    assert r_txt.status_code == 200
    assert "Supernote Manta" in r_txt.get_json()["text"]

    r_search = client.get(f"/api/notes/search?path={sample_note}&q=architecture")
    assert r_search.status_code == 200
    assert any(m["source"] == "keyword" and m["page"] == 1 for m in r_search.get_json()["matches"])

    r_fsearch = client.get(f"/api/search?folder={notes_dir}&q=summarization")
    assert r_fsearch.status_code == 200
    assert len(r_fsearch.get_json()["matches"]) >= 1

    # Exports
    r_exp_png = client.get(f"/api/notes/export/png?path={sample_note}&page=0")
    assert r_exp_png.status_code == 200
    assert r_exp_png.data.startswith(b"\x89PNG")

    r_exp_pdf = client.get(f"/api/notes/export/pdf?path={sample_note}")
    assert r_exp_pdf.status_code == 200
    assert r_exp_pdf.mimetype == "application/pdf"
    assert r_exp_pdf.data.startswith(b"%PDF-")

    # AI local status & preview
    r_ai_status = client.get("/api/ai/status")
    assert r_ai_status.status_code == 200
    ai_st = r_ai_status.get_json()
    assert ai_st["local_only"] is True
    assert ai_st["status"] in {"ready", "no_models", "offline"}

    r_ai_prev = client.get(f"/api/ai/preview?path={sample_note}")
    assert r_ai_prev.status_code == 200
    prev = r_ai_prev.get_json()
    assert prev["recommended_pipeline"] == "text_llm"
    assert prev["pages_with_recognized_text"] == 2
