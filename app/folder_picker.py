"""Native Windows Explorer folder picker executed in an isolated subprocess."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


_PICKER_SCRIPT = r"""
import os
import sys
import tkinter as tk
from tkinter import filedialog

initial = os.environ.get("SN_PICKER_INITIAL") or None
root = tk.Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass
root.update()
selected = filedialog.askdirectory(
    parent=root,
    title="Select Supernote Notes Folder",
    initialdir=initial,
    mustexist=True,
)
root.destroy()
if selected:
    sys.stdout.write(selected)
"""


def pick_local_folder(initial_dir: str | None = None, timeout: int = 180) -> str | None:
    """Open a native Windows folder selection dialog and return the chosen path or None."""
    env = os.environ.copy()
    if initial_dir and Path(initial_dir).is_dir():
        env["SN_PICKER_INITIAL"] = str(Path(initial_dir).resolve())
    else:
        env.pop("SN_PICKER_INITIAL", None)

    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PICKER_SCRIPT],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Failed to launch folder picker: {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        raise RuntimeError(f"Folder picker failed: {err or 'unknown error'}")

    chosen = (proc.stdout or "").strip()
    if not chosen:
        return None
    return str(Path(chosen).resolve())
