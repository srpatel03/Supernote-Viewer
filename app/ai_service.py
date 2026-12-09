"""100% Local AI Handwriting Text Extraction and Summarization service."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from app.config import ConfigManager
from app.note_engine import NoteEngine


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_VISION_MODEL_RE = re.compile(
    r"(?:^|[-_/:.\d])(vl|vision|gemma3|llava|minicpm-v|moondream|bakllava|pixtral|"
    r"mistral-small3\.1|granite3\.2-vision|internvl|smolvlm|ocr)(?:$|[-_/:.\d])",
    re.IGNORECASE,
)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OPENAI_LOCAL_URL = "http://127.0.0.1:1234"
MAX_JOB_HISTORY = 40
MAX_SUMMARY_CHUNK_CHARS = 24000
CLOUD_MODEL_CACHE_TTL = 600.0  # 10 minutes

_NON_CHAT_MODEL_RE = re.compile(
    r"(?:embedding|embed|whisper|tts|dall-e|moderation|sora|transcribe|"
    r"realtime|audio|babbage|davinci|aqa|imagen|veo|robotics|computer-use|rerank)",
    re.IGNORECASE,
)

# Provider registry: NO hardcoded versioned model strings — models are discovered live via the user's API key.
CLOUD_PROVIDERS: dict[str, dict[str, str]] = {
    "gemini": {
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
    },
    "openai": {
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
    },
    "anthropic": {
        "name": "Anthropic Claude",
        "base_url": "https://api.anthropic.com/v1",
    },
    "xai": {
        "name": "xAI (Grok)",
        "base_url": "https://api.x.ai/v1",
    },
    "mistral": {
        "name": "Mistral AI",
        "base_url": "https://api.mistral.ai/v1",
    },
    "openrouter": {
        "name": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
    },
    "openai_custom": {
        "name": "Custom OpenAI-Compatible (HTTPS)",
        "base_url": "",
    },
}

_cloud_cache_lock = threading.RLock()
_cloud_models_cache: dict[tuple[str, str, str], tuple[float, list[str]]] = {}

_EXTRACTION_SYSTEM_PROMPT = (
    "You are an accurate handwriting transcription (OCR) assistant. "
    "Transcribe all handwritten and printed text visible on this notebook page faithfully. "
    "Preserve headings, bullet lists, numbered lists, checkboxes as [ ] or [x], dates, and simple tables. "
    "Output ONLY the transcribed text in clean Markdown with no commentary or preamble. "
    "If a word is truly illegible, write [illegible]."
)

_SUMMARY_PROMPTS: dict[str, str] = {
    "key_points": (
        "Summarize the following notebook notes clearly in Markdown with:\n"
        "1. **Overview** (2-3 sentences)\n"
        "2. **Key Takeaways** (concise bullet points)\n"
        "3. **Topics & Details** (grouped by theme if applicable)\n"
        "Be accurate to the source notes and do not invent information."
    ),
    "action_items": (
        "Extract all tasks, decisions, and follow-ups from the following notebook notes in Markdown:\n"
        "1. **Action Items / To-Dos** (as `- [ ] ...` checklist items, noting owners/dates if mentioned)\n"
        "2. **Decisions Made**\n"
        "3. **Open Questions / Follow-Ups**"
    ),
    "detailed": (
        "Create well-structured, thorough study/meeting notes in Markdown preserving key facts, "
        "definitions, dates, formulas/lists, and conclusions from these notebook pages."
    ),
}


class LocalAIError(RuntimeError):
    """Raised when a local AI backend operation fails."""


class JobCancelledError(LocalAIError):
    """Raised when a user cancels an active AI job."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_local_endpoint(url: str) -> str:
    """Ensure the AI endpoint strictly targets local loopback (never online/remote)."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("AI endpoint URL is required.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("Only http:// or https:// local endpoints are allowed.")
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOCAL_HOSTS:
        raise ValueError(
            "Only local loopback AI endpoints (127.0.0.1 / localhost / ::1) are permitted — "
            "online/remote endpoints are blocked to keep your notes private."
        )
    return raw.rstrip("/")


def validate_cloud_endpoint(url: str) -> str:
    """Validate a custom external AI endpoint (must use HTTPS)."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Custom cloud endpoint URL is required.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("Custom cloud endpoints must use https:// with a valid hostname.")
    return raw.rstrip("/")


def is_vision_model(model_name: str) -> bool:
    """Return True if model_name appears to support multimodal vision/OCR input."""
    return bool(_VISION_MODEL_RE.search(model_name or ""))


def parse_page_scope(
    scope: str,
    current_page: int,
    total_pages: int,
    page_range_str: str = "",
) -> list[int]:
    """Resolve user page scope ('current', 'range', 'all') into sorted 0-based indices."""
    if total_pages <= 0:
        return []
    norm_scope = (scope or "current").strip().lower()
    if norm_scope == "current":
        if current_page < 0 or current_page >= total_pages:
            raise ValueError(f"Page {current_page + 1} is out of range (1..{total_pages}).")
        return [current_page]
    if norm_scope == "all":
        return list(range(total_pages))
    if norm_scope == "range":
        raw = (page_range_str or "").strip()
        if not raw:
            raise ValueError("Please enter a page range (for example: 1-5, 8).")
        pages: set[int] = set()
        for part in raw.split(","):
            token = part.strip()
            if not token:
                continue
            if "-" in token:
                bounds = token.split("-", 1)
                try:
                    start = int(bounds[0].strip())
                    end = int(bounds[1].strip())
                except ValueError as exc:
                    raise ValueError(f"Invalid page range segment: '{token}'") from exc
                if start < 1 or end < start or end > total_pages:
                    raise ValueError(
                        f"Page range '{token}' is out of bounds (1..{total_pages})."
                    )
                pages.update(range(start - 1, end))
            else:
                try:
                    num = int(token)
                except ValueError as exc:
                    raise ValueError(f"Invalid page number: '{token}'") from exc
                if num < 1 or num > total_pages:
                    raise ValueError(f"Page {num} is out of bounds (1..{total_pages}).")
                pages.add(num - 1)
        if not pages:
            raise ValueError("No valid pages specified in range.")
        return sorted(pages)
    raise ValueError(f"Unknown page scope: '{scope}'")


