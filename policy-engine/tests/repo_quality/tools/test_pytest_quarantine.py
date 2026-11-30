"""Exercise quarantine policy through the real pytest collection and execution hooks."""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET  # noqa: S405
from datetime import date, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PROBE = "tests/test_quarantine_probe.py"
QUARANTINED_NODE = f"{PROBE}::test_quarantined_case"
UNKNOWN_NODE = f"{PROBE}::test_not_in_this_lane"


@pytest.fixture
def quarantine_checkout(tmp_path: Path) -> Path:
    tests = tmp_path / "tests"
    tests.mkdir()
    for relative_path in ("pytest.ini", "tests/conftest.py"):
        (tmp_path / relative_path).write_bytes((REPO_ROOT / relative_path).read_bytes())
    (tmp_path / PROBE).write_text(
        'def test_kept_case():\n    assert "kept".startswith("k")\n'
        'def test_quarantined_case():\n    assert "quarantined".startswith("q")\n',
        encoding="utf-8",
    )
    return tmp_path


def _register(checkout: Path, *entries: tuple[str, str, str]) -> None:
    rows = ["schema_version = 1\n"]
    for runner, selector, expires in entries:
        rows.append(
            f'[[case]]\nrunner = "{runner}"\nselector = "{selector}"\n'
            f'owner = "quarantine-probe"\nexpires_on = "{expires}"\n'
            'reason = "controlled quarantine"\nreentry_criteria = "known result"\n'
        )
    (checkout / "tests/quarantine.toml").write_text("\n".join(rows), encoding="utf-8")


def _run_pytest(checkout: Path, report: str, *lane_args: str) -> subprocess.CompletedProcess[str]:
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(str(REPO_ROOT / name) for name in ("src", "tests")),
        PYTEST_ADDOPTS="",
    )
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", PROBE, "--junitxml", report, *lane_args],
        cwd=checkout,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=25,
    )


def _case_statuses(report: Path) -> dict[str, str]:
    cases = ET.parse(report).getroot().iter("testcase")  # noqa: S314
    return {
        case.attrib["name"]: next(
            (tag for tag in ("error", "failure", "skipped") if case.find(tag) is not None),
            "passed",
        )
        for case in cases
    }


@pytest.mark.parametrize("selector", [QUARANTINED_NODE, UNKNOWN_NODE])
def test_expired_pytest_quarantine_blocks_the_standard_lane(
    quarantine_checkout: Path, selector: str
) -> None:
    _register(quarantine_checkout, ("pytest", selector, "2000-01-01"))

    completed = _run_pytest(quarantine_checkout, "standard.xml", "-m", "not quarantine")

    assert completed.returncode == pytest.ExitCode.USAGE_ERROR, completed.stdout + completed.stderr
    assert "Expired pytest quarantine" in completed.stderr
    assert selector in completed.stderr
    assert "quarantine-probe" in completed.stderr
    assert "2000-01-01" in completed.stderr
    assert not (quarantine_checkout / "standard.xml").exists()


def test_active_and_unselected_quarantines_preserve_standard_selection(
    quarantine_checkout: Path,
) -> None:
    future = (date.today() + timedelta(days=30)).isoformat()
    _register(
        quarantine_checkout,
        ("pytest", QUARANTINED_NODE, future),
        ("pytest", UNKNOWN_NODE, future),
        ("playwright", "unrelated browser case", "2000-01-01"),
    )

    standard = _run_pytest(quarantine_checkout, "standard.xml", "-m", "not quarantine")
    default = _run_pytest(quarantine_checkout, "default.xml")

    assert standard.returncode == default.returncode == pytest.ExitCode.OK
    assert _case_statuses(quarantine_checkout / "standard.xml") == {"test_kept_case": "passed"}
    assert _case_statuses(quarantine_checkout / "default.xml") == {
        "test_kept_case": "passed",
        "test_quarantined_case": "skipped",
    }


def test_explicit_quarantine_diagnosis_runs_the_expired_case(
    quarantine_checkout: Path,
) -> None:
    _register(quarantine_checkout, ("pytest", QUARANTINED_NODE, "2000-01-01"))

    completed = _run_pytest(quarantine_checkout, "diagnostic.xml", "--run-quarantine")

    assert completed.returncode == pytest.ExitCode.OK, completed.stdout + completed.stderr
    assert _case_statuses(quarantine_checkout / "diagnostic.xml") == {
        "test_kept_case": "passed",
        "test_quarantined_case": "passed",
    }
