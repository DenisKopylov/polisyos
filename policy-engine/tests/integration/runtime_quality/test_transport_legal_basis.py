"""Prove the exact local legal-action/transport-run join and its refusal edges."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    InputRef,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.ir import NormPack, NormRef, NormRule, RuleType
from polisyos.ir.analytics.causal import persist_causal_effect_report
from polisyos.ir.analytics.causal_graph import persist_causal_graph_model
from polisyos.ir.analytics.context import ContextProfile, IncomeLevel
from polisyos.ir.analytics.transportability import TransportabilityCandidateRequestV1
from polisyos.ir.governance import InterventionSpec
from polisyos.ir.loading import CitationRef, DocumentRef
from polisyos.runtime.http.services.run_index import RunIndexService
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTarget,
    LegalAppointmentWithdrawal,
    LegalCheckReviewDecision,
    LegalCheckReviewInput,
    LegalCheckReviewMandate,
    LegalCheckReviewSelection,
    LegalCompetenceAppointment,
    execute_legal_action_applicability,
    persist_legal_appointment_withdrawal,
    persist_legal_check_review_decision,
    persist_legal_check_review_mandate,
    persist_legal_competence_appointment,
)
from polisyos.runtime.quality.transport_legal_basis import (
    RuntimeTransportRunSelection,
    read_runtime_transport_legal_basis,
)
from polisyos.scientist.orchestration.engine import REPORT_LEGAL_REPORT_REF
from tests._helpers.candidate_mechanism_registry import (
    district_funding_action,
    district_funding_policy,
)
from tests._helpers.legal_action_applicability import (
    LEGAL_SCOPE,
    LocalSigner,
    build_legal_action_fixture,
    fixture_instrument,
)
from tests.integration.runtime_quality.test_conditional_transport_candidate_served import (
    _OUTCOME,
    _PROFILE_ID,
    _PROFILE_REVISION,
    _SELECTION,
    _TREATMENT,
    _run_transportability_node,
    _source_graph,
    _source_report,
)
from tools.ops_runners._cli_transport_legal_basis import run_transport_legal_basis_review


def _persist_norm_pack(store: FileSystemCAS, as_of: date) -> ArtifactRef:
    citation = CitationRef(
        doc=DocumentRef(doc_id="doc.notice_act", doc_version_id="docv.n1"),
        fragment_id="frag.section_8",
    )
    pack = NormPack(
        pack_id="controlled.transport.legal.basis",
        jurisdiction="test",
        effective_date=as_of.isoformat(),
        norms=[
            NormRule(
                norm_id="controlled.notice_days",
                rule_type=RuleType.OBLIGATION,
                description="The prior notice period must be at least fourteen days.",
                provision_refs=[NormRef(provision_id="frag.section_8", citations=[citation])],
                backend_metadata={
                    "predicate_id": "notice_days",
                    "operator": ">=",
                    "value_decimal": "14",
                    "value_text": "14",
                    "unit_id": None,
                },
            )
        ],
    )
    return store.put_json(
        pack.model_dump(mode="json"),
        PutOptions(
            kind="lex.norm_pack",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.NormPack", version="1.0"),
        ),
        return_selected_profile=True,
    )


def _make_policy_target(
    store: FileSystemCAS,
) -> LegalActionTarget:
    scope = LEGAL_SCOPE.model_copy(update={"population": "resident"})
    action = district_funding_action(_TREATMENT)
    action_payload = action.model_dump(mode="json")
    action_payload.update(
        {
            "lex_provision_ref": "notice_rule",
            "target_population_type": scope.population,
            "target_region_ids": [scope.territory],
            "params": {
                "purpose": scope.purpose,
                "recipient": scope.recipient,
                "audience": scope.audience,
                "target_world_slot": _TREATMENT,
                "rate": ".25",
            },
        }
    )
    selected_action = InterventionSpec.model_validate(action_payload)
    policy = district_funding_policy("transport_legal_basis_policy_v1", selected_action)
    policy_ref = store.put_json(
        policy.model_dump(mode="json"),
        PutOptions(
            kind="ir.policy_spec",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.PolicySpec", version="1.0"),
        ),
        return_selected_profile=True,
    )
    return LegalActionTarget(
        step_id=_TREATMENT,
        policy_ref=policy_ref,
        requirement_id="notice_rule",
        scope=scope,
    )


def _selection_for_run(
    *,
    target: LegalActionTarget,
    run_id: str,
    run_ref: ArtifactRef,
    finalization_ref: ArtifactRef,
    report_ref: ArtifactRef,
    norm_pack_ref: ArtifactRef,
    as_of: date,
) -> LegalCheckReviewSelection:
    return LegalCheckReviewSelection(
        target=target,
        run_id=run_id,
        rule_id="controlled.notice_days",
        as_of=as_of,
        run_ref=run_ref,
        finalization_ref=finalization_ref,
        report_ref=report_ref,
        norm_pack_ref=norm_pack_ref,
    )


@pytest.mark.integration
def test_current_local_action_basis_is_bound_to_exact_candidate_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(UTC)
    known_at = now + timedelta(hours=6)
    as_of = known_at.date()
    tenant_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    cell_id = "cell-transport-legal-basis"
    store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id)
    target = _make_policy_target(store)
    case = build_legal_action_fixture(
        store,
        targets=(target,),
        as_of=as_of,
        known_at=known_at,
        tmp_path=tmp_path / "legal-sources",
    )
    norm_pack_ref = _persist_norm_pack(store, as_of)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        ir_store = ensure_ir_artifact_store(store)
        registry = build_default_registry_bundle(store, return_selected_profile=True)
        source_report_ref = persist_causal_effect_report(
            ir_store,
            _source_report(),
            return_selected_profile=True,
        )
        source_graph = _source_graph()
        source_graph_ref = persist_causal_graph_model(
            ir_store,
            source_graph,
            return_selected_profile=True,
        )
        graph_ref = persist_causal_graph_model(
            ir_store,
            source_graph,
            inputs=[
                InputRef(
                    artifact_id=source_graph_ref.artifact_id,
                    manifest_profile_sha256=source_graph_ref.manifest_profile_sha256,
                    role="data_graph",
                )
            ],
            return_selected_profile=True,
        )

    candidate_request = TransportabilityCandidateRequestV1(
        schema_version="1.0",
        profile_id=_PROFILE_ID,
        profile_revision=_PROFILE_REVISION,
        selection_identity=_SELECTION,
    )
    params = {
        "conditional_transport_request": candidate_request.model_dump(mode="json"),
        "query_treatment": _TREATMENT,
        "query_outcome": _OUTCOME,
        "transport_solver_mode": "simplified",
        "source_context": ContextProfile(
            context_id="source", countries=["source-country"], income_level=IncomeLevel.HIGH
        ).model_dump(mode="json"),
        "target_context": ContextProfile(
            context_id="target",
            countries=[target.scope.territory],
            income_level=IncomeLevel.LOW,
        ).model_dump(mode="json"),
        "as_of": as_of.isoformat(),
        "known_at": known_at.isoformat(),
        "jurisdiction": target.scope.jurisdiction,
        "purpose": target.scope.purpose,
        "recipient": target.scope.recipient,
        "audience": target.scope.audience,
    }
    run_id, result_ref, result, execution, run_outputs = _run_transportability_node(
        store=store,
        registry_bundle_ref=registry.bundle_ref,
        source_report_ref=source_report_ref,
        graph_ref=graph_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
        request_params=params,
        legal_policy_ref=target.policy_ref,
        legal_norm_pack_ref=norm_pack_ref,
    )
    node_errors = [
        record.error.model_dump(mode="json")
        for record in execution.report.nodes
        if record.error is not None
    ]
    assert result_ref is not None and result is not None, node_errors or execution.report.nodes
    assert execution.run_ref is not None
    assert execution.state.reports_index.get(REPORT_LEGAL_REPORT_REF) is not None
    finalizations = [
        ref for ref in run_outputs if ref.kind == "scientist.workflow_state_finalization"
    ]
    assert len(finalizations) == 1

    run_index = RunIndexService(store=store, core_runs_root=store.root / "runs")
    indexed = run_index.get_run(run_id)
    assert indexed.details.finished_at is not None
    assert indexed.details.manifest_ref is not None
    assert indexed.experiment_state_ref is not None
    from polisyos.runtime.http.routes.runs import _conditional_transport_candidate_for_indexed_run

    candidate_projection = _conditional_transport_candidate_for_indexed_run(indexed, store=store)
    assert candidate_projection is not None

    reviewer = LocalSigner.make("test-independent-calculation-reviewer")
    appointment = LegalCompetenceAppointment(
        role="legal_check_reviewer",
        institution="test-independent-calculation-review-board",
        holder=reviewer.name,
        holder_public_key_pem=reviewer.public_pem,
        scope=target.scope,
        action_ids=(target.step_id,),
        appointing_instrument_ref=case.instrument_ref,
        delegation_ref=fixture_instrument(store, "independent calculation review delegation"),
        valid_from=as_of - timedelta(days=1),
        valid_until=known_at.date() + timedelta(days=1),
    )
    appointment_ref = case.registrar.sign(
        store, persist_legal_competence_appointment(store, appointment)
    )
    reviewed_at = known_at - timedelta(minutes=10)
    selection = _selection_for_run(
        target=target,
        run_id=run_id,
        run_ref=indexed.details.manifest_ref,
        finalization_ref=finalizations[0],
        report_ref=execution.state.reports_index[REPORT_LEGAL_REPORT_REF],
        norm_pack_ref=norm_pack_ref,
        as_of=as_of,
    )
    mandate = LegalCheckReviewMandate(
        selection=selection,
        review_appointment_ref=appointment_ref,
        valid_from=as_of - timedelta(days=1),
        valid_until=known_at.date() + timedelta(days=1),
    )
    mandate_ref = case.registrar.sign(store, persist_legal_check_review_mandate(store, mandate))
    decision = LegalCheckReviewDecision(
        mandate_ref=mandate_ref,
        reviewed_at=reviewed_at,
        disposition="confirm",
    )
    decision_ref = reviewer.sign(store, persist_legal_check_review_decision(store, decision))
    docket = case.docket.model_copy(
        update={
            "previous_ref": case.request.docket_ref,
            "published_at": known_at - timedelta(minutes=5),
            "appointment_refs": (*case.docket.appointment_refs, appointment_ref),
            "mandate_refs": (mandate_ref,),
            "decision_refs": (decision_ref,),
        }
    )
    docket_ref, trust = case.publish(docket)
    checked_request = case.request.model_copy(
        update={
            "docket_ref": docket_ref,
            "legal_checks": (
                LegalCheckReviewInput(
                    selection=selection,
                    mandate_ref=mandate_ref,
                    decision_ref=decision_ref,
                ),
            ),
        }
    )
    assessment_ref = execute_legal_action_applicability(store, checked_request, trust=trust)
    run_selection = RuntimeTransportRunSelection(
        run_id=indexed.run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        status=indexed.details.status,
        finished_at=indexed.details.finished_at,
        manifest_ref=indexed.details.manifest_ref,
        final_state_ref=indexed.experiment_state_ref,
        root_artifacts=tuple(indexed.details.root_artifacts),
    )
    result_read = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=assessment_ref,
        trust=trust,
    )
    assert result_read.status == "limited", result_read.reason_code
    assert result_read.reason_code == "current_local_basis_bound_to_exact_candidate_calculation"
    assert result_read.legal_action_status == "admissible"
    assert result_read.current_docket == "current_in_selected_profile"
    assert result_read.trust_root_provenance == "caller_supplied_not_established"
    assert result_read.general_legal_authorization == "blocked"
    assert result_read.transport_effect_authority == "not_established"
    assert result_read.publication_authority == "blocked"
    assert result_read.transport_result_ref is not None
    assert result_read.transport_result_ref.model_dump(mode="json") == result_ref.model_dump(
        mode="json"
    )
    assert result_read.query_treatment == _TREATMENT
    assert result_read.query_outcome == _OUTCOME
    assert result_read.graph_ref is not None
    assert result_read.graph_ref.model_dump(mode="json") == graph_ref.model_dump(mode="json")
    assert result.candidate_diagnostics is not None
    input_state_edge = next(
        edge
        for edge in result.candidate_diagnostics.inputs.lineage_refs
        if edge.role == "transportability_input_state"
    )
    assert any(
        ref.kind == "scientist.experiment_state"
        and str(ref.artifact_id) == str(input_state_edge.artifact_id)
        and str(ref.manifest_profile_sha256) == str(input_state_edge.manifest_profile_sha256)
        for ref in result_read.exact_inputs_read
    )

    missing_root = read_runtime_transport_legal_basis(
        store,
        run=run_selection.model_copy(update={"root_artifacts": run_selection.root_artifacts[:-1]}),
        assessment_ref=assessment_ref,
        trust=trust,
    )
    assert missing_root.status == "blocked"
    assert missing_root.reason_code == "transport_legal_basis_run_roots_not_exact"

    substituted_report_selection = selection.model_copy(update={"report_ref": source_report_ref})
    substituted_report_request = checked_request.model_copy(
        update={
            "legal_checks": (
                LegalCheckReviewInput(
                    selection=substituted_report_selection,
                    mandate_ref=mandate_ref,
                    decision_ref=decision_ref,
                ),
            )
        }
    )
    substituted_report_assessment = execute_legal_action_applicability(
        store, substituted_report_request, trust=trust
    )
    substituted_report = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=substituted_report_assessment,
        trust=trust,
    )
    assert substituted_report.status == "blocked"
    assert substituted_report.reason_code == "transport_legal_basis_same_run_review_not_confirmed"

    substituted_manifest_ref = run_selection.manifest_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    substituted_manifest = read_runtime_transport_legal_basis(
        store,
        run=run_selection.model_copy(update={"manifest_ref": substituted_manifest_ref}),
        assessment_ref=assessment_ref,
        trust=trust,
    )
    assert substituted_manifest.status == "blocked"

    trust_path = tmp_path / "trust.json"
    assessment_path = tmp_path / "assessment-ref.json"
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")
    assessment_path.write_text(assessment_ref.model_dump_json(), encoding="utf-8")
    cli_status = run_transport_legal_basis_review(
        argparse.Namespace(
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            assessment=assessment_path,
            trust=trust_path,
            cas_root=store.root,
            runs_dir=store.root / "runs",
        )
    )
    assert cli_status == 0
    cli_readback = json.loads(capsys.readouterr().out)
    assert cli_readback["status"] == "limited"
    assert cli_readback["legal_action_status"] == "admissible"
    assert cli_readback["trust_root_provenance"] == "caller_supplied_not_established"
    assert cli_readback["general_legal_authorization"] == "blocked"
    assert cli_readback["publication_authority"] == "blocked"
    wrong_scope_cli_status = run_transport_legal_basis_review(
        argparse.Namespace(
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id="cell-outside-run-scope",
            assessment=assessment_path,
            trust=trust_path,
            cas_root=store.root,
            runs_dir=store.root / "runs",
        )
    )
    assert wrong_scope_cli_status == 1

    old_basis = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=case.ref,
        trust=trust,
    )
    assert old_basis.status == "blocked"
    assert old_basis.reason_code == "legal_action_newer_docket_available_at_knowledge_cut"

    substituted_time = checked_request.model_copy(
        update={"known_at": checked_request.known_at + timedelta(hours=1)}
    )
    substituted_time_ref = execute_legal_action_applicability(store, substituted_time, trust=trust)
    changed_time = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=substituted_time_ref,
        trust=trust,
    )
    assert changed_time.status == "blocked"
    assert changed_time.reason_code == "transport_legal_basis_calculation_time_or_query_mismatch"

    changed_scope_target = target.model_copy(
        update={"scope": target.scope.model_copy(update={"territory": "south"})}
    )
    changed_scope = checked_request.model_copy(
        update={"targets": (changed_scope_target,), "legal_checks": ()}
    )
    changed_scope_ref = execute_legal_action_applicability(store, changed_scope, trust=trust)
    wrong_scope = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=changed_scope_ref,
        trust=trust,
    )
    assert wrong_scope.status == "blocked"
    assert wrong_scope.reason_code == "transport_legal_basis_action_not_currently_admissible"

    changed_step_target = target.model_copy(update={"step_id": "unrelated_action"})
    changed_step = checked_request.model_copy(
        update={"targets": (changed_step_target,), "legal_checks": ()}
    )
    changed_step_ref = execute_legal_action_applicability(store, changed_step, trust=trust)
    wrong_step = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=changed_step_ref,
        trust=trust,
    )
    assert wrong_step.status == "blocked"
    assert wrong_step.reason_code == "transport_legal_basis_query_action_not_unique"

    withdrawal_time = known_at - timedelta(minutes=20)
    withdrawal = LegalAppointmentWithdrawal(
        appointment_ref=case.act.appointment_ref,
        instrument_ref=fixture_instrument(store, "withdrawal record for assigned issuer"),
        recorded_at=withdrawal_time,
        effective_from=as_of,
        reason="controlled test withdrawal removes the active issuer assignment",
    )
    withdrawal_ref = case.registrar.sign(
        store, persist_legal_appointment_withdrawal(store, withdrawal)
    )
    withdrawn_docket = docket.model_copy(
        update={
            "previous_ref": docket_ref,
            "published_at": known_at - timedelta(minutes=1),
            "withdrawal_refs": (*docket.withdrawal_refs, withdrawal_ref),
        }
    )
    withdrawn_docket_ref, withdrawn_trust = case.publish(withdrawn_docket)
    withdrawn_request = checked_request.model_copy(update={"docket_ref": withdrawn_docket_ref})
    withdrawn_assessment_ref = execute_legal_action_applicability(
        store, withdrawn_request, trust=withdrawn_trust
    )
    after_withdrawal = read_runtime_transport_legal_basis(
        store,
        run=run_selection,
        assessment_ref=withdrawn_assessment_ref,
        trust=withdrawn_trust,
    )
    assert after_withdrawal.status == "blocked"
    assert after_withdrawal.reason_code == "transport_legal_basis_action_not_currently_admissible"
