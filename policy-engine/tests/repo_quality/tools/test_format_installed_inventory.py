"""Installed target inventory reports measured structure and refuses drift."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
from pathlib import Path

from tools.quality.validation.format_installed_inventory import installed_distribution


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


def _install(
    root: Path, *, entry_points: str = "[console_scripts]\npolisyos-tools = tools.cli:main\n"
) -> None:
    files = {
        "polisyos/__init__.py": b'"""test package"""\n',
        "polisyos/never_import_me.py": b"raise RuntimeError('entry point inventory executed package code')\n",
        "tools/__init__.py": b'"""test tools"""\n',
        "tools/cli.py": b"from pathlib import Path\nPath(__file__).parents[1].joinpath(\x27polisyos/entrypoint_imported\x27).touch()\ndef main():\n    return 0\n",
        "bin/polisyos-tools": b"#!/usr/bin/env python\n",
    }
    dist_info = root / "policy_engine-1.0.dist-info"
    files[f"{dist_info.name}/METADATA"] = (
        b"Metadata-Version: 2.1\nName: policy-engine\nVersion: 1.0\n\n"
    )
    files[f"{dist_info.name}/entry_points.txt"] = entry_points.encode("utf-8")
    files[f"{dist_info.name}/INSTALLER"] = b"uv"
    for relative, raw in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for relative, raw in sorted(files.items()):
        writer.writerow((relative, _digest(raw), str(len(raw))))
    writer.writerow((f"{dist_info.name}/RECORD", "", ""))
    (dist_info / "RECORD").write_text(record.getvalue(), encoding="utf-8", newline="")


def test_clean_target_reconciles_record_inventory_and_entry_points_without_importing_code(
    tmp_path: Path,
) -> None:
    root = tmp_path / "site"
    root.mkdir()
    _install(root)

    report = installed_distribution(root)

    assert report["complete"] is True
    assert report["failures"] == []
    assert report["errors"] == []
    assert report["paths"] == sorted(report["paths"])
    assert len(report["paths"]) == 9
    assert report["entries"] == {"console_scripts": {"polisyos-tools": "tools.cli:main"}}
    assert set(report["hashes"]) == set(report["paths"]) - {"policy_engine-1.0.dist-info/RECORD"}
    assert all({"path", "sha256"} <= set(row) for row in report["reads"])
    assert any(
        "No installed module or entry-point target is imported" in boundary
        for boundary in report["scope_limits"]
    )
    assert not (root / "polisyos/entrypoint_imported").exists()
    json.dumps(report)


def test_target_inventory_reports_tampered_and_unrecorded_files(tmp_path: Path) -> None:
    root = tmp_path / "site"
    root.mkdir()
    _install(root)
    (root / "tools/cli.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (root / "tools/unrecorded.py").write_text("# extra\n", encoding="utf-8")

    report = installed_distribution(root)

    assert any("RECORD hash mismatch: tools/cli.py" in failure for failure in report["failures"])
    assert "installed leaf is not recorded: tools/unrecorded.py" in report["failures"]
    assert "tools/cli.py" not in report["hashes"]


def test_target_inventory_rejects_unsafe_record_path_and_ambiguous_entrypoint(
    tmp_path: Path,
) -> None:
    root = tmp_path / "site"
    root.mkdir()
    duplicate = (
        "[console_scripts]\npolisyos-tools = tools.cli:main\npolisyos-tools = tools.cli:other\n"
    )
    _install(root, entry_points=duplicate)
    record_path = root / "policy_engine-1.0.dist-info/RECORD"
    existing = list(csv.reader(io.StringIO(record_path.read_text(encoding="utf-8"), newline="")))
    existing.insert(0, ("../escape.py", _digest(b"outside"), "7"))
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerows(existing)
    record_path.write_text(output.getvalue(), encoding="utf-8", newline="")

    report = installed_distribution(root)

    assert any("unsafe RECORD path '../escape.py'" in failure for failure in report["failures"])
    assert any("entry_points.txt is malformed" in failure for failure in report["failures"])


def test_uv_control_is_visible_but_cannot_hide_installed_code(tmp_path: Path) -> None:
    root = tmp_path / "target"
    root.mkdir()
    _install(root)
    lock = root / ".lock"
    lock.touch()
    report = installed_distribution(root)
    assert report["failures"] == []
    assert report["installer_controls"] == [".lock"]
    assert ".lock" in report["paths"]
    lock.write_bytes(b"from polisyos.common.migrations.manifest import migrate")
    red = installed_distribution(root)
    assert red["installer_controls"] == []
    assert "installed leaf is not recorded: .lock" in red["failures"]
