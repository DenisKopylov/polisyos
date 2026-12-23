from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from polisyos.runtime.quality.promotion_sequence import (
    CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION,
)
from tests.unit.runtime.quality.historical_artifacts import (
    GENERATION_CYCLE_V1_BLOB,
    historical_generation_cycle_v1,
    historical_owner_bytes,
)
from tests.unit.runtime.quality.test_generation_cycle_history import _tracked_n6_runs
from tools.quality.validation import check_layer3_gy_generation_cycle_contract as checker

POLICY_ENGINE_ROOT = Path(__file__).resolve().parents[3]


def _issue_codes(report: dict[str, object]) -> set[str]:
    issues = report.get("issues")
    assert isinstance(issues, list)
    return {
        str(issue.get("code")) for issue in issues if isinstance(issue, dict) and issue.get("code")
    }


def test_generation_cycle_payload_rejects_stale_embedded_promotion_receipt() -> None:
    payload = copy.deepcopy(checker.load_contract_payload(POLICY_ENGINE_ROOT))
    promotion = payload["generation_cycle_run"]["promotion_port"]
    receipts = promotion["receipts"]
    assert isinstance(receipts, list) and receipts
    receipt = receipts[0]
    assert isinstance(receipt, dict)
    receipt["schema_version"] = "policyos.policy_design_case.layer3_gy.n9_promotion.v1"
    payload["contract_content_hash"] = checker._contract_content_hash(payload)

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert "embedded_promotion_receipt_invalid" in _issue_codes(report)


def test_generation_cycle_payload_rejects_empty_promotion_receipt_denominator() -> None:
    payload = copy.deepcopy(checker.load_contract_payload(POLICY_ENGINE_ROOT))
    payload["generation_cycle_run"]["promotion_port"]["receipts"] = []
    payload["contract_content_hash"] = checker._contract_content_hash(payload)

    report = checker.validate_payload(payload)

    assert report["status"] == "fail"
    assert "embedded_promotion_receipt_denominator_mismatch" in _issue_codes(report)


def test_lane0_generation_port_binds_each_result_to_its_current_problem() -> None:
    """The scripted Lane-0 candidate stays tied to each exact N6 problem revision."""

    generation_port = checker._Lane0GenerationPort()
    initial_problem = checker._design_problem()
    revised_problem = initial_problem.model_copy(
        update={
            "runtime_hints": {
                **initial_problem.runtime_hints,
                "generation_cycle_grammar": (
                    "seed",
                    "repair:search_ceiling_repair_required",
                ),
            }
        }
    )

    initial_result = asyncio.run(generation_port(initial_problem, cycle_index=0))
    revised_result = asyncio.run(generation_port(revised_problem, cycle_index=1))

    for problem, result in (
        (initial_problem, initial_result),
        (revised_problem, revised_result),
    ):
        problem_ref = checker.gy_content_hash(problem.model_dump(mode="json"))
        assert result.design_problem_ref == problem_ref
        assert len(result.candidates) == 1
        assert result.candidates[0].atom.problem_frame_ref == problem_ref
    assert initial_result.candidates[0].candidate_id == "candidate_lane0_cycle_001"
    assert revised_result.candidates[0].candidate_id == "candidate_lane0_cycle_002"


