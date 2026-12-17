"""Exercise the S3 report envelope over the real owner's retained behavior run."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tools.quality.validation import check_layer3_gy_intervention_substrate_contract as contract


@pytest.fixture
def emitted_payload(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replay the actual wrapper with the complete run-emitted behavior as input."""
    from polisyos.runtime.quality import intervention_substrate

    root = Path(__file__).resolve().parents[3]
    saved = json.loads((root / contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    monkeypatch.setattr(
        intervention_substrate,
        "intervention_substrate_behavior_report",
        lambda _root: copy.deepcopy(saved["behavior_report"]),
    )
    return contract.build_live_payload(root)


def _validate_equal_saved_and_live(
    payload: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_limitations: dict[str, Any] | None = None,
) -> dict[str, Any]:
    path = tmp_path / contract.OUTPUT_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(contract, "build_live_payload", lambda _root: copy.deepcopy(payload))
    monkeypatch.setattr(
        contract,
        "_live_l6_release_limitations",
        lambda _root: copy.deepcopy(release_limitations or {}),
    )
    return contract.validate(tmp_path)


def test_actual_wrapper_marks_its_constructed_report(
    emitted_payload: dict[str, Any],
) -> None:
    assert emitted_payload.get("synthetic") is True


def test_actual_marked_report_remains_valid(
    emitted_payload: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _validate_equal_saved_and_live(emitted_payload, tmp_path, monkeypatch)
    assert result["status"] == "pass", result
    assert result["behavior_status"] == "pass"
    assert result["release_limitations"] == {}


def test_live_l6_diagnostic_binds_limitation_to_selected_member_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.runtime.quality import intervention_substrate

    source_ref = (
        "repo://production_data/ukraine_agent_simulation_baseline_20260410/"
        "production_bundle/bundles/intervention_bundle_v1/intervention_knob_dictionary.json"
    )
    bundle = SimpleNamespace(
        release_limitations={"intervention_knob_dictionary": "release_bytes_mismatch"},
        source_refs={"intervention_knob_dictionary": source_ref},
    )
    observed_roots: list[Path] = []

    def load_selected(root: Path) -> SimpleNamespace:
        observed_roots.append(root)
        return bundle

    monkeypatch.setattr(intervention_substrate, "load_l6_intervention_substrate", load_selected)
    result = contract._live_l6_release_limitations(tmp_path)

    assert observed_roots == [tmp_path]
    assert result == {
        "l6_intervention_substrate": {
            "bundle_root": intervention_substrate.DEFAULT_L6_BUNDLE_ROOT.as_posix(),
            "member_limitations": {
                "intervention_knob_dictionary": {
                    "limitation": "release_bytes_mismatch",
                    "source_ref": source_ref,
                }
            },
            "authority_effect": (
                "diagnostic_only; does not establish admission or change candidate semantics"
            ),
        }
    }


def test_validation_keeps_release_limitation_outside_pinned_payload_and_serializes_it(
    emitted_payload: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diagnostic = {
        "l6_intervention_substrate": {
            "bundle_root": "production_data/.../production_bundle/bundles",
            "member_limitations": {
                "intervention_knob_dictionary": {
                    "limitation": "release_bytes_mismatch",
                    "source_ref": "repo://production_data/.../intervention_knob_dictionary.json",
                }
            },
            "authority_effect": (
                "diagnostic_only; does not establish admission or change candidate semantics"
            ),
        }
    }
    result = _validate_equal_saved_and_live(
        emitted_payload, tmp_path, monkeypatch, release_limitations=diagnostic
    )

    assert result["status"] == "pass", result
    assert result["release_limitations"] == diagnostic
    assert "release_limitations" not in emitted_payload
    assert json.loads(json.dumps(result, ensure_ascii=False)) == result


def test_text_audit_prints_live_release_limitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report = {
        "status": "pass",
        "artifact": contract.OUTPUT_PATH,
        "outputs": [contract.OUTPUT_PATH],
        "issues": [],
        "behavior_status": "pass",
        "release_limitations": {
            "l6_intervention_substrate": {
                "member_limitations": {
                    "intervention_knob_dictionary": {
                        "limitation": "release_bytes_mismatch",
                        "source_ref": "repo://production_data/.../intervention_knob_dictionary.json",
                    }
                },
                "authority_effect": "diagnostic_only; does not establish admission",
            }
        },
    }
    monkeypatch.setattr(contract, "validate", lambda _root: report)

    assert contract.main(["--repo-root", str(tmp_path), "--output-format", "text"]) == 0
    output = capsys.readouterr().out
    assert "release limitation: l6_intervention_substrate.intervention_knob_dictionary" in output
    assert "release_bytes_mismatch" in output
    assert "diagnostic_only; does not establish admission" in output


@pytest.mark.parametrize("invalid_marker", ["absent", False, None])
def test_validator_refuses_equal_unmarked_live_and_saved_report(
    emitted_payload: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_marker: str | bool | None,
) -> None:
    if invalid_marker == "absent":
        emitted_payload.pop("synthetic", None)
    else:
        emitted_payload["synthetic"] = invalid_marker
    result = _validate_equal_saved_and_live(emitted_payload, tmp_path, monkeypatch)
    assert result["behavior_status"] == "pass"
    assert result["status"] == "fail", result
    assert {issue["code"] for issue in result["issues"]} == {
        "intervention_substrate_report_synthetic_marker_missing"
    }


def test_owner_reads_exact_json_bytes_and_requires_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lifecycle observer needs a complete binary read of owner input."""
    from polisyos.runtime.quality import intervention_substrate

    source = tmp_path / "source.json"
    original = '{\r\n  "subject": "café"\r\n}\r\n'
    source.write_bytes(original.encode("utf-8"))
    read_bytes = Path.read_bytes
    observed: list[bytes] = []

    def observe(path: Path) -> bytes:
        raw = read_bytes(path)
        if path == source:
            observed.append(raw)
        return raw

    monkeypatch.setattr(Path, "read_bytes", observe)
    assert intervention_substrate._read_json_object(source) == {"subject": "café"}
    assert observed == [original.encode("utf-8")]

    source.write_bytes(original.encode("utf-16"))
    with pytest.raises(UnicodeDecodeError):
        intervention_substrate._read_json_object(source)
