"""Join a current local legal action basis to one exact transport candidate run.

The positive result is local and scoped. It never promotes a candidate transport
effect or establishes general legal or publication authority.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from polisyos.core import RunManifest
from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, read_core_json_artifact
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.ir import (
    CausalEffectReport,
    ContextProfile,
    PolicySpec,
    TransportabilityResult,
    TransportabilityStatus,
    TransportMode,
    TrinityBundle,
    load_causal_graph_model,
)
from polisyos.ir.analytics import graph_content_sha256, transportability_candidate_query_sha256
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionApplicabilityRead,
    LegalActionResult,
    LegalActionTarget,
    LegalActionTrust,
    LegalCheckReviewResult,
    legal_action_target_digest,
    read_legal_action_applicability,
)
from polisyos.scientist import resolve_transport_attempt_selection
from polisyos.scientist.nodes.builtins.state_keys import INPUT_POLICY_SPEC_REF
from polisyos.scientist.orchestration.engine import (
    REPORT_LEGAL_REPORT_REF,
    ExperimentState,
    WorkflowStateFinalization,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest, InputRef
    from polisyos.ir.governance import InterventionSpec

_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True, sort_keys=True, exclude_none=False)
_UNVERIFIED = (KeyError, OSError, TypeError, ValueError)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class RuntimeTransportRunSelection(_Model):
    """Exact run snapshot supplied by Runtime's indexed-run reader."""

    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    status: str = Field(min_length=1)
    finished_at: AwareDatetime
    manifest_ref: ArtifactRef
    final_state_ref: ArtifactRef
    root_artifacts: tuple[ArtifactRef, ...]


class RuntimeTransportLegalBasisRead(_Model):
    """Exact local result with candidate and legal-authority limits visible."""

    status: Literal["limited", "blocked"]
    reason_code: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    assessment_ref: ArtifactRef
    run_manifest_ref: ArtifactRef
    finalization_ref: ArtifactRef | None = None
    final_state_ref: ArtifactRef | None = None
    transport_result_ref: ArtifactRef | None = None
    causal_report_ref: ArtifactRef | None = None
    source_report_ref: ArtifactRef | None = None
    graph_ref: ArtifactRef | None = None
    query_treatment: str | None = None
    query_outcome: str | None = None
    query_sha256: str | None = None
    source_context_sha256: str | None = None
    target_context_sha256: str | None = None
    legal_target_digest: str | None = None
    legal_action_status: Literal["not_established", "admissible"] = "not_established"
    current_docket: Literal["not_established", "current_in_selected_profile"] = "not_established"
    trust_root_provenance: Literal["caller_supplied_not_established"] = (
        "caller_supplied_not_established"
    )
    general_legal_authorization: Literal["blocked"] = "blocked"
    transport_effect_authority: Literal["not_established"] = "not_established"
    publication_authority: Literal["blocked"] = "blocked"
    exact_inputs_read: tuple[ArtifactRef, ...] = ()
    unresolved_by_construction: tuple[str, ...] = (
        "external_legal_determination",
        "other_legal_obstacles",
        "transport_effect_or_identification",
        "execution_or_publication_permission",
        "caller_supplied_legal_trust_root_provenance",
        "legal_applicability_replay_dependency_closure_delegated_to_existing_reader",
    )


def _same_ref(left: ArtifactRef, right: ArtifactRef) -> bool:
    return (
        left.kind == right.kind
        and left.media_type == right.media_type
        and str(left.artifact_id) == str(right.artifact_id)
        and left.manifest_profile_sha256 is not None
        and left.manifest_profile_sha256 == right.manifest_profile_sha256
    )


def _unique_refs(refs: tuple[ArtifactRef, ...] | list[ArtifactRef]) -> tuple[ArtifactRef, ...]:
    unique: list[ArtifactRef] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for ref in refs:
        key = (str(ref.artifact_id), ref.kind, ref.media_type, ref.manifest_profile_sha256)
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    return tuple(unique)


