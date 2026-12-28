"""Keep lifecycle CLI trust files inside the selected local JSON profile."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_LIFECYCLE_COMMANDS = (
    "compare-policy-rollouts",
    "review-study-protocol",
    "review-institutional-events",
    "review-signature-currentness",
    "review-decision-revision",
    "review-confirmatory-feedback",
    "evaluate-diagnosis-holdout",
    "explore-policy-outcomes",
    "review-world-learning",
    "review-execution-handoff",
)


def _write_limits(
    path: Path,
    *,
    control_bytes: int = 4096,
    control_depth: int = 64,
) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": "polisyos.cli_local_json_input_limits.v1",
                "control": {
                    "max_bytes": control_bytes,
                    "max_depth": control_depth,
                    "max_elements": 20_000,
                    "max_manifest_bytes": control_bytes,
                },
                "data": {
                    "max_bytes": 4096,
                    "max_depth": 128,
                    "max_elements": 1_000_000,
                    "max_manifest_bytes": 4096,
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _run_lifecycle_cli(
    root: Path,
    command: str,
    *,
    trust_path: Path,
    limits_path: Path,
    request_path: Path,
) -> subprocess.CompletedProcess[str]:
    product_root = Path(__file__).resolve().parents[4]
    return subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            command,
            "--cas-root",
            str(root / "cas"),
            "--trust",
            str(trust_path),
            "--local-json-input-limits",
            str(limits_path),
            "--request",
            str(request_path),
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        cwd=product_root,
    )


@pytest.mark.parametrize("command", _LIFECYCLE_COMMANDS)
@pytest.mark.parametrize("failure", ["oversized", "overdeep"])
def test_lifecycle_cli_rejects_unbounded_trust_before_request_dispatch(
    tmp_path: Path,
    command: str,
    failure: str,
) -> None:
    """Every lifecycle trust reader refuses over-limit bytes before request parsing."""
    request_path = tmp_path / "request.json"
    request_path.write_text("{}", encoding="utf-8")

    if failure == "oversized":
        limits_path = _write_limits(tmp_path / "limits.json", control_bytes=256, control_depth=64)
        trust_payload = json.dumps({"padding": "x" * 512})
        expected = "local_json_input_max_bytes_exceeded"
    else:
        limits_path = _write_limits(tmp_path / "limits.json", control_bytes=4096, control_depth=2)
        trust_payload = '{"outer":{"middle":{"inner":1}}}'
        expected = "local_json_input_structure_bounds_exceeded"

    trust_path = tmp_path / "trust.json"
    trust_path.write_text(trust_payload, encoding="utf-8")

    result = _run_lifecycle_cli(
        tmp_path,
        command,
        trust_path=trust_path,
        limits_path=limits_path,
        request_path=request_path,
    )

    assert result.returncode != 0
    assert expected in result.stderr
    assert "ValidationError" not in result.stderr
    assert not list((tmp_path / "cas").rglob("*.blob"))


def test_lifecycle_cli_admits_small_bounded_trust_before_request_validation(
    tmp_path: Path,
) -> None:
    """A valid bounded trust reaches request validation instead of failing the input cap."""
    design_ref = {
        "artifact_id": "sha256:" + "0" * 64,
        "kind": "runtime.quality.diagnosis_design",
        "media_type": "application/json",
        "manifest_profile_sha256": "sha256:" + "f" * 64,
    }
    trust_path = tmp_path / "trust.json"
    trust_path.write_text(
        json.dumps(
            {
                "design_ref": design_ref,
                "reviewer_identity": "local-reviewer",
                "reviewer_public_key_pem": "local-test-key",
                "journal_path": str(tmp_path / "reviewer.sqlite"),
            }
        ),
        encoding="utf-8",
    )
    request_path = tmp_path / "request.json"
    request_path.write_text("{}", encoding="utf-8")
    limits_path = _write_limits(tmp_path / "limits.json", control_bytes=4096)

    result = _run_lifecycle_cli(
        tmp_path,
        "evaluate-diagnosis-holdout",
        trust_path=trust_path,
        limits_path=limits_path,
        request_path=request_path,
    )

    assert result.returncode != 0
    assert "local_json_input_" not in result.stderr
    assert "enrollment_ref" in result.stderr
