"""Exercise the registered Task 0 capability census through its CLI."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
CHECKER = Path("tools/quality/validation/check_layer3_gy_capability_coverage_matrix.py")
MATRIX = Path(
    "architecture/policy_design_case/layer3_gy_task0_audit/"
    "layer3_gy_capability_coverage_matrix.json"
)
REGISTRY = Path("architecture/generated_artifacts.toml")


def _run_cli(
    work: Path,
    *args: str,
    root: Path = ROOT,
    json_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "POLISYOS_TOOLS_TIMING_LOG": str(work / "timing.jsonl"),
    }
    return subprocess.run(
        [
            sys.executable,
            "-B",
            str(root / CHECKER),
            *(("--json",) if json_output else ()),
            *args,
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _write_candidate(path: Path, artifact: dict[str, Any]) -> None:
    body = {name: value for name, value in artifact.items() if name != "digest"}
    artifact["digest"] = (
        "sha256:"
        + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    )
    path.write_text(json.dumps(artifact), encoding="utf-8")


def test_current_task0_baseline_is_bound_to_registered_ids(tmp_path: Path) -> None:
    proc = _run_cli(tmp_path)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    baseline = json.loads((ROOT / MATRIX).read_bytes())
    assert (
        report["row_count"]
        == report["registered_source"]["capability_count"]
        == len(baseline["rows"])
    )
    assert report["registered_source"]["status"] == "bound"
    assert {row["path"] for row in report["measurement"]["inputs"]} == {
        REGISTRY.as_posix(),
        MATRIX.as_posix(),
    }


def test_rejects_same_name_and_summary_with_one_capability_replaced(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / MATRIX.name
    artifact = json.loads((ROOT / MATRIX).read_bytes())
    omitted = artifact["rows"][0]["capability"]
    substitute = "unregistered task-0 row"
    artifact["rows"][0]["capability"] = substitute
    _write_candidate(candidate, artifact)
    proc = _run_cli(tmp_path, "--artifact", str(candidate))
    assert proc.returncode == 1, proc.stdout
    report = json.loads(proc.stdout)
    assert report["row_count"] == len(artifact["rows"])
    assert report["registered_source"]["capability_count"] == len(artifact["rows"])
    assert report["violations"] == [
        {
            "code": "capability_set_drift",
            "detail": "capability IDs differ from the registered Task 0 source",
            "missing": [omitted],
            "unexpected": [substitute],
        }
    ]
    assert {row["path"] for row in report["measurement"]["inputs"]} == {
        REGISTRY.as_posix(),
        MATRIX.as_posix(),
        str(candidate),
    }


def test_preserves_shape_and_digest_checks_with_the_expected_id_set(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / MATRIX.name
    artifact = json.loads((ROOT / MATRIX).read_bytes())
    artifact["summary"]["row_count"] = 999
    candidate.write_text(json.dumps(artifact), encoding="utf-8")
    proc = _run_cli(tmp_path, "--artifact", str(candidate), json_output=False)
    assert proc.returncode == 1
    assert "[digest_mismatch]" in proc.stdout and "[row_count_drift]" in proc.stdout
    assert "[capability_set_drift]" not in proc.stdout
    assert "Registered Task 0 capability denominator: " in proc.stdout
    assert REGISTRY.as_posix() in proc.stdout
    assert str(candidate) in proc.stdout


def test_allows_an_equivalent_copy_and_refuses_another_schema(tmp_path: Path) -> None:
    candidate = tmp_path / MATRIX.name
    artifact = json.loads((ROOT / MATRIX).read_bytes())
    _write_candidate(candidate, artifact)
    assert _run_cli(tmp_path, "--artifact", candidate.name).returncode == 0

    artifact["schema_version"] = "policyos.other_matrix.v1"
    _write_candidate(candidate, artifact)
    proc = _run_cli(tmp_path, "--artifact", candidate.name)
    assert proc.returncode == 1
    assert [row["code"] for row in json.loads(proc.stdout)["violations"]] == [
        "artifact_scope_mismatch",
    ]


@pytest.mark.parametrize(
    "custody", ["missing_registry", "bad_pin", "registry_escape", "source_escape"]
)
def test_refuses_unavailable_or_foreign_baseline_custody(
    tmp_path: Path, custody: str
) -> None:
    isolated = tmp_path / "isolated"
    for relative in (CHECKER, MATRIX):
        destination = isolated / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / relative).read_bytes())
    registry = isolated / REGISTRY
    if custody == "bad_pin":
        data = (ROOT / REGISTRY).read_text(encoding="utf-8")
        expected = hashlib.sha256((ROOT / MATRIX).read_bytes()).hexdigest()
        registry.write_text(
            data.replace(
                f'source_integrity_sha256."{MATRIX.as_posix()}" = "sha256:{expected}"',
                f'source_integrity_sha256."{MATRIX.as_posix()}" = "sha256:{"0" * 64}"',
                1,
            ),
            encoding="utf-8",
        )
    elif custody == "registry_escape":
        registry.symlink_to(ROOT / REGISTRY)
    elif custody == "source_escape":
        registry.write_bytes((ROOT / REGISTRY).read_bytes())
        (isolated / MATRIX).unlink()
        (isolated / MATRIX).symlink_to(ROOT / MATRIX)
    # An explicit outside candidate is a valid subject but cannot supply the expected census.
    proc = _run_cli(tmp_path, "--artifact", str(ROOT / MATRIX), root=isolated)
    assert proc.returncode == 1, proc.stdout
    report = json.loads(proc.stdout)
    assert report["registered_source"]["status"] == "not_established"
    assert report["registered_source"]["capability_count"] is None
    assert report["measurement"]["complete_verdict"] is False
    assert [item["code"] for item in report["violations"]] == [
        "registered_source_unavailable"
    ]
    if custody == "missing_registry":
        assert any(
            obs["path"] == REGISTRY.as_posix() and obs.get("status") == "unreadable"
            for obs in report["measurement"]["inputs"]
        )
