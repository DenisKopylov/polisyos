"""Recalculate a retained, candidate-only NCM scenario after a verified correction.

A worker selects the existing correction and predecessor by identity. It cannot
supply replacement model parameters, actions, numerical values or a new verdict.
The historical packet remains stale. A comparison never reissues it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import WorldModelCorrectionRequest
from polisyos.runtime.quality.generation_cycle import (
    load_joint_simulation_result,
    persist_joint_simulation_result,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
    intervention_atom_content_hash,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    JointSimulationHorizonController,
    JointSimulationRequest,
    JointSimulationResult,
    bind_world_model_observation_to_ncm_evidence,
    observed_world_slot_result_inputs,
)
from polisyos.runtime.quality.world_model_record import (
    WorldModelRecord,
    load_world_model_record,
    verify_observed_world_model_correction,
)
from polisyos.scientist import DecisionValidityService

if TYPE_CHECKING:
    from collections.abc import Callable

_PRODUCER = ProducerInfo(component="polisyos.runtime.quality.world_feedback", version="1.0")
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_INPUT_KIND = "runtime.quality.observed_ncm_candidate"
_REPORT_KIND = "runtime.quality.observed_ncm_correction"


class _ObservedCandidate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    world_ref: ArtifactRef
    request: JointSimulationRequest
    result_ref: ArtifactRef
    purpose: Literal["candidate_simulation_input"] = "candidate_simulation_input"


class ObservedCandidateComparison(BaseModel):
    """Selected old and new results for review without any authority change."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    event_id: str
    correction: WorldModelCorrectionRequest
    previous_candidate_ref: ArtifactRef
    corrected_candidate_ref: ArtifactRef
    previous_result_ref: ArtifactRef
    corrected_result_ref: ArtifactRef
    purpose: Literal["candidate_comparison_only"] = "candidate_comparison_only"
    target_applicability: Literal["not_established"] = "not_established"


@dataclass(frozen=True)
class ObservedCandidateReadback:
    """Reopened trajectories under identical actions and a corrected observation."""

    comparison: ObservedCandidateComparison
    previous: JointSimulationResult
    corrected: JointSimulationResult


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if not ref.manifest_profile_sha256:
        raise ValueError("observed_candidate_selected_profile_required")
    return input_ref_from_artifact_ref(ref, role=role)


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=kind, version="1.0")