def _read_selected_json(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    kind: str,
    schema: str,
    version: str | None = None,
    tenant_id: str | None = None,
    cell_id: str | None = None,
) -> tuple[dict[str, object], ArtifactManifest]:
    """Read one exact selected JSON ref and verify bytes, profile, and owner scope."""
    from polisyos.core.artifacts import read_core_manifest_profile

    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("transport_legal_basis_selected_ref_invalid")
    manifest, _declaration = read_core_manifest_profile(store, ref)
    raw = store.get_bytes(ref)
    expected_id = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    owner = manifest.tenant_context
    if (
        not store.verify(ref).ok
        or manifest.artifact_id != ref.artifact_id
        or manifest.kind != kind
        or manifest.media_type != ref.media_type
        or str(ref.artifact_id) != expected_id
        or str(manifest.artifact_id) != expected_id
        or manifest.integrity.sha256 != expected_id.removeprefix("sha256:")
        or manifest.byte_size != len(raw)
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != schema
        or (version is not None and manifest.artifact_schema.version != version)
        or (owner is not None and (owner.tenant_id != tenant_id or owner.cell_id != cell_id))
    ):
        raise ValueError("transport_legal_basis_selected_artifact_unverified")
    payload = read_core_json_artifact(store, ref, raw_payload_bytes=raw).value
    if not isinstance(payload, dict):
        raise ValueError("transport_legal_basis_selected_payload_not_object")
    return payload, manifest


def _one_edge(manifest: ArtifactManifest, role: str) -> InputRef:
    matches = [edge for edge in manifest.inputs if edge.role == role]
    if len(matches) != 1:
        raise ValueError("transport_legal_basis_manifest_edge_not_unique")
    return matches[0]


def _edge_ref(edge: InputRef, *, kind: str) -> ArtifactRef:
    if edge.manifest_profile_sha256 is None:
        raise ValueError("transport_legal_basis_manifest_edge_unqualified")
    return ArtifactRef(
        artifact_id=edge.artifact_id,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256=edge.manifest_profile_sha256,
    )


def _context_digest(profile: ContextProfile) -> str:
    return hashlib.sha256(to_canonical_bytes(profile.model_dump(mode="json"), _CANON)).hexdigest()


def _selected_action(store: FileSystemCAS, target: LegalActionTarget) -> InterventionSpec:
    payload = read_core_json_artifact(store, target.policy_ref).value
    if target.policy_ref.kind == "ir.policy_spec":
        policy = PolicySpec.model_validate(payload)
    elif target.policy_ref.kind == "ir.trinity_bundle":
        policy = TrinityBundle.model_validate(payload).policy_spec
    else:
        raise ValueError("transport_legal_basis_policy_kind_unsupported")
    matches = [item for item in policy.interventions if item.intervention_id == target.step_id]
    if len(matches) != 1 or not matches[0].enabled:
        raise ValueError("transport_legal_basis_policy_step_not_unique_and_enabled")
    return matches[0]


def _find_one_matching_action(
    read: LegalActionApplicabilityRead,
    *,
    target: LegalActionTarget,
) -> LegalActionResult:
    digest = legal_action_target_digest(target)
    matches = [
        action for action in read.actions if legal_action_target_digest(action.target) == digest
    ]
    if len(matches) != 1:
        raise ValueError("transport_legal_basis_legal_target_not_unique")
    action = matches[0]
    if (
        action.status != "admissible"
        or action.effect_status != "effective"
        or action.competence_status != "verified"
        or action.notice_status not in {"acknowledged", "not_required"}
        or not action.act_refs
    ):
        raise ValueError("transport_legal_basis_action_not_currently_admissible")
    return action