def _http_json_request(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 2.0,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {}


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 2.0,
) -> Any:
    validate_local_endpoint(url)
    return _http_json_request(url, method=method, payload=payload, timeout=timeout)


def _probe_ollama(endpoint: str) -> list[dict[str, Any]] | None:
    try:
        data = _http_json(f"{endpoint}/api/tags", timeout=1.5)
    except Exception:
        return None
    models: list[dict[str, Any]] = []
    for item in data.get("models") or []:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        models.append(
            {
                "name": name,
                "is_vision": is_vision_model(name),
                "size_bytes": int(item.get("size") or 0),
            }
        )
    return models


def _openai_v1_base(endpoint: str) -> str:
    base = endpoint.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def _probe_openai_local(endpoint: str) -> list[dict[str, Any]] | None:
    try:
        data = _http_json(f"{_openai_v1_base(endpoint)}/models", timeout=1.5)
    except Exception:
        return None
    models: list[dict[str, Any]] = []
    for item in data.get("data") or []:
        name = str(item.get("id") or "").strip()
        if not name:
            continue
        models.append(
            {
                "name": name,
                "is_vision": is_vision_model(name),
                "size_bytes": 0,
            }
        )
    return models


def _is_ollama_installed() -> bool:
    if shutil.which("ollama"):
        return True
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app and (Path(local_app) / "Programs" / "Ollama" / "ollama.exe").is_file():
        return True
    return (Path.home() / ".ollama").is_dir()


def clear_cloud_model_cache() -> None:
    """Clear the cached list of live-discovered cloud models."""
    with _cloud_cache_lock:
        _cloud_models_cache.clear()


def _rank_gemini_model(model_id: str) -> tuple[int, int, int, str]:
    low = model_id.lower()
    # Prefer balanced/fast production tiers over experimental/lite
    tier = 0
    if "neon" in low or "flash-latest" in low:
        tier = 5
    elif "flash" in low and "lite" not in low:
        tier = 4
    elif "pro-latest" in low or "carbon" in low or "pro" in low:
        tier = 3
    elif "hydrogen" in low:
        tier = 2
    elif "lite" not in low:
        tier = 1
    if "exp" in low or "preview" in low:
        tier -= 1

    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", low)
    major = int(m.group(1)) if m else 0
    minor = int(m.group(2)) if (m and m.group(2)) else 0
    return (major, minor, tier, low)


