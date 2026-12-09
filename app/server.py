"""Flask REST API and static frontend server for Supernote Viewer."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

from flask import Flask, Response, jsonify, request, send_from_directory

from app import __version__, ai_service, folder_picker, mtp_windows
from app.config import ConfigManager
from app.note_engine import NoteEngine, parse_layer_spec
from app.sources import (
    PathAccessError,
    build_local_tree,
    save_uploaded_note,
    validate_folder_path,
    validate_note_path,
)


def create_app(
    project_root: Path | None = None,
    config_mgr: ConfigManager | None = None,
    note_engine: NoteEngine | None = None,
    lan_mode: bool = False,
    shutdown_callback: Callable[[], None] | None = None,
) -> Flask:
    """Create and configure the Supernote Viewer Flask application."""
    root = Path(project_root or Path(__file__).resolve().parent.parent).resolve()
    static_dir = Path(__file__).resolve().parent / "static"

    cfg = config_mgr or ConfigManager(root)
    engine = note_engine or NoteEngine(render_cache_dir=cfg.cache_root / "renders")
    ai_jobs = ai_service.AIJobManager()

    app = Flask(__name__, static_folder=str(static_dir), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 256 * 1024 * 1024  # 256 MB max .note upload

    def _error(message: str, status: int = 400) -> tuple[Response, int]:
        return jsonify({"error": message}), status

    def _resolve_note(raw_path: str | None) -> Path:
        return validate_note_path(raw_path or "", cfg.get_allowed_roots())

    @app.errorhandler(PathAccessError)
    def _handle_access_error(exc: PathAccessError):
        return _error(str(exc), 403)

    @app.errorhandler(FileNotFoundError)
    def _handle_not_found(exc: FileNotFoundError):
        return _error(str(exc), 404)

    @app.errorhandler(ValueError)
    def _handle_value_error(exc: ValueError):
        return _error(str(exc), 400)

    @app.errorhandler(IndexError)
    def _handle_index_error(exc: IndexError):
        return _error(str(exc), 404)

    @app.get("/")
    def index():
        return send_from_directory(static_dir, "index.html")

    @app.get("/api/health")
    def health():
        import supernotelib

        return jsonify(
            {
                "status": "ok",
                "version": __version__,
                "supernotelib_version": getattr(supernotelib, "__version__", "unknown"),
                "lan_mode": lan_mode,
            }
        )

    @app.get("/api/config")
    def get_config():
        return jsonify(cfg.get_config())

    @app.post("/api/config/preferences")
    def update_preferences():
        payload = request.get_json(silent=True) or {}
        prefs = cfg.update_preferences(payload)
        return jsonify({"preferences": prefs})

    @app.post("/api/sources/folders")
    def add_folder():
        payload = request.get_json(silent=True) or {}
        raw_path = (payload.get("path") or "").strip()
        name = payload.get("name")
        if not raw_path:
            return _error("Folder path is required.", 400)
        entry = cfg.add_saved_folder(raw_path, name=name)
        if payload.get("activate", True):
            cfg.set_active_source("local", entry["path"], entry["name"])
        return jsonify({"folder": entry, "config": cfg.get_config()})

    @app.delete("/api/sources/folders/<folder_id>")
    def remove_folder(folder_id: str):
        removed = cfg.remove_saved_folder(folder_id)
        if not removed:
            return _error("Folder not found.", 404)
        return jsonify({"removed": True, "config": cfg.get_config()})

    @app.post("/api/sources/pick-folder")
    def pick_folder():
        payload = request.get_json(silent=True) or {}
        initial_dir = payload.get("initial_dir")
        try:
            chosen = folder_picker.pick_local_folder(initial_dir=initial_dir)
        except RuntimeError as exc:
            return _error(str(exc), 500)
        if not chosen:
            return jsonify({"cancelled": True, "folder": None})
        entry = cfg.add_saved_folder(chosen)
        cfg.set_active_source("local", entry["path"], entry["name"])
        return jsonify({"cancelled": False, "folder": entry, "config": cfg.get_config()})

    @app.get("/api/sources/local/tree")
    def local_tree():
        raw_path = request.args.get("path", "")
        folder = validate_folder_path(raw_path, cfg.get_allowed_roots())
        cfg.set_active_source("local", str(folder), folder.name or str(folder))
        tree = build_local_tree(folder)
        return jsonify(tree)

    @app.get("/api/mtp/devices")
    def mtp_devices():
        try:
            devices = mtp_windows.list_mtp_devices()
        except mtp_windows.MTPError as exc:
            return _error(str(exc), 500)
        return jsonify({"devices": devices})

    @app.get("/api/mtp/browse")
    def mtp_browse():
        device = (request.args.get("device") or "").strip()
        if not device:
            return _error("Query parameter 'device' is required.", 400)
        subpath_raw = request.args.get("subpath")
        auto_note = request.args.get("auto_note") == "1"

        subpath: list[str] = []
        if subpath_raw:
            try:
                parsed = json.loads(subpath_raw)
                if isinstance(parsed, list):
                    subpath = [str(s) for s in parsed if s]
            except json.JSONDecodeError:
                return _error("Invalid 'subpath' JSON list.", 400)
        elif auto_note:
            subpath = mtp_windows.find_note_root(device)

        try:
            listing = mtp_windows.list_mtp_folder(device, subpath)
        except mtp_windows.MTPError as exc:
            return _error(str(exc), 500)
        return jsonify(listing)

    @app.post("/api/mtp/open")
    def mtp_open():
        payload = request.get_json(silent=True) or {}
        device = (payload.get("device") or "").strip()
        subpath = payload.get("subpath") or []
        force_refresh = bool(payload.get("force_refresh", False))
        if not device or not isinstance(subpath, list) or not subpath:
            return _error("'device' and non-empty 'subpath' are required.", 400)
        try:
            cached_path = mtp_windows.fetch_mtp_file(
                device,
                [str(s) for s in subpath],
                cfg.mtp_cache_dir,
                force_refresh=force_refresh,
            )
        except mtp_windows.MTPError as exc:
            return _error(str(exc), 500)

        cfg.set_active_source("mtp", device, device)
        cfg.record_recent_note("mtp", str(cached_path), cached_path.name)
        return jsonify(
            {
                "cached_path": str(cached_path),
                "name": cached_path.name,
                "device": device,
                "subpath": subpath,
            }
        )

    @app.post("/api/uploads")
    def upload_note():
        if "file" not in request.files:
            return _error("Missing 'file' form field.", 400)
        saved = save_uploaded_note(request.files["file"], cfg.uploads_dir)
        cfg.record_recent_note("uploads", saved["path"], saved["name"])
        return jsonify(saved)

    @app.get("/api/notes/info")
    def note_info():
        note_path = _resolve_note(request.args.get("path"))
        info = engine.get_notebook_info(note_path)
        source_type = request.args.get("source_type") or "local"
        cfg.record_recent_note(source_type, str(note_path), note_path.name)
        return jsonify(info)

    @app.get("/api/notes/page")
    def note_page():
        note_path = _resolve_note(request.args.get("path"))
        try:
            page_idx = int(request.args.get("page", "0"))
        except ValueError:
            return _error("Invalid 'page' parameter.", 400)

        layers_spec = request.args.get("layers", "")
        layer_vis = parse_layer_spec(layers_spec)
        thumb_raw = request.args.get("thumb")
        thumb_width: int | None = None
        if thumb_raw:
            try:
                thumb_width = max(40, min(800, int(thumb_raw)))
            except ValueError:
                return _error("Invalid 'thumb' parameter.", 400)

        png_bytes = engine.render_page_png(
            note_path,
            page_idx,
            layer_visibility=layer_vis or None,
            thumb_width=thumb_width,
        )
        etag = engine.get_file_etag(note_path, f"p{page_idx}-{layers_spec}-{thumb_width or 0}")
        resp = Response(png_bytes, mimetype="image/png")
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, max-age=60"
        return resp

    @app.get("/api/notes/title-preview")
    def title_preview():
        note_path = _resolve_note(request.args.get("path"))
        try:
            title_idx = int(request.args.get("title_index", "0"))
        except ValueError:
            return _error("Invalid 'title_index' parameter.", 400)

        png_bytes = engine.render_title_preview_png(note_path, title_idx)
        resp = Response(png_bytes, mimetype="image/png")
        resp.headers["Cache-Control"] = "private, max-age=120"
        return resp

    @app.get("/api/notes/text")
    def note_text():
        note_path = _resolve_note(request.args.get("path"))
        if request.args.get("all") == "1":
            pages = engine.get_all_text(note_path)
            return jsonify({"pages": pages})
        try:
            page_idx = int(request.args.get("page", "0"))
        except ValueError:
            return _error("Invalid 'page' parameter.", 400)
        text = engine.get_page_text(note_path, page_idx)
        return jsonify({"page": page_idx, "text": text or ""})

    @app.get("/api/notes/search")
    def note_search():
        note_path = _resolve_note(request.args.get("path"))
        q = request.args.get("q", "")
        matches = engine.search_notebook(note_path, q)
        return jsonify({"query": q, "matches": matches})

    @app.get("/api/search")
    def folder_search():
        raw_folder = request.args.get("folder", "")
        q = request.args.get("q", "")
        folder = validate_folder_path(raw_folder, cfg.get_allowed_roots())
        matches = engine.search_folder(folder, q)
        return jsonify({"folder": str(folder), "query": q, "matches": matches})

    @app.get("/api/notes/export/png")
    def export_png():
        note_path = _resolve_note(request.args.get("path"))
        try:
            page_idx = int(request.args.get("page", "0"))
        except ValueError:
            return _error("Invalid 'page' parameter.", 400)
        layer_vis = parse_layer_spec(request.args.get("layers", ""))
        png_bytes = engine.render_page_png(
            note_path,
            page_idx,
            layer_visibility=layer_vis or None,
            thumb_width=None,
        )
        filename = f"{note_path.stem}_page_{page_idx + 1}.png"
        resp = Response(png_bytes, mimetype="image/png")
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp

    @app.get("/api/notes/export/pdf")
    def export_pdf():
        note_path = _resolve_note(request.args.get("path"))
        pdf_bytes = engine.export_notebook_pdf(note_path)
        filename = f"{note_path.stem}.pdf"
        resp = Response(pdf_bytes, mimetype="application/pdf")
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return resp

    @app.get("/api/ai/status")
    def ai_status():
        force_refresh = request.args.get("refresh") == "1"
        return jsonify(ai_service.get_ai_status(cfg, force_refresh=force_refresh))

    @app.post("/api/ai/config")
    def ai_config_update():
        payload = dict(request.get_json(silent=True) or {})
        if "endpoint" in payload:
            payload["endpoint"] = ai_service.validate_local_endpoint(str(payload["endpoint"]))
        cloud_provider = str(
            payload.get("cloud_provider") or cfg.get_ai_config().get("cloud_provider", "gemini")
        )
        if cloud_provider == "openai_custom" and payload.get("cloud_endpoint"):
            payload["cloud_endpoint"] = ai_service.validate_cloud_endpoint(
                str(payload["cloud_endpoint"])
            )

        updated = cfg.update_ai_config(payload)
        if payload.get("clear_api_key"):
            cfg.clear_api_key(updated["cloud_provider"])
            ai_service.clear_cloud_model_cache()
        elif isinstance(payload.get("api_key"), str) and payload["api_key"].strip():
            cfg.set_api_key(updated["cloud_provider"], payload["api_key"])
            ai_service.clear_cloud_model_cache()

        return jsonify({"ai": updated, "status": ai_service.get_ai_status(cfg)})

    @app.delete("/api/ai/key/<provider>")
    def ai_key_delete(provider: str):
        cfg.clear_api_key(provider)
        ai_service.clear_cloud_model_cache()
        return jsonify({"cleared": True, "status": ai_service.get_ai_status(cfg)})

    @app.get("/api/ai/preview")
    def ai_preview():
        note_path = _resolve_note(request.args.get("path"))
        return jsonify(ai_service.summarize_notebook_stub(engine, note_path, cfg))

    @app.get("/api/ai/extracted")
    def ai_extracted():
        note_path = _resolve_note(request.args.get("path"))
        if request.args.get("all") == "1":
            info = engine.get_notebook_info(note_path)
            pages = []
            for p_idx in range(info["total_pages"]):
                rec = ai_service.get_cached_page_ocr(cfg.ai_cache_dir, note_path, p_idx)
                if rec:
                    pages.append(rec)
            return jsonify({"pages": pages})
        try:
            page_idx = int(request.args.get("page", "0"))
        except ValueError:
            return _error("Invalid 'page' parameter.", 400)
        rec = ai_service.get_cached_page_ocr(cfg.ai_cache_dir, note_path, page_idx)
        return jsonify(
            rec or {"page": page_idx, "text": "", "model": "", "updated_at": ""}
        )

    @app.post("/api/ai/extract")
    def ai_extract_start():
        payload = request.get_json(silent=True) or {}
        note_path = _resolve_note(payload.get("path"))
        info = engine.get_notebook_info(note_path)
        pages = ai_service.parse_page_scope(
            scope=str(payload.get("scope", "current")),
            current_page=int(payload.get("current_page", 0)),
            total_pages=int(info["total_pages"]),
            page_range_str=str(payload.get("page_range", "")),
        )
        model = str(payload.get("model") or "").strip()
        force_refresh = bool(payload.get("force_refresh", False))

        job = ai_jobs.start_job(
            "extract",
            lambda prog, cancel: ai_service.extract_pages(
                engine=engine,
                config_mgr=cfg,
                path=note_path,
                pages=pages,
                model=model,
                force_refresh=force_refresh,
                progress_cb=prog,
                cancel_event=cancel,
            ),
        )
        return jsonify(job), 202

    @app.post("/api/ai/summarize")
    def ai_summarize_start():
        payload = request.get_json(silent=True) or {}
        note_path = _resolve_note(payload.get("path"))
        info = engine.get_notebook_info(note_path)
        pages = ai_service.parse_page_scope(
            scope=str(payload.get("scope", "current")),
            current_page=int(payload.get("current_page", 0)),
            total_pages=int(info["total_pages"]),
            page_range_str=str(payload.get("page_range", "")),
        )
        style = str(payload.get("style") or "key_points")
        custom_prompt = str(payload.get("custom_prompt") or "")
        text_model = str(payload.get("text_model") or "").strip()
        vision_model = str(payload.get("vision_model") or "").strip()
        force_refresh = bool(payload.get("force_refresh", False))

        job = ai_jobs.start_job(
            "summarize",
            lambda prog, cancel: ai_service.summarize_pages(
                engine=engine,
                config_mgr=cfg,
                path=note_path,
                pages=pages,
                style=style,
                custom_prompt=custom_prompt,
                text_model=text_model,
                vision_model=vision_model,
                force_refresh=force_refresh,
                progress_cb=prog,
                cancel_event=cancel,
            ),
        )
        return jsonify(job), 202

    @app.get("/api/ai/jobs/<job_id>")
    def ai_job_status(job_id: str):
        job = ai_jobs.get_job(job_id)
        if job is None:
            return _error("AI job not found.", 404)
        return jsonify(job)

    @app.post("/api/ai/jobs/<job_id>/cancel")
    def ai_job_cancel(job_id: str):
        job = ai_jobs.cancel_job(job_id)
        if job is None:
            return _error("AI job not found.", 404)
        return jsonify(job)

    @app.post("/api/system/shutdown")
    def system_shutdown():
        if shutdown_callback is not None:
            threading.Timer(0.25, shutdown_callback).start()
        return jsonify({"status": "shutting_down"})

    return app
