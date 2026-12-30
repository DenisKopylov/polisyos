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


@pytest.fixture
def historical_envelope(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Use the prior passing envelope fields only to isolate wrapper behavior.

    The owner may now refuse a required law relation. Its current behavior is
    exercised separately against the live store, never inferred from this slice.
    """
    from polisyos.runtime.quality import intervention_substrate

    fixture = Path(__file__).parent / "fixtures" / "layer3_gy_intervention_envelope_pass_v1.json"
    saved = json.loads(fixture.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        intervention_substrate,
        "intervention_substrate_behavior_report",
        lambda _root: copy.deepcopy(saved["behavior_report"]),
    )
    return contract.build_live_payload(Path(__file__).resolve().parents[3])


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


def _mark_law_basis_unestablished(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a complete owner-report shape for the known source-relation refusal."""
    behavior = payload["behavior_report"]
    behavior["status"] = "fail"
    refusal = contract.LEGAL_SOURCE_RELATION_REFUSAL_CODE
    behavior["issues"] = [
        {
            "code": "intervention_substrate_law_review_not_established",
            "thresholds": [
                {
                    "threshold_id": f"probe-threshold-{index}",
                    "as_of": f"2026-01-0{index}",
                    "reason": refusal,
                }
                for index in (1, 2)
            ],
        }
    ]
    law_trace = behavior["coverage"]["law_trace"]
    law_trace.update(
        {
            "total": 2,
            "traced": 0,
            "unresolved": 2,
            "identity_symmetric_difference": [],
            "details": [
                {
                    "law_token": f"probe-law-{index}",
                    "knob_id": f"probe-knob-{index}",
                    "status": "unresolved",
                    "reason": refusal,
                }
                for index in (1, 2)
            ],
        }
    )
    behavior["law_credal_consumers"].update(
        {"status": "fail", "source_relative_recognition_passed": False}
    )
    mutation = next(
        row
        for row in behavior["remove_property_mutations"]
        if row["mutation_id"] == contract.LEGAL_PROVISION_MUTATION_ID
    )
    mutation.update({"status": "not_established", "actual_signal": refusal})
    return payload


def _issue_by_code(result: dict[str, Any], code: str) -> dict[str, Any]:
    matches = [issue for issue in result["issues"] if issue.get("code") == code]
    assert len(matches) == 1, result["issues"]
    return matches[0]


def test_actual_wrapper_marks_its_constructed_report(
    emitted_payload: dict[str, Any],
) -> None:
    assert emitted_payload.get("synthetic") is True


def test_historical_marked_report_remains_valid(
    historical_envelope: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _validate_equal_saved_and_live(historical_envelope, tmp_path, monkeypatch)
    assert result["status"] == "pass", result
    assert result["behavior_status"] == "pass"
    assert result["release_limitations"] == {}


def test_validator_keeps_unestablished_required_mutation_as_a_blocking_issue(
    emitted_payload: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _mark_law_basis_unestablished(emitted_payload)
    result = _validate_equal_saved_and_live(payload, tmp_path, monkeypatch)

    issue = _issue_by_code(result, "intervention_substrate_required_mutation_basis_not_established")
    assert result["status"] == "fail"
    assert result["behavior_status"] == "fail"
    assert issue["mutation_ids"] == [contract.LEGAL_PROVISION_MUTATION_ID]
    assert issue["reason_code"] == contract.LEGAL_SOURCE_RELATION_REFUSAL_CODE
    assert issue["threshold_ids"] == ["probe-threshold-1", "probe-threshold-2"]
    mutation = next(
        row
        for row in payload["behavior_report"]["remove_property_mutations"]
        if row["mutation_id"] == contract.LEGAL_PROVISION_MUTATION_ID
    )
    assert mutation["status"] == "not_established"
    assert mutation["actual_signal"] == contract.LEGAL_SOURCE_RELATION_REFUSAL_CODE
    assert not any(
        issue.get("code") == "intervention_substrate_required_mutation_not_red"
        and contract.LEGAL_PROVISION_MUTATION_ID in issue.get("mutation_ids", [])
        for issue in result["issues"]
    )


@pytest.mark.parametrize(
    "incoherence",
    ["missing_review", "wrong_refusal", "wrong_threshold_reason"],
)
def test_validator_rejects_incoherent_unestablished_mutation_basis(
    emitted_payload: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    incoherence: str,
) -> None:
    payload = _mark_law_basis_unestablished(emitted_payload)
    behavior = payload["behavior_report"]
    mutation = next(
        row
        for row in behavior["remove_property_mutations"]
        if row["mutation_id"] == contract.LEGAL_PROVISION_MUTATION_ID
    )
    if incoherence == "missing_review":
        behavior["issues"] = []
    elif incoherence == "wrong_refusal":
        mutation["actual_signal"] = "legal_threshold_review_not_established"
    else:
        behavior["issues"][0]["thresholds"][0]["reason"] = "legal_threshold_review_not_established"

    result = _validate_equal_saved_and_live(payload, tmp_path, monkeypatch)
    issue = _issue_by_code(result, "intervention_substrate_required_mutation_status_incoherent")
    assert result["status"] == "fail"
    assert issue["mutation_ids"] == [contract.LEGAL_PROVISION_MUTATION_ID]
    assert not any(
        row.get("code") == "intervention_substrate_required_mutation_basis_not_established"
        for row in result["issues"]
    )


@pytest.mark.parametrize(
    ("status", "actual_signal", "expected_issue"),
    [
        (
            "green",
            "admitted",
            "intervention_substrate_required_mutation_not_red",
        ),
        (
            "red",
            "different_failure",
            "intervention_substrate_required_mutation_signal_mismatch",
        ),
        (
            "red",
            "law_threshold_unresolved",
            None,
        ),
    ],
)
def test_validator_distinguishes_surviving_and_wrong_required_mutations(
    historical_envelope: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    actual_signal: str,
    expected_issue: str | None,
) -> None:
    mutation = next(
        row
        for row in historical_envelope["behavior_report"]["remove_property_mutations"]
        if row["mutation_id"] == contract.LEGAL_PROVISION_MUTATION_ID
    )
    mutation.update({"status": status, "actual_signal": actual_signal})
    result = _validate_equal_saved_and_live(historical_envelope, tmp_path, monkeypatch)

    if expected_issue is None:
        assert result["status"] == "pass", result["issues"]
        assert not any(
            contract.LEGAL_PROVISION_MUTATION_ID in issue.get("mutation_ids", [])
            for issue in result["issues"]
        )
    else:
        issue = _issue_by_code(result, expected_issue)
        assert result["status"] == "fail"
        assert issue["mutation_ids"] == [contract.LEGAL_PROVISION_MUTATION_ID]


@pytest.mark.parametrize("fault", ["forged_expected_signal", "duplicate_result"])
def test_validator_rejects_incoherent_mutation_rows(
    emitted_payload: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    payload = copy.deepcopy(emitted_payload)
    mutation = next(
        row
        for row in payload["behavior_report"]["remove_property_mutations"]
        if row["mutation_id"] == contract.LEGAL_PROVISION_MUTATION_ID
    )
    if fault == "forged_expected_signal":
        mutation["expected_red_signal"] = "invented_signal"
        expected_reason = "expected_signal_mismatch"
    else:
        payload["behavior_report"]["remove_property_mutations"].append(copy.deepcopy(mutation))
        expected_reason = "duplicate_result"
    result = _validate_equal_saved_and_live(payload, tmp_path, monkeypatch)

    issue = _issue_by_code(result, "intervention_substrate_required_mutation_status_incoherent")
    assert result["status"] == "fail"
    assert issue["mutation_ids"] == [contract.LEGAL_PROVISION_MUTATION_ID]
    assert issue["mutation_observations"][0]["reason"] == expected_reason


def test_missing_observation_is_not_a_mutation_or_a_refused_basis(
    emitted_payload: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    behavior = emitted_payload["behavior_report"]
    rows = behavior["remove_property_mutations"]
    missing = contract.LEGAL_PROVISION_MUTATION_ID
    behavior["remove_property_mutations"] = [row for row in rows if row["mutation_id"] != missing]
    issue = {
        "code": "intervention_substrate_required_mutation_missing",
        "missing_mutations": [missing],
    }
    assert contract._required_mutation_diagnostic_issues(behavior) == [issue]
    result = _validate_equal_saved_and_live(emitted_payload, tmp_path, monkeypatch)
    assert result["status"] == "fail"
    assert issue in result["issues"]


def test_validator_reconciles_the_full_live_legal_basis_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.data_forge.read_api.legal import LegalSourceRelationVerificationMissingError
    from polisyos.lex.knowledge import LegalKnowledgeStore
    from polisyos.lex.knowledge.threshold_review import LegalThresholdReviewError
    from polisyos.runtime.quality import intervention_substrate

    root = Path(__file__).resolve().parents[3]
    seeds = (
        (
            intervention_substrate._REPRESENTATIVE_L3_THRESHOLD_ID,
            intervention_substrate._REPRESENTATIVE_L3_AS_OF,
        ),
        (
            intervention_substrate._FREE_GROW_L3_THRESHOLD_ID,
            intervention_substrate._FREE_GROW_L3_AS_OF,
        ),
    )
    database = root / intervention_substrate.DEFAULT_L3_LEX_DB_PATH
    lex = LegalKnowledgeStore(database, database.parent)
    observed_refusals: dict[tuple[str, str], str] = {}
    try:
        for threshold_id, as_of in seeds:
            try:
                selected = lex.resolve_rule_threshold(threshold_id=threshold_id, as_of=as_of)
            except LegalSourceRelationVerificationMissingError as exc:
                observed_refusals[(threshold_id, as_of)] = exc.refusal.code
            except LegalThresholdReviewError:
                observed_refusals[(threshold_id, as_of)] = "legal_threshold_review_not_established"
            else:
                assert selected is not None, (threshold_id, as_of)
    finally:
        lex.close()

    payload = contract.build_live_payload(root)
    result = _validate_equal_saved_and_live(payload, tmp_path, monkeypatch)
    behavior = payload["behavior_report"]
    mutation = next(
        row
        for row in behavior["remove_property_mutations"]
        if row["mutation_id"] == contract.LEGAL_PROVISION_MUTATION_ID
    )

    if observed_refusals:
        issue = _issue_by_code(
            result, "intervention_substrate_required_mutation_basis_not_established"
        )
        law_review = next(
            row["thresholds"]
            for row in behavior["issues"]
            if row.get("code") == "intervention_substrate_law_review_not_established"
        )
        reported_refusals = {
            (row["threshold_id"], row["as_of"]): row["reason"] for row in law_review
        }
        assert reported_refusals == observed_refusals
        assert result["status"] == "fail"
        assert mutation["status"] == "not_established"
        assert mutation["actual_signal"] == contract.LEGAL_SOURCE_RELATION_REFUSAL_CODE
        assert issue["mutation_ids"] == [contract.LEGAL_PROVISION_MUTATION_ID]
        assert issue["reason_code"] == contract.LEGAL_SOURCE_RELATION_REFUSAL_CODE
        assert issue["threshold_ids"] == sorted({key[0] for key in observed_refusals})
        diagnostics = contract._required_mutation_diagnostic_issues(behavior)
        assert diagnostics == [issue]
        assert issue in result["issues"]
    else:
        assert mutation["status"] == "red"
        assert mutation["actual_signal"] == mutation["expected_red_signal"]
        assert contract._required_mutation_diagnostic_issues(behavior) == []
        assert not any(
            row.get("code", "").startswith("intervention_substrate_required_mutation_")
            for row in result["issues"]
        )
        assert result["status"] == "pass", result["issues"]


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
    historical_envelope: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
        historical_envelope, tmp_path, monkeypatch, release_limitations=diagnostic
    )

    assert result["status"] == "pass", result
    assert result["release_limitations"] == diagnostic
    assert "release_limitations" not in historical_envelope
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
    historical_envelope: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_marker: str | bool | None,
) -> None:
    if invalid_marker == "absent":
        historical_envelope.pop("synthetic", None)
    else:
        historical_envelope["synthetic"] = invalid_marker
    result = _validate_equal_saved_and_live(historical_envelope, tmp_path, monkeypatch)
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
