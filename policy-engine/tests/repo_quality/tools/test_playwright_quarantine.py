"""Exercise Playwright quarantine expiry through its CI checker."""

from __future__ import annotations

import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

_PRODUCT_ROOT = Path(__file__).resolve().parents[3]
_CHECKER = _PRODUCT_ROOT / "tools/quality/testing/check_playwright_quarantines.py"
_TAGGED_TITLE = "Selected case @quarantine"
_UNKNOWN_TITLE = "Unknown case @quarantine"


def _entry(runner: str, selector: str, expiry: date) -> str:
    return (
        f'[[case]]\nrunner = "{runner}"\nselector = "{selector}"\n'
        f'owner = "team-qa"\nexpires_on = "{expiry}"\n'
        'reason = "Controlled quarantine"\nreentry_criteria = "Known result"\n'
    )


@pytest.mark.parametrize(
    ("days_from_today", "add_unknown", "expected_exit", "expected_output"),
    [
        (1, False, 0, "(1 tagged test(s), 1 registry entries)"),
        (0, False, 0, "(1 tagged test(s), 1 registry entries)"),
        (-1, False, 1, f"Expired Playwright quarantine entry `{_TAGGED_TITLE}`"),
        (1, True, 1, f"`{_UNKNOWN_TITLE}` does not match any tagged Playwright test title"),
    ],
    ids=["future", "expires-today", "expired", "unknown-selector"],
)
def test_playwright_quarantine_cli_enforces_expiry_and_selector(
    tmp_path: Path,
    days_from_today: int,
    add_unknown: bool,
    expected_exit: int,
    expected_output: str,
) -> None:
    e2e = tmp_path / "e2e"
    e2e.mkdir()
    (e2e / "quarantine.spec.ts").write_text(
        f'test("{_TAGGED_TITLE}", () => {{}});\n', encoding="utf-8"
    )
    registry = tmp_path / "quarantine.toml"
    today = date.today()
    expiry = today + timedelta(days=days_from_today)
    entries = [
        _entry("pytest", "tests/test_probe.py::test_example", today - timedelta(days=1)),
        _entry("playwright", _TAGGED_TITLE, expiry),
    ]
    if add_unknown:
        entries.append(_entry("playwright", _UNKNOWN_TITLE, expiry))
    registry.write_text("schema_version = 1\n" + "".join(entries), encoding="utf-8")

    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_CHECKER),
            "--dashboard-root",
            str(tmp_path),
            "--quarantine",
            str(registry),
        ],
        cwd=_PRODUCT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == expected_exit, result.stdout + result.stderr
    assert expected_output in result.stdout