def _verify_same_run_review(
    *,
    read: LegalActionApplicabilityRead,
    target: LegalActionTarget,
    run: RuntimeTransportRunSelection,
    run_manifest: RunManifest,
    finalization_ref: ArtifactRef,
    final_state: ExperimentState,
) -> LegalCheckReviewResult:
    target_digest = legal_action_target_digest(target)
    matches = [
        check
        for check in read.legal_checks
        if legal_action_target_digest(check.selection.target) == target_digest
        and check.selection.run_id == run.run_id
        and check.selection.run_ref is not None
        and _same_ref(check.selection.run_ref, run.manifest_ref)
        and check.selection.finalization_ref is not None
        and _same_ref(check.selection.finalization_ref, finalization_ref)
    ]
    if len(matches) != 1:
        raise ValueError("transport_legal_basis_same_run_review_not_unique")
    check = matches[0]
    report_ref = check.selection.report_ref
    final_report_ref = final_state.reports_index.get(REPORT_LEGAL_REPORT_REF)
    if (
        check.execution_status != "executed_with_report"
        or check.authority_status != "confirmed"
        or check.verified_mandate_ref is None
        or check.verified_decision_ref is None
        or report_ref is None
        # The Lex report is selected in the finalized state, not required to
        # be a separate top-level Core run output. _legal_node_output has
        # already reopened the workflow report and checked its exact node ref.
        or not isinstance(final_report_ref, ArtifactRef)
        or not _same_ref(final_report_ref, report_ref)
        or check.selection.as_of != read.request.as_of
    ):
        raise ValueError("transport_legal_basis_same_run_review_not_confirmed")
    return check