def test_generation_cycle_writer_reissues_exact_history_with_actual_current_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_session = checker.ConfidenceLedgerSession

    class _SessionProxy:
        @classmethod
        def _for_verification(cls, *args: object, **kwargs: object):
            del cls
            return live_session._for_verification(*args, **kwargs)

        @classmethod
        def from_repo(cls, *args: object, **kwargs: object) -> None:
            del cls, args, kwargs
            raise AssertionError("N6 checker touched the checkout confidence ledger")

    monkeypatch.setattr(
        checker,
        "ConfidenceLedgerSession",
        _SessionProxy,
    )

    emitted = json.loads(checker.build_contract_json_for_write(POLICY_ENGINE_ROOT))
    assert checker.validate_payload(emitted)["status"] == "pass"
    assert emitted["schema_version"] == checker.GENERATION_CYCLE_CONTRACT_SCHEMA_VERSION
    assert emitted["generation_cycle_run"]["source_preservation_receipt"]["status"] == (
        "not_established"
    )
    assert emitted["generation_cycle_run"]["source_handoff_refs"] == []
    assert "synthetic" in emitted, "standalone_report_synthetic_ancestry_absent"
    assert emitted["synthetic"] is emitted["generation_cycle_run"]["synthetic"] is True
    run = emitted["generation_cycle_run"]
    assert len(run["cycles"]) == 2
    assert run["cycles"][0]["grounding"]["status"] == "grounded_shadow"
    assert run["cycles"][0]["terminal_kind"] == "search_ceiling_repair_required"
    assert run["cycles"][1]["grounding"]["status"] == "grounding_gap"
    assert run["cycles"][1]["terminal_kind"] == "acquisition_required"
    assert "novel_cg3" in run["cycles"][1]["grounding"]["issue_codes"]
    assert "candidate_cgf_proposal_id_mismatch" not in run["cycles"][1]["grounding"]["issue_codes"]
    assert "candidate_cgf_raw_hash_mismatch" not in run["cycles"][1]["grounding"]["issue_codes"]
    assert [summary["candidate_id"] for summary in run["candidate_summaries"]] == [
        "candidate_lane0_cycle_001",
        "candidate_lane0_cycle_002",
    ]
    assert [receipt["candidate_id"] for receipt in run["promotion_port"]["receipts"]] == [
        "candidate_lane0_cycle_001",
        "candidate_lane0_cycle_002",
    ]
    assert all(
        receipt["promoted"] is False and receipt["consumer_promotable"] is False
        for receipt in run["promotion_port"]["receipts"]
    )


def test_generation_cycle_check_reports_historical_reissue_without_traceback() -> None:
    committed = historical_owner_bytes(GENERATION_CYCLE_V1_BLOB).decode()

    report = checker._validate_committed_contract_text(POLICY_ENGINE_ROOT, committed)

    assert report["status"] == "fail"
    issues = report["issues"]
    reissues = [
        issue
        for issue in issues
        if issue.get("code") == "embedded_promotion_open_world_reissue_required"
    ]
    assert [issue["receipt_index"] for issue in reissues] == [0, 1]
    assert {issue["historical_schema_version"] for issue in reissues} == {
        "policyos.policy_design_case.layer3_gy.n9_promotion.v3"
    }
    assert {issue["current_schema_version"] for issue in reissues} == {
        CANONICAL_PROMOTION_SEQUENCE_SCHEMA_VERSION
    }
    assert "schema_version_drift" in _issue_codes(report)


def test_generation_cycle_check_rejects_forged_historical_receipt_before_reissue() -> None:
    payload = historical_generation_cycle_v1()
    receipt = payload["generation_cycle_run"]["promotion_port"]["receipts"][0]
    receipt["risk_spend"]["within_budget"] = False
    payload["contract_content_hash"] = checker._contract_content_hash(payload)
    committed = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    report = checker._validate_committed_contract_text(
        POLICY_ENGINE_ROOT,
        committed,
    )

    assert report["status"] == "fail"
    assert "comparison_content_hash_drift" in _issue_codes(report)
    assert "contract_content_hash_drift" not in _issue_codes(report)
    replay = report["n9_replay_measurement"]
    if replay["status"] == "UNRUN":
        assert "n9_final_problem_session_not_reached" in _issue_codes(report)
        assert replay["callback_attempt_count"] == replay["session_open_count"] == 0
        assert replay["n6_gate_observation"]["promotion_port_reason"].startswith(
            "generation_cycle_n6_census_not_established:"
        )
        assert replay["selector_denominator"]["n9_candidate_summaries"] is None
        assert "embedded_promotion_open_world_reissue_required" not in _issue_codes(report)
    else:
        assert "embedded_promotion_open_world_reissue_required" in _issue_codes(report)