def discover_cloud_models(
    provider: str,
    api_key: str,
    custom_endpoint: str = "",
    force_refresh: bool = False,
    timeout: float = 6.0,
) -> list[str]:
    """Query the cloud provider's live Models API using the user's API key."""
    if not api_key:
        return []
    if provider not in CLOUD_PROVIDERS:
        raise LocalAIError(f"Unsupported cloud provider: {provider}")

    clean_custom = (
        validate_cloud_endpoint(custom_endpoint)
        if provider == "openai_custom" and custom_endpoint
        else ""
    )
    key_sig = hashlib.sha1(api_key.encode("utf-8")).hexdigest()[:10]
    cache_key = (provider, key_sig, clean_custom)

    if not force_refresh:
        with _cloud_cache_lock:
            cached = _cloud_models_cache.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < CLOUD_MODEL_CACHE_TTL:
                return list(cached[1])

    models: list[str] = []
    if provider == "gemini":
        url = f"{CLOUD_PROVIDERS['gemini']['base_url']}/models"
        try:
            resp = _http_json_request(
                url,
                method="GET",
                headers={"x-goog-api-key": api_key},
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(
                f"Gemini key check failed ({exc.code}): {detail[:200] or exc.reason}"
            ) from exc
        except Exception as exc:
            raise LocalAIError(f"Could not reach Gemini API: {type(exc).__name__}") from exc

        raw_models = resp.get("models") or []
        candidates: list[str] = []
        for item in raw_models:
            methods = item.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            mid = str(item.get("name") or "").removeprefix("models/").strip()
            if not mid or _NON_CHAT_MODEL_RE.search(mid):
                continue
            candidates.append(mid)
        candidates.sort(key=_rank_gemini_model, reverse=True)
        models = candidates

    elif provider == "anthropic":
        url = f"{CLOUD_PROVIDERS['anthropic']['base_url']}/models?limit=100"
        try:
            resp = _http_json_request(
                url,
                method="GET",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(
                f"Anthropic key check failed ({exc.code}): {detail[:200] or exc.reason}"
            ) from exc
        except Exception as exc:
            raise LocalAIError(f"Could not reach Anthropic API: {type(exc).__name__}") from exc

        ids = [
            str(item.get("id") or "").strip()
            for item in (resp.get("data") or [])
            if str(item.get("id") or "").strip()
        ]
        # Prefer sonnet balanced tier near the top if present, preserving newest-first order
        sonnets = [i for i in ids if "sonnet" in i.lower()]
        others = [i for i in ids if "sonnet" not in i.lower()]
        models = sonnets + others

    else:
        if provider == "openai_custom":
            if not clean_custom:
                return []
            v1_base = _openai_v1_base(clean_custom)
        else:
            v1_base = CLOUD_PROVIDERS[provider]["base_url"]

        try:
            resp = _http_json_request(
                f"{v1_base}/models",
                method="GET",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(
                f"{CLOUD_PROVIDERS[provider]['name']} key check failed ({exc.code}): {detail[:200] or exc.reason}"
            ) from exc
        except Exception as exc:
            raise LocalAIError(
                f"Could not reach {CLOUD_PROVIDERS[provider]['name']}: {type(exc).__name__}"
            ) from exc

        items = [
            item
            for item in (resp.get("data") or [])
            if str(item.get("id") or "").strip()
            and not _NON_CHAT_MODEL_RE.search(str(item.get("id") or ""))
        ]
        if provider == "openai":
            items.sort(
                key=lambda x: (
                    1 if str(x.get("id", "")).startswith("gpt-") else 0,
                    int(x.get("created") or 0),
                ),
                reverse=True,
            )
        else:
            items.sort(key=lambda x: int(x.get("created") or 0), reverse=True)
        models = [str(item["id"]).strip() for item in items]

    with _cloud_cache_lock:
        _cloud_models_cache[cache_key] = (time.monotonic(), list(models))
    return models


def select_best_cloud_model(
    provider: str,
    discovered_models: list[str],
    require_vision: bool = False,
) -> str:
    """Choose the best available model from the live list returned by the user's API key."""
    if not discovered_models:
        return ""
    if require_vision and provider in ("openrouter", "mistral", "openai_custom"):
        for mid in discovered_models:
            if is_vision_model(mid) or "pixtral" in mid.lower():
                return mid
    return discovered_models[0]


def get_ai_status(
    config_mgr: ConfigManager | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Probe local Ollama / LM Studio endpoints and live cloud models linked to saved API keys."""
    saved_cfg = (
        config_mgr.get_ai_config()
        if config_mgr is not None
        else {
            "provider_mode": "local",
            "backend": "ollama",
            "endpoint": DEFAULT_OLLAMA_URL,
            "vision_model": "",
            "text_model": "",
            "cloud_provider": "gemini",
            "cloud_model": "",
            "cloud_endpoint": "",
        }
    )

    provider_mode = saved_cfg.get("provider_mode", "local")
    backend = saved_cfg.get("backend", "ollama")
    endpoint = saved_cfg.get("endpoint") or (
        DEFAULT_OLLAMA_URL if backend == "ollama" else DEFAULT_OPENAI_LOCAL_URL
    )
    try:
        endpoint = validate_local_endpoint(endpoint)
    except ValueError:
        endpoint = DEFAULT_OLLAMA_URL

    detected_backends: list[dict[str, Any]] = []
    ollama_models = _probe_ollama(endpoint if backend == "ollama" else DEFAULT_OLLAMA_URL)
    if ollama_models is not None:
        detected_backends.append(
            {
                "backend": "ollama",
                "endpoint": endpoint if backend == "ollama" else DEFAULT_OLLAMA_URL,
                "models": ollama_models,
            }
        )

    lm_endpoint = endpoint if backend == "openai_local" else DEFAULT_OPENAI_LOCAL_URL
    openai_models = _probe_openai_local(lm_endpoint)
    if openai_models is not None:
        detected_backends.append(
            {
                "backend": "openai_local",
                "endpoint": lm_endpoint,
                "models": openai_models,
            }
        )

    active_models: list[dict[str, Any]] = []
    local_connected = False
    if backend == "ollama" and ollama_models is not None:
        local_connected = True
        active_models = ollama_models
    elif backend == "openai_local" and openai_models is not None:
        local_connected = True
        active_models = openai_models
    elif detected_backends:
        first = detected_backends[0]
        backend = first["backend"]
        endpoint = first["endpoint"]
        active_models = first["models"]
        local_connected = True

    local_ready = bool(local_connected and active_models)
    api_key_meta = (
        config_mgr.get_api_key_metadata()
        if config_mgr is not None
        else {p: {"has_key": False, "hint": ""} for p in CLOUD_PROVIDERS}
    )
    cloud_provider = saved_cfg.get("cloud_provider", "gemini")
    if cloud_provider not in CLOUD_PROVIDERS:
        cloud_provider = "gemini"

    cloud_has_key = bool(api_key_meta.get(cloud_provider, {}).get("has_key"))
    cloud_endpoint_ok = (
        True
        if cloud_provider != "openai_custom"
        else bool(saved_cfg.get("cloud_endpoint", "").startswith("https://"))
    )

    cloud_models: list[str] = []
    cloud_discovery_error = ""
    if (
        config_mgr is not None
        and provider_mode in ("local_or_cloud", "cloud")
        and cloud_has_key
        and cloud_endpoint_ok
    ):
        raw_key = config_mgr.get_api_key(cloud_provider)
        try:
            cloud_models = discover_cloud_models(
                cloud_provider,
                raw_key,
                custom_endpoint=saved_cfg.get("cloud_endpoint", ""),
                force_refresh=force_refresh,
            )
        except LocalAIError as exc:
            cloud_discovery_error = str(exc)

    explicit_cloud_model = (saved_cfg.get("cloud_model") or "").strip()
    resolved_cloud_model = explicit_cloud_model or select_best_cloud_model(
        cloud_provider, cloud_models
    )
    cloud_ready = bool(
        cloud_has_key
        and cloud_endpoint_ok
        and not cloud_discovery_error
        and (explicit_cloud_model or cloud_models)
    )

    using_cloud = False
    if provider_mode == "cloud":
        using_cloud = True
        overall_status = "ready" if cloud_ready else "offline"
    elif provider_mode == "local_or_cloud":
        if local_ready:
            overall_status = "ready"
        elif cloud_ready:
            using_cloud = True
            overall_status = "ready"
        else:
            overall_status = "no_models" if local_connected else "offline"
    else:  # "local"
        overall_status = "ready" if local_ready else ("no_models" if local_connected else "offline")

    ollama_installed = _is_ollama_installed()
    pname = CLOUD_PROVIDERS[cloud_provider]["name"]
    if using_cloud and cloud_ready:
        active_label = (
            f"Cloud Fallback: {pname}" if provider_mode == "local_or_cloud" else f"Cloud: {pname}"
        )
        setup_hint = f"Using {pname} ({resolved_cloud_model}) with your locally saved API key."
    elif provider_mode in ("local_or_cloud", "cloud") and cloud_discovery_error:
        active_label = f"{pname}: Check API Key"
        setup_hint = cloud_discovery_error
    elif local_ready:
        active_label = f"Local: {backend}"
        setup_hint = f"Connected locally to {backend} at {endpoint}."
    elif local_connected and not active_models:
        active_label = "Local AI: No Models"
        setup_hint = (
            "Local AI server is running, but no models are installed yet. "
            "Run `ollama pull qwen2.5vl:7b` (or `ollama pull gemma3:4b`) in a terminal, "
            "or switch AI Mode to Cloud Fallback in Settings."
        )
    else:
        active_label = "AI Offline"
        setup_hint = (
            "Ollama is installed — start it (`ollama serve`) and pull a local vision model, "
            "OR open Settings, choose a provider (e.g. Google Gemini), and add your API key."
            if ollama_installed
            else "Run Ollama/LM Studio locally for offline AI, OR open Settings to choose an AI provider "
            "and save your API key locally (excluded from GitHub)."
        )

    return {
        "enabled": True,
        "local_only": provider_mode == "local",
        "provider_mode": provider_mode,
        "using_cloud": using_cloud,
        "active_label": active_label,
        "status": overall_status,
        "connected": local_connected or (using_cloud and cloud_ready),
        "local_connected": local_connected,
        "active_backend": backend,
        "endpoint": endpoint,
        "models": active_models,
        "saved_config": saved_cfg,
        "cloud_providers": CLOUD_PROVIDERS,
        "cloud_models": cloud_models,
        "resolved_cloud_model": resolved_cloud_model,
        "cloud_discovery_error": cloud_discovery_error,
        "api_keys": api_key_meta,
        "detected_backends": detected_backends,
        "ollama_installed": ollama_installed,
        "recommended_models": ["qwen2.5vl:7b", "gemma3:4b", "llama3.2-vision"],
        "setup_hint": setup_hint,
        "description": (
            "Extract handwritten text and summarize pages locally with Ollama/LM Studio, "
            "with optional Cloud API fallback using a locally stored API key."
        ),
    }


def render_page_b64(
    engine: NoteEngine,
    path: Path,
    page_idx: int,
    max_edge: int = 1600,
) -> str:
    """Render a page to PNG and downscale gently for fast local vision inference."""
    png_bytes = engine.render_page_png(path, page_idx)
    with Image.open(BytesIO(png_bytes)) as im:
        if max(im.width, im.height) > max_edge:
            scale = max_edge / float(max(im.width, im.height))
            new_size = (
                max(1, int(round(im.width * scale))),
                max(1, int(round(im.height * scale))),
            )
            im = im.resize(new_size, Image.Resampling.LANCZOS)
        if im.mode not in ("L", "RGB"):
            im = im.convert("RGB")
        buf = BytesIO()
        im.save(buf, format="PNG", compress_level=1)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def call_local_llm(
    backend: str,
    endpoint: str,
    model: str,
    messages: list[dict[str, str]],
    images_b64: list[str] | None = None,
    timeout: float = 180.0,
) -> str:
    """Invoke a strictly local Ollama or OpenAI-compatible server and return text response."""
    clean_ep = validate_local_endpoint(endpoint)
    if not model:
        raise LocalAIError("No local model selected.")

    if backend == "ollama":
        ollama_msgs: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            entry: dict[str, Any] = {"role": msg["role"], "content": msg["content"]}
            if images_b64 and idx == len(messages) - 1 and msg["role"] == "user":
                entry["images"] = images_b64
            ollama_msgs.append(entry)
        try:
            resp = _http_json(
                f"{clean_ep}/api/chat",
                method="POST",
                payload={"model": model, "messages": ollama_msgs, "stream": False},
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(f"Ollama error ({exc.code}): {detail or exc.reason}") from exc
        except Exception as exc:
            raise LocalAIError(f"Could not reach local Ollama at {clean_ep}: {exc}") from exc
        content = ((resp.get("message") or {}).get("content") or "").strip()
        return content

    if backend == "openai_local":
        oai_msgs: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            if images_b64 and idx == len(messages) - 1 and msg["role"] == "user":
                blocks: list[dict[str, Any]] = [{"type": "text", "text": msg["content"]}]
                for b64 in images_b64:
                    blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{b64}"},
                        }
                    )
                oai_msgs.append({"role": msg["role"], "content": blocks})
            else:
                oai_msgs.append({"role": msg["role"], "content": msg["content"]})

        v1_url = f"{_openai_v1_base(clean_ep)}/chat/completions"
        try:
            resp = _http_json(
                v1_url,
                method="POST",
                payload={"model": model, "messages": oai_msgs, "stream": False},
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(f"Local LLM error ({exc.code}): {detail or exc.reason}") from exc
        except Exception as exc:
            raise LocalAIError(f"Could not reach local AI server at {clean_ep}: {exc}") from exc

        choices = resp.get("choices") or []
        if not choices:
            raise LocalAIError("Local AI server returned no choices.")
        return str((choices[0].get("message") or {}).get("content") or "").strip()

    raise LocalAIError(f"Unsupported local backend: {backend}")


def call_cloud_llm(
    provider: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    images_b64: list[str] | None = None,
    custom_endpoint: str = "",
    timeout: float = 180.0,
) -> str:
    """Invoke a configured cloud AI provider (Gemini, OpenAI, Anthropic, or HTTPS OpenAI-compatible)."""
    if not api_key:
        raise LocalAIError(f"No API key saved for {provider}. Add one in AI Settings.")
    if not model:
        raise LocalAIError(f"No model configured for {provider}.")

    system_parts = [m["content"] for m in messages if m.get("role") == "system"]
    system_text = "\n\n".join(system_parts).strip()
    chat_msgs = [m for m in messages if m.get("role") != "system"]

    if provider == "gemini":
        encoded_model = urllib.parse.quote(model, safe=".:-_")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{encoded_model}:generateContent"
        contents: list[dict[str, Any]] = []
        for idx, msg in enumerate(chat_msgs):
            parts: list[dict[str, Any]] = [{"text": msg["content"]}]
            if images_b64 and idx == len(chat_msgs) - 1 and msg["role"] == "user":
                for b64 in images_b64:
                    parts.append({"inline_data": {"mime_type": "image/png", "data": b64}})
            role = "model" if msg["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": parts})
        body: dict[str, Any] = {"contents": contents}
        if system_text:
            body["system_instruction"] = {"parts": [{"text": system_text}]}
        try:
            resp = _http_json_request(
                url,
                method="POST",
                payload=body,
                headers={"x-goog-api-key": api_key},
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(f"Gemini API error ({exc.code}): {detail[:300] or exc.reason}") from exc
        except Exception as exc:
            raise LocalAIError(f"Gemini API request failed: {type(exc).__name__}") from exc

        candidates = resp.get("candidates") or []
        if not candidates:
            raise LocalAIError("Gemini API returned no candidates.")
        parts_out = ((candidates[0].get("content") or {}).get("parts")) or []
        return "".join(str(p.get("text") or "") for p in parts_out).strip()

    if provider in ("openai", "xai", "mistral", "openrouter", "openai_custom"):
        if provider == "openai_custom":
            v1_base = _openai_v1_base(validate_cloud_endpoint(custom_endpoint))
        else:
            v1_base = CLOUD_PROVIDERS[provider]["base_url"]
        oai_msgs: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            if images_b64 and idx == len(messages) - 1 and msg["role"] == "user":
                blocks: list[dict[str, Any]] = [{"type": "text", "text": msg["content"]}]
                for b64 in images_b64:
                    blocks.append(
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                    )
                oai_msgs.append({"role": msg["role"], "content": blocks})
            else:
                oai_msgs.append({"role": msg["role"], "content": msg["content"]})
        try:
            resp = _http_json_request(
                f"{v1_base}/chat/completions",
                method="POST",
                payload={"model": model, "messages": oai_msgs},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(f"OpenAI API error ({exc.code}): {detail[:300] or exc.reason}") from exc
        except Exception as exc:
            raise LocalAIError(f"Cloud OpenAI request failed: {type(exc).__name__}") from exc

        choices = resp.get("choices") or []
        if not choices:
            raise LocalAIError("Cloud OpenAI returned no choices.")
        return str((choices[0].get("message") or {}).get("content") or "").strip()

    if provider == "anthropic":
        ant_msgs: list[dict[str, Any]] = []
        for idx, msg in enumerate(chat_msgs):
            if images_b64 and idx == len(chat_msgs) - 1 and msg["role"] == "user":
                blocks_a: list[dict[str, Any]] = []
                for b64 in images_b64:
                    blocks_a.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/png", "data": b64},
                        }
                    )
                blocks_a.append({"type": "text", "text": msg["content"]})
                ant_msgs.append({"role": "user", "content": blocks_a})
            else:
                ant_msgs.append({"role": msg["role"], "content": msg["content"]})

        ant_body: dict[str, Any] = {
            "model": model,
            "max_tokens": 4096,
            "messages": ant_msgs,
        }
        if system_text:
            ant_body["system"] = system_text
        try:
            resp = _http_json_request(
                "https://api.anthropic.com/v1/messages",
                method="POST",
                payload=ant_body,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
                timeout=timeout,
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LocalAIError(f"Anthropic API error ({exc.code}): {detail[:300] or exc.reason}") from exc
        except Exception as exc:
            raise LocalAIError(f"Anthropic API request failed: {type(exc).__name__}") from exc

        content_blocks = resp.get("content") or []
        texts = [str(b.get("text") or "") for b in content_blocks if b.get("type") == "text"]
        return "\n".join(texts).strip()

    raise LocalAIError(f"Unsupported cloud provider: {provider}")


def _note_ai_cache_dir(ai_cache_root: Path, path: Path) -> Path:
    resolved = path.resolve()
    st = resolved.stat()
    raw = f"{resolved}|{st.st_mtime_ns}|{st.st_size}"
    sig = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    d = ai_cache_root / sig
    d.mkdir(parents=True, exist_ok=True)
    return d


def _model_hash(model: str) -> str:
    return hashlib.sha1((model or "default").encode("utf-8")).hexdigest()[:10]


def get_cached_page_ocr(
    ai_cache_root: Path,
    path: Path,
    page_idx: int,
    model: str | None = None,
) -> dict[str, Any] | None:
    """Return cached local AI OCR dict `{page, text, model, updated_at}` if available."""
    note_dir = _note_ai_cache_dir(ai_cache_root, path)
    if model:
        exact = note_dir / f"ocr_p{page_idx}_{_model_hash(model)}.json"
        if exact.is_file():
            try:
                return json.loads(exact.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
        return None

    candidates = sorted(
        note_dir.glob(f"ocr_p{page_idx}_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for cand in candidates:
        try:
            return json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
    return None


def get_cached_extracted_pages(ai_cache_root: Path, path: Path) -> list[int]:
    """Return sorted list of 0-based page indices that have cached local AI OCR text."""
    note_dir = _note_ai_cache_dir(ai_cache_root, path)
    pages: set[int] = set()
    for f in note_dir.glob("ocr_p*_*.json"):
        m = re.match(r"ocr_p(\d+)_", f.name)
        if m:
            pages.add(int(m.group(1)))
    return sorted(pages)


def _save_page_ocr(
    ai_cache_root: Path,
    path: Path,
    page_idx: int,
    model: str,
    text: str,
) -> dict[str, Any]:
    note_dir = _note_ai_cache_dir(ai_cache_root, path)
    record = {
        "page": page_idx,
        "text": text,
        "model": model,
        "updated_at": _utc_now_iso(),
    }
    target = note_dir / f"ocr_p{page_idx}_{_model_hash(model)}.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    tmp.replace(target)
    return record


def _resolve_runtime_target(
    config_mgr: ConfigManager,
    preferred_model: str = "",
    require_vision: bool = False,
) -> dict[str, Any]:
    """Resolve runtime target (local or cloud fallback) from saved config + live local discovery."""
    status = get_ai_status(config_mgr)
    saved_ai = config_mgr.get_ai_config()
    provider_mode = saved_ai.get("provider_mode", "local")

    local_ready = bool(status.get("local_connected") and (status.get("models") or []))
    if provider_mode in ("local", "local_or_cloud") and local_ready:
        backend = status["active_backend"]
        endpoint = validate_local_endpoint(status["endpoint"])
        models = status["models"] or []
        model_names = [m["name"] for m in models]
        chosen = ""
        if preferred_model and preferred_model in model_names:
            chosen = preferred_model
        elif require_vision:
            for m in models:
                if m.get("is_vision"):
                    chosen = m["name"]
                    break
        if not chosen:
            chosen = model_names[0]
        return {
            "is_cloud": False,
            "provider": backend,
            "endpoint": endpoint,
            "model": chosen,
            "api_key": "",
        }

    if provider_mode in ("local_or_cloud", "cloud"):
        cloud_provider = saved_ai.get("cloud_provider", "gemini")
        if cloud_provider not in CLOUD_PROVIDERS:
            cloud_provider = "gemini"
        api_key = config_mgr.get_api_key(cloud_provider)
        custom_ep = saved_ai.get("cloud_endpoint", "")
        if not api_key:
            raise LocalAIError(
                f"No local AI is running and no API key is saved for {CLOUD_PROVIDERS[cloud_provider]['name']}. "
                "Start Ollama locally or add an API key in AI Settings."
            )
        if cloud_provider == "openai_custom":
            custom_ep = validate_cloud_endpoint(custom_ep)
        cloud_model = (saved_ai.get("cloud_model") or "").strip()
        if not cloud_model:
            discovered = discover_cloud_models(
                cloud_provider, api_key, custom_endpoint=custom_ep
            )
            cloud_model = select_best_cloud_model(
                cloud_provider, discovered, require_vision=require_vision
            )
        if not cloud_model:
            raise LocalAIError(
                f"Could not auto-detect any compatible model for {CLOUD_PROVIDERS[cloud_provider]['name']}. "
                "Check your API key or specify a model in AI Settings."
            )
        return {
            "is_cloud": True,
            "provider": cloud_provider,
            "endpoint": custom_ep,
            "model": cloud_model,
            "api_key": api_key,
        }

    if not status.get("local_connected"):
        raise LocalAIError(
            "No local AI server detected. Start Ollama (`ollama serve`) or LM Studio on localhost, "
            "or enable Cloud Fallback in AI Settings."
        )
    raise LocalAIError(
        "Local AI server is running, but no models are installed. "
        "Pull a model such as `ollama pull qwen2.5vl:7b`, or enable Cloud Fallback in AI Settings."
    )


def call_llm_target(
    target: dict[str, Any],
    messages: list[dict[str, str]],
    images_b64: list[str] | None = None,
) -> str:
    """Invoke either a local or cloud LLM target."""
    if target["is_cloud"]:
        return call_cloud_llm(
            provider=target["provider"],
            api_key=target["api_key"],
            model=target["model"],
            messages=messages,
            images_b64=images_b64,
            custom_endpoint=target.get("endpoint", ""),
        )
    return call_local_llm(
        backend=target["provider"],
        endpoint=target["endpoint"],
        model=target["model"],
        messages=messages,
        images_b64=images_b64,
    )


def extract_pages(
    engine: NoteEngine,
    config_mgr: ConfigManager,
    path: Path,
    pages: list[int],
    model: str = "",
    force_refresh: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run vision OCR across selected pages (local or cloud fallback), caching to `.cache/ai/`."""
    saved_ai = config_mgr.get_ai_config()
    chosen_model = model or saved_ai.get("vision_model") or ""
    target = _resolve_runtime_target(
        config_mgr, preferred_model=chosen_model, require_vision=True
    )
    resolved_model = target["model"]
    provider_label = target["provider"]

    total = len(pages)
    results: list[dict[str, Any]] = []
    cache_hits = 0

    for idx, page_idx in enumerate(pages):
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Text extraction cancelled.")
        if progress_cb:
            mode_tag = "cloud" if target["is_cloud"] else "local"
            progress_cb(
                idx,
                total,
                f"Extracting page {page_idx + 1} ({idx + 1}/{total}) via {mode_tag} {provider_label}...",
            )

        if not force_refresh:
            cached = get_cached_page_ocr(
                config_mgr.ai_cache_dir, path, page_idx, model=resolved_model
            )
            if cached is not None:
                cache_hits += 1
                results.append(
                    {
                        "page": page_idx,
                        "text": cached.get("text", ""),
                        "model": cached.get("model", resolved_model),
                        "cached": True,
                    }
                )
                continue

        b64 = render_page_b64(engine, path, page_idx)
        extracted = call_llm_target(
            target,
            messages=[
                {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Transcribe page {page_idx + 1} of this Supernote notebook:",
                },
            ],
            images_b64=[b64],
        )
        _save_page_ocr(config_mgr.ai_cache_dir, path, page_idx, resolved_model, extracted)
        results.append(
            {
                "page": page_idx,
                "text": extracted,
                "model": resolved_model,
                "cached": False,
            }
        )

    if progress_cb:
        progress_cb(total, total, f"Extracted {total} page(s).")

    combined_md = "\n\n".join(
        f"## Page {r['page'] + 1}\n\n{r['text'] or '(No text detected)'}" for r in results
    )
    return {
        "model": resolved_model,
        "backend": provider_label,
        "using_cloud": target["is_cloud"],
        "pages": results,
        "cache_hits": cache_hits,
        "combined_markdown": combined_md,
    }


def summarize_pages(
    engine: NoteEngine,
    config_mgr: ConfigManager,
    path: Path,
    pages: list[int],
    style: str = "key_points",
    custom_prompt: str = "",
    text_model: str = "",
    vision_model: str = "",
    force_refresh: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Summarize selected pages (local or cloud fallback) using RTR text, cached OCR, or vision OCR."""
    saved_ai = config_mgr.get_ai_config()
    pref_text = text_model or saved_ai.get("text_model") or saved_ai.get("vision_model") or ""
    pref_vision = vision_model or saved_ai.get("vision_model") or pref_text

    target = _resolve_runtime_target(
        config_mgr, preferred_model=pref_text, require_vision=False
    )
    sum_model = target["model"]
    provider_label = target["provider"]

    style_key = style if style in _SUMMARY_PROMPTS else "custom"
    instruction = (
        custom_prompt.strip()
        if style_key == "custom" and custom_prompt.strip()
        else _SUMMARY_PROMPTS.get(style_key, _SUMMARY_PROMPTS["key_points"])
    )

    note_dir = _note_ai_cache_dir(config_mgr.ai_cache_dir, path)
    sum_key_raw = json.dumps(
        {
            "pages": pages,
            "style": style_key,
            "instruction": instruction,
            "model": sum_model,
        },
        sort_keys=True,
    )
    sum_hash = hashlib.sha1(sum_key_raw.encode("utf-8")).hexdigest()[:16]
    sum_cache_file = note_dir / f"sum_{sum_hash}.json"

    if not force_refresh and sum_cache_file.is_file():
        try:
            cached = json.loads(sum_cache_file.read_text(encoding="utf-8"))
            if progress_cb:
                progress_cb(len(pages), len(pages), "Loaded cached local summary.")
            cached["cached"] = True
            return cached
        except (OSError, json.JSONDecodeError):
            pass

    page_texts: list[tuple[int, str, str]] = []  # (page_idx, text, source)
    used_vision_pages: list[int] = []
    total_steps = len(pages) + 1

    for idx, page_idx in enumerate(pages):
        if cancel_event and cancel_event.is_set():
            raise JobCancelledError("Summarization cancelled.")
        if progress_cb:
            progress_cb(idx, total_steps, f"Preparing text for page {page_idx + 1}...")

        # 1. Embedded Supernote RTR text
        rtr_txt = (engine.get_page_text(path, page_idx) or "").strip()
        if rtr_txt:
            page_texts.append((page_idx, rtr_txt, "rtr"))
            continue

        # 2. Cached local AI OCR
        cached_ocr = get_cached_page_ocr(config_mgr.ai_cache_dir, path, page_idx)
        if cached_ocr and (cached_ocr.get("text") or "").strip():
            page_texts.append((page_idx, cached_ocr["text"].strip(), "cached_ai_ocr"))
            continue

        # 3. Extract with a vision model (local or cloud fallback)
        if progress_cb:
            progress_cb(
                idx,
                total_steps,
                f"Reading handwriting on page {page_idx + 1} via vision AI...",
            )
        vis_target = _resolve_runtime_target(
            config_mgr, preferred_model=pref_vision, require_vision=True
        )
        vis_model = vis_target["model"]
        b64 = render_page_b64(engine, path, page_idx)
        ocr_txt = call_llm_target(
            vis_target,
            messages=[
                {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
                {"role": "user", "content": f"Transcribe page {page_idx + 1}:"},
            ],
            images_b64=[b64],
        )
        _save_page_ocr(config_mgr.ai_cache_dir, path, page_idx, vis_model, ocr_txt)
        used_vision_pages.append(page_idx)
        page_texts.append((page_idx, ocr_txt.strip(), "vision_ocr"))

    if cancel_event and cancel_event.is_set():
        raise JobCancelledError("Summarization cancelled.")

    if progress_cb:
        progress_cb(len(pages), total_steps, f"Generating summary with {sum_model}...")

    combined_sections = [
        f"--- Page {p + 1} ---\n{txt or '(Blank or no text)'}" for p, txt, _ in page_texts
    ]
    full_corpus = "\n\n".join(combined_sections)

    if len(full_corpus) <= MAX_SUMMARY_CHUNK_CHARS:
        summary_md = call_llm_target(
            target,
            messages=[
                {
                    "role": "system",
                    "content": "You summarize handwritten Supernote notebook pages accurately in Markdown.",
                },
                {
                    "role": "user",
                    "content": f"{instruction}\n\nNotebook content:\n\n{full_corpus}",
                },
            ],
        )
    else:
        # Chunked map-reduce for long multi-page notebooks
        chunks: list[str] = []
        current_buf: list[str] = []
        current_len = 0
        for sec in combined_sections:
            if current_len + len(sec) > MAX_SUMMARY_CHUNK_CHARS and current_buf:
                chunks.append("\n\n".join(current_buf))
                current_buf = [sec]
                current_len = len(sec)
            else:
                current_buf.append(sec)
                current_len += len(sec)
        if current_buf:
            chunks.append("\n\n".join(current_buf))

        partials: list[str] = []
        for c_idx, chunk_txt in enumerate(chunks):
            if cancel_event and cancel_event.is_set():
                raise JobCancelledError("Summarization cancelled.")
            if progress_cb:
                progress_cb(
                    len(pages),
                    total_steps,
                    f"Summarizing section {c_idx + 1}/{len(chunks)} with {sum_model}...",
                )
            part = call_llm_target(
                target,
                messages=[
                    {
                        "role": "system",
                        "content": "Summarize this section of notebook pages concisely, preserving facts and action items.",
                    },
                    {"role": "user", "content": chunk_txt},
                ],
            )
            partials.append(f"### Section {c_idx + 1}\n{part}")

        summary_md = call_llm_target(
            target,
            messages=[
                {
                    "role": "system",
                    "content": "Combine the following section summaries into one cohesive final summary in Markdown.",
                },
                {
                    "role": "user",
                    "content": f"{instruction}\n\nSection summaries:\n\n" + "\n\n".join(partials),
                },
            ],
        )

    record = {
        "summary": summary_md,
        "pages": pages,
        "style": style_key,
        "model": sum_model,
        "backend": provider_label,
        "using_cloud": target["is_cloud"],
        "used_vision_pages": used_vision_pages,
        "updated_at": _utc_now_iso(),
        "cached": False,
    }
    tmp = sum_cache_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    tmp.replace(sum_cache_file)

    if progress_cb:
        progress_cb(total_steps, total_steps, "Summary ready.")
    return record


def summarize_notebook_stub(
    engine: NoteEngine,
    path: Path,
    config_mgr: ConfigManager | None = None,
) -> dict[str, Any]:
    """Inspect a notebook's AI readiness (embedded RTR text + cached local AI OCR pages)."""
    info = engine.get_notebook_info(path)
    total_pages = info["total_pages"]
    is_rtr = info["is_realtime_recognition"]

    pages_with_text = 0
    total_chars = 0
    if is_rtr:
        for page_data in engine.get_all_text(path):
            txt = (page_data.get("text") or "").strip()
            if txt:
                pages_with_text += 1
                total_chars += len(txt)

    cached_ocr_pages = (
        get_cached_extracted_pages(config_mgr.ai_cache_dir, path)
        if config_mgr is not None
        else []
    )

    recommended_pipeline = (
        "text_llm" if (is_rtr and pages_with_text > 0) else "vision_llm"
    )
    return {
        "status": "ready",
        "ready_for_future_ai": True,
        "note_name": info["name"],
        "total_pages": total_pages,
        "is_realtime_recognition": is_rtr,
        "pages_with_recognized_text": pages_with_text,
        "recognized_char_count": total_chars,
        "cached_ocr_pages": cached_ocr_pages,
        "recommended_pipeline": recommended_pipeline,
        "message": (
            f"Detected {pages_with_text}/{total_pages} RTR pages ({total_chars} chars)."
            if recommended_pipeline == "text_llm"
            else (
                f"Handwritten note ({total_pages} pages). "
                + (
                    f"{len(cached_ocr_pages)} page(s) already have cached Local AI OCR text."
                    if cached_ocr_pages
                    else "Local Vision AI can extract handwriting text and summarize directly on your PC."
                )
            )
        ),
    }


class AIJobManager:
    """In-memory background job runner for local AI extraction and summarization."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancel_events: dict[str, threading.Event] = {}

    def start_job(
        self,
        kind: str,
        worker_fn: Callable[[Callable[[int, int, str], None], threading.Event], dict[str, Any]],
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        cancel_ev = threading.Event()
        job = {
            "job_id": job_id,
            "kind": kind,
            "status": "running",
            "current_step": 0,
            "total_steps": 1,
            "message": f"Starting {kind}...",
            "result": None,
            "error": None,
            "created_at": _utc_now_iso(),
        }
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_ev
            while len(self._jobs) > MAX_JOB_HISTORY:
                old_id, _ = self._jobs.popitem(last=False)
                self._cancel_events.pop(old_id, None)

        def _progress(cur: int, total: int, msg: str) -> None:
            with self._lock:
                j = self._jobs.get(job_id)
                if j is not None:
                    j["current_step"] = cur
                    j["total_steps"] = max(1, total)
                    j["message"] = msg

        def _runner() -> None:
            try:
                res = worker_fn(_progress, cancel_ev)
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j is not None:
                        j["status"] = "done"
                        j["result"] = res
            except JobCancelledError as exc:
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j is not None:
                        j["status"] = "cancelled"
                        j["error"] = str(exc)
            except Exception as exc:
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j is not None:
                        j["status"] = "error"
                        j["error"] = str(exc)

        thread = threading.Thread(target=_runner, name=f"ai-{kind}-{job_id}", daemon=True)
        thread.start()
        return self.get_job(job_id) or job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None else None

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            job = self._jobs.get(job_id)
            if ev is not None:
                ev.set()
            if job is not None and job["status"] == "running":
                job["message"] = "Cancelling..."
            return dict(job) if job is not None else None
