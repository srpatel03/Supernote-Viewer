"""Tests for 100% local AI text extraction, summarization, caching, and clean shutdown."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import Image

from app import ai_service
from app.config import ConfigManager
from app.note_engine import NoteEngine
from app.server import create_app


def test_validate_local_endpoint_allows_loopback_and_blocks_remote() -> None:
    assert ai_service.validate_local_endpoint("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    assert ai_service.validate_local_endpoint("http://localhost:1234") == "http://localhost:1234"
    assert ai_service.validate_local_endpoint("http://[::1]:11434") == "http://[::1]:11434"

    for bad in [
        "https://api.openai.com/v1",
        "http://192.168.1.50:11434",
        "http://example.com:11434",
        "file:///etc/passwd",
        "",
    ]:
        with pytest.raises(ValueError):
            ai_service.validate_local_endpoint(bad)


def test_parse_page_scope_and_vision_classification() -> None:
    assert ai_service.parse_page_scope("current", 2, 10) == [2]
    assert ai_service.parse_page_scope("all", 0, 4) == [0, 1, 2, 3]
    assert ai_service.parse_page_scope("range", 0, 10, "1-2, 4, 2, 7-8") == [0, 1, 3, 6, 7]

    with pytest.raises(ValueError):
        ai_service.parse_page_scope("range", 0, 5, "1-9")
    with pytest.raises(ValueError):
        ai_service.parse_page_scope("range", 0, 5, "")

    assert ai_service.is_vision_model("qwen2.5vl:7b") is True
    assert ai_service.is_vision_model("gemma3:4b") is True
    assert ai_service.is_vision_model("llama3.2-vision:11b") is True
    assert ai_service.is_vision_model("llama3.1:8b") is False


def _poll_until_done(client, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(f"/api/ai/jobs/{job_id}")
        assert r.status_code == 200
        job = r.get_json()
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish in time")


def test_ai_extract_summarize_cache_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import supernotelib
    from supernotelib import converter

    # Synthetic non-RTR handwritten notebook (2 pages)
    class _FakePage:
        def get_pageid(self): return "P0"
        def get_orientation(self): return "1000"
        def is_layer_supported(self): return False
        def get_style(self): return "style_white"
        def get_recogn_status(self): return 0
        def get_content(self): return b"ink"

    class _FakeNb:
        def get_total_pages(self): return 2
        def get_width(self): return 300
        def get_height(self): return 400
        def get_fileid(self): return "F1"
        def get_signature(self): return "SN_FILE_VER_20230015"
        def is_realtime_recognition(self): return False
        def supports_highres_grayscale(self): return True
        def get_page(self, i): return _FakePage()
        def get_titles(self): return []
        def get_keywords(self): return []
        def get_links(self): return []

    class _FakeImgConv:
        def __init__(self, nb, palette=None): self.note = nb
        def convert(self, page_number, visibility_overlay=None):
            return Image.new("L", (300, 400), 255)

    class _FakeTxtConv:
        def __init__(self, nb, palette=None): self.note = nb
        def convert(self, page_number): return None

    monkeypatch.setattr(supernotelib, "load_notebook", lambda path, policy="strict": _FakeNb())
    monkeypatch.setattr(converter, "ImageConverter", _FakeImgConv)
    monkeypatch.setattr(converter, "TextConverter", _FakeTxtConv)

    llm_calls: list[dict] = []

    def _fake_http_json(url: str, method: str = "GET", payload=None, timeout: float = 2.0):
        ai_service.validate_local_endpoint(url)
        if url.endswith("/api/tags"):
            return {"models": [{"name": "qwen2.5vl:7b", "size": 5_000_000_000}]}
        if url.endswith("/v1/models"):
            raise ConnectionRefusedError("no lm studio")
        if url.endswith("/api/chat"):
            llm_calls.append({"url": url, "payload": payload})
            msgs = payload["messages"]
            if any("images" in m for m in msgs):
                return {"message": {"content": "Handwritten note: Buy milk and finish Q4 plan."}}
            return {"message": {"content": "## Overview\n- Buy milk\n- Finish Q4 plan"}}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(ai_service, "_http_json", _fake_http_json)

    proj = tmp_path / "proj"
    proj.mkdir()
    notes_dir = tmp_path / "Notes"
    notes_dir.mkdir()
    note_file = notes_dir / "Handwritten.note"
    note_file.write_bytes(b"note-bytes")

    shutdown_called = False

    def _on_shutdown() -> None:
        nonlocal shutdown_called
        shutdown_called = True

    cfg = ConfigManager(proj)
    cfg.add_saved_folder(str(notes_dir))
    app = create_app(
        project_root=proj,
        config_mgr=cfg,
        note_engine=NoteEngine(render_cache_dir=cfg.cache_root / "renders"),
        shutdown_callback=_on_shutdown,
    )
    client = app.test_client()

    # 1. Status detects local Ollama model
    r_st = client.get("/api/ai/status")
    assert r_st.status_code == 200
    st = r_st.get_json()
    assert st["status"] == "ready"
    assert st["models"][0]["name"] == "qwen2.5vl:7b"

    # 2. Reject remote endpoint in /api/ai/config
    r_bad_cfg = client.post(
        "/api/ai/config",
        json={"backend": "ollama", "endpoint": "https://api.openai.com"},
    )
    assert r_bad_cfg.status_code == 400

    # 3. Extract page 0 -> calls local vision LLM once & caches to .cache/ai/
    r_ext = client.post(
        "/api/ai/extract",
        json={"path": str(note_file), "scope": "current", "current_page": 0},
    )
    assert r_ext.status_code == 202
    job1 = _poll_until_done(client, r_ext.get_json()["job_id"])
    assert job1["status"] == "done"
    assert "Buy milk" in job1["result"]["combined_markdown"]
    assert len(llm_calls) == 1

    # Check /api/ai/extracted returns cached page 0
    r_cached_ocr = client.get(f"/api/ai/extracted?path={note_file}&page=0")
    assert r_cached_ocr.status_code == 200
    assert "Buy milk" in r_cached_ocr.get_json()["text"]

    # Re-run extract without force_refresh -> 0 new LLM calls
    r_ext2 = client.post(
        "/api/ai/extract",
        json={"path": str(note_file), "scope": "current", "current_page": 0},
    )
    job2 = _poll_until_done(client, r_ext2.get_json()["job_id"])
    assert job2["result"]["cache_hits"] == 1
    assert len(llm_calls) == 1

    # 4. Summarize pages 1-2 -> page 0 uses cached OCR, page 1 auto-runs Vision OCR, then summarizes!
    r_sum = client.post(
        "/api/ai/summarize",
        json={
            "path": str(note_file),
            "scope": "range",
            "page_range": "1-2",
            "style": "action_items",
        },
    )
    assert r_sum.status_code == 202
    sum_job = _poll_until_done(client, r_sum.get_json()["job_id"])
    assert sum_job["status"] == "done"
    assert "Finish Q4 plan" in sum_job["result"]["summary"]
    assert sum_job["result"]["used_vision_pages"] == [1]
    assert len(llm_calls) == 3  # +1 vision OCR for page 1, +1 summary call

    # Re-run same summary -> 0 new LLM calls (summary disk cache hit)
    r_sum2 = client.post(
        "/api/ai/summarize",
        json={
            "path": str(note_file),
            "scope": "range",
            "page_range": "1-2",
            "style": "action_items",
        },
    )
    sum_job2 = _poll_until_done(client, r_sum2.get_json()["job_id"])
    assert sum_job2["result"]["cached"] is True
    assert len(llm_calls) == 3

    # 5. Shutdown endpoint triggers callback
    r_shut = client.post("/api/system/shutdown")
    assert r_shut.status_code == 200
    assert r_shut.get_json()["status"] == "shutting_down"
    deadline = time.monotonic() + 2.0
    while not shutdown_called and time.monotonic() < deadline:
        time.sleep(0.05)
    assert shutdown_called is True


def test_cloud_fallback_secrets_isolation_and_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import supernotelib
    from supernotelib import converter

    # 1. Verify .gitignore explicitly excludes secrets.local.json
    gitignore_text = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    assert "secrets.local.json" in gitignore_text
    assert "config.local.json" in gitignore_text

    # 2. Verify validate_cloud_endpoint enforces https://
    assert ai_service.validate_cloud_endpoint("https://api.example.com/v1/") == "https://api.example.com/v1"
    with pytest.raises(ValueError):
        ai_service.validate_cloud_endpoint("http://api.example.com/v1")

    class _FakePage:
        def get_pageid(self): return "P0"
        def get_orientation(self): return "1000"
        def is_layer_supported(self): return False
        def get_style(self): return "style_white"
        def get_recogn_status(self): return 0
        def get_content(self): return b"ink"

    class _FakeNb:
        def get_total_pages(self): return 1
        def get_width(self): return 200
        def get_height(self): return 300
        def get_fileid(self): return "F1"
        def get_signature(self): return "SN_FILE_VER_20230015"
        def is_realtime_recognition(self): return False
        def supports_highres_grayscale(self): return True
        def get_page(self, i): return _FakePage()
        def get_titles(self): return []
        def get_keywords(self): return []
        def get_links(self): return []

    class _FakeImgConv:
        def __init__(self, nb, palette=None): self.note = nb
        def convert(self, page_number, visibility_overlay=None):
            return Image.new("L", (200, 300), 255)

    class _FakeTxtConv:
        def __init__(self, nb, palette=None): self.note = nb
        def convert(self, page_number): return None

    monkeypatch.setattr(supernotelib, "load_notebook", lambda path, policy="strict": _FakeNb())
    monkeypatch.setattr(converter, "ImageConverter", _FakeImgConv)
    monkeypatch.setattr(converter, "TextConverter", _FakeTxtConv)

    cloud_calls: list[dict] = []

    def _fake_http_request(
        url: str, method: str = "GET", payload=None, headers=None, timeout: float = 2.0
    ):
        # Local Ollama/LM Studio are offline
        if "127.0.0.1" in url or "localhost" in url:
            raise ConnectionRefusedError("local ai offline")
        cloud_calls.append({"url": url, "headers": headers or {}, "payload": payload})
        if "generativelanguage.googleapis.com" in url:
            if method == "GET" and url.endswith("/models"):
                return {
                    "models": [
                        {
                            "name": "models/gemini-embedding-001",
                            "supportedGenerationMethods": ["embedContent"],
                        },
                        {
                            "name": "models/gemini-4-carbon",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                        {
                            "name": "models/gemini-4-neon",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                    ]
                }
            if any(
                "inline_data" in part
                for c in payload.get("contents", [])
                for part in c.get("parts", [])
            ):
                return {"candidates": [{"content": {"parts": [{"text": "Cloud OCR: Gemini reading notes"}]}}]}
            return {"candidates": [{"content": {"parts": [{"text": "## Gemini Summary\n- Notes extracted"}]}}]}
        if "api.openai.com" in url:
            return {"choices": [{"message": {"content": "OpenAI response"}}]}
        if "api.anthropic.com" in url:
            return {"content": [{"type": "text", "text": "Anthropic response"}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(ai_service, "_http_json_request", _fake_http_request)

    proj = tmp_path / "proj"
    proj.mkdir()
    notes_dir = tmp_path / "Notes"
    notes_dir.mkdir()
    note_file = notes_dir / "CloudFallback.note"
    note_file.write_bytes(b"note-bytes")

    cfg = ConfigManager(proj)
    cfg.add_saved_folder(str(notes_dir))
    app = create_app(
        project_root=proj,
        config_mgr=cfg,
        note_engine=NoteEngine(render_cache_dir=cfg.cache_root / "renders"),
    )
    client = app.test_client()

    secret_val = "AIzaSyTestSecretKey1234567890"
    # Save ONLY provider + API key (no hardcoded cloud_model!)
    r_save = client.post(
        "/api/ai/config",
        json={
            "provider_mode": "local_or_cloud",
            "cloud_provider": "gemini",
            "api_key": secret_val,
        },
    )
    assert r_save.status_code == 200
    st = r_save.get_json()["status"]
    assert st["status"] == "ready"
    assert st["using_cloud"] is True
    assert st["resolved_cloud_model"] == "gemini-4-neon"
    assert "gemini-4-carbon" in st["cloud_models"]
    assert st["api_keys"]["gemini"]["has_key"] is True
    assert st["api_keys"]["gemini"]["hint"] == "AIza...7890"

    # Raw secret must NEVER appear in /api/config, /api/ai/status, or config.local.json
    assert secret_val not in r_save.get_data(as_text=True)
    assert secret_val not in client.get("/api/config").get_data(as_text=True)
    assert secret_val not in client.get("/api/ai/status").get_data(as_text=True)
    assert secret_val not in (proj / "config.local.json").read_text(encoding="utf-8")
    secrets_json = json.loads((proj / "secrets.local.json").read_text(encoding="utf-8"))
    assert secrets_json["api_keys"]["gemini"] == secret_val

    # Summarize falls back to Cloud Gemini (extracts via Gemini vision, then summarizes)
    r_sum = client.post(
        "/api/ai/summarize",
        json={"path": str(note_file), "scope": "current", "current_page": 0},
    )
    assert r_sum.status_code == 202
    job = _poll_until_done(client, r_sum.get_json()["job_id"])
    assert job["status"] == "done"
    assert job["result"]["using_cloud"] is True
    assert job["result"]["model"] == "gemini-4-neon"
    assert "Gemini Summary" in job["result"]["summary"]
    post_calls = [c for c in cloud_calls if "generateContent" in c["url"]]
    assert len(post_calls) == 2
    assert "models/gemini-4-neon:generateContent" in post_calls[0]["url"]
    assert post_calls[0]["headers"]["x-goog-api-key"] == secret_val

    # Delete API key cleanly
    r_del = client.delete("/api/ai/key/gemini")
    assert r_del.status_code == 200
    st_after = r_del.get_json()["status"]
    assert st_after["api_keys"]["gemini"]["has_key"] is False
    assert st_after["status"] == "offline"


def test_dynamic_cloud_model_discovery_across_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    ai_service.clear_cloud_model_cache()

    def _fake_req(url: str, method: str = "GET", payload=None, headers=None, timeout: float = 2.0):
        if "api.openai.com/v1/models" in url:
            return {
                "data": [
                    {"id": "text-embedding-3-large", "created": 9999},
                    {"id": "gpt-6.1-terra", "created": 1000},
                    {"id": "gpt-6.2-sol", "created": 2000},
                ]
            }
        if "api.anthropic.com/v1/models" in url:
            return {
                "data": [
                    {"id": "claude-opus-5-5"},
                    {"id": "claude-sonnet-5-5"},
                    {"id": "claude-haiku-5-5"},
                ]
            }
        if "api.x.ai/v1/models" in url:
            return {"data": [{"id": "grok-4", "created": 3000}]}
        if "api.mistral.ai/v1/models" in url:
            return {"data": [{"id": "pixtral-large-latest", "created": 2500}]}
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(ai_service, "_http_json_request", _fake_req)

    oa_models = ai_service.discover_cloud_models("openai", "sk-test", force_refresh=True)
    assert oa_models == ["gpt-6.2-sol", "gpt-6.1-terra"]
    assert ai_service.select_best_cloud_model("openai", oa_models) == "gpt-6.2-sol"

    ant_models = ai_service.discover_cloud_models("anthropic", "sk-ant-test", force_refresh=True)
    assert ant_models[0] == "claude-sonnet-5-5"

    xai_models = ai_service.discover_cloud_models("xai", "xai-test", force_refresh=True)
    assert xai_models == ["grok-4"]

    mis_models = ai_service.discover_cloud_models("mistral", "mis-test", force_refresh=True)
    assert ai_service.select_best_cloud_model("mistral", mis_models, require_vision=True) == "pixtral-large-latest"