def _read_current_candidate(
    store: FileSystemCAS,
    run: RuntimeTransportRunSelection,
) -> tuple[
    ArtifactRef,
    ArtifactRef,
    ArtifactRef,
    ArtifactRef,
    ArtifactRef,
    TransportabilityResult,
    ExperimentState,
    ContextProfile,
    ContextProfile,
    str,
    str,
]:
    reports = tuple(ref for ref in run.root_artifacts if ref.kind == "ir.causal_effect_report")
    results = tuple(ref for ref in run.root_artifacts if ref.kind == "ir.transportability_result")
    if len(reports) != 1 or len(results) != 1:
        raise ValueError("transport_legal_basis_run_candidate_roots_not_unique")
    report_ref, result_ref = reports[0], results[0]
    report_payload, report_manifest = _read_selected_json(
        store,
        report_ref,
        kind="ir.causal_effect_report",
        schema="ir.causal_effect_report",
        version="1.1",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    result_payload, result_manifest = _read_selected_json(
        store,
        result_ref,
        kind="ir.transportability_result",
        schema="ir.transportability_result",
        version="2.2",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    report = CausalEffectReport.model_validate(report_payload)
    result = TransportabilityResult.model_validate(result_payload)
    result_edge = _one_edge(report_manifest, "transportability_result")
    if (
        not _same_ref(result_ref, _edge_ref(result_edge, kind="ir.transportability_result"))
        or report.transport_result is None
        or report.transport_result.model_dump(mode="json") != result.model_dump(mode="json")
        or result.status is not TransportabilityStatus.UNSUPPORTED
        or result.transport_mode is not TransportMode.NONE
        or result.feasible is not False
        or result.candidate_diagnostics is None
    ):
        raise ValueError("transport_legal_basis_candidate_result_binding_invalid")
    source_ref = _edge_ref(
        _one_edge(report_manifest, "causal_report_prev"), kind="ir.causal_effect_report"
    )
    source_payload, _source_manifest = _read_selected_json(
        store,
        source_ref,
        kind="ir.causal_effect_report",
        schema="ir.causal_effect_report",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    source_report = CausalEffectReport.model_validate(source_payload)
    diagnostic = result.candidate_diagnostics
    lineage = {edge.role: edge for edge in diagnostic.inputs.lineage_refs}
    if set(lineage) != {
        "transportability_attempt_basis",
        "transportability_workflow_spec",
        "transportability_input_state",
        "selected_causal_graph",
        "causal_effect_report",
    }:
        raise ValueError("transport_legal_basis_candidate_lineage_incomplete")
    if not _same_ref(
        source_ref, _edge_ref(lineage["causal_effect_report"], kind="ir.causal_effect_report")
    ):
        raise ValueError("transport_legal_basis_source_report_mismatch")
    input_state_ref = _edge_ref(
        lineage["transportability_input_state"], kind="scientist.experiment_state"
    )
    state_payload, state_manifest = _read_selected_json(
        store,
        input_state_ref,
        kind="scientist.experiment_state",
        schema="polisyos.scientist.orchestration.engine.ExperimentState",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    if not _same_ref(
        input_state_ref,
        _edge_ref(
            _one_edge(result_manifest, "transportability_input_state"),
            kind="scientist.experiment_state",
        ),
    ):
        raise ValueError("transport_legal_basis_state_manifest_edge_mismatch")
    state = ExperimentState.model_validate(state_payload)
    if state.run_id != run.run_id or state.schema_version != state_manifest.artifact_schema.version:
        raise ValueError("transport_legal_basis_candidate_state_run_mismatch")
    attempt = resolve_transport_attempt_selection(store, state, source_report, source_ref)
    if attempt is None:
        raise ValueError("transport_legal_basis_candidate_attempt_not_reselected")
    query_treatment, query_outcome, selected_graph_ref, _selected_graph = attempt
    graph_ref = ArtifactRef.model_validate(diagnostic.inputs.graph_ref.model_dump(mode="json"))
    if (
        diagnostic.inputs.query_treatment != query_treatment
        or diagnostic.inputs.query_outcome != query_outcome
        or diagnostic.inputs.query_sha256
        != transportability_candidate_query_sha256(query_treatment, query_outcome)
        or not _same_ref(graph_ref, selected_graph_ref)
    ):
        raise ValueError("transport_legal_basis_candidate_query_or_graph_mismatch")
    for role, expected in (
        ("causal_effect_report", source_ref),
        ("selected_causal_graph", graph_ref),
    ):
        if not _same_ref(
            expected,
            _edge_ref(
                _one_edge(result_manifest, role),
                kind=expected.kind,
            ),
        ):
            raise ValueError("transport_legal_basis_candidate_lineage_edge_mismatch")
    _read_selected_json(
        store,
        graph_ref,
        kind="ir.causal_graph_model",
        schema="ir.causal_graph_model",
        version="1.0",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    graph = load_causal_graph_model(store, graph_ref)
    if graph_content_sha256(graph) != diagnostic.inputs.graph_sha256:
        raise ValueError("transport_legal_basis_selected_graph_digest_mismatch")
    source_context = ContextProfile.model_validate(state.params.get("source_context"))
    target_context = ContextProfile.model_validate(state.params.get("target_context"))
    source_digest, target_digest = _context_digest(source_context), _context_digest(target_context)
    if (
        diagnostic.inputs.source_context_id != source_context.context_id
        or diagnostic.inputs.source_context_sha256 != source_digest
        or diagnostic.inputs.target_context_id != target_context.context_id
        or diagnostic.inputs.target_context_sha256 != target_digest
    ):
        raise ValueError("transport_legal_basis_selected_context_digest_mismatch")
    return (
        report_ref,
        result_ref,
        source_ref,
        graph_ref,
        input_state_ref,
        result,
        state,
        source_context,
        target_context,
        source_digest,
        target_digest,
    )


def read_runtime_transport_legal_basis(
    store: FileSystemCAS,
    *,
    run: RuntimeTransportRunSelection,
    assessment_ref: ArtifactRef,
    trust: LegalActionTrust,
) -> RuntimeTransportLegalBasisRead:
    """Reopen exact Runtime, Scientist, and current legal refs before joining them.

    A positive result requires the current legal review to select the same Core
    manifest and finalization as the indexed run. It then matches policy, step,
    requirement, scope, dates, and query to the re-opened candidate state.
    """
    read_refs: list[ArtifactRef] = [assessment_ref, run.manifest_ref, run.final_state_ref]
    from polisyos.core.artifacts import artifact_ref_identity_key

    report_ref: ArtifactRef | None = None
    result_ref: ArtifactRef | None = None
    source_ref: ArtifactRef | None = None
    graph_ref: ArtifactRef | None = None
    finalization_ref: ArtifactRef | None = None
    query_treatment: str | None = None
    query_outcome: str | None = None
    query_sha: str | None = None
    source_digest: str | None = None
    target_digest: str | None = None
    legal_digest: str | None = None
    try:
        run_payload, run_manifest_meta = _read_selected_json(
            store,
            run.manifest_ref,
            kind="core.run_manifest",
            schema="polisyos.core.RunManifest",
            version="0.1.0",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
        )
        run_manifest = RunManifest.model_validate(run_payload)
        if (
            run_manifest.run_id != run.run_id
            or run_manifest.status != run.status
            or run_manifest.finished_at is None
            or run_manifest.finished_at != run.finished_at
            or run_manifest.tenant_id != run.tenant_id
            or run_manifest.cell_id != run.cell_id
            or run_manifest_meta.artifact_schema.version != "0.1.0"
        ):
            raise ValueError("transport_legal_basis_run_manifest_mismatch")
        if tuple(map(artifact_ref_identity_key, run.root_artifacts)) != tuple(
            map(artifact_ref_identity_key, run_manifest.outputs)
        ):
            raise ValueError("transport_legal_basis_run_roots_not_exact")
        finalizations = tuple(
            ref
            for ref in run_manifest.outputs
            if ref.kind == "scientist.workflow_state_finalization"
        )
        if len(finalizations) != 1:
            raise ValueError("transport_legal_basis_finalization_not_unique")
        finalization_ref = finalizations[0]
        read_refs.append(finalization_ref)
        final_payload, _final_manifest = _read_selected_json(
            store,
            finalization_ref,
            kind="scientist.workflow_state_finalization",
            schema="polisyos.scientist.orchestration.engine.WorkflowStateFinalization",
            version="1.0",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
        )
        finalization = WorkflowStateFinalization.model_validate(final_payload)
        if finalization.run_id != run.run_id or not _same_ref(
            finalization.final_state_ref, run.final_state_ref
        ):
            raise ValueError("transport_legal_basis_finalization_state_mismatch")
        final_state_payload, _final_state_manifest = _read_selected_json(
            store,
            run.final_state_ref,
            kind="scientist.experiment_state",
            schema="polisyos.scientist.orchestration.engine.ExperimentState",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
        )
        final_state = ExperimentState.model_validate(final_state_payload)
        if final_state.run_id != run.run_id:
            raise ValueError("transport_legal_basis_final_state_run_mismatch")

        (
            report_ref,
            result_ref,
            source_ref,
            graph_ref,
            input_state_ref,
            result,
            candidate_state,
            _source_context,
            target_context,
            source_digest,
            target_digest,
        ) = _read_current_candidate(store, run)
        read_refs.extend((report_ref, result_ref, source_ref, graph_ref, input_state_ref))
        diagnostic = result.candidate_diagnostics
        if diagnostic is None:
            raise ValueError("transport_legal_basis_candidate_diagnostics_missing")

        legal_read = read_legal_action_applicability(store, assessment_ref, trust=trust)
        if legal_read.docket_state != "current_in_selected_profile":
            raise ValueError("transport_legal_basis_assessment_is_historical")
        targets = [
            item.target
            for item in legal_read.actions
            if item.target.policy_ref.kind in {"ir.policy_spec", "ir.trinity_bundle"}
            and item.target.step_id == diagnostic.inputs.query_treatment
        ]
        if len(targets) != 1:
            raise ValueError("transport_legal_basis_query_action_not_unique")
        target = targets[0]
        legal_digest = legal_action_target_digest(target)
        action = _find_one_matching_action(legal_read, target=target)
        check = _verify_same_run_review(
            read=legal_read,
            target=target,
            run=run,
            run_manifest=run_manifest,
            finalization_ref=finalization_ref,
            final_state=final_state,
        )
        if check.verified_mandate_ref is None or check.verified_decision_ref is None:
            raise ValueError("transport_legal_basis_review_refs_missing")
        selected_action = _selected_action(store, target)
        candidate_policy_ref = candidate_state.inputs.get(INPUT_POLICY_SPEC_REF)
        final_policy_ref = final_state.inputs.get(INPUT_POLICY_SPEC_REF)
        if (
            not isinstance(candidate_policy_ref, ArtifactRef)
            or not isinstance(final_policy_ref, ArtifactRef)
            or not _same_ref(target.policy_ref, candidate_policy_ref)
            or not _same_ref(candidate_policy_ref, final_policy_ref)
            or selected_action.intervention_id != diagnostic.inputs.query_treatment
        ):
            raise ValueError("transport_legal_basis_policy_or_action_mismatch")
        if (
            selected_action.lex_provision_ref != target.requirement_id
            or selected_action.target_population_type != target.scope.population
            or target.scope.territory not in selected_action.target_region_ids
            or target_context.countries != [target.scope.territory]
        ):
            raise ValueError("transport_legal_basis_requirement_or_target_scope_mismatch")
        for field_name in ("purpose", "recipient", "audience"):
            expected = getattr(target.scope, field_name)
            if (
                selected_action.params.get(field_name) != expected
                or candidate_state.params.get(field_name) != expected
                or final_state.params.get(field_name) != expected
            ):
                raise ValueError("transport_legal_basis_purpose_or_recipient_mismatch")
        if (
            candidate_state.params.get("jurisdiction") != target.scope.jurisdiction
            or final_state.params.get("jurisdiction") != target.scope.jurisdiction
        ):
            raise ValueError("transport_legal_basis_jurisdiction_mismatch")
        as_of_raw = candidate_state.params.get("as_of")
        known_at_raw = candidate_state.params.get("known_at")
        if isinstance(as_of_raw, datetime):
            selected_as_of = as_of_raw.date()
        elif isinstance(as_of_raw, date):
            selected_as_of = as_of_raw
        elif isinstance(as_of_raw, str):
            selected_as_of = date.fromisoformat(as_of_raw)
        else:
            selected_as_of = None
        if isinstance(known_at_raw, datetime):
            selected_known_at = known_at_raw
        elif isinstance(known_at_raw, str):
            selected_known_at = datetime.fromisoformat(
                known_at_raw[:-1] + "+00:00" if known_at_raw.endswith("Z") else known_at_raw
            )
        else:
            selected_known_at = None
        if (
            selected_as_of is None
            or selected_known_at is None
            or selected_known_at.tzinfo is None
            or selected_as_of != legal_read.request.as_of
            or selected_known_at != legal_read.request.known_at
            or final_state.params.get("as_of") != as_of_raw
            or final_state.params.get("known_at") != known_at_raw
            or diagnostic.inputs.query_sha256
            != transportability_candidate_query_sha256(
                diagnostic.inputs.query_treatment, diagnostic.inputs.query_outcome
            )
        ):
            raise ValueError("transport_legal_basis_calculation_time_or_query_mismatch")
        query_treatment = diagnostic.inputs.query_treatment
        query_outcome = diagnostic.inputs.query_outcome
        query_sha = diagnostic.inputs.query_sha256
        exact_inputs = _unique_refs(
            [
                *read_refs,
                legal_read.request.corpus_ref,
                legal_read.request.docket_ref,
                target.policy_ref,
                *action.act_refs,
                *action.notice_refs,
                *action.withdrawal_refs,
                check.verified_mandate_ref,
                check.verified_decision_ref,
            ]
        )
        return RuntimeTransportLegalBasisRead(
            status="limited",
            reason_code="current_local_basis_bound_to_exact_candidate_calculation",
            run_id=run.run_id,
            assessment_ref=assessment_ref,
            run_manifest_ref=run.manifest_ref,
            finalization_ref=finalization_ref,
            final_state_ref=run.final_state_ref,
            transport_result_ref=result_ref,
            causal_report_ref=report_ref,
            source_report_ref=source_ref,
            graph_ref=graph_ref,
            query_treatment=query_treatment,
            query_outcome=query_outcome,
            query_sha256=query_sha,
            source_context_sha256=source_digest,
            target_context_sha256=target_digest,
            legal_target_digest=legal_digest,
            legal_action_status="admissible",
            current_docket="current_in_selected_profile",
            exact_inputs_read=exact_inputs,
        )
    except _UNVERIFIED as exc:
        return RuntimeTransportLegalBasisRead(
            status="blocked",
            reason_code=str(exc) or "transport_legal_basis_replay_not_established",
            run_id=run.run_id,
            assessment_ref=assessment_ref,
            run_manifest_ref=run.manifest_ref,
            finalization_ref=finalization_ref,
            final_state_ref=run.final_state_ref,
            transport_result_ref=result_ref,
            causal_report_ref=report_ref,
            source_report_ref=source_ref,
            graph_ref=graph_ref,
            query_treatment=query_treatment,
            query_outcome=query_outcome,
            query_sha256=query_sha,
            source_context_sha256=source_digest,
            target_context_sha256=target_digest,
            legal_target_digest=legal_digest,
            exact_inputs_read=_unique_refs(read_refs),
        )


__all__ = [
    "RuntimeTransportLegalBasisRead",
    "RuntimeTransportRunSelection",
    "read_runtime_transport_legal_basis",
]