@pytest.mark.parametrize("mutation", ["intact", "reformatted", "comparison", "outer", "missing"])
def test_historical_envelope_integrity_precedes_live_currentness(
    tmp_path: Path, mutation: str
) -> None:
    """An unavailable live owner cannot erase an observed historical binding defect."""
    payload = historical_generation_cycle_v1()
    if mutation in {"comparison", "outer"}:
        receipt = payload["generation_cycle_run"]["promotion_port"]["receipts"][0]
        assert receipt["risk_spend"]["within_budget"] is True
        receipt["risk_spend"]["within_budget"] = False
        if mutation == "comparison":
            payload["contract_content_hash"] = checker._contract_content_hash(payload)
    if mutation == "missing":
        del payload["comparison_content_hash"]
        payload["contract_content_hash"] = checker._contract_content_hash(payload)
    destination = tmp_path / checker.OUTPUT_PATH
    destination.parent.mkdir(parents=True)
    destination.write_text(
        json.dumps(
            payload, sort_keys=mutation != "reformatted", indent=2 if mutation == "intact" else None
        ),
        encoding="utf-8",
    )
    report = checker.validate(tmp_path)
    codes = _issue_codes(report)
    replay = report["measurement"]["selector_denominator"]["n6_n9_replay"]
    assert replay["callback_attempt_count"] == replay["session_open_count"] == 0
    assert replay["selector_denominator"]["n9_candidate_summaries"] is None
    if mutation in {"intact", "reformatted"}:
        assert report["status"] == "UNRUN"
        assert "generation_cycle_currentness_reissue_required" in codes
        assert "comparison_content_hash_drift" not in codes
        assert replay["currentness"]["historical_replay"]["status"] == "pass"
    else:
        assert report["status"] == "fail"
        assert report["measurement"]["predicate"]["stage"] == "committed_contract_integrity"
        assert "comparison_content_hash_drift" in codes
        assert ("contract_content_hash_drift" in codes) == (mutation == "outer")


@pytest.mark.parametrize(
    ("field", "replacement", "issue"),
    [
        ("schema_version", "unknown.version", "schema_version_drift"),
        ("denominators", {}, "full_denominator_curated_subset"),
        ("behavioral_mutations", [], "behavioral_mutations_missing"),
    ],
)
def test_rehashed_envelope_still_requires_stored_evidence(
    tmp_path: Path, field: str, replacement: object, issue: str
) -> None:
    payload = historical_generation_cycle_v1()
    payload[field] = replacement
    plan = checker.build_gy_comparison_projection_plan_from_manifest(
        payload,
        manifest=payload["comparison_admission_manifest"],
        owner_rule_registry=checker.canonical_promotion_verification_comparison_owner_rule_registry(),
    )
    checker._set_comparison_identity(payload, plan)
    payload["contract_content_hash"] = checker._contract_content_hash(payload)
    destination = tmp_path / checker.OUTPUT_PATH
    destination.parent.mkdir(parents=True)
    destination.write_text(json.dumps(payload), encoding="utf-8")
    report = checker.validate(tmp_path)
    assert report["status"] == "fail"
    assert _issue_codes(report) == {issue}
    assert (
        report["measurement"]["selector_denominator"]["n6_n9_replay"]["callback_attempt_count"] == 0
    )


def test_generation_cycle_check_rejects_rehashed_stale_live_field() -> None:
    payload = copy.deepcopy(checker.load_contract_payload(POLICY_ENGINE_ROOT))
    payload["compute_economics"]["non_cached_run_visibility"] = "stale_but_structurally_allowed"
    payload["contract_content_hash"] = checker._contract_content_hash(payload)
    committed = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    report = checker._validate_committed_contract_text(
        POLICY_ENGINE_ROOT,
        committed,
    )

    assert report["status"] == "fail"
    assert "generation_cycle_contract_canonical_bytes_drift" in _issue_codes(report)


@pytest.fixture(scope="module")
def current_owner_emission():
    """Run and admit the actual current owner once for bounded transition mutations."""
    with TemporaryDirectory(prefix="n6-reissue-test-") as directory:
        payload, context = asyncio.run(
            checker._build_live_payload_in_verification_namespace(
                POLICY_ENGINE_ROOT, state_root=Path(directory)
            )
        )
        report = checker.validate_payload(payload, repo_root=POLICY_ENGINE_ROOT)
        assert report["status"] == "pass", report.get("issues")
        assert context.comparison_admissions
        yield payload, context.comparison_plan


