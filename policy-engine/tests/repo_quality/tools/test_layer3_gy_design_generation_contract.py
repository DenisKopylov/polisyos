from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tools.quality.validation import check_layer3_gy_design_generation_contract as checker


def _issue_codes(report: dict[str, Any]) -> set[str]:
    return {
        str(issue["code"])
        for issue in report.get("issues", [])
        if isinstance(issue, dict) and "code" in issue
    }


def _recording_path(root: Path) -> Path:
    return root / checker.RECORDING_FIXTURE_PATH


def _contract_path(root: Path) -> Path:
    return root / checker.OUTPUT_PATH


def test_missing_recording_and_contract_inputs_return_bounded_issues(tmp_path: Path) -> None:
    report = checker.validate(tmp_path)

    assert {
        "recording_fixture_integrity_failed",
        "current_wmr_reissue_receipt_verification_blocked",
        "design_generation_contract_missing",
    }.issubset(_issue_codes(report))
    assert str(tmp_path) not in json.dumps(report)


@pytest.mark.parametrize(
    ("fixture_bytes", "reason"),
    [
        (b"\xff", "recording_fixture_invalid_encoding"),
        (b"{", "recording_fixture_invalid_json"),
        (b"[]", "gy_n4_recordings_not_object"),
    ],
)
def test_invalid_recording_inputs_are_bounded(
    tmp_path: Path, fixture_bytes: bytes, reason: str
) -> None:
    fixture = _recording_path(tmp_path)
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(fixture_bytes)

    report = checker.validate(tmp_path)

    errors = {
        issue.get("error")
        for issue in report.get("issues", [])
        if isinstance(issue, dict) and issue.get("code") == "recording_fixture_integrity_failed"
    }
    assert errors == {reason}
    assert "current_wmr_reissue_receipt_verification_blocked" in _issue_codes(report)
    assert "design_generation_contract_missing" in _issue_codes(report)
    assert str(tmp_path) not in json.dumps(report)


def test_unreadable_recording_input_does_not_expose_os_error_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _recording_path(tmp_path)
    fixture.parent.mkdir(parents=True)
    fixture.write_text("{}", encoding="utf-8")
    original_read_text = Path.read_text

    def unreadable(path: Path, *args: object, **kwargs: object) -> str:
        if path == fixture:
            raise PermissionError(13, "denied", str(path))
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    report = checker.validate(tmp_path)

    assert any(
        issue.get("error") == "recording_fixture_unavailable"
        for issue in report.get("issues", [])
        if isinstance(issue, dict)
    )
    assert str(tmp_path) not in json.dumps(report)


@pytest.mark.parametrize(
    ("contract_bytes", "expected_issue"),
    [
        (b"\xff", "design_generation_contract_invalid_encoding"),
        (b"{", "design_generation_contract_invalid_json"),
        (b"[]", "design_generation_contract_invalid_shape"),
        (b"null", "design_generation_contract_invalid_shape"),
    ],
)
def test_invalid_contract_inputs_are_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract_bytes: bytes,
    expected_issue: str,
) -> None:
    destination = _contract_path(tmp_path)
    destination.parent.mkdir(parents=True)
    destination.write_bytes(contract_bytes)
    monkeypatch.setattr(checker, "_load_recordings", lambda _root: [])

    report = checker.validate(tmp_path)

    assert expected_issue in _issue_codes(report)
    assert str(tmp_path) not in json.dumps(report)


def test_unreadable_contract_input_does_not_expose_os_error_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = _contract_path(tmp_path)
    destination.parent.mkdir(parents=True)
    destination.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(checker, "_load_recordings", lambda _root: [])
    original_read_text = Path.read_text

    def unreadable(path: Path, *args: object, **kwargs: object) -> str:
        if path == destination:
            raise PermissionError(13, "denied", str(path))
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    report = checker.validate(tmp_path)

    assert "design_generation_contract_unavailable" in _issue_codes(report)
    assert str(tmp_path) not in json.dumps(report)
