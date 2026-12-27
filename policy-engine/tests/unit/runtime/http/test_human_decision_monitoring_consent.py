"""Test-only HDS custody integration for exact monitoring consent.

All authority and custody signers in this module are ephemeral fixture keys.
These tests exercise the real local HDS and decision-validity consumers; they
do not establish a production appointment or real human approval.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core.artifacts import artifact_ref_for_manifest
from polisyos.core.artifacts.manifest import (
    ArtifactTenantContextInfo,
    InputRef,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.decision_validity import (
    DecisionMonitoringConsentTerms,
    DecisionMonitoringCostAssessment,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.contracts.feedback import (
    DecisionMonitoringContract,
    MonitoredMetric,
    MonitoringRange,
)
from polisyos.runtime.http.services import human_decision_contracts as contracts
from polisyos.runtime.http.services.control.decision_monitoring_source import (
    DecisionMonitoringMetricSamples,
    DecisionMonitoringSourceDispatchRequest,
    DecisionMonitoringSourceRead,
)
from polisyos.runtime.quality import (
    build_decision_rights_matrix,
    build_delegation_contract,
    build_governance_decision_class_registry,
    build_monitoring_consent_request,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.control_worker import dispatch_one_control_job
from tests._helpers.runtime_http import _build_control_service
from tests.unit.runtime.http import test_human_decision_service as hds_fixtures

_RULE_VERSION = "policyos.layer2.s7.delegation.v1"
_MANDATE_REF = "test://s6/budget-owner-mandate"


def _put_profiled_json(
    store: Any,
    payload: dict[str, Any],
    *,
    tenant_id: str,
    cell_id: str,
    kind: str,
) -> Any:
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _monitoring_case(tmp_path: Path, *, principal_role: str) -> dict[str, Any]:
    """Build a temporary signed production gate around one exact consent request."""
    production_fixture = hds_fixtures._signed_current_production_gate_fixture(tmp_path)
    base = production_fixture.base
    tenant_id = base.adapter_input.tenant_id
    run_id = base.adapter_input.run_id
    cell_id = base.write_context.cell_id
    lineage_key = "lineage.monitoring-consent-test"

    packet_ref = _put_profiled_json(
        base.store,
        {"run_id": run_id, "decision_lineage_key": lineage_key, "test_only": True},
        tenant_id=tenant_id,
        cell_id=cell_id,
        kind="scientist.decision_packet",
    )
    scope_ref = _put_profiled_json(
        base.store,
        {"scope_id": "test-monitoring-scope", "claim_ids": ["claim-a"]},
        tenant_id=tenant_id,
        cell_id=cell_id,
        kind="policyos.scope",
    )

    previous_request = base.source_decision.human_decision_request
    assert previous_request is not None
    source_id = previous_request.disconfirming_evidence_refs[0]
    source_ref = artifact_ref_for_manifest(base.store.get_manifest(source_id))
    monitoring_contract = DecisionMonitoringContract(
        run_id=run_id,
        decision_lineage_key=lineage_key,
        anchor_at=hds_fixtures.NOW,
        metrics=[
            MonitoredMetric(
                metric_id="site-count",
                source_metric_id="site_count",
                baseline_value=10.0,
                confirm_range=MonitoringRange(lower=9.0, upper=11.0),
                refute_range=MonitoringRange(lower=5.0, upper=15.0),
                min_observations=2,
            )
        ],
        notes=["test-only consent contract"],
    )
    from polisyos.scientist.validation import decision_validity

    contract_digest = decision_validity._canonical_sha256(
        monitoring_contract.model_dump(mode="json"),
        forbid_floats=False,
    )
    terms = DecisionMonitoringConsentTerms(
        decision_packet_ref=packet_ref,
        decision_lineage_key=lineage_key,
        monitoring_contract_digest=contract_digest,
        recipient_ref="test://recipient/monitoring-review",
        scope_ref=scope_ref,
        scope_claim_ids=("claim-a",),
        source_refs=(source_ref,),
        cadence_seconds=86_400,
        response_rule="review_required",
        budget_limit_micro_usd=2_000_000,
        expires_at=hds_fixtures.NOW + timedelta(minutes=10),
    )

    case_id = str(packet_ref.artifact_id)
    registry = build_governance_decision_class_registry(
        case_id=case_id,
        rule_version_ref=_RULE_VERSION,
    )
    matrix = build_decision_rights_matrix(
        case_id=case_id,
        governance_decision_classes=registry,
        rule_version_ref=_RULE_VERSION,
    )
    delegation = build_delegation_contract(
        case_id=case_id,
        matrix=matrix,
        governance_decision_classes=registry,
        s6_mandate_record_ref=_MANDATE_REF,
        s6_mandate_firewall_disposition="pass",
        rule_version_ref=_RULE_VERSION,
    )
    request = build_monitoring_consent_request(
        terms,
        delegation,
        s6_mandate_record_ref=_MANDATE_REF,
        s6_mandate_firewall_disposition="pass",
        rule_version_ref=_RULE_VERSION,
        requested_at=hds_fixtures.NOW,
    )
    request = request.model_copy(
        update={
            "disconfirming_evidence_refs": [source_id],
            "five_rights_binding": request.five_rights_binding.model_copy(
                update={"required_information_refs": (source_id,)}
            ),
        }
    )
    request = type(request).model_validate(request.model_dump(mode="json"))

    from polisyos.runtime.quality.agent_action_authority import agent_action_content_hash

    request_digest = agent_action_content_hash(request)
    basis = production_fixture.basis.model_copy(
        update={
            "basis_id": "monitoring-consent-test-basis",
            "basis_ref": "test://production-basis/monitoring-consent",
            "case_id": case_id,
            "governed_action_key": "sha256:" + "a" * 64,
            "decision_request": request,
            "requester_actor_ref": "user:agent-operator",
            "decision_request_ref": request.request_ref,
            "decision_request_digest": request_digest,
            "mandate_record_ref": request.s6_mandate_record_ref,
            "mandate_owner_ref": str(base.principal_payload["actor_ref"]),
            "decision_rights_matrix_ref": request.decision_rights_matrix_ref,
            "required_role": request.required_role,
            "offered_actions": tuple(request.available_actions),
            "valid_from": hds_fixtures.NOW,
            "valid_until": min(
                value
                for value in (
                    terms.expires_at,
                    request.decision_due_at,
                    request.decidable_until,
                )
                if value is not None
            ),
            "authority_boundary": request.authority_boundary,
            "rule_version_ref": request.rule_version_ref,
            "issued_at": hds_fixtures.NOW,
        }
    )
    basis_ref = base.sign_production_basis(basis, True)
    principal_ref = base.sign_principal(
        {
            **base.principal_payload,
            "decision_roles": [principal_role],
        }
    )
    bundle = base.resign_request_bundle(
        request,
        basis_ref=basis_ref,
        principal_ref_override=principal_ref,
    )
    gate_input = contracts.HumanDecisionProductionGateInput(
        tenant_id=tenant_id,
        run_id=run_id,
        source_kind="production_approval",
        source_ref=basis_ref,
        basis_ref=basis_ref,
        basis_digest=basis_ref,
        decision_request_ref=request.request_ref,
        decision_request_digest=request_digest,
        principal_binding_ref=bundle["principal_binding_ref"],
        reviewer_separation_ref=bundle["reviewer_separation_ref"],
        presentation_contract_ref=bundle["presentation_contract_ref"],
        exposure_session_ref=bundle["exposure_session_ref"],
    )

    decision_validity = DecisionValidityService(
        base.store,
        monitoring_consent_record_reader=base.service,
    )
    envelope = DecisionValidityEnvelope(
        decision_lineage_key=lineage_key,
        policy_fingerprint="test-monitoring-consent-policy",
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    decision_validity.register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        envelope=envelope,
        baseline=baseline,
        selected_packet_ref=packet_ref,
    )
    return {
        "base": base,
        "production_fixture": production_fixture,
        "delegation": delegation,
        "request": request,
        "gate_input": gate_input,
        "terms": terms,
        "monitoring_contract": monitoring_contract,
        "decision_validity": decision_validity,
        "packet_ref": packet_ref,
        "tenant_id": tenant_id,
        "run_id": run_id,
    }


def _issue_distinct_revocation_request(case: dict[str, Any]) -> None:
    """Build a new exact request so HDS records revocation as a distinct action."""
    request = build_monitoring_consent_request(
        case["terms"],
        case["delegation"],
        s6_mandate_record_ref=_MANDATE_REF,
        s6_mandate_firewall_disposition="pass",
        rule_version_ref=_RULE_VERSION,
        requested_at=hds_fixtures.NOW,
    )
    source_id = case["request"].disconfirming_evidence_refs[0]
    request = request.model_copy(
        update={
            "disconfirming_evidence_refs": [source_id],
            "five_rights_binding": request.five_rights_binding.model_copy(
                update={"required_information_refs": (source_id,)}
            ),
        }
    )
    request = type(request).model_validate(request.model_dump(mode="json"))
    from polisyos.runtime.quality.agent_action_authority import agent_action_content_hash

    request_digest = agent_action_content_hash(request)
    base = case["base"]
    terms = case["terms"]
    basis = case["production_fixture"].basis.model_copy(
        update={
            "basis_id": "monitoring-consent-revocation-test-basis",
            "basis_ref": "test://production-basis/monitoring-consent-revocation",
            "decision_request": request,
            "case_id": request.case_id,
            "decision_request_ref": request.request_ref,
            "decision_request_digest": request_digest,
            "governed_action_key": "sha256:" + hashlib.sha256(request_digest.encode()).hexdigest(),
            "requester_actor_ref": "user:agent-operator",
            "mandate_record_ref": request.s6_mandate_record_ref,
            "mandate_owner_ref": str(base.principal_payload["actor_ref"]),
            "decision_rights_matrix_ref": request.decision_rights_matrix_ref,
            "valid_from": request.requested_at,
            "issued_at": request.requested_at,
            "rule_version_ref": request.rule_version_ref,
            "required_role": request.required_role,
            "offered_actions": tuple(request.available_actions),
            "valid_until": terms.expires_at,
            "authority_boundary": request.authority_boundary,
        }
    )
    basis_ref = base.sign_production_basis(basis, True)
    principal_ref = base.sign_principal(
        {
            **base.principal_payload,
            "decision_roles": ["budget_owner"],
        }
    )
    bundle = base.resign_request_bundle(
        request,
        basis_ref=basis_ref,
        principal_ref_override=principal_ref,
    )
    case["request"] = request
    case["gate_input"] = contracts.HumanDecisionProductionGateInput(
        tenant_id=case["tenant_id"],
        run_id=case["run_id"],
        source_kind="production_approval",
        source_ref=basis_ref,
        basis_ref=basis_ref,
        basis_digest=basis_ref,
        decision_request_ref=request.request_ref,
        decision_request_digest=request_digest,
        principal_binding_ref=bundle["principal_binding_ref"],
        reviewer_separation_ref=bundle["reviewer_separation_ref"],
        presentation_contract_ref=bundle["presentation_contract_ref"],
        exposure_session_ref=bundle["exposure_session_ref"],
    )


def _create_decision(case: dict[str, Any], *, action: str) -> Any:
    base = case["base"]
    mode = "blocking" if action == "reject" else "ordinary"
    command = contracts.HumanDecisionCreateCommand(
        gate_input=case["gate_input"],
        decision_action=action,
        decision_mode=mode,
        accountability_statement="I choose within this exact test-only monitoring scope.",
        dissent_statement="No additional dissent is recorded in this test fixture.",
        blocking_reason="The budget owner declines this exact monitoring plan."
        if action == "reject"
        else None,
    )
    return hds_fixtures._create_record_with_bound_mutation(
        base.service,
        command,
        bound_permission=base.bound_permission,
        write_context=base.write_context,
    )


def _feedback_test_client(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """Serve the real feedback route over the exact test packet and tenant scope."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from polisyos.core.contracts.runtime import ApiMeta, RunDetails, RunSummary
    from polisyos.core.security import AccessScope
    from polisyos.core.trace.record import RunTerminality
    from polisyos.runtime.http.dependencies import get_runtime_api_context
    from polisyos.runtime.http.routes import debug as debug_routes
    from polisyos.runtime.http.services.feedback import FeedbackService
    from polisyos.runtime.http.services.run_index import IndexedRunRecord

    run_id = case["run_id"]
    tenant_id = case["tenant_id"]
    cell_id = case["base"].write_context.cell_id
    details = RunDetails(
        run_id=run_id,
        source_kind="core_run",
        status="completed",
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    summary = RunSummary(
        run_id=run_id,
        source_kind="core_run",
        status="completed",
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_terminality=RunTerminality.TERMINAL,
    )
    indexed_run = IndexedRunRecord(
        run_id=run_id,
        source_kind="core_run",
        details=details,
        summary=summary,
        run_dir=tmp_path,
        trace_path=None,
        workflow_report_ref=None,
        experiment_state_ref=None,
        decision_packet_ref=case["packet_ref"],
        manifest_errors=(),
    )
    run_index = SimpleNamespace(get_run=lambda requested_run_id: indexed_run)
    feedback = FeedbackService(store=case["base"].store, run_index=run_index)
    runtime_context = SimpleNamespace(run_index=run_index, feedback=feedback)
    app = FastAPI()
    app.include_router(debug_routes.router)
    app.dependency_overrides[get_runtime_api_context] = lambda: runtime_context

    def build_fixture_clock_meta(request: Any, *, source_kinds: list[str]) -> ApiMeta:
        del request
        return ApiMeta(
            request_id="feedback-consent-test-request",
            generated_at=hds_fixtures.NOW,
            source_kinds=source_kinds,
        )

    monkeypatch.setattr(debug_routes, "build_meta", build_fixture_clock_meta)

    @app.middleware("http")
    async def attach_test_access_scope(request: Any, call_next: Any) -> Any:
        request.state.access_scope = AccessScope.for_service(
            tenant_id=tenant_id,
            cell_id=cell_id,
            spiffe_id="test://monitoring-consent-feedback",
        )
        return await call_next(request)

    return TestClient(app)


def test_hds_budget_owner_record_establishes_only_exact_monitoring_consent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real HDS custody can feed the consumer when a test-signed role binding exists."""
    from polisyos.scientist.validation import decision_validity

    case = _monitoring_case(tmp_path, principal_role="budget_owner")
    monkeypatch.setattr(decision_validity, "utc_now", lambda: hds_fixtures.NOW)

    gate = case["base"].service.resolve_gate(
        case["gate_input"],
        bound_permission=case["base"].bound_permission,
    )
    assert gate.status == "available", gate.model_dump(mode="json")
    receipt = _create_decision(case, action="approve")
    assert receipt.record.actor_role == "budget_owner"
    assert receipt.record.decision_action_exercised == "approve"

    record_ref = artifact_ref_for_manifest(case["base"].store.get_manifest(receipt.record_ref))
    validity = case["decision_validity"]
    persisted = validity.record_monitoring_consent(
        str(case["packet_ref"].artifact_id),
        request=case["request"],
        consent_record_ref=record_ref,
        tenant_id=case["tenant_id"],
        run_id=case["run_id"],
    )
    assert persisted == record_ref
    contract_ref = validity.persist_consented_monitoring_contract(
        str(case["packet_ref"].artifact_id),
        contract=case["monitoring_contract"],
        tenant_id=case["tenant_id"],
        run_id=case["run_id"],
    )
    # This profiled ref only satisfies the required argument: absent a configured
    # verifier, the cost assessment reader must reject before resolving any ref.
    with pytest.raises(
        ValueError,
        match="decision_monitoring_cost_verifier_not_configured",
    ):
        validity.bind_monitoring_cost_assessment(
            str(case["packet_ref"].artifact_id),
            monitoring_contract_ref=contract_ref,
            cost_assessment_ref=record_ref,
        )
    state = validity._state.load_packet(str(case["packet_ref"].artifact_id))
    assert state is not None
    assert state.monitoring_consent_binding is not None
    assert state.monitoring_consent_binding.consent_record_ref == record_ref
    assert state.monitoring_contract_ref is not None
    assert state.lifecycle_jobs == []
    assert validity.list_pending_monitoring_jobs() == ()

    with _feedback_test_client(case, tmp_path, monkeypatch) as client:
        response = client.get(f"/api/v1/debug/runs/{case['run_id']}/feedback")
    assert response.status_code == 200, response.text
    meta_generated_at = datetime.fromisoformat(
        response.json()["meta"]["generated_at"].replace("Z", "+00:00")
    )
    assert meta_generated_at == hds_fixtures.NOW
    feedback = response.json()["feedback"]
    lifecycle = feedback["decision_validity"]["lifecycle"]
    consent = lifecycle["monitoring_consent"]
    assert consent["status"] == "approved_pending_cost"
    assert datetime.fromisoformat(consent["terms"]["expires_at"].replace("Z", "+00:00")) > (
        meta_generated_at
    )
    assert consent["consent_record_ref"]["artifact_id"] == str(record_ref.artifact_id)
    assert consent["monitoring_contract_ref"]["artifact_id"] == str(contract_ref.artifact_id)
    assert consent["cost_assessment_ref"] is None
    assert lifecycle["scheduled_jobs"] == []
    assert feedback["decision_validity"]["checked_at"] is not None
    assert feedback["readout"]["monitoring_subscription_status"] == "not_established"
    assert feedback["readout"]["last_checked_at"] is None
    assert feedback["readout"]["next_review_at"] is None
    assert "monitoring_subscription_state_not_persisted" in feedback["readout"]["limitations"]


def test_hds_monitoring_consent_rejects_a_signed_wrong_role(tmp_path: Path) -> None:
    """A test-signed non-budget role cannot produce an admissible consent record."""
    case = _monitoring_case(tmp_path, principal_role="mandate_owner")
    gate = case["base"].service.resolve_gate(
        case["gate_input"],
        bound_permission=case["base"].bound_permission,
    )
    assert gate.status == "blocked"
    assert "DS9-WRONG-ROLE" in {reason.code for reason in gate.reasons}
    records_before = hds_fixtures._human_decision_record_ids(case["base"].store)

    with pytest.raises(
        hds_fixtures._service_module().HumanDecisionUnavailableError,
        match="blocked",
    ):
        _create_decision(case, action="approve")
    assert hds_fixtures._human_decision_record_ids(case["base"].store) == records_before


def test_hds_rejection_never_establishes_monitoring_consent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact reject record remains auditable but does not set consent state."""
    from polisyos.scientist.validation import decision_validity

    case = _monitoring_case(tmp_path, principal_role="budget_owner")
    monkeypatch.setattr(decision_validity, "utc_now", lambda: hds_fixtures.NOW)
    receipt = _create_decision(case, action="reject")
    record_ref = artifact_ref_for_manifest(case["base"].store.get_manifest(receipt.record_ref))

    with pytest.raises(
        ValueError,
        match="decision_monitoring_human_decision_not_admissible",
    ):
        case["decision_validity"].record_monitoring_consent(
            str(case["packet_ref"].artifact_id),
            request=case["request"],
            consent_record_ref=record_ref,
            tenant_id=case["tenant_id"],
            run_id=case["run_id"],
        )
    state = case["decision_validity"]._state.load_packet(str(case["packet_ref"].artifact_id))
    assert state is not None
    assert state.monitoring_consent_binding is None
    assert state.lifecycle_jobs == []


class _FixtureMonitoringSourceDispatcher:
    """Record test-only dispatch events and write a synthetic source receipt.

    The event list observes requests accepted by this fixture boundary. It does
    not model provider billing or establish that an external read was paid.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self._receipts: dict[str, tuple[str, Any]] = {}
        self.calls = 0
        self.requests: list[DecisionMonitoringSourceDispatchRequest] = []
        self.receiver_events: list[dict[str, str]] = []

    def dispatch(self, request: DecisionMonitoringSourceDispatchRequest) -> Any:
        existing = self._receipts.get(request.idempotency_key)
        if existing is not None:
            if existing[0] != request.content_digest():
                raise ValueError("fixture_source_dispatch_idempotency_conflict")
            return existing[1]
        self.calls += 1
        self.requests.append(request)
        receipt = DecisionMonitoringSourceRead(
            idempotency_key=request.idempotency_key,
            request_digest=request.content_digest(),
            decision_packet_ref=request.decision_packet_ref,
            monitoring_contract_ref=request.monitoring_contract_ref,
            consent_record_ref=request.consent_record_ref,
            cost_assessment_ref=request.cost_assessment_ref,
            recipient_ref=request.recipient_ref,
            tenant_id=request.tenant_id,
            cell_id=request.cell_id,
            run_id=request.run_id,
            decision_lineage_key=request.decision_lineage_key,
            consent_terms_digest=request.consent_terms_digest,
            scope_ref=request.scope_ref,
            scope_claim_ids=request.scope_claim_ids,
            source_refs=request.source_refs,
            observed_at=request.minimum_observed_at,
            actual_cost_micro_usd=0,
            observations=(
                DecisionMonitoringMetricSamples(
                    metric_id="site_count",
                    source_ref=request.source_refs[0],
                    values=(10.0, 10.5),
                ),
            ),
        )
        edges = [
            (request.decision_packet_ref, "decision_packet"),
            (request.monitoring_contract_ref, "monitoring_contract"),
            (request.consent_record_ref, "monitoring_consent"),
            (request.cost_assessment_ref, "monitoring_cost_assessment"),
            (request.scope_ref, "monitoring_scope"),
            *[(ref, f"monitoring_source_{index}") for index, ref in enumerate(request.source_refs)],
        ]
        ref = self._store.put_json(
            receipt.model_dump(mode="json"),
            PutOptions(
                kind="runtime.decision_monitoring_source_read",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.runtime.DecisionMonitoringSourceRead",
                    version="1.0",
                ),
                producer=ProducerInfo(
                    component="tests.runtime.decision_monitoring_source",
                    version="1.0.0",
                ),
                inputs=[
                    InputRef(
                        artifact_id=selected.artifact_id,
                        manifest_profile_sha256=selected.manifest_profile_sha256,
                        role=role,
                    )
                    for selected, role in edges
                ],
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=request.tenant_id,
                    cell_id=request.cell_id,
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        self._receipts[request.idempotency_key] = (request.content_digest(), ref)
        self.receiver_events.append(
            {
                "event": "source_read_completed",
                "idempotency_key": request.idempotency_key,
                "request_digest": request.content_digest(),
                "source_read_ref": str(ref.artifact_id),
            }
        )
        return ref


class _FixtureMonitoringCostReader:
    """Return one exact test-only cost fixture; never used in Runtime composition."""

    def __init__(
        self,
        *,
        assessment: DecisionMonitoringCostAssessment,
        assessment_ref: Any,
        tenant_id: str,
        run_id: str,
    ) -> None:
        self._assessment = assessment
        self._assessment_ref = assessment_ref
        self._tenant_id = tenant_id
        self._run_id = run_id

    def read_verified_cost_assessment(
        self,
        assessment_ref: Any,
        *,
        tenant_id: str,
        run_id: str,
    ) -> DecisionMonitoringCostAssessment:
        if (
            assessment_ref != self._assessment_ref
            or tenant_id != self._tenant_id
            or run_id != self._run_id
        ):
            raise ValueError("fixture_cost_scope_mismatch")
        return self._assessment


@pytest.mark.parametrize(
    ("source_dispatch_enabled", "during_dispatch"),
    [(False, None), (True, None), (True, "revoke"), (True, "changed_binding")],
)
def test_durable_monitoring_worker_scopes_and_dispatches_only_with_source_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_dispatch_enabled: bool,
    during_dispatch: str | None,
) -> None:
    """The worker blocks without a port and cold-reads its fresh receipt with one."""
    from polisyos.scientist.validation import decision_validity

    case = _monitoring_case(tmp_path, principal_role="budget_owner")
    monkeypatch.setattr(decision_validity, "utc_now", lambda: hds_fixtures.NOW)
    receipt = _create_decision(case, action="approve")
    consent_ref = artifact_ref_for_manifest(case["base"].store.get_manifest(receipt.record_ref))
    validity: DecisionValidityService = case["decision_validity"]
    packet_ref = case["packet_ref"]
    packet_id = str(packet_ref.artifact_id)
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
    pricing_basis_ref = _put_profiled_json(
        case["base"].store,
        {"test_only": True, "basis": "fixture-only"},
        tenant_id=case["tenant_id"],
        cell_id=case["base"].write_context.cell_id,
        kind="test.monitoring_pricing_basis",
    )
    assessment = DecisionMonitoringCostAssessment(
        decision_packet_ref=packet_ref,
        monitoring_contract_ref=contract_ref,
        consent_record_ref=consent_ref,
        consent_terms_digest=decision_validity._canonical_sha256(
            case["terms"].model_dump(mode="json")
        ),
        pricing_basis_ref=pricing_basis_ref,
        estimated_cost_micro_usd=0,
        budget_limit_micro_usd=case["terms"].budget_limit_micro_usd,
        checked_at=hds_fixtures.NOW,
        valid_until=case["terms"].expires_at,
    )
    cost_ref = _put_profiled_json(
        case["base"].store,
        assessment.model_dump(mode="json"),
        tenant_id=case["tenant_id"],
        cell_id=case["base"].write_context.cell_id,
        kind="scientist.decision_monitoring_cost_assessment",
    )
    cost_reader = _FixtureMonitoringCostReader(
        assessment=assessment,
        assessment_ref=cost_ref,
        tenant_id=case["tenant_id"],
        run_id=case["run_id"],
    )
    validity.bind_monitoring_consent_authorities(
        record_reader=case["base"].service,
        cost_assessment_reader=cost_reader,
    )
    lifecycle_job = validity.bind_monitoring_cost_assessment(
        packet_id,
        monitoring_contract_ref=contract_ref,
        cost_assessment_ref=cost_ref,
    )

    control = _build_control_service(tmp_path, artifact_store=case["base"].store)
    control._decision_validity_service = validity
    source_dispatcher = (
        _FixtureMonitoringSourceDispatcher(case["base"].store) if source_dispatch_enabled else None
    )
    revocation_refs = []
    if source_dispatcher is not None:
        control._registry_providers = replace(
            control._registry_providers,
            decision_monitoring_source_dispatcher=source_dispatcher,
        )
        if during_dispatch == "changed_binding":
            authorize = validity.authorize_scheduled_monitoring_job

            def update_after_dispatch(*args, **kwargs):
                current = authorize(*args, **kwargs)
                if source_dispatcher.calls:
                    return current.model_copy(update={"reason": "changed_after_provider_read"})
                return current

            monkeypatch.setattr(
                validity, "authorize_scheduled_monitoring_job", update_after_dispatch
            )
        if during_dispatch == "revoke":
            dispatch_once = source_dispatcher.dispatch

            def dispatch_then_revoke(request):
                source_ref = dispatch_once(request)
                _issue_distinct_revocation_request(case)
                rejection = _create_decision(case, action="reject")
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
                revocation_refs.append(revocation_ref)
                return source_ref

            source_dispatcher.dispatch = dispatch_then_revoke
    try:
        assert control._control_store.get_job(lifecycle_job.job_id) is None
        assert control.reconcile_pending_decision_monitoring_jobs() == 1
        control_job = control._control_store.get_job(lifecycle_job.job_id)
        assert control_job is not None
        assert control_job.kind == "decision_monitoring"
        assert control_job.run_id == case["run_id"]
        assert control_job.payload_ref is not None

        # Existing-row reconciliation must prove exact readback and remain idempotent.
        assert control.reconcile_pending_decision_monitoring_jobs() == 0
        assert control._control_store.get_job(lifecycle_job.job_id) == control_job

        control._start_external_advisory_memory_maintenance()
        assert control._worker is not None
        control._worker.stop()
        assert control._control_store.get_job(lifecycle_job.job_id) == control_job
        payload_manifest = control._artifact_store.get_manifest(control_job.payload_ref)
        assert payload_manifest.tenant_context == ArtifactTenantContextInfo(
            tenant_id=case["tenant_id"],
            cell_id=case["base"].write_context.cell_id,
        )
        from polisyos.runtime.http.services.control.run_lifecycle import (
            _DecisionMonitoringControlJobPayload,
        )

        persisted_payload = control._load_payload_ref(
            control_job.payload_ref,
            kind="runtime.control_job_payload.decision_monitoring",
        )
        dispatch = _DecisionMonitoringControlJobPayload.model_validate(
            persisted_payload["decision_monitoring"],
            strict=True,
        )
        foreign_scope_dispatch = dispatch.model_copy(update={"tenant_id": "tenant-other"})
        with pytest.raises(
            ValueError,
            match="decision_monitoring_job_payload_manifest_not_established",
        ):
            control._verify_decision_monitoring_job_payload_manifest(
                job=control_job,
                dispatch=foreign_scope_dispatch,
            )
        assert (
            dispatch_one_control_job(
                store=control._control_store,
                handler=control._process_control_job,
                expected_job_id=lifecycle_job.job_id,
            )
            == lifecycle_job.job_id
        )
        completed_job = control._control_store.get_job(lifecycle_job.job_id)
        assert completed_job is not None
        state = validity._state.load_packet(packet_id)
        assert state is not None
        lifecycle = next(job for job in state.lifecycle_jobs if job.job_id == lifecycle_job.job_id)
        if source_dispatcher is None:
            assert completed_job.state == "failed"
            assert (
                completed_job.error_message == "decision_monitoring_source_dispatch_not_configured"
            )
            assert lifecycle.state == "pending"
            assert (
                lifecycle.reason
                == "dispatch_blocked:decision_monitoring_source_dispatch_not_configured"
            )
            assert lifecycle.payload["dispatch_status"] == "blocked"
            assert validity.list_pending_monitoring_jobs() == ()
        elif during_dispatch == "changed_binding":
            assert completed_job.state == "failed"
            assert source_dispatcher.calls == 1
            assert state.latest_monitoring_report_ref is None
            outcome = completed_job.progress["decision_monitoring"]
            assert outcome["request_digest"] == source_dispatcher.requests[0].content_digest()
            assert outcome["authority_failure_code"] == (
                "decision_monitoring_job_current_lifecycle_binding_mismatch"
            )
            verified = source_dispatcher._receipts[lifecycle_job.job_id][1]
            assert outcome["source_read_ref"] == verified.model_dump(mode="json")
            assert outcome["metering_status"] == "consumer_asserted"
        elif during_dispatch == "revoke":
            assert completed_job.state == "failed"
            assert (
                completed_job.error_message
                == "decision_monitoring_source_read_completed_without_current_authority:"
                "decision_monitoring_job_not_pending"
            )
            outcome = completed_job.progress["decision_monitoring"]
            assert outcome["lifecycle_job_id"] == lifecycle_job.job_id
            assert outcome["request_digest"] == source_dispatcher.requests[0].content_digest()
            source_ref = source_dispatcher._receipts[lifecycle_job.job_id][1]
            assert outcome["source_read_ref"]["artifact_id"] == str(source_ref.artifact_id)
            assert outcome["authority_status"] == "not_current"
            assert outcome["authority_failure_code"] == "decision_monitoring_job_not_pending"
            assert outcome["metering_status"] == "consumer_asserted"
            assert outcome["actual_cost_micro_usd"] == 0
            assert len(revocation_refs) == 1
            assert source_dispatcher.calls == 1
            assert state.monitoring_consent_binding is not None
            assert state.monitoring_consent_binding.revocation_record_ref == revocation_refs[0]
            assert state.latest_monitoring_report_ref is None
            assert lifecycle.state == "cancelled"
            assert lifecycle.reason == "monitoring_consent_revoked"
            assert lifecycle.completed_at is None
            assert validity.list_pending_monitoring_jobs() == ()
            assert control.reconcile_pending_decision_monitoring_jobs() == 0
            receiver_events_before_restart = tuple(source_dispatcher.receiver_events)
            assert len(receiver_events_before_restart) == 1
            assert receiver_events_before_restart[0] == {
                "event": "source_read_completed",
                "idempotency_key": lifecycle_job.job_id,
                "request_digest": source_dispatcher.requests[0].content_digest(),
                "source_read_ref": str(source_ref.artifact_id),
            }

            # Reopen both owners against their persisted local state. The new
            # validity service must observe the cancelled lifecycle row, and a
            # newly constructed control service must find no retry to dispatch.
            restarted_validity = DecisionValidityService(case["base"].store)
            restarted_validity.bind_monitoring_consent_authorities(
                record_reader=case["base"].service,
                cost_assessment_reader=cost_reader,
            )
            restarted_control = _build_control_service(
                tmp_path,
                artifact_store=case["base"].store,
            )
            restarted_control._decision_validity_service = restarted_validity
            restarted_control._registry_providers = replace(
                restarted_control._registry_providers,
                decision_monitoring_source_dispatcher=source_dispatcher,
            )
            restarted_state = restarted_validity._state.load_packet(packet_id)
            assert restarted_state is not None
            restarted_lifecycle = next(
                job for job in restarted_state.lifecycle_jobs if job.job_id == lifecycle_job.job_id
            )
            assert restarted_lifecycle.state == "cancelled"
            assert restarted_state.monitoring_consent_binding is not None
            assert (
                restarted_state.monitoring_consent_binding.revocation_record_ref
                == revocation_refs[0]
            )
            assert restarted_state.latest_monitoring_report_ref is None
            assert restarted_validity.list_pending_monitoring_jobs() == ()
            assert restarted_control.reconcile_pending_decision_monitoring_jobs() == 0
            assert (
                dispatch_one_control_job(
                    store=restarted_control._control_store,
                    handler=restarted_control._process_control_job,
                )
                is None
            )
            assert tuple(source_dispatcher.receiver_events) == receiver_events_before_restart
            restarted_job = restarted_control._control_store.get_job(lifecycle_job.job_id)
            assert restarted_job is not None
            assert restarted_job.state == "failed"
            assert restarted_job.progress["decision_monitoring"]["authority_status"] == (
                "not_current"
            )
        else:
            assert completed_job.state == "completed", completed_job.error_message
            assert completed_job.progress["state"] == "completed"
            assert completed_job.progress["phase"] == "decision_monitoring_source_read_and_report"
            decision_progress = completed_job.progress["decision_monitoring"]
            assert decision_progress["lifecycle_job_id"] == lifecycle_job.job_id
            assert (
                decision_progress["source_read_ref"]["artifact_id"]
                == lifecycle.payload["source_read_ref"]
            )
            assert (
                decision_progress["monitoring_report_ref"]["artifact_id"]
                == lifecycle.payload["monitoring_report_ref"]
            )
            assert decision_progress["metering_status"] == "consumer_asserted"
            assert decision_progress["actual_cost_micro_usd"] == 0
            assert lifecycle.state == "completed"
            assert lifecycle.completed_at is not None
            assert lifecycle.payload["dispatch_status"] == "completed"
            assert lifecycle.payload["source_read_ref"]
            assert lifecycle.payload["monitoring_report_ref"]
            assert validity.list_pending_monitoring_jobs() == ()
            assert source_dispatcher.calls == 1
            assert (
                source_dispatcher.dispatch(source_dispatcher.requests[0])
                == (source_dispatcher._receipts[lifecycle_job.job_id][1])
            )
            assert source_dispatcher.calls == 1
            assert control.reconcile_pending_decision_monitoring_jobs() == 0
            from polisyos.core.artifacts import read_core_json_artifact
            from polisyos.scientist.feedback.core import DecisionFeedbackService

            feedback_refs = DecisionFeedbackService(case["base"].store).load_feedback_refs(
                packet_id
            )
            assert feedback_refs.monitoring_report_ref == lifecycle.payload["monitoring_report_ref"]
            report = read_core_json_artifact(
                case["base"].store,
                feedback_refs.monitoring_report_ref,
            ).value
            assert report["metrics"][0]["actual_value"] == 10.5
            assert report["metrics"][0]["observed_count"] == 2
            assert "monitoring_source_currentness:consumer_asserted" in report["notes"]
            report_manifest = case["base"].store.get_manifest(feedback_refs.monitoring_report_ref)
            assert any(
                edge.role == "monitoring_source_read"
                and str(edge.artifact_id) == lifecycle.payload["source_read_ref"]
                for edge in report_manifest.inputs
            )
    finally:
        control.close()


def test_monitoring_consent_revocation_cancels_before_control_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked consent cannot enqueue or dispatch its pending monitoring read."""
    from polisyos.scientist.validation import decision_validity

    case = _monitoring_case(tmp_path, principal_role="budget_owner")
    monkeypatch.setattr(decision_validity, "utc_now", lambda: hds_fixtures.NOW)
    approve = _create_decision(case, action="approve")
    consent_ref = artifact_ref_for_manifest(case["base"].store.get_manifest(approve.record_ref))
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
    pricing_basis_ref = _put_profiled_json(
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
        checked_at=hds_fixtures.NOW,
        valid_until=case["terms"].expires_at,
    )
    cost_ref = _put_profiled_json(
        case["base"].store,
        assessment.model_dump(mode="json"),
        tenant_id=case["tenant_id"],
        cell_id=case["base"].write_context.cell_id,
        kind="scientist.decision_monitoring_cost_assessment",
    )
    validity.bind_monitoring_consent_authorities(
        record_reader=case["base"].service,
        cost_assessment_reader=_FixtureMonitoringCostReader(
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
    assert lifecycle_job.state == "pending"

    with _feedback_test_client(case, tmp_path, monkeypatch) as client:
        response = client.get(f"/api/v1/debug/runs/{case['run_id']}/feedback")
    assert response.status_code == 200, response.text
    meta_generated_at = datetime.fromisoformat(
        response.json()["meta"]["generated_at"].replace("Z", "+00:00")
    )
    assert meta_generated_at == hds_fixtures.NOW
    feedback = response.json()["feedback"]
    lifecycle_summary = feedback["decision_validity"]["lifecycle"]
    consent_summary = lifecycle_summary["monitoring_consent"]
    assert consent_summary["status"] == "scheduled"
    assert datetime.fromisoformat(consent_summary["terms"]["expires_at"].replace("Z", "+00:00")) > (
        meta_generated_at
    )
    assert consent_summary["consent_record_ref"]["artifact_id"] == str(consent_ref.artifact_id)
    assert consent_summary["monitoring_contract_ref"]["artifact_id"] == str(
        contract_ref.artifact_id
    )
    assert consent_summary["cost_assessment_ref"]["artifact_id"] == str(cost_ref.artifact_id)
    scheduled_job = next(
        job for job in lifecycle_summary["scheduled_jobs"] if job["job_id"] == lifecycle_job.job_id
    )
    assert scheduled_job["state"] == "pending"
    assert scheduled_job["reason"] == "signed_monitoring_consent_and_cost_assessment_verified"
    scheduled_at = datetime.fromisoformat(scheduled_job["scheduled_for"].replace("Z", "+00:00"))
    assert scheduled_at == hds_fixtures.NOW
    assert feedback["readout"]["monitoring_subscription_status"] == "not_established"
    assert feedback["readout"]["last_checked_at"] is None
    assert feedback["readout"]["next_review_at"] is None
    assert "monitoring_subscription_state_not_persisted" in feedback["readout"]["limitations"]

    control = _build_control_service(tmp_path, artifact_store=case["base"].store)
    control._decision_validity_service = validity
    source_dispatcher = _FixtureMonitoringSourceDispatcher(case["base"].store)
    control._registry_providers = replace(
        control._registry_providers,
        decision_monitoring_source_dispatcher=source_dispatcher,
    )
    try:
        assert control.reconcile_pending_decision_monitoring_jobs() == 1
        queued = control._control_store.get_job(lifecycle_job.job_id)
        assert queued is not None
        assert queued.state == "pending"

        _issue_distinct_revocation_request(case)
        rejection = _create_decision(case, action="reject")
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
        with _feedback_test_client(case, tmp_path, monkeypatch) as client:
            response = client.get(f"/api/v1/debug/runs/{case['run_id']}/feedback")
        assert response.status_code == 200, response.text
        meta_generated_at = datetime.fromisoformat(
            response.json()["meta"]["generated_at"].replace("Z", "+00:00")
        )
        assert meta_generated_at == hds_fixtures.NOW
        feedback = response.json()["feedback"]
        lifecycle_summary = feedback["decision_validity"]["lifecycle"]
        consent_summary = lifecycle_summary["monitoring_consent"]
        assert consent_summary["status"] == "revoked"
        assert consent_summary["consent_record_ref"]["artifact_id"] == str(consent_ref.artifact_id)
        assert consent_summary["cost_assessment_ref"]["artifact_id"] == str(cost_ref.artifact_id)
        assert consent_summary["revocation_record_ref"]["artifact_id"] == str(
            revocation_ref.artifact_id
        )
        lifecycle_summary_job = next(
            job
            for job in lifecycle_summary["scheduled_jobs"]
            if job["job_id"] == lifecycle_job.job_id
        )
        assert lifecycle_summary_job["state"] == "cancelled"
        assert lifecycle_summary_job["reason"] == "monitoring_consent_revoked"
        assert feedback["decision_validity"]["checked_at"] is not None
        assert feedback["readout"]["monitoring_subscription_status"] == "not_established"
        assert feedback["readout"]["last_checked_at"] is None
        assert feedback["readout"]["next_review_at"] is None
        assert "monitoring_subscription_state_not_persisted" in feedback["readout"]["limitations"]
        stored = validity._state.load_packet(packet_id)
        assert stored is not None
        cancelled = next(job for job in stored.lifecycle_jobs if job.job_id == lifecycle_job.job_id)
        assert cancelled.state == "cancelled"
        assert cancelled.reason == "monitoring_consent_revoked"
        assert cancelled.completed_at is None
        assert validity.list_pending_monitoring_jobs() == ()
        assert control.reconcile_pending_decision_monitoring_jobs() == 0

        assert (
            dispatch_one_control_job(
                store=control._control_store,
                handler=control._process_control_job,
                expected_job_id=lifecycle_job.job_id,
            )
            == lifecycle_job.job_id
        )
        rejected = control._control_store.get_job(lifecycle_job.job_id)
        assert rejected is not None
        assert rejected.state == "failed"
        assert rejected.error_message == "decision_monitoring_job_not_pending"
        assert source_dispatcher.calls == 0
    finally:
        control.close()
