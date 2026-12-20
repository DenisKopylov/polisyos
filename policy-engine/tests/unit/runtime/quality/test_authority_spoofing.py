from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.quality.attestation import build_verified_attestation_record
from polisyos.runtime.quality.authority import AuthorityRole
from polisyos.runtime.quality.report_registry import (
    QUALITY_REPORT_RUNTIME_REFS,
    runtime_quality_report_owner_contract,
)
from polisyos.runtime.quality.scorecard import normalize_quality_evidence
from polisyos.runtime.quality.semantic_binding import SEMANTIC_BINDING_SCHEMA_VERSION
from tests._helpers.hds_quality import (
    attestation_material_refs,
    attestation_product_refs,
    blocking_codes,
    complete_job_payload,
    complete_quality_evidence,
    runtime_cas_refs,
    scorecard_for,
    sha,
)

Mutation = Callable[[dict[str, Any], dict[str, Any]], None]


@dataclass(frozen=True)
class SpoofCase:
    expected_code: str
    mutate: Mutation
    persisted_authority_role: AuthorityRole | None = None


def _details(job_payload: dict[str, Any]) -> dict[str, Any]:
    progress = job_payload["progress"]
    assert isinstance(progress, dict)
    details = progress["details"]
    assert isinstance(details, dict)
    return details


def _runtime_refs(job_payload: dict[str, Any]) -> dict[str, str]:
    refs = _details(job_payload)["runtime_quality_refs"]
    assert isinstance(refs, dict)
    return refs


def _authority_envelope(evidence: dict[str, Any], report_key: str) -> dict[str, Any]:
    report = evidence[report_key]
    assert isinstance(report, dict)
    envelope = report["authority_envelope"]
    assert isinstance(envelope, dict)
    return envelope


def _bind_envelope_to_registered_report_owner(
    evidence: dict[str, Any],
    report_key: str,
) -> None:
    """Keep a spoof probe on the projection check after owner identity validation."""
    report = evidence[report_key]
    assert isinstance(report, dict)
    ref_key = QUALITY_REPORT_RUNTIME_REFS[report_key]
    contract = runtime_quality_report_owner_contract(report_key, ref_key)
    assert contract is not None
    envelope = _authority_envelope(evidence, report_key)
    envelope.update(
        {
            "artifact_kind": contract.artifact_kind,
            "schema_name": contract.schema_name,
            "schema_version": contract.schema_version,
            "producer_component": contract.producer_component,
            "producer_version": contract.producer_version,
            "phase": contract.phase,
        }
    )
    status = str(report.get("status") or report.get("quality_status") or "").casefold()
    if status in {"pass", "passed", "ok", "success", "completed", "match"}:
        envelope["validation_status"] = "pass"
    elif status in {"fail", "failed", "error"}:
        envelope["validation_status"] = "fail"
    event = report.get("diagnostic_event")
    runtime_event_ref = report.get("runtime_event_ref") or report.get("diagnostic_event_ref")
    if not runtime_event_ref and isinstance(event, dict):
        runtime_event_ref = event.get("runtime_event_ref") or event.get("event_id")
    if isinstance(runtime_event_ref, str) and runtime_event_ref:
        envelope["runtime_event_ref"] = runtime_event_ref
    event_profile = report.get("runtime_event_manifest_profile_sha256")
    if event_profile is None and isinstance(event, dict):
        event_profile = event.get("runtime_event_manifest_profile_sha256")
    if event_profile is not None:
        envelope["runtime_event_manifest_profile_sha256"] = event_profile


def _diagnostic_events(job_payload: dict[str, Any]) -> list[dict[str, Any]]:
    events = _details(job_payload)["diagnostic_events"]
    assert isinstance(events, list)
    return [event for event in events if isinstance(event, dict)]