def test_current_verification_json_separates_candidate_and_release_results() -> None:
    """Real current bytes retain release blockers and cannot replace the archive."""

    stored_path = POLICY_ENGINE_ROOT / checker.OUTPUT_PATH
    original = stored_path.read_bytes()
    current_text = checker.build_current_verification_json(POLICY_ENGINE_ROOT)
    current_payload = json.loads(current_text)
    owner_report = checker.validate_payload(current_payload, repo_root=POLICY_ENGINE_ROOT)
    report = checker.validate_current_verification_json(POLICY_ENGINE_ROOT, current_text)
    run = current_payload["generation_cycle_run"]

    assert run["synthetic"] is True
    assert report["candidate_validation"]["status"] == "pass", report["candidate_validation"]
    assert report["existing_current_owner_validation"] == owner_report
    assert report["authority_provenance"] == "verification"
    assert report["consumer_promotable"] is False
    assert report["historical_equivalence"] == "not_established"
    assert report["current_payload_content_hash"] == current_payload["contract_content_hash"]
    assert report["current_run_ref"] == checker.gy_content_hash(run)
    assert report["typed_strangle_limitation"]["production_single_pass_callers"] == []
    assert report["typed_strangle_limitation"]["parse_errors"] == []
    receipts = run["promotion_port"]["receipts"]
    assert receipts
    assert all(not receipt["promoted"] for receipt in receipts)
    assert all(not receipt["consumer_promotable"] for receipt in receipts)
    assert all(
        receipt["confidence_ledger_projection"]["authority_provenance"] == "verification"
        for receipt in receipts
    )
    assert stored_path.read_bytes() == original

    current_run = copy.deepcopy(run)
    current_run["deployment_identity_status"] = "not_established"
    current_run["deployment_identity"] = None
    current_run["deployment_identity_reason"] = "canonical_loaded_runtime_mismatch"
    changed_payload = copy.deepcopy(current_payload)
    changed_payload["generation_cycle_run"] = current_run
    changed_payload["contract_content_hash"] = checker._contract_content_hash(changed_payload)
    changed_text = json.dumps(changed_payload, sort_keys=True)
    changed_owner_report = checker.validate_payload(
        changed_payload,
        repo_root=POLICY_ENGINE_ROOT,
    )
    changed_report = checker.validate_current_verification_json(
        POLICY_ENGINE_ROOT,
        changed_text,
    )
    assert changed_report["existing_current_owner_validation"] == changed_owner_report
    assert changed_report["historical_equivalence"] == "not_established"
    assert changed_report["consumer_promotable"] is False
    assert changed_report["candidate_validation"]["status"] == "fail"

    for key, value in (("source_state", "available"), ("limitation_refs", ["unverified"])):
        mutated = copy.deepcopy(current_payload)
        for container in (mutated, mutated["generation_cycle_run"]):
            container["strangle_receipt"][key] = value
        mutated["contract_content_hash"] = checker._contract_content_hash(mutated)
        refusal = checker.validate_current_verification_json(
            POLICY_ENGINE_ROOT, json.dumps(mutated)
        )
        assert refusal["candidate_validation"]["status"] == "fail"
        assert _issue_codes(refusal["candidate_validation"]) & {
            "n6_current_verification_strangle_limitations_invalid",
            "generation_cycle_run_invalid",
        }
    assert stored_path.read_bytes() == original


def test_current_v3_requires_authorized_reissue_and_preserves_old_bytes(
    current_owner_emission, tmp_path
):
    """The live v3 run is current, but the old report cannot be restamped as current."""
    from polisyos.runtime.quality.generation_cycle import GENERATION_CYCLE_SCHEMA_VERSION

    live, plan = current_owner_emission
    assert live["generation_cycle_run"]["schema_version"] == GENERATION_CYCLE_SCHEMA_VERSION
    assert (
        checker._persisted_run_currentness_observation(live["generation_cycle_run"])["status"]
        == "pass"
    )
    mismatched_current_run = copy.deepcopy(live["generation_cycle_run"])
    mismatched_identity = "policy-engine-deployment:sha256:" + "f" * 64
    if mismatched_identity == mismatched_current_run["deployment_identity"]:
        mismatched_identity = "policy-engine-deployment:sha256:" + "e" * 64
    mismatched_current_run["deployment_identity"] = mismatched_identity
    assert (
        checker._persisted_run_currentness_observation(mismatched_current_run)["reason_code"]
        == "generation_cycle_currentness_deployment_identity_mismatch"
    )
    destination = tmp_path / checker.OUTPUT_PATH
    destination.parent.mkdir(parents=True)
    original = historical_owner_bytes(GENERATION_CYCLE_V1_BLOB)
    destination.write_bytes(original)

    with pytest.raises(ValueError, match="generation_cycle_governed_reissue_refused"):
        checker._reconcile_frozen_contract(tmp_path, live, plan)
    assert destination.read_bytes() == original
    report = checker.validate(tmp_path)
    assert report["status"] == "UNRUN"
    # This isolated fixture has historical bytes and no source census.
    assert _issue_codes(report) == {
        "generation_cycle_currentness_reissue_required",
        "n6_source_census_not_established",
    }
    assert report["n6_source_census"]["source_verdict"] == "UNRUN"


