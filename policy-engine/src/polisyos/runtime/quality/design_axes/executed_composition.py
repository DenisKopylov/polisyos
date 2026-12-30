"""Bind bounded native graph participants to the GY composition owner."""

from __future__ import annotations

from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, cast

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bounded,
    read_core_manifest_profile,
    read_core_manifest_profile_bounded,
    validate_core_model_bounded_read,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    ExecPlan,
    ExecuteRequest,
    ExecuteResult,
    FoundryExecutionInputBasis,
    MethodExecutionBundle,
    MethodExecutionBundleRef,
    ProgramGraph,
    ProgramGraphActuationSelection,
    ProgramGraphRef,
    ResolvedLimit,
    SimulationResultRef,
    StateSnapshotRef,
)
from polisyos.foundry.execute import (
    admit_execution_source,
    execute,
    resolve_program_graph_actuation,
)
from polisyos.pdc import (
    CompositionCertificate,
    FrontierSnapshot,
    SearchExitContract,
    SearchIncompletenessRecord,
    SearchTerminalKind,
    SearchTerminalState,
    SubDesignContract,
)
from polisyos.runtime.quality.design_axes.composition_capacity import require_composition_capacity
from polisyos.runtime.quality.design_axes.coupling_composition import (
    CouplingEdge,
    build_coupling_graph,
    compose_subdesigns,
    discover_design_modules,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.foundry.contracts.state import GlobalState
    from polisyos.foundry.execute import ExecutionSourceAdmission

_RULE = "policyos.layer2.s5.native_step_composition.v1"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_PROFILED_PRODUCER = ProducerInfo(component=__name__, version="2.0")
_Index = Annotated[int, Field(strict=True, ge=0)]


def _direct_model[Model: BaseModel](
    model: type[Model],
    store: FileSystemCAS,
    ref: ArtifactRef,
    limits: CoreJsonReadLimits | None,
) -> Model:
    """Read one directly owned model under the independently selected limit."""
    if limits is None:
        return validate_core_model_json_artifact(model, store, ref)
    if type(limits) is not CoreJsonReadLimits:
        raise TypeError("composition_direct_read_limits_required")
    selected = ArtifactRef.model_validate(ref.model_dump(mode="python"))
    read = read_core_json_artifact_bounded(store, selected, limits=limits)
    return validate_core_model_bounded_read(model, read)


class _Participant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: str
    plan_index: _Index
    selected_rows: tuple[_Index, ...] | None

    @field_validator("selected_rows")
    @classmethod
    def _ordered_rows(cls, value: tuple[int, ...] | None) -> tuple[int, ...] | None:
        if value is not None and value != tuple(sorted(set(value))):
            raise ValueError("composition_native_mask_rows_not_distinct")
        return value


class ExecutedComposition(BaseModel):
    """Read back participant identities; observed target rows remain asserted."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.executed_composition"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.ExecutedComposition"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    result_ref: SimulationResultRef
    program_ref: ProgramGraphRef
    candidate_ref: str
    participants: tuple[_Participant, ...]
    certificate: CompositionCertificate | None = None
    composition_limit: ResolvedLimit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def selected_rows_status(self) -> Literal["consumer_asserted"]:
        """Classify observer masks until native occurrence evidence binds them."""
        return "consumer_asserted"


class SingleActuationProof(BaseModel):
    """Bind one freshly recomputed native action to its exact rows and states.

    This candidate-only witness describes one observed invocation. It does not
    establish causal effects, joint interactions, policy admissibility, or
    publication authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    proof_version: Literal["1.0"] = "1.0"
    authority_purpose: Literal["candidate_replay_diagnostic"] = "candidate_replay_diagnostic"
    selected_rows_status: Literal["recomputed"] = "recomputed"
    composition_ref: ArtifactRef
    step: _Index
    plan_index: _Index
    node_id: str = Field(min_length=1)
    selected_rows: tuple[_Index, ...]
    before_ref: StateSnapshotRef
    after_ref: StateSnapshotRef

    @field_validator("selected_rows")
    @classmethod
    def _ordered_rows(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("composition_single_actuation_rows_not_distinct")
        return value

    @model_validator(mode="after")
    def _selected_artifact_profiles(self) -> SingleActuationProof:
        if any(
            ref.manifest_profile_sha256 is None
            for ref in (self.composition_ref, self.before_ref, self.after_ref)
        ):
            raise ValueError("composition_single_actuation_profile_unselected")
        return self


class CompositionEvidenceReading(BaseModel):
    """Distinguish structural replay from unverified target and causal scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selected_rows_status: Literal["consumer_asserted"] = "consumer_asserted"
    direct_artifact_reads: Literal["not_established", "consumer_asserted_bounded_per_artifact"] = (
        "not_established"
    )
    dependent_source_reads: Literal["not_established"] = "not_established"
    interaction_coverage: Literal["not_applicable", "not_established"]
    structural_gate: Literal[
        "not_applicable",
        "valid",
        "requires_joint_workspace",
        "requires_capacity_aggregation",
        "requires_system_dynamics",
        "invalid",
    ]
    certificate_verdict: Literal[
        "not_applicable", "composable", "composable_with_limits", "not_composable"
    ]
    unresolved_obligation_codes: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Reason codes from the revalidated composition certificate.",
    )


def composition_evidence_reading(
    record: ExecutedComposition,
    *,
    direct_read_limits: CoreJsonReadLimits | None = None,
    include_obligation_codes: bool = False,
) -> CompositionEvidenceReading:
    """Project the full certificate without treating the observed mask as proof.

    A single execution records the observer's mask, but the retained native
    occurrence bundle does not independently bind it. Consecutive invocation
    edges also do not enumerate the causal interactions of the participants.
    The search review may expose obligation codes while retained package
    metrics continue to use their existing projection.
    """
    if direct_read_limits is not None and type(direct_read_limits) is not CoreJsonReadLimits:
        raise TypeError("composition_direct_read_limits_required")
    certificate = record.certificate
    return CompositionEvidenceReading(
        direct_artifact_reads=(
            "not_established"
            if direct_read_limits is None
            else "consumer_asserted_bounded_per_artifact"
        ),
        interaction_coverage=(
            "not_applicable" if len(record.participants) < 2 else "not_established"
        ),
        structural_gate=(
            "not_applicable" if certificate is None else certificate.coupling_gate.verdict
        ),
        certificate_verdict="not_applicable" if certificate is None else certificate.verdict,
        unresolved_obligation_codes=(
            tuple(sorted({row.obligation_type for row in certificate.unresolved_obligations}))
            if certificate is not None and include_obligation_codes
            else ()
        ),
    )


class _InvocationObserver:
    def __init__(self) -> None:
        self.started: dict[tuple[int, str], _Participant] = {}
        self.returned: list[_Participant] = []
        self.complete = False

    def graph_started(self, **_values: object) -> None:
        pass

    def mechanism_started(
        self, *, step: int, plan_index: int, node_id: str, target_mask: object, **_values: object
    ) -> None:
        if step == 0:
            self.started[plan_index, node_id] = _Participant(
                node_id=node_id,
                plan_index=plan_index,
                selected_rows=None
                if target_mask is None
                else tuple(int(row) for row in np.flatnonzero(np.asarray(target_mask))),
            )

    def mechanism_finished(
        self, *, step: int, plan_index: int, node_id: str, status: Literal["returned", "raised"]
    ) -> None:
        participant = self.started.pop((plan_index, node_id), None)
        if step == 0 and status == "returned" and participant is not None:
            self.returned.append(participant)

    def node_finished(self, **_values: object) -> None:
        pass

    def graph_finished(self, *, step: int, seed: int) -> None:
        del seed
        self.complete = step == 0


class _SingleActuationObserver(_InvocationObserver):
    """Capture one native call's pre-call state and exact boolean target mask."""

    def __init__(self) -> None:
        super().__init__()
        self.single_calls: list[tuple[int, int, str, tuple[int, ...], tuple[object, ...]]] = []

    def mechanism_started(
        self,
        *,
        step: int,
        plan_index: int,
        node_id: str,
        state: object,
        target_mask: object,
        **values: object,
    ) -> None:
        if step == 0:
            if target_mask is None:
                raise ValueError("composition_single_actuation_native_mask_not_established")
            mask = np.asarray(target_mask)
            if mask.ndim != 1 or mask.dtype.kind != "b":
                raise ValueError("composition_single_actuation_native_mask_shape_invalid")
            from polisyos.foundry.execute import state_snapshot_value_projection

            selected_rows = tuple(int(row) for row in np.flatnonzero(mask))
            self.single_calls.append(
                (
                    step,
                    plan_index,
                    node_id,
                    selected_rows,
                    state_snapshot_value_projection(cast("GlobalState", state)),
                )
            )
        super().mechanism_started(
            step=step,
            plan_index=plan_index,
            node_id=node_id,
            target_mask=target_mask,
            **values,
        )


def _inputs(record: ExecutedComposition) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(record.program_ref, role="program_graph"),
        input_ref_from_artifact_ref(record.result_ref, role="simulation_result"),
    ]


def _child(
    workspace: str, participant: _Participant, result_ref: SimulationResultRef
) -> SubDesignContract:
    child = f"{workspace}-{participant.plan_index}"
    trial = str(result_ref.artifact_id)
    return SubDesignContract(
        subdesign_id=child,
        workspace_id=child,
        parent_workspace_id=workspace,
        # The native observer is the sole source of selected_rows. Keep that
        # assertion out of the composition owner's scope and authority inputs.
        scope=participant.model_dump(mode="json", exclude={"selected_rows"}),
        search_exit=SearchExitContract(
            exit_id=f"{child}-exit",
            workspace_id=child,
            cycle_index=0,
            terminal_state=SearchTerminalState(
                kind=SearchTerminalKind.FRONTIER_STABLE,
                reason="The single selected modeled mechanism call returned.",
            ),
            frontier_snapshot=FrontierSnapshot(
                snapshot_id=f"{child}-frontier", workspace_id=child, cycle_index=0
            ),
            incompleteness_record=SearchIncompletenessRecord(
                record_id=f"{child}-scope",
                workspace_id=child,
                coverage={"operations_attempted": [participant.node_id]},
                search_quality={
                    "recall_at_known_seeds": None,
                    "freshness_ok": True,
                    "semantic_benchmark_run": {
                        "schema_version": "policyos.gy.unestablished_search_population.v1",
                        "population_state": "not_established",
                        "request_ref": trial,
                        "reason": "This record describes an invocation of a fixed executable.",
                    },
                },
                unresolved={},
                budget={"consumed": {}, "remaining": {}},
                next_best_actions=[],
                ceiling_classification="unknown",
            ),
            budget_ledger={},
            output_artifacts=[],
        ),
        internal_trace_ref=trial,
    )


def _describe(
    store: FileSystemCAS,
    result_ref: SimulationResultRef,
    candidate_ref: str,
    participants: tuple[_Participant, ...],
    *,
    composition_limit: ResolvedLimit | None = None,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> tuple[ExecutedComposition, ExecutionSourceAdmission]:
    composition_limit = require_composition_capacity(composition_limit, len(participants))
    admitted = admit_execution_source(store, result_ref)
    basis = admitted.basis
    if basis is None or basis.effective_step != 0 or basis.execution_mode != "single_step":
        raise ValueError("composition_fixed_native_step_required")
    plan = _direct_model(ExecPlan, store, basis.exec_plan_ref, direct_read_limits)
    if basis.actuation_selection_ref is not None:
        apply_nodes = _selected_apply_nodes(
            store, basis, result_ref, plan, direct_read_limits=direct_read_limits
        )
    else:
        graph = _direct_model(ProgramGraph, store, basis.program_graph_ref, direct_read_limits)
        apply_nodes = {
            node.node_id
            for node in graph.nodes
            if node.op is not None and node.op.op_kind == "apply_mechanism"
        }
        if not apply_nodes:
            raise ValueError("composition_native_apply_nodes_missing")
    required = tuple((index, node) for index, node in enumerate(plan.order) if node in apply_nodes)
    observed = tuple((row.plan_index, row.node_id) for row in participants)
    if len(required) != len(apply_nodes) or observed != required:
        raise ValueError("composition_active_native_participant_denominator_mismatch")
    record = ExecutedComposition(
        result_ref=result_ref,
        program_ref=basis.program_graph_ref,
        candidate_ref=candidate_ref,
        participants=participants,
        certificate=(
            _joint_certificate(
                result_ref,
                basis.program_graph_ref,
                candidate_ref,
                participants,
                composition_limit=composition_limit,
            )
            if len(participants) > 1
            else None
        ),
        composition_limit=composition_limit,
    )
    return record, admitted


def _selected_apply_nodes(
    store: FileSystemCAS,
    basis: FoundryExecutionInputBasis,
    result_ref: SimulationResultRef,
    plan: ExecPlan,
    *,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> set[str]:
    """Bind actual active and skipped occurrences to the complete selected plan."""
    selection = basis.actuation_selection_ref
    if selection is None:
        raise ValueError("composition_selected_actuation_missing")
    if direct_read_limits is not None:
        _direct_model(ProgramGraph, store, basis.program_graph_ref, direct_read_limits)
        _direct_model(ProgramGraphActuationSelection, store, selection, direct_read_limits)
    resolved = resolve_program_graph_actuation(
        store,
        program_ref=basis.program_graph_ref,
        exec_plan_ref=basis.exec_plan_ref,
        actuation_selection_ref=selection,
    )
    result_manifest = (
        store.get_manifest(result_ref)
        if direct_read_limits is None
        else read_core_manifest_profile_bounded(
            store,
            ArtifactRef.model_validate(result_ref.model_dump(mode="python")),
            max_manifest_bytes=direct_read_limits.max_manifest_bytes,
        ).manifest
    )
    captures = [edge for edge in result_manifest.inputs if edge.role == "method_execution"]
    if len(captures) != 1 or captures[0].manifest_profile_sha256 is None:
        raise ValueError("composition_selected_occurrence_capture_missing")
    (source,) = captures
    if direct_read_limits is None:
        manifest, _ = read_core_manifest_profile(
            store, source.artifact_id, manifest_profile_sha256=source.manifest_profile_sha256
        )
        capture = validate_core_model_json_artifact(
            MethodExecutionBundle, store, artifact_ref_for_manifest(manifest)
        )
    else:
        capture_ref = MethodExecutionBundleRef(
            artifact_id=source.artifact_id, manifest_profile_sha256=source.manifest_profile_sha256
        )
        read = read_core_json_artifact_bounded(
            store,
            ArtifactRef.model_validate(capture_ref.model_dump(mode="python")),
            limits=direct_read_limits,
        )
        manifest = read.manifest
        capture = validate_core_model_bounded_read(MethodExecutionBundle, read)
    if (
        artifact_ref_identity_key(capture.program_graph_ref)
        != artifact_ref_identity_key(basis.program_graph_ref)
        or artifact_ref_identity_key(capture.exec_plan_ref)
        != artifact_ref_identity_key(basis.exec_plan_ref)
        or [edge for edge in manifest.inputs if edge.role == "actuation_selection"]
        != [input_ref_from_artifact_ref(selection, role="actuation_selection")]
        or len({row.invocation_id for row in capture.occurrences}) != 1
        or tuple((row.plan_index, row.node_id) for row in capture.occurrences)
        != tuple(enumerate(plan.order))
    ):
        raise ValueError("composition_selected_occurrence_source_mismatch")
    statuses = {row.node_id: row.status for row in capture.occurrences}
    if any(statuses[node] != "succeeded" for node in resolved.active_apply_node_ids) or any(
        statuses[node] != "skipped" for node in resolved.inactive_apply_node_ids
    ):
        raise ValueError("composition_selected_occurrence_status_mismatch")
    return set(resolved.active_apply_node_ids)


def _joint_certificate(
    result_ref: SimulationResultRef,
    program_ref: ProgramGraphRef,
    candidate_ref: str,
    participants: tuple[_Participant, ...],
    *,
    composition_limit: ResolvedLimit | None = None,
) -> CompositionCertificate:
    program = str(program_ref.artifact_id)
    result = str(result_ref.artifact_id)
    workspace = f"native-joint-{result_ref.artifact_id.hex[:24]}"
    children = [_child(workspace, row, result_ref) for row in participants]
    modules = [child.workspace_id for child in children]
    discovery = discover_design_modules(
        design_ref=program,
        candidate_module_refs=modules,
        case_signal_refs=(result,),
        rule_version_ref=_RULE,
        composition_limit=composition_limit,
    )
    coupling = build_coupling_graph(
        design_ref=program,
        module_refs=modules,
        module_discovery_ref=discovery.module_discovery_ref,
        interaction_edges=[
            CouplingEdge(
                boundary_ref=f"{source}:{target}",
                source_module_ref=source,
                target_module_ref=target,
                relation="observed_native_step_sequence",
                interaction_strength="strong",
                evidence_ref=result,
            )
            for source, target in pairwise(modules)
        ],
        rule_version_ref=_RULE,
        evidence_state="observed",
    )
    return compose_subdesigns(
        subdesigns=children,
        graph=coupling,
        claims=[
            {
                "claim_ref": result,
                "candidate_ref": candidate_ref,
                "target_policy_program_ref": program,
                "grounding_refs": [result],
            }
        ],
        parent_workspace_id=workspace,
        rule_version_ref=_RULE,
    )


def _selected_participant_count(
    store: FileSystemCAS,
    request: ExecuteRequest,
    *,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> int:
    """Count the selected plan's native apply nodes before executing it."""
    plan = _direct_model(ExecPlan, store, request.exec_plan_ref, direct_read_limits)
    if request.actuation_selection_ref is not None:
        if direct_read_limits is not None:
            _direct_model(ProgramGraph, store, plan.program_ref, direct_read_limits)
            _direct_model(
                ProgramGraphActuationSelection,
                store,
                request.actuation_selection_ref,
                direct_read_limits,
            )
        selected = resolve_program_graph_actuation(
            store,
            program_ref=plan.program_ref,
            exec_plan_ref=request.exec_plan_ref,
            actuation_selection_ref=request.actuation_selection_ref,
        )
        return len(selected.active_apply_node_ids)
    graph = _direct_model(ProgramGraph, store, plan.program_ref, direct_read_limits)
    return sum(node.op is not None and node.op.op_kind == "apply_mechanism" for node in graph.nodes)


def execute_composed_program(
    store: FileSystemCAS,
    request: ExecuteRequest,
    *,
    candidate_ref: str,
    composition_limit: ResolvedLimit | None = None,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> tuple[ExecuteResult, ArtifactRef | None]:
    """Execute and persist selected native participants under an executor profile.

    The profile governs work capacity only; it does not grant authority to the
    candidate or establish the completeness of its causal interactions.
    Direct JSON limits apply per selected artifact. They do not bound the
    dependent Foundry execution, source admission, or aggregate transfers.
    """
    try:
        participant_count = _selected_participant_count(
            store, request, direct_read_limits=direct_read_limits
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        if composition_limit is not None or direct_read_limits is not None:
            raise
        # Preserve the historical executor's own error behavior for inputs
        # that could not be preflighted without an explicit profile.
    else:
        require_composition_capacity(composition_limit, participant_count)
    observer = _InvocationObserver()
    execution = execute(store, request, observer=observer)
    if not execution.ok or execution.simulation_result_ref is None or not observer.complete:
        return execution, None
    try:
        record, _ = _describe(
            store,
            execution.simulation_result_ref,
            candidate_ref,
            tuple(observer.returned),
            composition_limit=composition_limit,
            direct_read_limits=direct_read_limits,
        )
    except ValueError:
        if direct_read_limits is not None:
            raise
        return execution, None
    ref = store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=record.ARTIFACT_KIND,
            media_type=record.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=record.ARTIFACT_SCHEMA_NAME,
                version="2.0" if record.composition_limit is not None else "1.0",
            ),
            producer=_PROFILED_PRODUCER if record.composition_limit is not None else _PRODUCER,
            inputs=_inputs(record),
        ),
        return_selected_profile=True,
    )
    return execution, ref


def recompute_single_actuation(
    store: FileSystemCAS,
    request: ExecuteRequest,
    *,
    candidate_ref: str,
    composition_limit: ResolvedLimit | None = None,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> tuple[ArtifactRef, SingleActuationProof]:
    """Run one selected native action and verify its mask against admitted inputs.

    The proof binds the new composition result, one native invocation, its exact
    target rows, and the complete pre/post state snapshots. It carries candidate
    replay evidence only. It does not certify joint interactions, causal effects,
    policy choice, admissibility, or publication authority.

    Args:
        store: CAS that owns the request and execution evidence.
        request: Exact execution request with one selected intervention.
        candidate_ref: Candidate identity to record with the fresh composition.
        composition_limit: Optional selected capacity profile for this run.
        direct_read_limits: Optional per-artifact direct JSON read limits.

    Returns:
        The newly persisted composition reference and its recomputed single-action
        proof.

    Raises:
        TypeError: If request or direct read limits are not their exact contracts.
        ValueError: If selection, execution, state, invocation, or target rows do
            not reconcile to one admitted action.
    """
    if type(request) is not ExecuteRequest:
        raise TypeError("composition_single_actuation_request_type_invalid")
    request = ExecuteRequest.model_validate(request.model_dump(mode="python"))
    if not isinstance(candidate_ref, str) or not candidate_ref.strip():
        raise ValueError("composition_single_actuation_candidate_missing")
    if request.actuation_selection_ref is None:
        raise ValueError("composition_single_actuation_selection_missing")
    selection = _direct_model(
        ProgramGraphActuationSelection,
        store,
        request.actuation_selection_ref,
        direct_read_limits,
    )
    if len(selection.selected_intervention_ids) != 1:
        raise ValueError("composition_single_actuation_measure_count_mismatch")
    participant_count = _selected_participant_count(
        store, request, direct_read_limits=direct_read_limits
    )
    if participant_count != 1:
        raise ValueError("composition_single_actuation_participant_count_mismatch")
    require_composition_capacity(composition_limit, participant_count)

    observer = _SingleActuationObserver()
    execution = execute(store, request, observer=observer)
    if not execution.ok or execution.simulation_result_ref is None or not observer.complete:
        raise ValueError("composition_single_actuation_execution_not_established")
    if len(observer.single_calls) != 1 or len(observer.returned) != 1:
        raise ValueError("composition_single_actuation_invocation_count_mismatch")

    record, admitted = _describe(
        store,
        execution.simulation_result_ref,
        candidate_ref,
        tuple(observer.returned),
        composition_limit=composition_limit,
        direct_read_limits=direct_read_limits,
    )
    basis = admitted.basis
    if (
        basis is None
        or basis.effective_step != 0
        or basis.execution_mode != "single_step"
        or basis.actuation_selection_ref is None
        or basis.request.model_dump(mode="json") != request.model_dump(mode="json")
    ):
        raise ValueError("composition_single_actuation_admitted_basis_mismatch")
    admitted_selection = _direct_model(
        ProgramGraphActuationSelection,
        store,
        basis.actuation_selection_ref,
        direct_read_limits,
    )
    if (
        artifact_ref_identity_key(basis.actuation_selection_ref)
        != artifact_ref_identity_key(request.actuation_selection_ref)
        or len(admitted_selection.selected_intervention_ids) != 1
    ):
        raise ValueError("composition_single_actuation_selection_mismatch")

    step, plan_index, node_id, actual_rows, observed_before = observer.single_calls[0]
    (participant,) = record.participants
    if (
        step != 0
        or plan_index != participant.plan_index
        or node_id != participant.node_id
        or participant.selected_rows != actual_rows
    ):
        raise ValueError("composition_single_actuation_observation_mismatch")
    from polisyos.foundry.execute import (
        load_state_snapshot,
        recompute_single_actuation_rows,
        state_snapshot_value_projection,
    )

    before_state = load_state_snapshot(store, snapshot_ref=basis.bound_state_snapshot_ref)
    if observed_before != state_snapshot_value_projection(before_state):
        raise ValueError("composition_single_actuation_prestate_mismatch")
    expected_rows = recompute_single_actuation_rows(
        store, basis, node_id=node_id, plan_index=plan_index
    )
    if (
        type(expected_rows) is not tuple
        or expected_rows != tuple(sorted(set(expected_rows)))
        or actual_rows != expected_rows
    ):
        raise ValueError("composition_single_actuation_rows_recomputation_mismatch")
    after_ref = admitted.simulation_result.state_snapshot_ref
    if after_ref is None:
        raise ValueError("composition_single_actuation_poststate_missing")

    ref = store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=record.ARTIFACT_KIND,
            media_type=record.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=record.ARTIFACT_SCHEMA_NAME,
                version="2.0" if record.composition_limit is not None else "1.0",
            ),
            producer=(_PROFILED_PRODUCER if record.composition_limit is not None else _PRODUCER),
            inputs=_inputs(record),
        ),
        return_selected_profile=True,
    )
    reopened = read_executed_composition(
        store,
        ref,
        composition_limit=composition_limit,
        direct_read_limits=direct_read_limits,
    )
    if reopened != record or reopened.selected_rows_status != "consumer_asserted":
        raise ValueError("composition_single_actuation_reopen_mismatch")
    proof = SingleActuationProof(
        composition_ref=ref,
        step=step,
        plan_index=plan_index,
        node_id=node_id,
        selected_rows=expected_rows,
        before_ref=basis.bound_state_snapshot_ref,
        after_ref=after_ref,
    )
    return ref, proof


def read_executed_composition(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    composition_limit: ResolvedLimit | None = None,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> ExecutedComposition:
    """Recompute a composition; direct JSON limits exclude dependent source reads."""
    record, _ = _read_executed_composition_with_source(
        store,
        ref,
        composition_limit=composition_limit,
        direct_read_limits=direct_read_limits,
    )
    return record


def _read_executed_composition_with_source(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    composition_limit: ResolvedLimit | None = None,
    direct_read_limits: CoreJsonReadLimits | None = None,
) -> tuple[ExecutedComposition, ExecutionSourceAdmission]:
    """Return the source admission actually used for this composition replay."""
    if direct_read_limits is None:
        record = validate_core_model_json_artifact(ExecutedComposition, store, ref)
        manifest = store.get_manifest(ref)
    else:
        selected = ArtifactRef.model_validate(ref.model_dump(mode="python"))
        read = read_core_json_artifact_bounded(store, selected, limits=direct_read_limits)
        record = validate_core_model_bounded_read(ExecutedComposition, read)
        manifest = read.manifest
    profiled = record.composition_limit is not None
    if profiled and (composition_limit is None or composition_limit != record.composition_limit):
        raise ValueError("composition_participant_profile_mismatch")
    if composition_limit is not None:
        require_composition_capacity(composition_limit, len(record.participants))
    if (
        manifest.producer != (_PROFILED_PRODUCER if profiled else _PRODUCER)
        or manifest.artifact_schema
        != SchemaInfo(name=record.ARTIFACT_SCHEMA_NAME, version="2.0" if profiled else "1.0")
        or list(manifest.inputs) != _inputs(record)
    ):
        raise ValueError("composition_native_trial_replay_mismatch")
    actual, admitted = _describe(
        store,
        record.result_ref,
        record.candidate_ref,
        record.participants,
        composition_limit=record.composition_limit,
        direct_read_limits=direct_read_limits,
    )
    if actual != record:
        raise ValueError("composition_native_trial_replay_mismatch")
    return record, admitted
