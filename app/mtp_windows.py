"""Windows USB MTP bridge using PowerShell + Shell.Application COM."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any


_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:\\")
_SUPERNOTE_NAME_RE = re.compile(r"supernote|manta|nomad|a5x|a6x", re.IGNORECASE)


class MTPError(RuntimeError):
    """Raised when an MTP device operation fails."""


def _encode_ps_command(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _run_powershell_json(script: str, env_vars: dict[str, str] | None = None, timeout: int = 45) -> Any:
    env = os.environ.copy()
    if env_vars:
        env.update(env_vars)

    wrapped = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        f"{script}\n"
    )
    encoded = _encode_ps_command(wrapped)
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-STA",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MTPError("powershell.exe is not available on this system.") from exc
    except subprocess.TimeoutExpired as exc:
        raise MTPError(f"MTP operation timed out after {timeout}s.") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise MTPError(f"Windows MTP command failed: {err or 'unknown error'}")

    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MTPError(f"Invalid JSON from Windows MTP command: {raw[:200]}") from exc


def parse_mtp_devices_payload(payload: Any) -> list[dict[str, Any]]:
    """Normalize raw JSON from Shell.Application Namespace(17) into MTP device records."""
    if not payload:
        return []
    items = [payload] if isinstance(payload, dict) else list(payload)
    devices: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        path = str(item.get("Path") or "").strip()
        item_type = str(item.get("Type") or "").strip()
        is_folder = bool(item.get("IsFolder", False))
        if not name or not is_folder:
            continue
        # Exclude standard local/network drive letters (C:\, G:\, etc.)
        if _DRIVE_PATH_RE.match(path):
            continue
        devices.append(
            {
                "name": name,
                "path": path,
                "type": item_type or "Portable Device",
                "is_supernote": bool(_SUPERNOTE_NAME_RE.search(name)),
            }
        )
    devices.sort(key=lambda d: (not d["is_supernote"], d["name"].lower()))
    return devices


def parse_mtp_folder_payload(
    payload: Any, device_name: str, subpath: list[str]
) -> dict[str, Any]:
    """Normalize raw JSON from a Shell.Application folder listing into folders + .note files."""
    if not payload:
        entries: list[dict[str, Any]] = []
    elif isinstance(payload, dict):
        entries = [payload]
    else:
        entries = [e for e in payload if isinstance(e, dict)]

    folders: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for entry in entries:
        name = str(entry.get("Name") or "").strip()
        if not name:
            continue
        is_folder = bool(entry.get("IsFolder", False))
        child_subpath = [*subpath, name]
        if is_folder:
            folders.append(
                {
                    "name": name,
                    "subpath": child_subpath,
                }
            )
        elif name.lower().endswith(".note"):
            files.append(
                {
                    "name": name,
                    "subpath": child_subpath,
                    "size_str": str(entry.get("SizeStr") or "").strip(),
                    "modified_str": str(entry.get("ModifiedStr") or "").strip(),
                }
            )

    folders.sort(key=lambda f: f["name"].lower())
    files.sort(key=lambda f: f["name"].lower())
    return {
        "device": device_name,
        "subpath": list(subpath),
        "folders": folders,
        "files": files,
    }


def list_mtp_devices() -> list[dict[str, Any]]:
    """List connected Windows Portable/MTP devices (highlighting Supernote devices)."""
    ps = r"""
$shell = New-Object -ComObject Shell.Application
$pc = $shell.Namespace(17)
$out = @()
if ($null -ne $pc) {
    foreach ($item in $pc.Items()) {
        $out += [PSCustomObject]@{
            Name     = $item.Name
            Path     = $item.Path
            IsFolder = [bool]$item.IsFolder
            Type     = $item.Type
        }
    }
}
if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out) -Depth 3 -Compress }
"""
    payload = _run_powershell_json(ps, timeout=20)
    return parse_mtp_devices_payload(payload)


def list_mtp_folder(device_name: str, subpath: list[str] | None = None) -> dict[str, Any]:
    """Browse folders and `.note` files inside an MTP device."""
    clean_subpath = [seg for seg in (subpath or []) if seg]
    ps = r"""
$deviceName = $env:SN_MTP_DEVICE
$subpathJson = $env:SN_MTP_SUBPATH
$segments = @()
if ($subpathJson) {
    $parsed = ConvertFrom-Json -InputObject $subpathJson
    if ($parsed -is [System.Array]) { $segments = @($parsed) }
    elseif ($null -ne $parsed -and "$parsed" -ne "") { $segments = @("$parsed") }
}

$shell = New-Object -ComObject Shell.Application
$pc = $shell.Namespace(17)
$deviceItem = $null
foreach ($item in $pc.Items()) {
    if ($item.Name -eq $deviceName) {
        $deviceItem = $item
        break
    }
}
if ($null -eq $deviceItem) {
    throw "MTP device not found: $deviceName"
}

$folder = $deviceItem.GetFolder
foreach ($seg in $segments) {
    $nextItem = $null
    foreach ($child in $folder.Items()) {
        if ($child.Name -eq $seg -and $child.IsFolder) {
            $nextItem = $child
            break
        }
    }
    if ($null -eq $nextItem) {
        throw "MTP folder not found: $seg"
    }
    $folder = $nextItem.GetFolder
}

