"""Shared finite projection of owner-resolved N5 candidate results."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactRef,
    read_core_manifest_profile,
)
from polisyos.core.contracts import (
    RunCandidateSimulationN5EvidenceBoundary,
    RunCandidateSimulationN5ResultBody,
    RunCandidateSimulationN5WorkGroup,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest, CoreJSONArtifactStore
    from polisyos.runtime.quality.candidate_simulation import CandidateSimulationExecutionV5
    from polisyos.runtime.quality.generation_source import N4CandidateScenarioSourceRecordV3
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationRequest,
        JointSimulationResult,
    )


class CandidateSimulationScopeNotEstablishedError(ValueError):
    """The selected N5 result has no declared tenant and cell binding."""


def read_selected_n5_result_manifest(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
    *,
    tenant_id: str,
    cell_id: str,
) -> ArtifactManifest:
    """Reopen the exact result manifest and enforce its tenant and cell scope."""
    manifest = read_core_manifest_profile(store, ref)[0]
    scope = manifest.tenant_context
    if scope is None:
        raise CandidateSimulationScopeNotEstablishedError("generic_n5_result_scope_not_established")
    if (scope.tenant_id, scope.cell_id) != (tenant_id, cell_id):
        raise ArtifactOwnershipError("selected N5 result belongs to another tenant or cell")
    return manifest


def build_candidate_n5_result_body(
    *,
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
    result: JointSimulationResult,
    execution: CandidateSimulationExecutionV5,
    source: N4CandidateScenarioSourceRecordV3,
    tenant_id: str,
    cell_id: str,
    authority_purpose: str,
) -> RunCandidateSimulationN5ResultBody:
    """Project owner-resolved candidate N5 numbers and their declared units."""
    manifest = read_selected_n5_result_manifest(
        store,
        ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    from polisyos.runtime.quality.n5_candidate_content import CONTENT_OBSERVATION_KEY

    selected_work = None
    if CONTENT_OBSERVATION_KEY in result.diagnostics:
        from polisyos.runtime.quality.acquisition_evaluation import (
            rebuild_selected_candidate_n5_request,
        )
        from polisyos.runtime.quality.generation_source import N4CandidateScenarioSourceRecordV3

        if isinstance(source, N4CandidateScenarioSourceRecordV3):
            selected_work = (
                execution.n5_input_ref,
                rebuild_selected_candidate_n5_request(
                    store=store,
                    input_ref=execution.n5_input_ref,
                    run_id=execution.run_id,
                    job_id=execution.job_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                ),
            )
    return RunCandidateSimulationN5ResultBody.model_validate(
        {
            **build_candidate_simulation_result_payload(
                ref=ref,
                manifest=manifest,
                result=result,
                authority_purpose=authority_purpose,
                include_candidate_evidence_boundary=True,
                selected_work=selected_work,
            ),
            **n5_declared_candidate_units(source, result),
        }
    )


def build_candidate_simulation_result_payload(
    *,
    ref: ArtifactRef,
    manifest: ArtifactManifest,
    result: JointSimulationResult,
    authority_purpose: str,
    store: CoreJSONArtifactStore | None = None,
    request: JointSimulationRequest | None = None,
    include_candidate_evidence_boundary: bool = False,
    selected_work: tuple[ArtifactRef, JointSimulationRequest] | None = None,
) -> dict[str, object]:
    """Project finite numerical fields and selected-slot units when replay establishes them."""
    if ref.manifest_profile_sha256 is None or manifest.artifact_schema is None:
        raise ValueError("candidate_n5_result_body_selected_manifest_view_not_established")
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationResult,
        SimulationProofReceipt,
    )

    if (
        type(result) is not JointSimulationResult
        or type(result.receipt) is not SimulationProofReceipt
        or result.receipt.calibration_status != "content_bound_run_receipt"
        or not result.trajectories
    ):
        raise ValueError("candidate_n5_result_body_execution_not_successful")
    payload: dict[str, object] = {
        "artifact_ref": ref,
        "artifact_schema_name": manifest.artifact_schema.name,
        "artifact_schema_version": manifest.artifact_schema.version,
        "result_schema_version": result.schema_version,
        "selected_manifest_profile_sha256": ref.manifest_profile_sha256,
        "world_model_record_ref": result.world_model_record_ref,
        "world_model_record_content_hash": result.world_model_record_content_hash,
        "atom_ids": result.atom_ids,
        "selected_outcomes": result.selected_outcomes,
        "horizon": result.horizon.model_dump(mode="python"),
        "trajectories": tuple(
            {
                "run_level": trajectory.run_level,
                "atom_ids": trajectory.atom_ids,
                "points": tuple(
                    {
                        "step": point.step,
                        "outcomes": point.outcomes,
                        "effects": point.effect,
                    }
                    for point in trajectory.points
                ),
            }
            for trajectory in result.trajectories
        ),
        "uncertainty_kind": result.uncertainty_kind,
        "authority_purpose": authority_purpose,
        "candidate_status": "candidate_unverified",
        "currentness_status": "not_established",
        "publication_authority": False,
    }
    if include_candidate_evidence_boundary:
        payload["evidence_boundary"] = _build_n5_evidence_boundary(
            result, selected_work=selected_work
        ).model_dump(mode="json")
    if request is not None:
        if store is None:
            raise ValueError("generic_n5_outcome_units_store_not_established")
        payload.update(_generic_program_graph_outcome_unit_fields(store, request, result))
    return payload


def _observed_work_groups(
    result: JointSimulationResult,
) -> tuple[RunCandidateSimulationN5WorkGroup, ...] | None:
    """Count calls once, even when the same run supports several trajectory roles."""
    events = result.physical_work_observations
    if not events:
        return None
    event_specs = {event.event_id: event.physical_spec_ref for event in events}
    completed: Counter[str] = Counter()
    failed: Counter[str] = Counter()
    roles: dict[str, list[int]] = {}
    for event in events:
        spec = event.physical_spec_ref
        roles.setdefault(spec, [])
        if event.status == "completed":
            completed[spec] += 1
        else:
            failed[spec] += 1
    # The result owner checks every role's ordered seed/event binding above.
    for index, trajectory in enumerate(result.trajectories):
        event_id = trajectory.diagnostics["physical_work_event_ids"][0]
        roles[event_specs[event_id]].append(index)
    return tuple(
        RunCandidateSimulationN5WorkGroup(
            physical_spec_ref=spec,
            completed_units=completed[spec],
            failed_units=failed[spec],
            trajectory_indices=tuple(indices),
        )
        for spec, indices in roles.items()
    )


def _build_n5_evidence_boundary(
    result: JointSimulationResult,
    *,
    selected_work: tuple[ArtifactRef, JointSimulationRequest] | None,
) -> RunCandidateSimulationN5EvidenceBoundary:
    """Build a display-only projection from one already verified numerical result."""
    selected = tuple(item for item in result.engine_decisions if item.decision == "selected")
    if len(selected) != 1 or result.receipt.calibration_status != "content_bound_run_receipt":
        raise ValueError("candidate_n5_result_body_execution_not_successful")

    raw_blockers = result.promotion_ready_value_packet.get("authority_blockers", ())
    if not isinstance(raw_blockers, (list, tuple)) or any(
        not isinstance(item, str) or not item for item in raw_blockers
    ):
        raise ValueError("candidate_n5_result_body_authority_blockers_not_established")

    planned = None
    if selected_work is not None:
        from polisyos.runtime.quality.n5_candidate_content import (
            read_candidate_n5_content_observation,
        )

        input_ref, request = selected_work
        observation = read_candidate_n5_content_observation(
            result, input_ref=input_ref, expected_request=request
        )
        completion = observation.completion
        work = completion.completed_units + completion.failed_units
        if len(set(work)) != len(work) or set(work).difference(completion.planned_units):
            raise ValueError("candidate_n5_observed_work_outside_plan")
        planned = dict(Counter(spec for spec, _ in completion.planned_units))
    groups = _observed_work_groups(result)
    # Every projected numerical trajectory is bound to the full ordered seed
    # set. Without observed events the request alone is not execution proof.
    observed_replication_seed_count = (
        len(result.diagnostics["replication_seeds"]) if groups is not None else None
    )
    raw_requested = result.diagnostics.get("requested_replications")
    requested_replication_count = (
        raw_requested if type(raw_requested) is int and raw_requested >= 1 else None
    )
    if result.world_credal_state_before and result.world_credal_state_after:
        world_uncertainty_relation = (
            "unchanged"
            if result.world_credal_state_before == result.world_credal_state_after
            else "changed"
        )
    else:
        world_uncertainty_relation = "not_established"

    unsupported_reason_codes = _reason_codes(result.diagnostics.get("unsupported_reasons", ()))
    refinement_reason_codes = _reason_codes(result.refinement_decisions)
    acquisition_reason_codes = _reason_codes(result.acquisition_requests)
    return RunCandidateSimulationN5EvidenceBoundary(
        simulation_receipt_payload_hash=result.receipt.payload_hash,
        simulation_receipt_trajectory_hash=result.receipt.trajectory_hash,
        simulation_receipt_metrics_hash=result.receipt.metrics_hash,
        simulation_receipt_diagnostics_hash=result.receipt.diagnostics_hash,
        simulation_receipt_calibration_status=result.receipt.calibration_status,
        simulation_receipt_trajectory_count=result.receipt.trajectory_count,
        simulation_receipt_authoritative_for=result.receipt.authoritative_for,
        simulation_receipt_may_not_use_for=result.receipt.may_not_use_for,
        selected_engine_kind=selected[0].engine_kind,
        selected_method_fqn=selected[0].method_fqn,
        requested_replication_count=requested_replication_count,
        observed_replication_seed_count=observed_replication_seed_count,
        planned_units_by_spec=planned,
        observed_work_groups=groups,
        physical_work_interruption=result.diagnostics.get("physical_work_interruption"),
        world_uncertainty_relation=world_uncertainty_relation,
        authority_blockers=tuple(raw_blockers),
        unsupported_reason_codes=unsupported_reason_codes,
        refinement_status=_reason_status(
            result.refinement_decisions,
            refinement_reason_codes,
            empty_status="no_decisions_recorded",
        ),
        refinement_reason_codes=refinement_reason_codes,
        acquisition_status=_reason_status(
            result.acquisition_requests,
            acquisition_reason_codes,
            empty_status="no_requests_recorded",
        ),
        acquisition_reason_codes=acquisition_reason_codes,
    )


def _reason_codes(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    codes: list[str] = []
    for item in value:
        if isinstance(item, str) and item:
            codes.append(item)
        elif isinstance(item, Mapping):
            for key in ("reason_code", "reason", "code"):
                code = item.get(key)
                if isinstance(code, str) and code:
                    codes.append(code)
            blockers = item.get("blockers")
            if isinstance(blockers, (list, tuple)):
                codes.extend(code for code in blockers if isinstance(code, str) and code)
    return tuple(dict.fromkeys(codes))


def _reason_status(
    value: object,
    reason_codes: tuple[str, ...],
    *,
    empty_status: str,
) -> str:
    if not value:
        return empty_status
    return "reason_codes_projected" if reason_codes else "details_not_established"


def _generic_program_graph_outcome_unit_fields(
    store: CoreJSONArtifactStore,
    request: JointSimulationRequest,
    result: JointSimulationResult,
) -> dict[str, object]:
    """Reopen the selected registry and bind each outcome to its declared slot unit.

    The result's recorded aggregation witness is checked when an aggregation was
    used. A variable name or profile declaration by itself never supplies a unit.
    """
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.core.registry import load_registry_bundle_content
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views

    def limited(code: str) -> dict[str, object]:
        return {
            "outcome_units_status": "not_established",
            "outcome_units_limitation_code": code,
        }

    if len(request.engine_plan) != 1 or request.engine_plan[0].engine_kind != "program_graph":
        return limited("generic_n5_outcome_unit_program_graph_not_selected")
    plan = request.engine_plan[0]
    graph_ref = plan.program_graph_ref
    if graph_ref is None or plan.exec_plan_ref is None:
        return limited("generic_n5_outcome_unit_program_graph_not_selected")
    try:
        views = world_model_artifact_views(request.world_model_record)
        selected_graphs = tuple(
            candidate
            for candidate in views.program_graph_refs
            if artifact_ref_identity_key(candidate) == artifact_ref_identity_key(graph_ref)
        )
        if len(selected_graphs) != 1:
            return limited("generic_n5_outcome_unit_graph_view_not_selected")
        registry_ref = views.registry_bundle_ref
        if (
            registry_ref.kind != "core.registry_bundle"
            or registry_ref.media_type != "application/json"
            or registry_ref.manifest_profile_sha256 is None
        ):
            return limited("generic_n5_outcome_unit_registry_view_not_selected")
        registries = load_registry_bundle_content(store, registry_ref)
        if plan.slot_registry != registries.slot_registry:
            return limited("generic_n5_outcome_unit_slot_registry_mismatch")
        units_registry = registries.units_registry
        if units_registry is None:
            return limited("generic_n5_outcome_unit_units_registry_missing")
        if tuple(result.selected_outcomes) != tuple(request.selected_outcomes):
            return limited("generic_n5_outcome_unit_result_scope_mismatch")

        outcome_units: dict[str, str] = {}
        for outcome in request.selected_outcomes:
            state_path = plan.variable_map.get(outcome, outcome)
            slots = tuple(
                slot
                for slot in registries.slot_registry.slots.values()
                if slot.state_path == state_path
            )
            if len(slots) != 1:
                return limited("generic_n5_outcome_unit_slot_not_unique")
            (slot,) = slots
            unit_id = None if slot.unit is None else slot.unit.unit_id
            policy_slots = tuple(
                binding
                for binding in request.world_model_record.policy_slot_map
                if binding.state_path == state_path
            )
            if (
                unit_id is None
                or unit_id not in units_registry.units
                or len(policy_slots) != 1
                or policy_slots[0].slot_id != slot.slot_id
                or policy_slots[0].unit != unit_id
            ):
                return limited("generic_n5_outcome_unit_policy_binding_mismatch")
            aggregation = plan.outcome_aggregations.get(outcome)
            if aggregation is not None:
                if aggregation.unit != unit_id:
                    return limited("generic_n5_outcome_unit_aggregation_mismatch")
                if not _result_records_selected_outcome_unit(
                    result,
                    outcome=outcome,
                    unit_id=unit_id,
                    slot_id=str(slot.slot_id),
                ):
                    return limited("generic_n5_outcome_unit_execution_witness_missing")
            outcome_units[outcome] = unit_id
        if set(outcome_units) != set(request.selected_outcomes):
            return limited("generic_n5_outcome_unit_denominator_mismatch")
        return {
            "outcome_units": outcome_units,
            "outcome_units_status": "resolved",
            "outcome_unit_registry_ref": registry_ref,
        }
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        code = getattr(exc, "code", None)
        return limited(
            code if isinstance(code, str) else "generic_n5_outcome_unit_source_not_established"
        )


def _result_records_selected_outcome_unit(
    result: JointSimulationResult,
    *,
    outcome: str,
    unit_id: str,
    slot_id: str,
) -> bool:
    """Require every retained aggregation row to match the selected slot unit."""
    states_seen = 0
    for trajectory in result.trajectories:
        for point in trajectory.points:
            engine_state = point.engine_state
            replicated_states = engine_state.get("replication_engine_states")
            states = replicated_states if isinstance(replicated_states, list) else [engine_state]
            for state in states:
                if not isinstance(state, dict):
                    return False
                aggregation_basis = state.get("outcome_aggregation_basis")
                basis = (
                    aggregation_basis.get(outcome) if isinstance(aggregation_basis, dict) else None
                )
                if (
                    not isinstance(basis, dict)
                    or basis.get("unit") != unit_id
                    or basis.get("unit_binding_status") != "matched_producer_slot"
                    or basis.get("unit_slot_id") != slot_id
                ):
                    return False
                states_seen += 1
    return states_seen > 0


def n5_declared_candidate_units(
    source: N4CandidateScenarioSourceRecordV3, result: JointSimulationResult
) -> dict[str, object]:
    """Project units from the actual selected declaration already reopened by N5."""
    declaration = source.model_declaration
    if set(result.selected_outcomes) != {declaration.outcome_variable}:
        raise ValueError("candidate_n5_public_outcome_unit_binding_mismatch")
    return {
        "outcome_units": {declaration.outcome_variable: declaration.outcome_unit_id},
        "unit_provenance": "declared_candidate_model",
        "model_declaration_ref": source.model_declaration_ref,
    }