def _write(
    store: FileSystemCAS, kind: str, record: BaseModel, edges: list[InputRef]
) -> ArtifactRef:
    return store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=_PRODUCER,
            schema=_schema(kind),
            inputs=edges,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _read[T: BaseModel](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    if ref.kind != kind or ref.media_type != "application/json" or not ref.manifest_profile_sha256:
        raise ValueError("observed_candidate_selected_profile_required")
    manifest = store.get_manifest(ref)
    if (
        artifact_ref_for_manifest(manifest) != ref
        or manifest.producer != _PRODUCER
        or manifest.artifact_schema != _schema(kind)
        or not store.verify(ref).ok
    ):
        raise ValueError("observed_candidate_origin_mismatch")
    payload = load_core_json_artifact(store, ref)
    row = model.model_validate_json(json.dumps(payload, allow_nan=False))
    if to_canonical_bytes(payload, _CANON) != to_canonical_bytes(
        row.model_dump(mode="json"), _CANON
    ):
        raise ValueError("observed_candidate_payload_mismatch")
    return row


def _reissue_atom(atom: InterventionAtomBinding, world_id: str) -> InterventionAtomBinding:
    if atom.status != "candidate_unverified":
        raise ValueError("observed_candidate_atom_not_candidate")
    candidate = atom.model_copy(update={"world_model_record_ref": world_id})
    digest = intervention_atom_content_hash(candidate)
    return InterventionAtomBinding.model_validate(
        candidate.model_dump(mode="python")
        | {"atom_id": f"atom_{digest.removeprefix('sha256:')[:16]}", "content_hash": digest}
    )


def _rebind(
    store: FileSystemCAS, request: JointSimulationRequest, world: WorldModelRecord
) -> JointSimulationRequest:
    if (
        len(request.engine_plan) != 1
        or request.engine_plan[0].engine_kind != "ncm_parallel_worlds"
        or request.engine_plan[0].ncm_spec is None
        or not request.observed_world_slot_inputs
        or request.budget_ref is not None
        or request.candidate_intent is not None
        or request.coupling_graph is not None
        or request.comparator_profile is not None
        or request.program_graph_comparator_profile is not None
        or request.comparator_refs
    ):
        raise ValueError("observed_candidate_replay_profile_unsupported")
    world_id = world.world_model_record_id
    replay = JointSimulationRequest.model_validate(
        request.model_dump(mode="python")
        | {
            "world_model_record": world,
            "world_model_record_ref": world_id,
            "intervention_atoms": tuple(
                _reissue_atom(a, world_id) for a in request.intervention_atoms
            ),
            "observed_world_slot_inputs": (),
        }
    )
    for observation in request.observed_world_slot_inputs:
        replay = bind_world_model_observation_to_ncm_evidence(
            store,
            replay,
            target_slot_id=observation.target_slot_id,
            source_unit=observation.source_unit,
        )
    return replay


def _candidate_edges(row: _ObservedCandidate, result: JointSimulationResult) -> list[InputRef]:
    return [
        _edge(row.world_ref, "world_model_record"),
        _edge(row.result_ref, "simulation_result"),
        *observed_world_slot_result_inputs(result, expected_request=row.request),
    ]


def _open_candidate(
    store: FileSystemCAS, ref: ArtifactRef
) -> tuple[_ObservedCandidate, JointSimulationResult]:
    row = _read(store, ref, _INPUT_KIND, _ObservedCandidate)
    world = load_world_model_record(store, row.world_ref)
    if _rebind(store, row.request, world) != row.request:
        raise ValueError("observed_candidate_source_replay_mismatch")
    result = load_joint_simulation_result(row.result_ref, store=store, expected_request=row.request)
    if store.get_manifest(ref).inputs != _candidate_edges(row, result):
        raise ValueError("observed_candidate_lineage_mismatch")
    return row, result


def persist_observed_candidate(
    store: FileSystemCAS,
    *,
    world_ref: ArtifactRef,
    request: JointSimulationRequest,
    result_ref: ArtifactRef,
) -> ArtifactRef:
    """Pin the actual request and selected result for a future correction worker."""
    row = _ObservedCandidate(world_ref=world_ref, request=request, result_ref=result_ref)
    world = load_world_model_record(store, world_ref)
    if _rebind(store, request, world) != request:
        raise ValueError("observed_candidate_source_replay_mismatch")
    result = load_joint_simulation_result(result_ref, store=store, expected_request=request)
    ref = _write(store, _INPUT_KIND, row, _candidate_edges(row, result))
    _open_candidate(store, ref)
    return ref


@dataclass(frozen=True)
class _CorrectionInputs:
    correction: WorldModelCorrectionRequest
    previous_ref: ArtifactRef
    previous: _ObservedCandidate
    result: JointSimulationResult
    request: JointSimulationRequest


def _resolve_correction(
    store: FileSystemCAS, predecessor: ArtifactRef, event_id: str
) -> _CorrectionInputs:
    scope = store.ownership_scope_evidence()
    tenant, cell = scope.get("tenant_id"), scope.get("cell_id")
    if (
        not isinstance(tenant, str)
        or not isinstance(cell, str)
        or not (store.has_scoped_read_owner(tenant_id=tenant, cell_id=cell))
    ):
        raise ValueError("observed_candidate_owner_scope_required")
    event = DecisionValidityService(store).read_current_world_model_correction_event(
        predecessor_packet_ref=predecessor, event_id=event_id
    )
    correction = WorldModelCorrectionRequest.model_validate(event.payload["world_model_correction"])
    if correction.predecessor_packet_ref != predecessor:
        raise ValueError("observed_candidate_correction_predecessor_mismatch")
    basis = verify_observed_world_model_correction(
        store,
        previous_world_ref=correction.previous_world_ref,
        corrected_world_ref=correction.corrected_world_ref,
    )
    for role, ref in (
        ("previous_snapshot_ref", basis.previous_snapshot_ref),
        ("corrected_snapshot_ref", basis.corrected_snapshot_ref),
        ("previous_certificate_ref", basis.previous_certificate_ref),
        ("corrected_certificate_ref", basis.corrected_certificate_ref),
    ):
        if event.payload.get(role) != ref.model_dump(mode="json"):
            raise ValueError("observed_candidate_correction_ref_mismatch")
    if (
        event.payload.get("slot_id") != basis.slot_id
        or event.payload.get("previous_value") != str(basis.previous_value)
        or event.payload.get("corrected_value") != str(basis.corrected_value)
        or event.payload.get("source_known_at") != basis.source_known_at.isoformat()
        or event.payload.get("world_retained_at") != basis.retained_at.isoformat()
        or event.occurred_at != basis.valid_at
    ):
        raise ValueError("observed_candidate_correction_basis_mismatch")
    packet = load_core_json_artifact(store, predecessor)
    if not isinstance(packet, dict):
        raise ValueError("observed_candidate_packet_missing")
    previous_ref = ArtifactRef.model_validate(packet.get("observed_candidate_ref"))
    result_ref = ArtifactRef.model_validate(packet.get("candidate_simulation_result_ref"))
    manifest = store.get_manifest(predecessor)
    for ref, role in (
        (previous_ref, "input.observed_candidate_ref"),
        (result_ref, "input.candidate_simulation_result_ref"),
        (basis.previous_snapshot_ref, "input.data_snapshot_ref"),
    ):
        if [edge for edge in manifest.inputs if edge.role == role] != [_edge(ref, role)]:
            raise ValueError("observed_candidate_packet_lineage_mismatch")
    previous, result = _open_candidate(store, previous_ref)
    if previous.world_ref != correction.previous_world_ref or previous.result_ref != result_ref:
        raise ValueError("observed_candidate_prior_selection_mismatch")
    corrected_world = load_world_model_record(store, correction.corrected_world_ref)
    request = _rebind(store, previous.request, corrected_world)
    before = {b.target_slot_id: b for b in previous.request.observed_world_slot_inputs}
    after = {b.target_slot_id: b for b in request.observed_world_slot_inputs}
    changed = {slot for slot, row in before.items() if row.value != after[slot].value}
    if changed != {basis.slot_id} or (
        before[basis.slot_id].value != basis.previous_value
        or after[basis.slot_id].value != basis.corrected_value
    ):
        raise ValueError("observed_candidate_corrected_input_not_established")
    return _CorrectionInputs(correction, previous_ref, previous, result, request)


def _report_edges(report: ObservedCandidateComparison) -> list[InputRef]:
    return [
        _edge(report.correction.predecessor_packet_ref, "predecessor_packet"),
        _edge(report.correction.previous_world_ref, "previous_world"),
        _edge(report.correction.corrected_world_ref, "corrected_world"),
        _edge(report.previous_candidate_ref, "previous_candidate"),
        _edge(report.corrected_candidate_ref, "corrected_candidate"),
        _edge(report.previous_result_ref, "previous_result"),
        _edge(report.corrected_result_ref, "corrected_result"),
    ]


def prepare_observed_candidate_recalculation(
    store: FileSystemCAS,
    *,
    predecessor_packet_ref: ArtifactRef,
    event_id: str,
) -> Callable[[], ArtifactRef]:
    """Resolve the selected inputs without claiming an operation or launching work.

    The local worker acquires exclusive ownership after this read-only step.
    Publication and repeated reads separately recheck the event's currentness.
    """
    selected = _resolve_correction(store, predecessor_packet_ref, event_id)
    return partial(_run_observed_candidate, store, selected, event_id)


def _run_observed_candidate(
    store: FileSystemCAS, selected: _CorrectionInputs, event_id: str
) -> ArtifactRef:
    predecessor_packet_ref = selected.correction.predecessor_packet_ref
    result = JointSimulationHorizonController().run(selected.request)
    result_ref = persist_joint_simulation_result(result, store=store)
    candidate_ref = persist_observed_candidate(
        store,
        world_ref=selected.correction.corrected_world_ref,
        request=selected.request,
        result_ref=result_ref,
    )
    report = ObservedCandidateComparison(
        event_id=event_id,
        correction=selected.correction,
        previous_candidate_ref=selected.previous_ref,
        corrected_candidate_ref=candidate_ref,
        previous_result_ref=selected.previous.result_ref,
        corrected_result_ref=result_ref,
    )
    ref = _write(store, _REPORT_KIND, report, _report_edges(report))
    read_observed_candidate_comparison(
        store, ref, predecessor_packet_ref=predecessor_packet_ref, event_id=event_id
    )
    return ref


def read_observed_candidate_comparison(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    predecessor_packet_ref: ArtifactRef,
    event_id: str,
) -> ObservedCandidateReadback:
    """Reconcile both selected runs and refuse a superseded correction on fresh read."""
    row = _read(store, ref, _REPORT_KIND, ObservedCandidateComparison)
    if (
        row.correction.predecessor_packet_ref != predecessor_packet_ref
        or row.event_id != event_id
        or store.get_manifest(ref).inputs != _report_edges(row)
    ):
        raise ValueError("observed_candidate_comparison_binding_mismatch")
    selected = _resolve_correction(store, predecessor_packet_ref, event_id)
    corrected, result = _open_candidate(store, row.corrected_candidate_ref)
    if (
        selected.correction != row.correction
        or row.previous_candidate_ref != selected.previous_ref
        or row.previous_result_ref != selected.previous.result_ref
        or row.corrected_result_ref != corrected.result_ref
        or corrected.world_ref != row.correction.corrected_world_ref
        or corrected.request != selected.request
    ):
        raise ValueError("observed_candidate_comparison_replay_mismatch")
    return ObservedCandidateReadback(row, selected.result, result)
