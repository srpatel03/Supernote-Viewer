"""Tests for config persistence, path confinement, folder trees, and MTP payload parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import ConfigManager
from app.mtp_windows import parse_mtp_devices_payload, parse_mtp_folder_payload
from app.sources import PathAccessError, build_local_tree, validate_note_path


def test_config_saved_folders_and_preferences(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    notes_dir = tmp_path / "MyNotes"
    notes_dir.mkdir()

    cfg = ConfigManager(proj)
    assert (proj / "config.local.json").exists()

    entry = cfg.add_saved_folder(str(notes_dir))
    assert entry["path"] == str(notes_dir.resolve())
    assert entry["name"] == "MyNotes"

    # Re-adding is idempotent
    entry2 = cfg.add_saved_folder(str(notes_dir))
    assert entry2["id"] == entry["id"]
    assert len(cfg.get_config()["saved_folders"]) == 1

    # Preferences update & persistence across reload
    prefs = cfg.update_preferences({"theme": "light", "paper_mode": "invert", "invalid": "ignored"})
    assert prefs["theme"] == "light"
    assert prefs["paper_mode"] == "invert"

    cfg_reloaded = ConfigManager(proj)
    assert cfg_reloaded.get_config()["preferences"]["theme"] == "light"

    assert cfg_reloaded.remove_saved_folder(entry["id"]) is True
    assert cfg_reloaded.get_config()["saved_folders"] == []


def test_path_confinement_blocks_outside_files(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    ok_note = allowed_dir / "valid.note"
    ok_note.write_bytes(b"note")

    outside_dir = tmp_path / "secret"
    outside_dir.mkdir()
    bad_note = outside_dir / "secret.note"
    bad_note.write_bytes(b"secret")

    resolved = validate_note_path(str(ok_note), [allowed_dir])
    assert resolved == ok_note.resolve()

    with pytest.raises(PathAccessError):
        validate_note_path(str(bad_note), [allowed_dir])

    with pytest.raises(PathAccessError):
        validate_note_path(str(allowed_dir / ".." / "secret" / "secret.note"), [allowed_dir])


def test_build_local_tree_filters_only_note_files(tmp_path: Path) -> None:
    root = tmp_path / "Note"
    (root / "Work" / "Empty").mkdir(parents=True)
    (root / "Personal").mkdir(parents=True)

    (root / "root_sketch.note").write_bytes(b"123")
    (root / "Work" / "meeting.note").write_bytes(b"1234")
    (root / "Work" / "ignore.pdf").write_bytes(b"pdf")
    (root / "Personal" / "journal.note").write_bytes(b"12345")

    tree = build_local_tree(root)
    assert tree["note_count"] == 3
    assert [f["name"] for f in tree["files"]] == ["root_sketch.note"]
    folder_names = [d["name"] for d in tree["folders"]]
    assert folder_names == ["Personal", "Work"]
    work_node = [d for d in tree["folders"] if d["name"] == "Work"][0]
    assert [f["name"] for f in work_node["files"]] == ["meeting.note"]
    # Empty directory without .note files should be omitted
    assert work_node["folders"] == []


def test_mtp_payload_parsers() -> None:
    raw_devices = [
        {"Name": "Windows-SSD (C:)", "Path": "C:\\", "IsFolder": True, "Type": "Local Disk"},
        {
            "Name": "Supernote Manta",
            "Path": "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}\\usb#vid",
            "IsFolder": True,
            "Type": "Portable Device",
        },
        {"Name": "Phone", "Path": "\\\\?\\usb#phone", "IsFolder": True, "Type": "Portable Device"},
    ]
    devices = parse_mtp_devices_payload(raw_devices)
    assert len(devices) == 2
    assert devices[0]["name"] == "Supernote Manta"
    assert devices[0]["is_supernote"] is True
    assert devices[1]["name"] == "Phone"
    assert devices[1]["is_supernote"] is False

    raw_folder = [
        {"Name": "Work", "IsFolder": True, "SizeStr": "", "ModifiedStr": ""},
        {"Name": "Daily.note", "IsFolder": False, "SizeStr": "1.2 MB", "ModifiedStr": "2026-12-08"},
        {"Name": "readme.txt", "IsFolder": False, "SizeStr": "1 KB", "ModifiedStr": "2026-12-08"},
    ]
    listing = parse_mtp_folder_payload(raw_folder, "Supernote Manta", ["Internal shared storage", "Note"])
    assert len(listing["folders"]) == 1
    assert listing["folders"][0]["subpath"] == ["Internal shared storage", "Note", "Work"]
    assert len(listing["files"]) == 1
    assert listing["files"][0]["name"] == "Daily.note"
