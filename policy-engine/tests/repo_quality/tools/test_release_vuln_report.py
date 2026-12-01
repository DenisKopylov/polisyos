from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

EVALUATOR = (
    Path(__file__).resolve().parents[3] / "tools/ops_runners/release/evaluate_vuln_report.py"
)


def _run_evaluator(
    tmp_path: Path,
    report: object,
    exceptions: str = "",
    summary_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    report_path = tmp_path / "report.json"
    exceptions_path = tmp_path / "exceptions.toml"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    exceptions_path.write_text(exceptions, encoding="utf-8")
    command = [
        sys.executable,
        str(EVALUATOR),
        "--report",
        str(report_path),
        "--exceptions",
        str(exceptions_path),
    ]
    if summary_path is not None:
        command.extend(["--summary", str(summary_path)])
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
    )


def _critical_report(*, severity: str = "Critical") -> dict[str, object]:
    return {
        "matches": [
            {
                "vulnerability": {
                    "id": "CVE-2099-12345",
                    "severity": severity,
                    "fix": {"versions": ["1.0.1"]},
                },
                "artifact": {"name": "example-package", "version": "1.0.0"},
            }
        ],
        "errors": [],
    }


def test_release_vulnerability_evaluator_accepts_a_valid_empty_result(
    tmp_path: Path,
) -> None:
    result = _run_evaluator(tmp_path, {"matches": [], "errors": []})

    assert result.returncode == 0


@pytest.mark.parametrize(
    "report",
    [
        {},
        {"matches": {}},
        {"errors": [{"message": "scanner could not inspect an input"}]},
        {"matches": [], "errors": [{"message": "scanner could not inspect an input"}]},
        {"matches": [], "errors": "scanner failed"},
        {"matches": [None]},
        {"matches": [{"artifact": {"name": "example-package"}}]},
        {
            "matches": [
                {
                    "vulnerability": {"id": "CVE-2099-12345", "severity": "Critical"},
                    "artifact": None,
                }
            ]
        },
        {
            "matches": [
                {
                    "vulnerability": {"id": "CVE-2099-12345", "severity": 4},
                    "artifact": {"name": "example-package"},
                }
            ]
        },
        {
            "matches": [
                {
                    "vulnerability": {
                        "id": "CVE-2099-12345",
                        "severity": "Critical",
                        "fix": "1.0.1",
                    },
                    "artifact": {"name": "example-package"},
                }
            ]
        },
        {
            "matches": [
                {
                    "vulnerability": {
                        "id": "CVE-2099-12345",
                        "severity": "Critical",
                        "fix": {"versions": "1.0.1"},
                    },
                    "artifact": {"name": "example-package"},
                }
            ]
        },
    ],
    ids=[
        "missing-matches",
        "non-array-matches",
        "scanner-errors-without-matches",
        "scanner-error-with-empty-matches",
        "wrong-errors-type",
        "non-object-match",
        "missing-vulnerability-object",
        "wrong-artifact-type",
        "wrong-severity-type",
        "wrong-vulnerability-fix-type",
        "wrong-fix-versions-type",
    ],
)
def test_release_vulnerability_evaluator_rejects_incomplete_or_malformed_reports(
    tmp_path: Path,
    report: object,
) -> None:
    result = _run_evaluator(tmp_path, report)

    assert result.returncode == 2
    assert "Invalid vulnerability report:" in result.stderr


def test_release_vulnerability_evaluator_blocks_a_critical_match(
    tmp_path: Path,
) -> None:
    result = _run_evaluator(tmp_path, _critical_report())

    assert result.returncode == 1
    assert "Blocking vulnerability: CVE-2099-12345 critical" in result.stdout


def test_release_vulnerability_evaluator_summarizes_grype_nested_fix_versions(
    tmp_path: Path,
) -> None:
    summary_path = tmp_path / "summary.md"

    result = _run_evaluator(
        tmp_path,
        _critical_report(),
        summary_path=summary_path,
    )

    assert result.returncode == 1
    assert "| `CVE-2099-12345` | critical | `example-package` | `1.0.0` | `1.0.1` |" in (
        summary_path.read_text(encoding="utf-8")
    )


def test_release_vulnerability_evaluator_accepts_null_grype_fix_versions(
    tmp_path: Path,
) -> None:
    report = {
        "matches": [
            {
                "vulnerability": {
                    "id": "CVE-2099-12345",
                    "severity": "Critical",
                    "fix": {"versions": None},
                },
                "artifact": {"name": "example-package", "version": "1.0.0"},
            }
        ],
        "errors": [],
    }
    summary_path = tmp_path / "summary.md"

    result = _run_evaluator(tmp_path, report, summary_path=summary_path)

    assert result.returncode == 1
    assert "| `CVE-2099-12345` | critical | `example-package` | `1.0.0` | `n/a` |" in (
        summary_path.read_text(encoding="utf-8")
    )


def test_release_vulnerability_evaluator_preserves_missing_severity_policy(
    tmp_path: Path,
) -> None:
    report = {
        "matches": [
            {
                "vulnerability": {"id": "CVE-2099-12345"},
                "artifact": {"name": "example-package", "version": "1.0.0"},
            }
        ],
        "errors": [],
    }

    result = _run_evaluator(tmp_path, report)

    assert result.returncode == 0


@pytest.mark.parametrize("severity", ["Unknown", "unrecognized"])
def test_release_vulnerability_evaluator_preserves_unknown_severity_policy(
    tmp_path: Path,
    severity: str,
) -> None:
    result = _run_evaluator(tmp_path, _critical_report(severity=severity))

    assert result.returncode == 0


def test_release_vulnerability_evaluator_preserves_exception_expiry_semantics(
    tmp_path: Path,
) -> None:
    future_expiry = (date.today() + timedelta(days=30)).isoformat()
    valid_exception = (
        '[[exception]]\nid = "CVE-2099-12345"\n'
        'package = "example-package"\nreason = "accepted test exception"\n'
        f'expires_on = "{future_expiry}"\n'
    )
    expired_exception = (
        '[[exception]]\nid = "CVE-2099-12345"\n'
        'package = "example-package"\nreason = "expired test exception"\n'
        f'expires_on = "{(date.today() - timedelta(days=1)).isoformat()}"\n'
    )

    valid_result = _run_evaluator(tmp_path, _critical_report(), valid_exception)
    expired_result = _run_evaluator(tmp_path, _critical_report(), expired_exception)

    assert valid_result.returncode == 0
    assert expired_result.returncode == 1
