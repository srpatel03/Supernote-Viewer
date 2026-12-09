"""Local filesystem source browsing, path confinement, and .note upload handling."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from werkzeug.datastructures import FileStorage


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


class PathAccessError(PermissionError):
    """Raised when a path escapes allowed configured roots."""


def is_within_root(target: Path, root: Path) -> bool:
    """Return True if resolved target is inside or equal to resolved root."""
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def validate_note_path(raw_path: str, allowed_roots: list[Path]) -> Path:
    """Resolve raw_path and ensure it is an existing `.note` file inside allowed_roots."""
    if not raw_path or not isinstance(raw_path, str):
        raise ValueError("Missing note path.")

    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError as exc:
        raise ValueError(f"Invalid path: {raw_path}") from exc

    if not any(is_within_root(resolved, root) for root in allowed_roots):
        raise PathAccessError(
            "Access denied: file is outside registered folders and app caches."
        )

    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"Note file not found: {resolved}")

    if resolved.suffix.lower() != ".note":
        raise ValueError("Only .note files are supported.")

    return resolved


def validate_folder_path(raw_path: str, allowed_roots: list[Path]) -> Path:
    """Resolve raw_path and ensure it is an existing directory inside allowed_roots."""
    if not raw_path or not isinstance(raw_path, str):
        raise ValueError("Missing folder path.")

    resolved = Path(raw_path).expanduser().resolve()
    if not any(is_within_root(resolved, root) for root in allowed_roots):
        raise PathAccessError(
            "Access denied: folder is outside registered folders."
        )
    if not resolved.exists() or not resolved.is_dir():
        raise FileNotFoundError(f"Folder not found: {resolved}")
    return resolved


def build_local_tree(root_path: Path) -> dict[str, Any]:
    """Recursively build a folder tree containing `.note` files under root_path."""
    root = root_path.resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Folder not found: {root}")

    def _walk(current: Path) -> dict[str, Any]:
        subfolders: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        total_notes = 0

        try:
            entries = list(os.scandir(current))
        except OSError:
            entries = []

        dirs = [e for e in entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
        note_entries = [
            e
            for e in entries
            if e.is_file(follow_symlinks=False) and e.name.lower().endswith(".note")
        ]

        dirs.sort(key=lambda e: e.name.lower())
        note_entries.sort(key=lambda e: e.name.lower())

        for d in dirs:
            child = _walk(Path(d.path))
            if child["note_count"] > 0:
                subfolders.append(child)
                total_notes += child["note_count"]

        for f in note_entries:
            try:
                st = f.stat()
                size_bytes = st.st_size
                modified_ts = st.st_mtime
            except OSError:
                size_bytes = 0
                modified_ts = 0.0
            full_p = Path(f.path).resolve()
            rel_p = full_p.relative_to(root).as_posix()
            files.append(
                {
                    "name": f.name,
                    "rel_path": rel_p,
                    "full_path": str(full_p),
                    "size_bytes": size_bytes,
                    "modified_ts": modified_ts,
                }
            )
            total_notes += 1

        rel_dir = "." if current == root else current.relative_to(root).as_posix()
        return {
            "name": root.name or str(root) if current == root else current.name,
            "rel_path": rel_dir,
            "full_path": str(current),
            "note_count": total_notes,
            "folders": subfolders,
            "files": files,
        }

    return _walk(root)


def iter_note_files(root_path: Path) -> list[Path]:
    """Return sorted list of all `.note` files under root_path."""
    root = root_path.resolve()
    results: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            if fname.lower().endswith(".note"):
                results.append(Path(dirpath) / fname)
    return results


def save_uploaded_note(file_storage: FileStorage, uploads_dir: Path) -> dict[str, Any]:
    """Validate and save an uploaded `.note` file into uploads_dir."""
    orig_name = Path(file_storage.filename or "").name
    if not orig_name or not orig_name.lower().endswith(".note"):
        raise ValueError("Please upload a valid .note file.")

    sanitized = _SAFE_NAME_RE.sub("_", orig_name).strip()
    if not sanitized.lower().endswith(".note"):
        sanitized = f"{sanitized}.note"

    uploads_dir.mkdir(parents=True, exist_ok=True)
    data = file_storage.read()
    if not data:
        raise ValueError("Uploaded file is empty.")

    digest = hashlib.sha256(data).hexdigest()[:10]
    target_dir = uploads_dir / digest
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = (target_dir / sanitized).resolve()
    dest.write_bytes(data)

    return {
        "name": sanitized,
        "path": str(dest),
        "size_bytes": len(data),
    }
