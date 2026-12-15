from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.quality.scenario_evidence_contract import (
    normalize_scenario_evidence_contract,
)
from tools.quality.validation import check_production_data_scenario_contracts as checker


def test_checker_does_not_pass_when_zero_data_requirements_have_unknown_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = {
        "scenario_id": "no-data-basis",
        "text": "A neutral public policy statement.",
        "domain": "healthcare",
        "expected_evidence_contract": {"admissible_data_source_families": []},
    }
    evidence_contract = normalize_scenario_evidence_contract(scenario).to_dict()
    monkeypatch.setattr(
        checker,
        "load_quality_scenario_contract",
        lambda _scenario_id: {"scenario_evidence_contract": evidence_contract},
    )
    production_data_root = tmp_path / "production_data"
    production_data_root.mkdir()
    (production_data_root / "manifest.json").write_text(
        json.dumps({"bundles": {}}),
        encoding="utf-8",
    )

    report = checker.build_report(
        repo_root=Path(__file__).resolve().parents[3],
        production_data_root=production_data_root,
        scenario="no-data-basis",
    )

    assert report["status"] == "candidate"
    assert report["summary"]["requirements"] == 0
    assert report["requirement_basis"]["state"] == "not_established"
    assert report["requirement_basis"]["basis_grade"] == "not_established"
    assert report["authority_eligible"] is False
    assert any(
        item["code"] == "production_data_requirement_basis_not_established"
        and item["status"] == "candidate"
        for item in report["findings"]
    )


def test_input_inventory_reopens_files_and_limits_only_changed_bundles(tmp_path: Path) -> None:
    root = tmp_path / "release"
    payload = b"verified"
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    bundles = {
        name: {
            "path": name,
            "version_id": "first",
            "required_files": ["table", "schema"],
            "artifact_checksums": {"schema": digest},
        }
        for name in ("a", "b")
    }
    manifest = {
        "schema_version": "1.0",
        "kind": "policyos.production_data_root",
        "bundles": bundles,
    }
    for name in bundles:
        (root / name).mkdir(parents=True)
        for file in ("schema", "table"):
            (root / name / file).write_bytes(payload)
    bundles["a"]["catalog_db_path"] = "a/table"
    bundles["a"]["runtime_bundle_dir"] = "a/runtime"
    (root / "a/runtime").mkdir()
    reference = tmp_path / "expected.json"

    def inspect(*, baseline: bool = False, code: int = 0) -> dict[str, Any]:
        (root / "manifest.json").write_text(json.dumps(manifest))
        output = reference if baseline else tmp_path / "current.json"
        args = [
            "--production-data-root",
            str(root),
            "--inspect-inputs",
            "--json-output",
            str(output),
        ]
        if not baseline:
            args.extend(["--compare-inputs", str(reference)])
        assert checker.main(args) == code
        result = json.loads(output.read_bytes())
        assert result["authority_eligible"] is False
        assert result["bundles"]["b"]["status"] == "observed"
        return result["bundles"]["a"]

    expected = inspect(baseline=True)
    assert expected["status"] == "observed"
    assert expected["supply"]["acquisition_rights"] == "not_established"
    (root / "a/runtime").rename(tmp_path / "runtime")
    assert "missing selected directory" in inspect(code=2)["reason"]
    (tmp_path / "runtime").rename(root / "a/runtime")
    bundles["a"]["catalog_db_path"] = "b/table"
    assert "outside its declared bundle" in inspect(code=2)["reason"]
    bundles["a"]["catalog_db_path"] = "a/table"
    bundles["a"]["required_files"].reverse()
    assert inspect() == expected
    (root / "a/table").write_bytes(b"verifieD")
    assert inspect(code=2)["differs_from_reference"]
    (root / "a/table").write_bytes(payload)
    assert inspect() == expected
    bundles["a"]["version_id"] = "second"
    assert inspect(code=2)["status"] == "limited"
    bundles["a"]["version_id"] = "first"
    (root / "a/schema").rename(tmp_path / "sibling")
    assert inspect(code=2)["files"][0]["status"] == "missing_or_not_regular"
    (root / "a/schema").symlink_to(tmp_path / "sibling")
    assert inspect(code=2)["files"][0]["status"] == "unreadable"


def test_input_inventory_refuses_implicit_or_escaped_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "production_data"
    root.mkdir()
    foreign = tmp_path / "manifest.json"
    foreign.write_text('{"schema_version": "1.0", "bundles": {"datasets": {}}}')
    (root / "manifest.json").symlink_to(foreign)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="requires --production-data-root"):
        checker.main(["--inspect-inputs"])
    result = tmp_path / "inputs.json"
    assert (
        checker.main(
            ["--production-data-root", str(root), "--inspect-inputs", "--json-output", str(result)]
        )
        == 2
    )
    report = json.loads(result.read_bytes())
    assert report["status"] == "unrun"
    assert not report["measurement"]["inputs"]
    scenario = checker.build_report(repo_root=tmp_path, production_data_root=root)
    assert scenario["status"] == "fail"
    assert scenario["findings"][0]["code"] == "production_data_manifest_missing"
