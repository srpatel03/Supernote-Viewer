"""Per-machine configuration and cache management for Supernote Viewer."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_PREFERENCES: dict[str, Any] = {
    "theme": "dark",
    "paper_mode": "normal",
    "view_mode": "single",
    "default_zoom": "fit-width",
}

DEFAULT_AI_CONFIG: dict[str, Any] = {
    "provider_mode": "local",  # "local" | "local_or_cloud" | "cloud"
    "backend": "ollama",
    "endpoint": "http://127.0.0.1:11434",
    "vision_model": "",
    "text_model": "",
    "cloud_provider": "gemini",
    "cloud_model": "",  # Empty = Auto-detect best model linked to the API key
    "cloud_endpoint": "",
}

ALLOWED_CLOUD_PROVIDERS = {
    "gemini",
    "openai",
    "anthropic",
    "xai",
    "mistral",
    "openrouter",
    "openai_custom",
}

MAX_RECENT_NOTES = 20


def _mask_secret(value: str) -> str:
    val = (value or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "*" * len(val)
    return f"{val[:4]}...{val[-4:]}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _folder_id(resolved_path: str) -> str:
    return hashlib.sha1(resolved_path.lower().encode("utf-8")).hexdigest()[:12]


class ConfigManager:
    """Thread-safe reader/writer for `config.local.json` and cache directories."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root).resolve()
        self.config_path = self.project_root / "config.local.json"
        self.secrets_path = self.project_root / "secrets.local.json"
        self.cache_root = self.project_root / ".cache"
        self.mtp_cache_dir = self.cache_root / "mtp"
        self.uploads_dir = self.cache_root / "uploads"
        self.ai_cache_dir = self.cache_root / "ai"
        self._lock = threading.RLock()

        self.mtp_cache_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.ai_cache_dir.mkdir(parents=True, exist_ok=True)
        self._data = self._load_or_init()

    def _default_config(self) -> dict[str, Any]:
        return {
            "saved_folders": [],
            "active_source": None,
            "recent_notes": [],
            "preferences": copy.deepcopy(DEFAULT_PREFERENCES),
            "ai": copy.deepcopy(DEFAULT_AI_CONFIG),
        }

    def _load_or_init(self) -> dict[str, Any]:
        with self._lock:
            if not self.config_path.exists():
                data = self._default_config()
                self._write_locked(data)
                return data
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raw = {}
            except (OSError, json.JSONDecodeError):
                raw = {}

            data = self._default_config()
            if isinstance(raw.get("saved_folders"), list):
                data["saved_folders"] = raw["saved_folders"]
            if isinstance(raw.get("active_source"), dict) or raw.get("active_source") is None:
                data["active_source"] = raw.get("active_source")
            if isinstance(raw.get("recent_notes"), list):
                data["recent_notes"] = raw["recent_notes"][:MAX_RECENT_NOTES]
            if isinstance(raw.get("preferences"), dict):
                prefs = copy.deepcopy(DEFAULT_PREFERENCES)
                for key in DEFAULT_PREFERENCES:
                    if key in raw["preferences"]:
                        prefs[key] = raw["preferences"][key]
                data["preferences"] = prefs
            if isinstance(raw.get("ai"), dict):
                ai_cfg = copy.deepcopy(DEFAULT_AI_CONFIG)
                for key in DEFAULT_AI_CONFIG:
                    if key in raw["ai"] and isinstance(raw["ai"][key], str):
                        ai_cfg[key] = raw["ai"][key]
                data["ai"] = ai_cfg
            return data

    def _write_locked(self, data: dict[str, Any]) -> None:
        tmp_path = self.config_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp_path.replace(self.config_path)

    def get_config(self) -> dict[str, Any]:
        """Return a deep copy of the current configuration."""
        with self._lock:
            return copy.deepcopy(self._data)

    def get_allowed_roots(self) -> list[Path]:
        """Return all filesystem roots permitted for note reads."""
        with self._lock:
            roots = [self.mtp_cache_dir.resolve(), self.uploads_dir.resolve()]
            for folder in self._data["saved_folders"]:
                p = folder.get("path")
                if p:
                    try:
                        roots.append(Path(p).resolve())
                    except OSError:
                        continue
            return roots

    def add_saved_folder(self, folder_path: str, name: str | None = None) -> dict[str, Any]:
        """Register a local folder in saved_folders (idempotent) and return its entry."""
        resolved = Path(folder_path).expanduser().resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise ValueError(f"Folder does not exist or is not a directory: {folder_path}")

        resolved_str = str(resolved)
        fid = _folder_id(resolved_str)
        display_name = (name or "").strip() or resolved.name or resolved_str

        with self._lock:
            for existing in self._data["saved_folders"]:
                if existing.get("id") == fid or existing.get("path", "").lower() == resolved_str.lower():
                    if name and name.strip():
                        existing["name"] = display_name
                    self._write_locked(self._data)
                    return copy.deepcopy(existing)

            entry = {
                "id": fid,
                "name": display_name,
                "path": resolved_str,
                "added_at": _utc_now_iso(),
            }
            self._data["saved_folders"].append(entry)
            if self._data["active_source"] is None:
                self._data["active_source"] = {
                    "type": "local",
                    "id_or_path": resolved_str,
                    "label": display_name,
                }
            self._write_locked(self._data)
            return copy.deepcopy(entry)

    def remove_saved_folder(self, folder_id: str) -> bool:
        """Remove a saved folder by ID. Returns True if removed."""
        with self._lock:
            before = len(self._data["saved_folders"])
            removed_paths = {
                f.get("path", "").lower()
                for f in self._data["saved_folders"]
                if f.get("id") == folder_id
            }
            self._data["saved_folders"] = [
                f for f in self._data["saved_folders"] if f.get("id") != folder_id
            ]
            if len(self._data["saved_folders"]) == before:
                return False

            active = self._data.get("active_source")
            if active and active.get("type") == "local":
                if active.get("id_or_path", "").lower() in removed_paths:
                    if self._data["saved_folders"]:
                        nxt = self._data["saved_folders"][0]
                        self._data["active_source"] = {
                            "type": "local",
                            "id_or_path": nxt["path"],
                            "label": nxt["name"],
                        }
                    else:
                        self._data["active_source"] = None

            self._write_locked(self._data)
            return True

    def set_active_source(self, source_type: str, id_or_path: str, label: str) -> dict[str, Any]:
        """Update the active source."""
        source = {
            "type": source_type,
            "id_or_path": id_or_path,
            "label": label,
        }
        with self._lock:
            self._data["active_source"] = source
            self._write_locked(self._data)
            return copy.deepcopy(source)

    def update_preferences(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Update UI preferences with validated values."""
        valid_options = {
            "theme": {"dark", "light"},
            "paper_mode": {"normal", "warm", "invert"},
            "view_mode": {"single", "continuous"},
            "default_zoom": {"fit-width", "fit-page", "actual"},
        }
        with self._lock:
            prefs = self._data["preferences"]
            for key, allowed in valid_options.items():
                if key in updates and updates[key] in allowed:
                    prefs[key] = updates[key]
            self._write_locked(self._data)
            return copy.deepcopy(prefs)

    def record_recent_note(self, source_type: str, path: str, name: str) -> list[dict[str, Any]]:
        """Prepend/deduplicate a note in recent_notes."""
        with self._lock:
            filtered = [
                item
                for item in self._data["recent_notes"]
                if item.get("path", "").lower() != path.lower()
            ]
            filtered.insert(
                0,
                {
                    "source_type": source_type,
                    "path": path,
                    "name": name,
                    "opened_at": _utc_now_iso(),
                },
            )
            self._data["recent_notes"] = filtered[:MAX_RECENT_NOTES]
            self._write_locked(self._data)
            return copy.deepcopy(self._data["recent_notes"])

    def get_ai_config(self) -> dict[str, Any]:
        """Return a copy of the saved local AI configuration."""
        with self._lock:
            return copy.deepcopy(self._data["ai"])

    def update_ai_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate and persist AI configuration updates (never stores API keys here)."""
        with self._lock:
            ai_cfg = self._data["ai"]
            if "provider_mode" in updates and updates["provider_mode"] in {
                "local",
                "local_or_cloud",
                "cloud",
            }:
                ai_cfg["provider_mode"] = updates["provider_mode"]
            if "backend" in updates and updates["backend"] in {"ollama", "openai_local"}:
                ai_cfg["backend"] = updates["backend"]
            if "endpoint" in updates and isinstance(updates["endpoint"], str):
                ai_cfg["endpoint"] = updates["endpoint"].strip()
            if "vision_model" in updates and isinstance(updates["vision_model"], str):
                ai_cfg["vision_model"] = updates["vision_model"].strip()
            if "text_model" in updates and isinstance(updates["text_model"], str):
                ai_cfg["text_model"] = updates["text_model"].strip()
            if "cloud_provider" in updates and updates["cloud_provider"] in ALLOWED_CLOUD_PROVIDERS:
                ai_cfg["cloud_provider"] = updates["cloud_provider"]
            if "cloud_model" in updates and isinstance(updates["cloud_model"], str):
                ai_cfg["cloud_model"] = updates["cloud_model"].strip()
            if "cloud_endpoint" in updates and isinstance(updates["cloud_endpoint"], str):
                ai_cfg["cloud_endpoint"] = updates["cloud_endpoint"].strip()
            self._write_locked(self._data)
            return copy.deepcopy(ai_cfg)

    def _load_secrets_locked(self) -> dict[str, dict[str, str]]:
        if not self.secrets_path.exists():
            return {"api_keys": {}}
        try:
            raw = json.loads(self.secrets_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("api_keys"), dict):
                return {
                    "api_keys": {
                        str(k): str(v)
                        for k, v in raw["api_keys"].items()
                        if k in ALLOWED_CLOUD_PROVIDERS and isinstance(v, str) and v.strip()
                    }
                }
        except (OSError, json.JSONDecodeError):
            pass
        return {"api_keys": {}}

    def _write_secrets_locked(self, secrets: dict[str, dict[str, str]]) -> None:
        tmp_path = self.secrets_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(secrets, indent=2), encoding="utf-8")
        tmp_path.replace(self.secrets_path)

    def set_api_key(self, provider: str, api_key: str) -> None:
        """Store an API key locally in gitignored `secrets.local.json`."""
        if provider not in ALLOWED_CLOUD_PROVIDERS:
            raise ValueError(f"Unsupported cloud provider: {provider}")
        cleaned = (api_key or "").strip()
        with self._lock:
            secrets = self._load_secrets_locked()
            if cleaned:
                secrets["api_keys"][provider] = cleaned
            else:
                secrets["api_keys"].pop(provider, None)
            self._write_secrets_locked(secrets)

    def clear_api_key(self, provider: str) -> None:
        """Delete a stored API key from `secrets.local.json`."""
        self.set_api_key(provider, "")

    def get_api_key(self, provider: str) -> str:
        """Return the raw API key for backend requests (never expose to frontend)."""
        if provider not in ALLOWED_CLOUD_PROVIDERS:
            return ""
        with self._lock:
            secrets = self._load_secrets_locked()
            return secrets["api_keys"].get(provider, "")

    def get_api_key_metadata(self) -> dict[str, dict[str, Any]]:
        """Return safe masked hints indicating which cloud providers have a saved key."""
        with self._lock:
            secrets = self._load_secrets_locked()
            api_keys = secrets["api_keys"]
            return {
                provider: {
                    "has_key": bool(api_keys.get(provider)),
                    "hint": _mask_secret(api_keys.get(provider, "")),
                }
                for provider in sorted(ALLOWED_CLOUD_PROVIDERS)
            }
