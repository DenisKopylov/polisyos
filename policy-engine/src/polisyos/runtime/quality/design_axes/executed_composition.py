"""Bind bounded native graph participants to the GY composition owner."""

from __future__ import annotations

from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    read_core_manifest_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    ExecPlan,
    ExecuteRequest,
    ExecuteResult,
    FoundryExecutionInputBasis,
    MethodExecutionBundle,
    ProgramGraph,
    ProgramGraphRef,
    SimulationResultRef,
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
from polisyos.runtime.quality.design_axes.coupling_composition import (
    CouplingEdge,
    build_coupling_graph,
    compose_subdesigns,
    discover_design_modules,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef

_RULE = "policyos.layer2.s5.native_step_composition.v1"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_Index = Annotated[int, Field(strict=True, ge=0)]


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
    """Readback of exact native participants and any applicable composition gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.executed_composition"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.ExecutedComposition"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    result_ref: SimulationResultRef
    program_ref: ProgramGraphRef
    candidate_ref: str
    participants: tuple[_Participant, ...]
    certificate: CompositionCertificate | None = None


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
        scope=participant.model_dump(mode="json"),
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
) -> ExecutedComposition:
    admitted = admit_execution_source(store, result_ref)
    basis = admitted.basis
    if basis is None or basis.effective_step != 0 or basis.execution_mode != "single_step":
        raise ValueError("composition_fixed_native_step_required")
    plan = validate_core_model_json_artifact(ExecPlan, store, basis.exec_plan_ref)
    if basis.actuation_selection_ref is not None:
        apply_nodes = _selected_apply_nodes(store, basis, result_ref, plan)
    else:
        graph = validate_core_model_json_artifact(ProgramGraph, store, basis.program_graph_ref)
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
    return ExecutedComposition(
        result_ref=result_ref,
        program_ref=basis.program_graph_ref,
        candidate_ref=candidate_ref,
        participants=participants,
        certificate=(
            _joint_certificate(result_ref, basis.program_graph_ref, candidate_ref, participants)
            if len(participants) > 1
            else None
        ),
    )


def _selected_apply_nodes(
    store: FileSystemCAS,
    basis: FoundryExecutionInputBasis,
    result_ref: SimulationResultRef,
    plan: ExecPlan,
) -> set[str]:
    """Bind actual active and skipped occurrences to the complete selected plan."""
    selection = basis.actuation_selection_ref
    if selection is None:
        raise ValueError("composition_selected_actuation_missing")
    resolved = resolve_program_graph_actuation(
        store,
        program_ref=basis.program_graph_ref,
        exec_plan_ref=basis.exec_plan_ref,
        actuation_selection_ref=selection,
    )
    captures = [
        edge for edge in store.get_manifest(result_ref).inputs if edge.role == "method_execution"
    ]
    if len(captures) != 1 or captures[0].manifest_profile_sha256 is None:
        raise ValueError("composition_selected_occurrence_capture_missing")
    (source,) = captures
    manifest, _ = read_core_manifest_profile(
        store, source.artifact_id, manifest_profile_sha256=source.manifest_profile_sha256
    )
    capture = validate_core_model_json_artifact(
        MethodExecutionBundle, store, artifact_ref_for_manifest(manifest)
    )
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


def execute_composed_program(
    store: FileSystemCAS, request: ExecuteRequest, *, candidate_ref: str
) -> tuple[ExecuteResult, ArtifactRef | None]:
    """Execute native Foundry and persist the actual participants and joint certificate."""
    observer = _InvocationObserver()
    execution = execute(store, request, observer=observer)
    if not execution.ok or execution.simulation_result_ref is None or not observer.complete:
        return execution, None
    try:
        record = _describe(
            store, execution.simulation_result_ref, candidate_ref, tuple(observer.returned)
        )
    except ValueError:
        return execution, None
    ref = store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=record.ARTIFACT_KIND,
            media_type=record.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=record.ARTIFACT_SCHEMA_NAME, version=record.ARTIFACT_SCHEMA_VERSION
            ),
            producer=_PRODUCER,
            inputs=_inputs(record),
        ),
        return_selected_profile=True,
    )
    return execution, ref


def read_executed_composition(store: FileSystemCAS, ref: ArtifactRef) -> ExecutedComposition:
    """Recompute the joint certificate from the admitted graph and participant receipt."""
    record = validate_core_model_json_artifact(ExecutedComposition, store, ref)
    manifest = store.get_manifest(ref)
    if (
        manifest.producer != _PRODUCER
        or list(manifest.inputs) != _inputs(record)
        or _describe(store, record.result_ref, record.candidate_ref, record.participants) != record
    ):
        raise ValueError("composition_native_trial_replay_mismatch")
    return record
