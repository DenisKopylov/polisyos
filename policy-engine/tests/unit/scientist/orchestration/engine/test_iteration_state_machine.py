from __future__ import annotations

import pytest

from polisyos.core.contracts.execution_plan import (
    EvaluatorReportRef,
    IterationDecisionRecord,
    IterationState,
)
from polisyos.scientist.orchestration.engine.iteration_state_machine import (
    IterationTransitionError,
    can_transition,
    derive_terminal_state_from_verdict,
    transition,
)


def test_iteration_state_machine_happy_path() -> None:
    state = IterationState(run_id="R_smoke")
    state = transition(state, "start_preflight")
    state = transition(state, "preflight_ready")
    state = transition(state, "start_execute")
    state = transition(state, "execute_done")
    state = transition(state, "approve", verdict="APPROVE", stop_reason="approved")
    assert state.lifecycle_state == "approved"
    assert state.stop_reason == "approved"
    assert state.last_verdict == "APPROVE"


def test_iteration_state_machine_rejects_invalid_transition() -> None:
    state = IterationState(run_id="R_invalid")
    assert can_transition(state.lifecycle_state, "approve") is False
    with pytest.raises(IterationTransitionError):
        transition(state, "approve")


def test_iteration_state_machine_rejects_unknown_event() -> None:
    with pytest.raises(IterationTransitionError, match="Unsupported transition event"):
        can_transition("plan_created", "teleport")


@pytest.mark.parametrize("schema_version", ["1.0", "1.1"])
def test_legacy_iteration_state_cannot_claim_an_objection_index(schema_version: str) -> None:
    report_ref = EvaluatorReportRef(
        artifact_id="sha256:" + "c" * 64,
        manifest_profile_sha256="sha256:" + "d" * 64,
    )
    record = IterationDecisionRecord(
        iteration=1,
        evaluator_report_ref=report_ref,
        verdict="REPLAN_METHOD",
        issue_count=1,
        objection_ids=["unresolved-source-backed-objection"],
        disposition="replan_required",
    )

    with pytest.raises(ValueError, match="iteration_state_objection_index_requires_schema_1_2"):
        IterationState(
            schema_version=schema_version,
            run_id="R_legacy_objection_index",
            lifecycle_state="replanning",
            iteration=1,
            last_verdict="REPLAN_METHOD",
            evaluator_report_ref=report_ref,
            decision_history=[record],
        )


def test_terminal_state_mapping() -> None:
    assert derive_terminal_state_from_verdict("APPROVE") == ("approved", "approved")
    assert derive_terminal_state_from_verdict("STOP_BUDGET") == (
        "stopped_budget",
        "budget_exhausted",
    )


def test_iteration_limit_is_a_terminal_limited_state_not_approval() -> None:
    report_ref = EvaluatorReportRef(
        artifact_id="sha256:" + "a" * 64,
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    state = IterationState(
        run_id="R_iteration_limit",
        iteration=1,
        lifecycle_state="evaluating",
        last_verdict="REPLAN_METHOD",
        evaluator_report_ref=report_ref,
        effective_max_iterations=1,
        decision_history=[
            IterationDecisionRecord(
                iteration=1,
                evaluator_report_ref=report_ref,
                verdict="REPLAN_METHOD",
                issue_count=1,
                objection_ids=["early-objection"],
                disposition="iteration_limit_reached",
            )
        ],
    )

    stopped = transition(
        state,
        "stop_iteration_limit",
        verdict="REPLAN_METHOD",
        stop_reason="iteration_limit",
    ).model_copy(update={"resume_iteration": 2})
    stopped = IterationState.model_validate(stopped.model_dump(mode="python"))

    assert stopped.lifecycle_state == "stopped_iteration_limit"
    assert stopped.stop_reason == "iteration_limit"
    assert stopped.resume_iteration == 2
    assert stopped.last_verdict == "REPLAN_METHOD"


def test_cancelled_iteration_persists_an_exact_resume_position() -> None:
    state = IterationState(run_id="R_cancelled")
    state = transition(state, "start_preflight")
    state = transition(state, "preflight_ready")
    state = transition(state, "start_execute")
    cancelled = transition(state, "stop_cancelled", stop_reason="cancelled").model_copy(
        update={"resume_iteration": 1}
    )
    restored = IterationState.model_validate(cancelled.model_dump(mode="python"))

    assert restored.lifecycle_state == "stopped_cancelled"
    assert restored.stop_reason == "cancelled"
    assert restored.resume_iteration == 1
    assert can_transition("stopped_cancelled", "start_execute") is False


def test_replan_returns_to_evaluation_and_can_end_limited() -> None:
    report_ref = EvaluatorReportRef(
        artifact_id="sha256:" + "c" * 64,
        manifest_profile_sha256="sha256:" + "d" * 64,
    )
    state = IterationState(
        run_id="R_replan_to_limit",
        iteration=1,
        lifecycle_state="evaluating",
        last_verdict="REPLAN_METHOD",
        evaluator_report_ref=report_ref,
        effective_max_iterations=1,
        decision_history=[
            IterationDecisionRecord(
                iteration=1,
                evaluator_report_ref=report_ref,
                verdict="REPLAN_METHOD",
                disposition="iteration_limit_reached",
            )
        ],
    )

    state = transition(state, "replan", verdict="REPLAN_METHOD")
    state = transition(state, "start_preflight")
    state = transition(state, "preflight_ready")
    state = transition(state, "start_execute")
    state = transition(state, "execute_done")
    state = transition(
        state,
        "stop_iteration_limit",
        verdict="REPLAN_METHOD",
        stop_reason="iteration_limit",
    ).model_copy(update={"resume_iteration": 2})
    restored = IterationState.model_validate(state.model_dump(mode="python"))

    assert restored.lifecycle_state == "stopped_iteration_limit"
    assert restored.resume_iteration == 2
