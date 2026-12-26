"""Public planning build execution plan module API."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts.control import DataNeed
from polisyos.core.contracts.execution_plan import ExecutionPlan, ExecutionPlanRef
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_EXECUTION_PLAN_REF,
    INPUT_EXECUTION_PLAN_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state
from polisyos.scientist.orchestration.llm.cycle import (
    build_default_execution_plan,
    persist_candidate_execution_plan,
    persist_execution_plan,
)

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_build_execution_plan@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Build Execution Plan",
    description="Create/persist ExecutionPlan as first-class CAS artifact.",
    tags=["builtin", "planning"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        "run_id",
        "params.execution_plan",
        "params.execution_plan_ref",
        "params.data_needs",
        "params.stop_criteria",
        "params.governance_constraints",
        "params.expected_outputs",
        f"inputs.{INPUT_TRINITY_BUNDLE_REF}",
        f"inputs.{INPUT_EXECUTION_PLAN_REF}",
    ],
    state_writes=[
        "params.execution_plan_ref",
        f"inputs.{INPUT_EXECUTION_PLAN_REF}",
        f"inputs.{INPUT_TRINITY_BUNDLE_REF}",
        f"artifacts_index.{ARTIFACT_EXECUTION_PLAN_REF}",
        "execution_plan_ref",
    ],
    produces=[ARTIFACT_EXECUTION_PLAN_REF],
)

_EXECUTION_PLAN_VALIDATION_ERRORS = (TypeError, ValueError, ValidationError)


@dataclass(frozen=True)
class BuildExecutionPlanNode:
    """Planning DAG node that persists the normalized execution plan for later preflight and execution.

    Reads `params.execution_plan` plus stop criteria and expected outputs, then
    writes the execution-plan artifact ref into both params and workflow inputs
    so simulation-stage nodes can reuse the same contract.
    """

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        existing = state.params.get("execution_plan_ref")
        input_plan_ref = state.inputs.get(INPUT_EXECUTION_PLAN_REF)
        candidate_ref = state.inputs.get(INPUT_TRINITY_BUNDLE_REF)
        events: list[NodeEvent] = []
        existing_ref: ExecutionPlanRef | None = None
        if input_plan_ref is not None:
            try:
                existing_ref = ExecutionPlanRef.model_validate(
                    input_plan_ref.model_dump(mode="python")
                )
            except _EXECUTION_PLAN_VALIDATION_ERRORS as exc:
                return _plan_failure(state, "execution_plan_source_ref_invalid", str(exc))
            if (
                existing_ref.kind != "scientist.execution_plan"
                or existing_ref.media_type != "application/json"
            ):
                return _plan_failure(
                    state,
                    "execution_plan_source_ref_invalid",
                    "Selected input reference is not an execution plan artifact",
                )

        if existing is not None and not isinstance(existing, str):
            return _plan_failure(
                state,
                "execution_plan_source_ref_invalid",
                "params.execution_plan_ref must be an artifact ID string",
            )
        if isinstance(existing, str):
            try:
                param_ref = ExecutionPlanRef(
                    artifact_id=existing,
                    kind="scientist.execution_plan",
                    media_type="application/json",
                )
            except _EXECUTION_PLAN_VALIDATION_ERRORS as exc:
                return _plan_failure(state, "execution_plan_source_ref_invalid", str(exc))
            if existing_ref is not None and existing_ref.artifact_id != param_ref.artifact_id:
                return _plan_failure(
                    state,
                    "execution_plan_source_ref_mismatch",
                    "params.execution_plan_ref conflicts with inputs.execution_plan_ref",
                )
            if existing_ref is None:
                existing_ref = param_ref

        if existing_ref is not None:
            new_state = branch_state(state, write_paths=_SPEC.state_writes).state
            if candidate_ref is not None:
                try:
                    from polisyos.core.artifacts import validate_core_model_json_artifact

                    plan = validate_core_model_json_artifact(ExecutionPlan, ctx.store, existing_ref)
                    plan_ref, exact_candidate_ref = persist_candidate_execution_plan(
                        ctx.store,
                        plan,
                        candidate_ref,
                        source_plan_ref=existing_ref,
                    )
                except Exception as exc:
                    return _plan_failure(
                        state,
                        "execution_plan_candidate_binding_failed",
                        str(exc),
                    )
                new_state.inputs[INPUT_TRINITY_BUNDLE_REF] = exact_candidate_ref
                new_state.inputs[INPUT_EXECUTION_PLAN_REF] = plan_ref
                new_state.artifacts_index[ARTIFACT_EXECUTION_PLAN_REF] = plan_ref
                new_state.execution_plan_ref = plan_ref
                new_state.params["execution_plan_ref"] = str(plan_ref.artifact_id)
                return NodeOutcome(status="ok", state=new_state, artifacts=[plan_ref])
            new_state.inputs[INPUT_EXECUTION_PLAN_REF] = existing_ref
            new_state.params["execution_plan_ref"] = str(existing_ref.artifact_id)
            new_state.execution_plan_ref = existing_ref
            events = [NodeEvent(level="info", message="Execution plan already provided")]
            return NodeOutcome(status="ok", state=new_state, events=events)

        has_raw_plan = "execution_plan" in state.params
        raw_plan = state.params.get("execution_plan")
        if has_raw_plan:
            if isinstance(raw_plan, ExecutionPlan):
                plan = raw_plan.model_copy(update={"run_id": state.run_id, "iteration": 1})
            elif isinstance(raw_plan, dict):
                try:
                    plan = ExecutionPlan.model_validate(raw_plan).model_copy(
                        update={"run_id": state.run_id, "iteration": 1}
                    )
                except _EXECUTION_PLAN_VALIDATION_ERRORS as exc:
                    return _plan_failure(
                        state,
                        "execution_plan_candidate_invalid",
                        str(exc),
                    )
            else:
                return _plan_failure(
                    state,
                    "execution_plan_candidate_invalid",
                    "Execution plan candidate must be a typed object",
                )
        else:
            data_needs, invalid_data_needs = _data_needs_from_params(
                {"data_needs": state.params.get("data_needs")}
            )
            plan = build_default_execution_plan(
                run_id=state.run_id,
                data_needs=data_needs,
                governance_constraints=_list_of_dict(state.params.get("governance_constraints")),
                expected_outputs=_list_of_dict(state.params.get("expected_outputs")),
            )
            if invalid_data_needs:
                events.append(
                    NodeEvent(
                        level="warn",
                        code="DATA_NEEDS_INVALID",
                        message=(
                            "Some params.data_needs entries were invalid and were ignored while "
                            "building the default execution plan."
                        ),
                        attrs={"invalid_count": invalid_data_needs},
                    )
                )

        exact_candidate_ref: ArtifactRef | None = None
        try:
            if candidate_ref is None:
                plan_ref = persist_execution_plan(ctx.store, plan)
            else:
                plan_ref, exact_candidate_ref = persist_candidate_execution_plan(
                    ctx.store,
                    plan,
                    candidate_ref,
                )
        except Exception as exc:
            return _plan_failure(
                state,
                "execution_plan_candidate_binding_failed",
                str(exc),
            )
        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        if exact_candidate_ref is not None:
            new_state.inputs[INPUT_TRINITY_BUNDLE_REF] = exact_candidate_ref
        new_state.inputs[INPUT_EXECUTION_PLAN_REF] = plan_ref
        new_state.artifacts_index[ARTIFACT_EXECUTION_PLAN_REF] = plan_ref
        new_state.execution_plan_ref = plan_ref
        new_state.params["execution_plan_ref"] = str(plan_ref.artifact_id)
        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=[plan_ref],
            events=events
            + [
                NodeEvent(
                    level="info",
                    message="Execution plan created",
                    attrs={"method_dag_nodes": len(plan.method_dag)},
                )
            ],
        )


def _plan_failure(state: ExperimentState, code: str, reason: str) -> NodeOutcome:
    """Fail a selected plan source without silently replacing its contents."""
    return NodeOutcome(
        status="fail",
        state=state,
        error=NodeError(code=code, message=reason[:512]),
    )


def _list_of_dict(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            result.append(dict(item))
    return result


def _data_needs_from_params(params: dict[str, Any]) -> tuple[list[DataNeed], int]:
    raw = params.get("data_needs")
    if not isinstance(raw, list):
        return [], 0
    result: list[DataNeed] = []
    invalid_count = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            result.append(DataNeed.model_validate(item))
        except _EXECUTION_PLAN_VALIDATION_ERRORS:
            invalid_count += 1
            continue
    return result, invalid_count


__all__ = ["BuildExecutionPlanNode"]
