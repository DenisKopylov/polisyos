from __future__ import annotations

from unittest.mock import patch

from polisyos.core.contracts.execution_plan import ExecutionPlan, ExecutionPlanRef
from polisyos.scientist.nodes.builtins.planning.build_execution_plan import BuildExecutionPlanNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_EXECUTION_PLAN_REF,
    INPUT_EXECUTION_PLAN_REF,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)
from polisyos.scientist.orchestration.llm.cycle import persist_execution_plan


def test_plan_generation_default(execution_context, minimal_state):
    """Build a default execution plan when no plan is supplied."""
    outcome = BuildExecutionPlanNode().execute(execution_context, minimal_state)
    assert outcome.status == "ok"
    assert INPUT_EXECUTION_PLAN_REF in outcome.state.inputs
    assert ARTIFACT_EXECUTION_PLAN_REF in outcome.state.artifacts_index
    assert outcome.state.params.get("execution_plan_ref") is not None
    assert len(outcome.artifacts) >= 1


def test_plan_reuses_existing_ref(execution_context, minimal_state):
    """When execution_plan_ref is already set in params, reuse it."""
    plan_id = "sha256:" + "a" * 64
    state = minimal_state.model_copy(update={"params": {"execution_plan_ref": plan_id}})
    outcome = BuildExecutionPlanNode().execute(execution_context, state)
    assert outcome.status == "ok"
    assert INPUT_EXECUTION_PLAN_REF in outcome.state.inputs
    ref = outcome.state.inputs[INPUT_EXECUTION_PLAN_REF]
    assert str(ref.artifact_id) == plan_id


def test_plan_reuses_input_only_source_ref_without_default_replacement(
    execution_context, minimal_state
):
    plan_ref = persist_execution_plan(
        execution_context.store,
        ExecutionPlan(plan_id="input_selected_plan", run_id=minimal_state.run_id),
    )
    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_EXECUTION_PLAN_REF] = plan_ref

    outcome = BuildExecutionPlanNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert outcome.state.inputs[INPUT_EXECUTION_PLAN_REF] == plan_ref
    assert outcome.state.execution_plan_ref == plan_ref
    assert outcome.state.params["execution_plan_ref"] == str(plan_ref.artifact_id)
    assert outcome.artifacts == []


def test_conflicting_plan_source_refs_fail_closed(execution_context, minimal_state):
    param_ref = "sha256:" + "a" * 64
    input_ref = ExecutionPlanRef(
        artifact_id="sha256:" + "b" * 64,
        kind="scientist.execution_plan",
        media_type="application/json",
    )
    state = minimal_state.model_copy(
        update={
            "params": {"execution_plan_ref": param_ref},
            "inputs": {INPUT_EXECUTION_PLAN_REF: input_ref},
        }
    )

    outcome = BuildExecutionPlanNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "execution_plan_source_ref_mismatch"
    assert outcome.state.inputs[INPUT_EXECUTION_PLAN_REF] == input_ref


def test_invalid_raw_candidate_is_refused_without_default_replacement(
    execution_context, minimal_state
):
    """A malformed candidate must not be silently replaced by an unrelated plan."""
    state = minimal_state.model_copy(update={"params": {"execution_plan": {"invalid_field": True}}})
    outcome = BuildExecutionPlanNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "execution_plan_candidate_invalid"
    assert INPUT_EXECUTION_PLAN_REF not in outcome.state.inputs


def test_non_object_raw_candidate_is_refused_without_default_replacement(
    execution_context, minimal_state
):
    state = minimal_state.model_copy(update={"params": {"execution_plan": "not-a-plan"}})

    outcome = BuildExecutionPlanNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "execution_plan_candidate_invalid"
    assert INPUT_EXECUTION_PLAN_REF not in outcome.state.inputs


def test_plan_invalid_data_needs_emit_warning(execution_context, minimal_state):
    state = minimal_state.model_copy(
        update={"params": {"data_needs": [{"not": "a-valid-data-need"}]}}
    )

    outcome = BuildExecutionPlanNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert any(event.code == "DATA_NEEDS_INVALID" for event in outcome.events)


def test_plan_builder_uses_branch_state_for_declared_outputs(execution_context, minimal_state):
    state = minimal_state.model_copy(deep=True)
    state.params["nested"] = {"baseline": True}
    observed: dict[str, tuple[str, ...]] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with patch(
        "polisyos.scientist.nodes.builtins.planning.build_execution_plan.branch_state",
        _spy_branch,
    ):
        outcome = BuildExecutionPlanNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert observed["write_paths"] == (
        "params.execution_plan_ref",
        "inputs.execution_plan_ref",
        "inputs.trinity_bundle_ref",
        "artifacts_index.execution_plan_ref",
        "execution_plan_ref",
    )
    assert state.params["nested"] == {"baseline": True}
    assert INPUT_EXECUTION_PLAN_REF not in state.inputs
    assert INPUT_EXECUTION_PLAN_REF in outcome.state.inputs