def test_validator_types_persisted_historical_run_as_currentness_unrun(tmp_path):
    """Old valid history remains replayable but needs an authorized current reissue."""

    historical_run = historical_generation_cycle_v1()["generation_cycle_run"]
    from polisyos.runtime.quality.generation_cycle import validate_generation_cycle_run_history

    assert validate_generation_cycle_run_history(historical_run) == ()
    destination = tmp_path / checker.OUTPUT_PATH
    destination.parent.mkdir(parents=True)
    destination.write_text(
        json.dumps({"generation_cycle_run": historical_run}),
        encoding="utf-8",
    )

    report = checker.validate(tmp_path)

    assert report["status"] == "UNRUN"
    # This isolated fixture has historical bytes and no source census.
    assert _issue_codes(report) == {
        "generation_cycle_currentness_reissue_required",
        "n6_source_census_not_established",
    }
    assert report["n6_source_census"]["source_verdict"] == "UNRUN"
    assert report["measurement"]["predicate"]["result"] == "not_run"
    replay = report["measurement"]["selector_denominator"]["n6_n9_replay"]
    assert replay["callback_attempt_count"] == 0
    assert replay["currentness"]["historical_replay"] == {
        "status": "pass",
        "predicate": "recomputed",
    }


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("historical_schema", "generation_cycle_historical_replay_invalid"),
        ("identity_unknown", "generation_cycle_currentness_reissue_required"),
        ("identity_mismatch", "generation_cycle_currentness_deployment_identity_mismatch"),
    ],
)
def test_currentness_gate_refuses_historical_or_mismatched_identity(
    current_owner_emission, mutation, expected_reason
):
    """Run schema and owner identity, not markers alone, determine currentness."""
    emitted, _plan = current_owner_emission
    run_payload = copy.deepcopy(emitted["generation_cycle_run"])
    if mutation == "historical_schema":
        run_payload["schema_version"] = "policyos.runtime.generation_cycle_controller.v2"
        run_payload.pop("deployment_identity_status", None)
        run_payload.pop("deployment_identity", None)
        run_payload.pop("deployment_identity_reason", None)
    if mutation == "identity_unknown":
        run_payload["deployment_identity_status"] = "not_established"
        run_payload["deployment_identity"] = None
        run_payload["deployment_identity_reason"] = "canonical_loaded_runtime_mismatch"
    elif mutation == "identity_mismatch":
        run_payload["deployment_identity"] = "policy-engine-deployment:sha256:" + "f" * 64
        if (
            run_payload["deployment_identity"]
            == emitted["generation_cycle_run"]["deployment_identity"]
        ):
            run_payload["deployment_identity"] = "policy-engine-deployment:sha256:" + "e" * 64

    observed = checker._persisted_run_currentness_observation(run_payload)
    if mutation == "historical_schema":
        assert observed["status"] == "fail"
        assert observed["reason_code"] == expected_reason
        assert observed["historical_replay_status"] == "fail"
    else:
        assert observed["status"] == "UNRUN"
        assert observed["reason_code"] == expected_reason


def test_genuine_v2_run_replays_but_currentness_requires_reissue() -> None:
    """One repository v2 record remains historically valid and currentness-unrun."""
    _tracked_file_count, occurrences = _tracked_n6_runs()
    run = next(
        payload
        for _path, _pointer, payload in occurrences
        if payload.get("schema_version") == "policyos.runtime.generation_cycle_controller.v2"
    )

    observed = checker._persisted_run_currentness_observation(run)

    assert observed["status"] == "UNRUN"
    assert observed["reason_code"] == "generation_cycle_currentness_reissue_required"
    assert observed["historical_replay"] == {"status": "pass", "predicate": "recomputed"}


def test_current_epoch_keeps_strict_complete_projection(current_owner_emission):
    """The real canonical freshness owner rejects a changed full report envelope."""
    emitted, plan = current_owner_emission
    changed = copy.deepcopy(emitted)
    changed.pop("capture_wall_time_seconds", None)
    changed["unrelated_governing_value"] = {"synthetic": True, "value": "changed"}
    checker._set_comparison_identity(changed, plan)
    changed["contract_content_hash"] = checker._contract_content_hash(changed)
    report = checker._validate_committed_contract_text(
        POLICY_ENGINE_ROOT, json.dumps(changed, indent=2, sort_keys=True) + "\n"
    )
    assert report["status"] == "fail"
    assert "generation_cycle_contract_canonical_bytes_drift" in _issue_codes(report)