$out = @()
foreach ($entry in $folder.Items()) {
    $out += [PSCustomObject]@{
        Name        = $entry.Name
        IsFolder    = [bool]$entry.IsFolder
        SizeStr     = $folder.GetDetailsOf($entry, 1)
        ModifiedStr = $folder.GetDetailsOf($entry, 3)
    }
}
if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out) -Depth 3 -Compress }
"""
    payload = _run_powershell_json(
        ps,
        env_vars={
            "SN_MTP_DEVICE": device_name,
            "SN_MTP_SUBPATH": json.dumps(clean_subpath),
        },
        timeout=30,
    )
    return parse_mtp_folder_payload(payload, device_name, clean_subpath)


def find_note_root(device_name: str) -> list[str]:
    """Try common Supernote Manta MTP folder paths and return the best starting subpath."""
    candidates = [
        ["Internal shared storage", "Note"],
        ["Internal storage", "Note"],
        ["Note"],
        ["Internal shared storage"],
    ]
    for candidate in candidates:
        try:
            list_mtp_folder(device_name, candidate)
            return candidate
        except MTPError:
            continue
    return []


def _mtp_cache_target(cache_dir: Path, device_name: str, subpath: list[str]) -> Path:
    filename = subpath[-1]
    safe_name = Path(filename).name
    key_raw = f"{device_name}::" + "/".join(subpath[:-1])
    key_hash = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:16]
    dest_dir = cache_dir / key_hash
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir / safe_name


def fetch_mtp_file(
    device_name: str,
    subpath: list[str],
    cache_dir: Path,
    force_refresh: bool = False,
    timeout: int = 90,
) -> Path:
    """Copy a single `.note` file from an MTP device into local cache and return its Path."""
    clean_subpath = [seg for seg in subpath if seg]
    if not clean_subpath or not clean_subpath[-1].lower().endswith(".note"):
        raise MTPError("MTP target must be a .note file.")

    target_path = _mtp_cache_target(cache_dir, device_name, clean_subpath)
    if target_path.exists() and target_path.stat().st_size > 0 and not force_refresh:
        return target_path

    if target_path.exists():
        try:
            target_path.unlink()
        except OSError:
            pass

    dest_dir = target_path.parent
    ps = r"""
$deviceName = $env:SN_MTP_DEVICE
$subpathJson = $env:SN_MTP_SUBPATH
$destDirPath = $env:SN_MTP_DESTDIR
$segments = @(ConvertFrom-Json -InputObject $subpathJson)
if ($segments.Count -lt 1) { throw "Empty MTP file path." }

$shell = New-Object -ComObject Shell.Application
$pc = $shell.Namespace(17)
$deviceItem = $null
foreach ($item in $pc.Items()) {
    if ($item.Name -eq $deviceName) {
        $deviceItem = $item
        break
    }
}
if ($null -eq $deviceItem) { throw "MTP device not found: $deviceName" }

$folder = $deviceItem.GetFolder
for ($i = 0; $i -lt ($segments.Count - 1); $i++) {
    $seg = $segments[$i]
    $nextItem = $null
    foreach ($child in $folder.Items()) {
        if ($child.Name -eq $seg -and $child.IsFolder) {
            $nextItem = $child
            break
        }
    }
    if ($null -eq $nextItem) { throw "MTP folder not found: $seg" }
    $folder = $nextItem.GetFolder
}

$targetName = $segments[$segments.Count - 1]
$fileItem = $null
foreach ($entry in $folder.Items()) {
    if ($entry.Name -eq $targetName -and -not $entry.IsFolder) {
        $fileItem = $entry
        break
    }
}
if ($null -eq $fileItem) { throw "MTP file not found: $targetName" }

$destNs = $shell.Namespace($destDirPath)
if ($null -eq $destNs) { throw "Destination folder inaccessible: $destDirPath" }
# 0x14 = FOF_SILENT (0x04) + FOF_NOCONFIRMATION (0x10)
$destNs.CopyHere($fileItem, 0x14)
ConvertTo-Json -InputObject @{ copied = $true; name = $targetName } -Compress
"""
    _run_powershell_json(
        ps,
        env_vars={
            "SN_MTP_DEVICE": device_name,
            "SN_MTP_SUBPATH": json.dumps(clean_subpath),
            "SN_MTP_DESTDIR": str(dest_dir.resolve()),
        },
        timeout=timeout,
    )

    # Shell CopyHere can complete asynchronously; wait for file presence & size stability.
    deadline = time.monotonic() + min(timeout, 30)
    last_size = -1
    stable_checks = 0
    while time.monotonic() < deadline:
        if target_path.exists():
            size = target_path.stat().st_size
            if size > 0 and size == last_size:
                stable_checks += 1
                if stable_checks >= 2:
                    return target_path
            else:
                stable_checks = 0
                last_size = size
        time.sleep(0.2)

    if target_path.exists() and target_path.stat().st_size > 0:
        return target_path
    raise MTPError(f"Timed out waiting for MTP file copy: {clean_subpath[-1]}")
