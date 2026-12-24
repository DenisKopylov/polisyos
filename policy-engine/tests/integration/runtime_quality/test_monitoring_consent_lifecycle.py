"""Read back a synthetic consented monitoring lifecycle through current services."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import artifact_ref_for_manifest
from polisyos.core.contracts.decision_validity import DecisionMonitoringCostAssessment
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.control_worker import dispatch_one_control_job
from tests.unit.runtime.http import test_human_decision_monitoring_consent as consent_fixture

if TYPE_CHECKING:
    from pathlib import Path


def test_synthetic_monitoring_grant_readback_review_and_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grant, read, review, and withdraw one test-signed monitoring scope."""
    from polisyos.scientist.validation import decision_validity

    case = consent_fixture._monitoring_case(tmp_path / "consent", principal_role="budget_owner")
    monkeypatch.setattr(decision_validity, "utc_now", lambda: consent_fixture.hds_fixtures.NOW)
    approval = consent_fixture._create_decision(case, action="approve")
    consent_ref = artifact_ref_for_manifest(case["base"].store.get_manifest(approval.record_ref))
    validity: DecisionValidityService = case["decision_validity"]
    packet_id = str(case["packet_ref"].artifact_id)

    validity.record_monitoring_consent(
        packet_id,
        request=case["request"],
        consent_record_ref=consent_ref,
        tenant_id=case["tenant_id"],
        run_id=case["run_id"],
    )
    contract_ref = validity.persist_consented_monitoring_contract(
        packet_id,
        contract=case["monitoring_contract"],
        tenant_id=case["tenant_id"],
        run_id=case["run_id"],
    )
    pricing_basis_ref = consent_fixture._put_profiled_json(
        case["base"].store,
        {"test_only": True, "basis": "fixture-only"},
        tenant_id=case["tenant_id"],
        cell_id=case["base"].write_context.cell_id,
        kind="test.monitoring_pricing_basis",
    )
    assessment = DecisionMonitoringCostAssessment(
        decision_packet_ref=case["packet_ref"],
        monitoring_contract_ref=contract_ref,
        consent_record_ref=consent_ref,
        consent_terms_digest=decision_validity._canonical_sha256(
            case["terms"].model_dump(mode="json")
        ),
        pricing_basis_ref=pricing_basis_ref,
        estimated_cost_micro_usd=0,
        budget_limit_micro_usd=case["terms"].budget_limit_micro_usd,
        checked_at=consent_fixture.hds_fixtures.NOW,
        valid_until=case["terms"].expires_at,
    )
    cost_ref = consent_fixture._put_profiled_json(
        case["base"].store,
        assessment.model_dump(mode="json"),
        tenant_id=case["tenant_id"],
        cell_id=case["base"].write_context.cell_id,
        kind="scientist.decision_monitoring_cost_assessment",
    )
    validity.bind_monitoring_consent_authorities(
        record_reader=case["base"].service,
        cost_assessment_reader=consent_fixture._FixtureMonitoringCostReader(
            assessment=assessment,
            assessment_ref=cost_ref,
            tenant_id=case["tenant_id"],
            run_id=case["run_id"],
        ),
    )
    lifecycle_job = validity.bind_monitoring_cost_assessment(
        packet_id,
        monitoring_contract_ref=contract_ref,
        cost_assessment_ref=cost_ref,
    )

    control = consent_fixture._build_control_service(
        tmp_path / "control", artifact_store=case["base"].store
    )
    control._decision_validity_service = validity
    dispatcher = consent_fixture._FixtureMonitoringSourceDispatcher(case["base"].store)
    control._registry_providers = replace(
        control._registry_providers,
        decision_monitoring_source_dispatcher=dispatcher,
    )
    try:
        assert control.reconcile_pending_decision_monitoring_jobs() == 1
        queued = control._control_store.get_job(lifecycle_job.job_id)
        assert queued is not None and queued.state == "pending"

        with pytest.raises(ValueError, match="decision_monitoring_job_authority_not_current"):
            validity.authorize_scheduled_monitoring_job(
                packet_id,
                lifecycle_job.job_id,
                recipient_ref="test://recipient/changed",
                tenant_id=case["tenant_id"],
                run_id=case["run_id"],
            )
        assert dispatcher.calls == 0
        assert (
            dispatch_one_control_job(
                store=control._control_store,
                handler=control._process_control_job,
                expected_job_id=lifecycle_job.job_id,
            )
            == lifecycle_job.job_id
        )
        completed = control._control_store.get_job(lifecycle_job.job_id)
        assert completed is not None and completed.state == "completed", (
            completed.error_message if completed is not None else "missing control job"
        )
        assert dispatcher.calls == 1

        state = validity._state.load_packet(packet_id)
        assert state is not None
        assert state.latest_monitoring_report_ref is not None
        completed_lifecycle = next(
            item for item in state.lifecycle_jobs if item.job_id == lifecycle_job.job_id
        )
        assert completed_lifecycle.state == "completed"
        assert completed_lifecycle.payload["source_read_ref"]
        assert (
            completed_lifecycle.payload["monitoring_report_ref"]
            == state.latest_monitoring_report_ref
        )
        assert validity.list_pending_monitoring_jobs() == ()

        from polisyos.core.artifacts import read_core_json_artifact
        from polisyos.scientist.feedback.core import DecisionFeedbackService

        feedback_refs = DecisionFeedbackService(case["base"].store).load_feedback_refs(packet_id)
        assert (
            feedback_refs.monitoring_report_ref
            == completed_lifecycle.payload["monitoring_report_ref"]
        )
        report = read_core_json_artifact(
            case["base"].store, feedback_refs.monitoring_report_ref
        ).value
        assert report["metrics"][0]["actual_value"] == 10.5
        assert report["metrics"][0]["observed_count"] == 2

        consent_fixture._issue_distinct_revocation_request(case)
        rejection = consent_fixture._create_decision(case, action="reject")
        revocation_ref = artifact_ref_for_manifest(
            case["base"].store.get_manifest(rejection.record_ref)
        )
        validity.revoke_monitoring_consent(
            packet_id,
            request=case["request"],
            revocation_record_ref=revocation_ref,
            tenant_id=case["tenant_id"],
            run_id=case["run_id"],
        )
        withdrawn = validity._state.load_packet(packet_id)
        assert withdrawn is not None
        assert withdrawn.monitoring_consent_binding is not None
        assert withdrawn.monitoring_consent_binding.revoked_at is not None
        assert withdrawn.monitoring_consent_binding.revocation_record_ref == revocation_ref
        assert withdrawn.latest_monitoring_report_ref == state.latest_monitoring_report_ref
        assert withdrawn.lifecycle_jobs[-1].state == "completed"
        with pytest.raises(ValueError, match="decision_monitoring_consent_not_current"):
            validity.bind_monitoring_cost_assessment(
                packet_id,
                monitoring_contract_ref=contract_ref,
                cost_assessment_ref=cost_ref,
            )
        assert validity.list_pending_monitoring_jobs() == ()
        assert dispatcher.calls == 1
    finally:
        control.close()