def _inject_input_quality_status_pass(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    job_payload["quality_status"] = "pass"


def _inject_progress_runtime_ref(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    _runtime_refs(job_payload)["policy_grounding_matrix_ref"] = sha("0")
    _details(job_payload)["policy_grounding_matrix_ref"] = sha("0")


def _inject_bundle_generated_cas_ref(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    ref_key = QUALITY_REPORT_RUNTIME_REFS["policy_grounding_matrix"]
    report = evidence["policy_grounding_matrix"]
    assert isinstance(report, dict)
    envelope = _authority_envelope(evidence, "policy_grounding_matrix")
    assert envelope["authority_role"] == "packaging_only"
    assert report[ref_key] == envelope["cas_ref"]


def _persisted_report_inputs(
    tmp_path: Path,
    *,
    report_key: str,
    run_suffix: str,
    report_payload: dict[str, Any],
    authority_role: AuthorityRole,
) -> tuple[Any, Any, dict[str, object], dict[str, object]]:
    """Persist with the sibling owner writer and bind its selected ref for scoring."""
    from tests.unit.runtime.quality.test_runtime_quality_report_owner_contract import (
        _persist_report,
    )

    ref_key = QUALITY_REPORT_RUNTIME_REFS[report_key]
    persisted_source = deepcopy(report_payload)
    persisted_source.pop("authority_envelope", None)
    store, result, report, _envelope = _persist_report(
        tmp_path,
        report_key=report_key,
        run_suffix=run_suffix,
        payload=persisted_source,
        derive_closure=True,
        validation_status="fail" if persisted_source.get("status") == "fail" else "pass",
        authority_role=authority_role,
    )
    evidence = normalize_quality_evidence(
        complete_quality_evidence(),
        canary_kind="production",
    )
    evidence[report_key] = report
    job_payload = complete_job_payload(runtime_refs=runtime_cas_refs())
    details = _details(job_payload)
    selected_ref = result.cas_ref
    selected_id = str(selected_ref.artifact_id)
    details[ref_key] = selected_id
    runtime_refs = details["runtime_quality_refs"]
    assert isinstance(runtime_refs, dict)
    runtime_refs[ref_key] = selected_id
    artifact_refs = details.setdefault("runtime_quality_artifact_refs", {})
    assert isinstance(artifact_refs, dict)
    artifact_refs[ref_key] = selected_ref.model_dump(mode="json")
    diagnostic_events = details["diagnostic_events"]
    assert isinstance(diagnostic_events, list)
    for event in diagnostic_events:
        if isinstance(event, dict) and event.get("event_name") == f"{report_key}.persisted":
            event["artifact_ref"] = selected_id
            event["runtime_cas_ref"] = selected_id
    job_payload["job_id"] = result.identity_context.job_id
    job_payload["run_id"] = result.identity_context.run_id
    return store, result, evidence, job_payload


def _inject_fake_approval_readiness(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    progress = job_payload["progress"]
    assert isinstance(progress, dict)
    progress["approval_state"] = "approval_ready"
    progress["approval_eligibility"] = {"eligible": True, "state": "approval_ready"}


def _inject_fake_privacy_security_metadata(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    for report_key in ("privacy_compliance_report", "security_assurance_report"):
        _bind_envelope_to_registered_report_owner(evidence, report_key)
        envelope = _authority_envelope(evidence, report_key)
        envelope["authority_role"] = "readiness_input"
        envelope["provenance_kind"] = "runtime_projection"


def _inject_dashboard_projection_authority(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    _details(job_payload)["dashboard_projection"] = {
        "quality_status": "pass",
        "approval_state": "approval_ready",
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
    }


def _inject_hidden_benchmark_pass(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    evidence["hidden_benchmark_result"] = {
        "schema_version": "policyos.quality_benchmark_result.v1",
        "scenario_pack_kind": "hidden",
        "status": "pass",
        "quality_status": "pass",
        "authority_role": "producer_authority",
        "hidden_answer_token": "HIDDEN-GOLD-ANSWER",
    }


def _inject_fake_provider_quality_ledger(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    _bind_envelope_to_registered_report_owner(evidence, "provider_model_quality_ledger")
    envelope = _authority_envelope(evidence, "provider_model_quality_ledger")
    envelope["provenance_kind"] = "fixture_input"


def _inject_fake_diagnostic_event_id(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    events = _diagnostic_events(job_payload)
    duplicate = deepcopy(events[0])
    duplicate["event_id"] = events[1]["event_id"]
    duplicate["artifact_ref"] = sha("0")
    duplicate["runtime_cas_ref"] = sha("0")
    _details(job_payload)["diagnostic_events"] = [duplicate, *events]


def _inject_sampled_away_serious_event(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    events = _diagnostic_events(job_payload)
    events[0]["sampling"] = {"decision": "sampled_away", "rate": 0.1}
    _details(job_payload)["diagnostic_events"] = events


def _inject_fake_attestation_record(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del evidence
    attestations = _details(job_payload)["trust_boundary_attestations"]
    assert isinstance(attestations, list)
    fake = build_verified_attestation_record(
        boundary_id="runtime_worker",
        material_refs=attestation_material_refs(),
        product_refs=attestation_product_refs(),
    ).model_dump(mode="json", exclude_none=True)
    fake["service_generated"] = False
    retained = [
        record
        for record in attestations
        if not isinstance(record, dict) or record.get("trust_boundary_id") != "runtime_worker"
    ]
    _details(job_payload)["trust_boundary_attestations"] = [fake, *retained]


def _inject_fake_schema_compatibility_decision(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    report = evidence["causal_statistical_validity"]
    assert isinstance(report, dict)
    report["schema_version"] = "policyos.unregistered_quality_report.v999"
    report["schema_compatibility"] = {"decision": "compatible"}


def _inject_fake_semantic_binding_ledger(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    evidence["semantic_binding_ledger"] = {
        "schema_version": SEMANTIC_BINDING_SCHEMA_VERSION,
        "semantic_binding_ref": sha("b"),
        "status": "pass",
    }


def _inject_fake_source_truth_winner(
    evidence: dict[str, Any],
    job_payload: dict[str, Any],
) -> None:
    del job_payload
    evidence["source_truth_conflicts"] = [
        {
            "field_family": "final_claims",
            "failure_code": "hds_fake_source_truth_winner",
            "authoritative_surface": "runtime.canary_bundle",
            "losing_surface": "runtime.dashboard",
            "lost_fields": ["approval_state", "claim_sets"],
            "winner": "runtime.dashboard",
            "owner": "team-policy-semantics",
            "downstream_impact": "Dashboard projection would choose a conflict winner.",
            "next_diagnostic_command": (
                "uv run pytest tests/unit/runtime/quality/test_source_truth_lattice.py -q"
            ),
        }
    ]


SPOOF_CASES = (
    pytest.param(
        SpoofCase(
            expected_code="projection_quality_status_not_authority",
            mutate=_inject_input_quality_status_pass,
        ),
        id="input_payload_quality_status_pass",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_ref_identity_mismatch",
            mutate=_inject_progress_runtime_ref,
        ),
        id="progress_injected_runtime_refs",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_projection_used_as_authority",
            mutate=_inject_bundle_generated_cas_ref,
            persisted_authority_role="packaging_only",
        ),
        id="bundle_generated_cas_looking_refs",
    ),
    pytest.param(
        SpoofCase(
            expected_code="projection_quality_status_not_authority",
            mutate=_inject_fake_approval_readiness,
        ),
        id="fake_approval_readiness",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_projection_used_as_authority",
            mutate=_inject_fake_privacy_security_metadata,
        ),
        id="fake_privacy_security_metadata",
    ),
    pytest.param(
        SpoofCase(
            expected_code="projection_quality_status_not_authority",
            mutate=_inject_dashboard_projection_authority,
        ),
        id="dashboard_projection_promoted_to_authority",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_hidden_benchmark_not_authority",
            mutate=_inject_hidden_benchmark_pass,
        ),
        id="fake_hidden_benchmark_pass",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_unknown_provenance",
            mutate=_inject_fake_provider_quality_ledger,
        ),
        id="fake_provider_quality_ledger",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_event_reconciliation_failed",
            mutate=_inject_fake_diagnostic_event_id,
        ),
        id="fake_diagnostic_event_id",
    ),
    pytest.param(
        SpoofCase(
            expected_code="serious_diagnostic_event_sampled_away",
            mutate=_inject_sampled_away_serious_event,
        ),
        id="sampled_away_serious_event",
    ),
    pytest.param(
        SpoofCase(
            expected_code="attestation_service_generation_failed",
            mutate=_inject_fake_attestation_record,
        ),
        id="fake_attestation_record",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_schema_incompatible",
            mutate=_inject_fake_schema_compatibility_decision,
        ),
        id="fake_schema_compatibility_decision",
    ),
    pytest.param(
        SpoofCase(
            expected_code="semantic_binding_ledger_invalid",
            mutate=_inject_fake_semantic_binding_ledger,
        ),
        id="fake_semantic_binding_ledger",
    ),
    pytest.param(
        SpoofCase(
            expected_code="hds_source_truth_conflict",
            mutate=_inject_fake_source_truth_winner,
        ),
        id="fake_source_of_truth_conflict_winner",
    ),
)


@pytest.mark.parametrize("case", SPOOF_CASES)
def test_authority_spoofing_fails_before_scorecard_or_readiness_closeout(
    case: SpoofCase,
    tmp_path: Path,
) -> None:
    evidence = complete_quality_evidence()
    job_payload = complete_job_payload(runtime_refs=runtime_cas_refs())
    artifact_store = None
    job_id = "job-hds-red-control"
    run_id = "R_hds_red_control"
    if case.persisted_authority_role is not None:
        report_payload = deepcopy(evidence["policy_grounding_matrix"])
        assert isinstance(report_payload, dict)
        artifact_store, result, evidence, job_payload = _persisted_report_inputs(
            tmp_path,
            report_key="policy_grounding_matrix",
            run_suffix="authority-spoof-packaging-role",
            report_payload=report_payload,
            authority_role=case.persisted_authority_role,
        )
        job_id = result.identity_context.job_id
        run_id = result.identity_context.run_id
    case.mutate(evidence, job_payload)

    if artifact_store is None:
        scorecard = scorecard_for(
            job_payload=job_payload,
            quality_evidence=evidence,
            normalize=True,
        )
    else:
        from polisyos.runtime.quality.scorecard import build_quality_scorecard

        scorecard = build_quality_scorecard(
            canary_kind="production",
            job_id=job_id,
            run_id=run_id,
            execution_status="completed",
            job_payload=job_payload,
            run_payload=None,
            provider_preflight={"status": "passed"},
            quality_evidence=evidence,
            artifact_store=artifact_store,
        )

    assert scorecard["quality_status"] == "fail"
    assert scorecard["approval_state"] != "approval_ready"
    assert scorecard["approval_eligibility"]["eligible"] is False

    failures = [
        failure
        for failure in scorecard["blocking_quality_failures"]
        if failure["code"] == case.expected_code
    ]
    assert failures, [failure.get("code") for failure in scorecard["blocking_quality_failures"]]

    failure = failures[0]
    assert failure["failure_code"] == case.expected_code
    assert failure["owner"].startswith("team-")
    assert failure["phase"]
    assert failure["source_surface"]
    assert failure["attempted_authority_upgrade"]
    assert failure["downstream_impact"]
    assert failure["next_diagnostic_command"].startswith("uv run ")


def test_runtime_owned_failing_artifact_keeps_domain_failure_code(tmp_path: Path) -> None:
    evidence = complete_quality_evidence()
    policy_grounding = evidence["policy_grounding_matrix"]
    assert isinstance(policy_grounding, dict)
    policy_grounding["status"] = "fail"
    policy_grounding["issues"] = [
        {
            "code": "scientist_claim_binding_missing",
            "phase": "policy_grounding",
            "next_action": "Repair Scientist claim binding from runtime-owned evidence.",
        }
    ]
    store, result, evidence, job_payload = _persisted_report_inputs(
        tmp_path,
        report_key="policy_grounding_matrix",
        run_suffix="authority-spoof-domain-failure",
        report_payload=policy_grounding,
        authority_role="producer_authority",
    )
    from polisyos.runtime.quality.scorecard import build_quality_scorecard

    scorecard = build_quality_scorecard(
        canary_kind="production",
        job_id=result.identity_context.job_id,
        run_id=result.identity_context.run_id,
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=evidence,
        artifact_store=store,
    )

    assert scorecard["quality_status"] == "fail"
    assert "scientist_claim_binding_missing" in blocking_codes(scorecard)

    failure = next(
        item
        for item in scorecard["blocking_quality_failures"]
        if item["code"] == "scientist_claim_binding_missing"
    )
    assert failure["root_cause_class"] == "runtime_owned_domain_failure"
    assert failure["first_failing_artifact_ref"] == str(result.cas_ref.artifact_id)

    authority_refusal = next(
        item
        for item in scorecard["blocking_quality_failures"]
        if item["code"] == "same_input_closure_owner_not_established"
        and item["first_failing_artifact_ref"] == failure["first_failing_artifact_ref"]
    )
    assert authority_refusal["producer_authority"]["authority_role"] == "producer_authority"
    assert authority_refusal["producer_authority"]["validation_status"] == "fail"
    assert authority_refusal["producer_authority"]["blocking_status"] == "blocking"
    assert not any(
        item["code"] == "hds_unknown_provenance"
        and item.get("first_failing_artifact_ref") == failure["first_failing_artifact_ref"]
        for item in scorecard["blocking_quality_failures"]
    )
