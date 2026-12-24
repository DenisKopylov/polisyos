from __future__ import annotations

import pytest

from tests._helpers.hds_quality import (
    authority_envelope_for,
    blocking_codes,
    bundle_local_runtime_refs,
    complete_job_payload,
    complete_quality_evidence,
    runtime_cas_refs,
    scorecard_for,
    sha,
)


def test_bundle_local_quality_evidence_paths_do_not_satisfy_runtime_ref_gates() -> None:
    scorecard = scorecard_for(
        job_payload=complete_job_payload(runtime_refs=bundle_local_runtime_refs()),
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_bundle_ref_used_as_runtime_ref" in blocking_codes(scorecard)
    assert {
        gate["name"]
        for gate in scorecard["quality_gates"]
        if gate["status"] == "fail" and gate["blocking"]
    } >= {
        "normative_evidence_present",
        "fabric_retrieval_trace_present",
        "foundry_method_evidence_present",
        "policy_grounding_matrix_present",
        "conflict_check_present",
    }


def test_report_embedded_ref_must_match_runtime_cas_ref() -> None:
    evidence = complete_quality_evidence()
    ref_key = "policy_grounding_matrix_ref"
    evidence["policy_grounding_matrix"][ref_key] = sha("0")
    runtime_refs = runtime_cas_refs()

    scorecard = scorecard_for(
        job_payload=complete_job_payload(runtime_refs=runtime_refs),
        quality_evidence=evidence,
        normalize=False,
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_source_truth_conflict" in blocking_codes(scorecard)
    (conflict,) = [
        row for row in scorecard["source_truth_conflicts"] if ref_key in row["lost_fields"]
    ]
    assert conflict["failure_code"] == "hds_runtime_ref_authority_conflict"
    assert set(conflict["cas_refs"]) == {runtime_refs[ref_key], sha("0")}
    (grounding_gate,) = [
        gate
        for gate in scorecard["quality_gates"]
        if gate["name"] == "policy_grounding_matrix_present"
    ]
    assert grounding_gate["status"] == "fail"
    assert grounding_gate["blocking"] is True


@pytest.mark.parametrize("canary_kind", ["research", "governed", "production"])
def test_fixture_only_authority_envelope_blocks_serious_closeout(canary_kind: str) -> None:
    from polisyos.runtime.quality.report_registry import runtime_quality_report_owner_contract

    report_key = "policy_grounding_matrix"
    contract = runtime_quality_report_owner_contract(report_key)
    assert contract is not None
    refs = runtime_cas_refs()
    runtime_ref = refs[contract.ref_key]
    evidence = complete_quality_evidence()
    envelope = authority_envelope_for(
        report_key=report_key, ref_key=contract.ref_key, ref_value=runtime_ref
    )
    envelope.update(
        artifact_kind=contract.artifact_kind,
        schema_name=contract.schema_name,
        schema_version=contract.schema_version,
        producer_component=contract.producer_component,
        producer_version=contract.producer_version,
        phase=contract.phase,
        provenance_kind="fixture_input",
        requested_execution_profile=canary_kind,
        effective_execution_profile=canary_kind,
    )
    evidence[report_key]["authority_envelope"] = envelope
    evidence[report_key][contract.ref_key] = runtime_ref
    if evidence[report_key].get("runtime_event_ref") is not None:
        envelope["runtime_event_ref"] = evidence[report_key]["runtime_event_ref"]

    scorecard = scorecard_for(
        canary_kind=canary_kind,
        job_payload=complete_job_payload(runtime_refs=refs),
        quality_evidence=evidence,
        normalize=False,
    )

    assert scorecard["quality_status"] == "fail"
    (failure,) = [
        row
        for row in scorecard["blocking_quality_failures"]
        if row["code"] == "hds_unknown_provenance"
        and row.get("first_failing_artifact_ref") == runtime_ref
    ]
    assert failure["authority_failure_code"] == "fixture_input_disallowed_for_serious_profile"
    assert failure["root_cause_class"] == "missing_provenance"


def test_malformed_fixture_envelope_is_quarantined_at_ref_intake() -> None:
    from polisyos.runtime.quality.refs import RuntimeQualityAuthorityRefs

    case = "policy_grounding_matrix"
    ref_key = "policy_grounding_matrix_ref"
    evidence = complete_quality_evidence()
    evidence[case]["authority_envelope"] = {
        "authority_kind": "fixture_only",
        "provenance_kind": "fixture",
        "producer": "tests.fixtures.runtime_quality",
        "runtime_event_ref": None,
        "cas_ref": None,
    }
    job = complete_job_payload()
    refs = RuntimeQualityAuthorityRefs.from_runtime_payloads(
        job_payload=job, quality_evidence=evidence
    )
    assert refs.get(ref_key) is None
    assert any(
        issue.key == ref_key
        and issue.path == "$.policy_grounding_matrix.authority_envelope"
        and issue.reason == "malformed_authority_envelope"
        for issue in refs.rejections
    )
    scorecard = scorecard_for(job_payload=job, quality_evidence=evidence, normalize=False)
    assert scorecard["quality_status"] == "fail"
    assert "policy_grounding_matrix_present" in blocking_codes(scorecard)


def test_packaging_only_manifest_cannot_satisfy_producer_authority() -> None:
    from polisyos.runtime.quality.authority import (
        AuthorityEnvelopeError,
        assert_runtime_emitted,
        classify_authority_failure,
    )

    envelope = authority_envelope_for(
        report_key="policy_grounding_matrix",
        ref_key="policy_grounding_matrix_ref",
        ref_value=runtime_cas_refs()["policy_grounding_matrix_ref"],
    )
    envelope["authority_role"] = "packaging_only"
    envelope["provenance_kind"] = "bundle_packaged"

    with pytest.raises(AuthorityEnvelopeError) as exc:
        assert_runtime_emitted(envelope)

    assert exc.value.code == "packaging_used_as_authority"
    classification = classify_authority_failure(
        authority_error_code=exc.value.code,
        envelope=envelope,
        artifact_ref="quality_evidence/quality_scorecard.json",
    )
    assert classification.root_cause_class == "packaging_only_projection"
    assert classification.producer_authority["authority_role"] == "packaging_only"


def test_borrowed_report_authority_envelope_is_not_missing_provenance() -> None:
    from polisyos.runtime.quality.authority import (
        authority_envelope_ownership_issues,
        classify_authority_failure,
    )

    runtime_ref = runtime_cas_refs()["continuous_governance_stale_report_ref"]
    borrowed = authority_envelope_for(
        report_key="production_data_quality",
        ref_key="production_data_quality_report_ref",
        ref_value=runtime_ref,
    )
    borrowed["artifact_ref"] = runtime_ref
    borrowed["cas_ref"] = runtime_ref
    borrowed["output_refs"] = [runtime_ref]
    borrowed["payload_sha256"] = runtime_ref

    issues = authority_envelope_ownership_issues(
        envelope=borrowed,
        report_key="continuous_governance_stale",
        report={
            "schema_version": "policyos.runtime.governance_lifecycle_report.v1",
            "status": "pass",
            "continuous_governance_stale_report_ref": runtime_ref,
        },
        ref_key="continuous_governance_stale_report_ref",
        runtime_ref=runtime_ref,
    )

    assert {issue["code"] for issue in issues} >= {
        "authority_envelope_artifact_kind_mismatch",
        "authority_envelope_schema_mismatch",
    }

    classification = classify_authority_failure(
        authority_error_code="hds_borrowed_authority_envelope",
        envelope=borrowed,
        artifact_ref=runtime_ref,
    )

    assert classification.root_cause_class == "borrowed_authority_envelope"
    assert classification.producer_authority["artifact_kind"] == "production_data_quality"


def test_warn_scorecards_fail_serious_deterministic_closeout() -> None:
    evidence = complete_quality_evidence()
    evidence["provider_model_quality_ledger"] = {
        "schema_version": "policyos.provider_model_quality_ledger.v1",
        "status": "warn",
        "summary": {"status": "warn"},
        "default_model_reviews": [
            {
                "model": "Qwen/Qwen3-235B-A22B-Instruct-2507-FP8",
                "provider": "gateway",
                "action": "require_review",
            }
        ],
    }

    scorecard = scorecard_for(
        canary_kind="production",
        job_payload=complete_job_payload(),
        quality_evidence=evidence,
    )

    assert scorecard["quality_status"] == "fail"
    assert scorecard["approval_state"] == "quality_failed"
    assert "serious_warn_scorecard_blocks_closeout" in blocking_codes(scorecard)


def test_every_runtime_ref_scorecard_gate_requires_authority_envelope_identity() -> None:
    scorecard = scorecard_for(
        job_payload=complete_job_payload(runtime_refs=runtime_cas_refs()),
        quality_evidence=complete_quality_evidence(authority_envelopes=False),
    )

    assert scorecard["quality_status"] == "fail"
    assert "hds_unknown_provenance" in blocking_codes(scorecard)


def _selected_security_assurance_envelope() -> dict[str, str]:
    """Use the physical CAS contract for the registered report owner check."""
    from polisyos.core.security.quality_gates import (
        SECURITY_ASSURANCE_ARTIFACT_KIND,
        SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME,
    )
    from polisyos.runtime.quality.report_registry import RUNTIME_QUALITY_OWNER_PRODUCER_VERSION

    return {
        "artifact_kind": SECURITY_ASSURANCE_ARTIFACT_KIND,
        "schema_name": SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME,
        "schema_version": "1.0",
        "producer_component": "polisyos.runtime.quality.security_assurance_report",
        "producer_version": RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
        "phase": "security_assurance_report",
        "validation_status": "pass",
    }


def test_security_assurance_owner_matches_exact_runtime_artifact_identity() -> None:
    from polisyos.runtime.quality.authority import authority_envelope_ownership_issues

    report = {
        "schema_version": "policyos.security_assurance_report.v1",
        "status": "pass",
    }
    valid = _selected_security_assurance_envelope()

    assert (
        authority_envelope_ownership_issues(
            envelope=valid, report_key="security_assurance_report", report=report
        )
        == []
    )

    wrong_kind = {**valid, "artifact_kind": "runtime.other_security_report"}
    kind_issues = authority_envelope_ownership_issues(
        envelope=wrong_kind, report_key="security_assurance_report", report=report
    )
    assert {issue["code"] for issue in kind_issues} == {"authority_envelope_artifact_kind_mismatch"}

    wrong_schema = {**valid, "schema_name": "polisyos.runtime.OtherQualityReport"}
    schema_issues = authority_envelope_ownership_issues(
        envelope=wrong_schema, report_key="security_assurance_report", report=report
    )
    assert {issue["code"] for issue in schema_issues} == {"authority_envelope_schema_mismatch"}


def test_authority_event_profile_must_match_report_and_reject_malformed_present_values() -> None:
    from polisyos.runtime.quality.authority import authority_envelope_ownership_issues

    event_id = "sha256:" + "a" * 64
    event_profile = "sha256:" + "b" * 64
    report = {
        "schema_version": "policyos.security_assurance_report.v1",
        "status": "pass",
        "runtime_event_ref": event_id,
        "runtime_event_manifest_profile_sha256": event_profile,
    }
    envelope = {
        **_selected_security_assurance_envelope(),
        "runtime_event_ref": event_id,
        "runtime_event_manifest_profile_sha256": event_profile,
    }
    assert (
        authority_envelope_ownership_issues(
            envelope=envelope,
            report_key="security_assurance_report",
            report=report,
        )
        == []
    )
    wrong_profile = {**envelope, "runtime_event_manifest_profile_sha256": "sha256:" + "c" * 64}
    issues = authority_envelope_ownership_issues(
        envelope=wrong_profile,
        report_key="security_assurance_report",
        report=report,
    )
    assert {issue["code"] for issue in issues} == {
        "authority_envelope_runtime_event_profile_mismatch"
    }
    malformed = {**envelope, "runtime_event_manifest_profile_sha256": "present-but-invalid"}
    issues = authority_envelope_ownership_issues(
        envelope=malformed,
        report_key="security_assurance_report",
        report=report,
    )
    assert {issue["code"] for issue in issues} == {
        "authority_envelope_runtime_event_profile_invalid",
        "authority_envelope_runtime_event_profile_mismatch",
    }
