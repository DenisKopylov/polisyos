"""Funnel attempts retain their own work and link explicitly authorized successors."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from typing import Any

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.scientist.methods.autotune.models import BenchmarkEvaluation, BenchmarkSplit
from polisyos.scientist.methods.search.adversarial import (
    PlatformMetaEvaluationInput,
    PlatformMetaEvaluator,
)
from polisyos.scientist.methods.search.frontier import policy_candidate_hash
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.funnel.types import (
    CheapSignalVector,
    FunnelContinuationRequest,
    FunnelStage,
    FunnelStageResult,
    UncertaintyEnvelope,
)
from polisyos.scientist.methods.search.objective import GDPGrowthObjective, ObjectiveScoreStatus
from polisyos.scientist.methods.search.sentinels import SENTINEL_METADATA_KEY
from polisyos.scientist.methods.search.voi_scheduler import ParetoSnapshot
from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_reporting import (
    _serialize_funnel_outcome,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState


class _CountingScoreStage(FunnelStage):
    """Execute the real score contract over a declared compact fixture source."""

    def __init__(self, level: int = 0, estimated_cost_usd: float = 0.2) -> None:
        self.calls = 0
        self.level = level
        self.tamper_source = False
        self._estimated_cost_usd = estimated_cost_usd

    @property
    def fidelity_level(self) -> int:
        return self.level

    @property
    def stage_name(self) -> str:
        return f"score-fixture-{self.level}"

    @property
    def estimated_cost_usd(self) -> float:
        return self._estimated_cost_usd

    def evaluate(
        self,
        candidate: dict[str, Any],
        context: dict[str, Any],
    ) -> FunnelStageResult:
        del context
        self.calls += 1
        source = {
            "gdp_change": 0.0,
            "metric_units": {"gdp_change": "fixture-unit"},
        }
        assessment = GDPGrowthObjective(expected_unit="fixture-unit").evaluate(source)
        if self.tamper_source:
            source["gdp_change"] = 0.3
        return FunnelStageResult(
            policy_candidate=candidate,
            objective_value=assessment.raw_value,
            is_promising=True,
            score_status=assessment.score_status,
            score_assessment=assessment.score_assessment,
            simulation_results=source,
            feedback={"verdict": "APPROVE"},
            stage_name=self.stage_name,
            uncertainty_envelope=UncertaintyEnvelope.deterministic(),
            cheap_signal=(CheapSignalVector(expected_value_proxy=0.5) if self.level == 2 else None),
            fidelity_level=self.level,
            compute_cost_usd=self.estimated_cost_usd,
            compute_cost_origin="estimated",
        )


def test_independent_requests_repeat_live_gates_without_reusing_a_terminal_decision() -> None:
    stage = _CountingScoreStage()
    runtime = FunnelOrchestrator([stage])
    candidate = {"candidate_id": "same-scientific-subject"}
    context = {"dataset_version": "dataset-v1", "evaluation_scope": "bounded"}

    first = runtime.submit(candidate, context)
    first_outcome = runtime.advance(first)
    source_results = deepcopy(first.stage_results)
    source_trace = deepcopy(first.trace)
    second = runtime.submit(candidate, context)
    second_outcome = runtime.advance(second)
    third = runtime.submit(candidate, context)
    third_outcome = runtime.advance(third)

    assert first_outcome.final_action == second_outcome.final_action == "complete"
    assert third_outcome.final_action == "complete"
    assert len({first.ticket_id, second.ticket_id, third.ticket_id}) == 3
    assert all(ticket.lineage == (ticket.ticket_id,) for ticket in (first, second, third))
    assert all(ticket.parent_ticket_id is None for ticket in (first, second, third))
    assert all(ticket.result_reuse_source_ticket_id is None for ticket in (first, second, third))
    assert first.stage_results == source_results
    assert first.trace == source_trace
    assert second.stage_results[0] is not first.stage_results[0]
    assert third.stage_results[0] is not second.stage_results[0]
    assert stage.calls == 3
    # This stage has no numerical-source reuse surface. Every independently
    # evaluated request keeps the actual estimated cost of its own gate.
    assert first_outcome.compute_cost_usd == second_outcome.compute_cost_usd == 0.2
    assert third_outcome.compute_cost_usd == 0.2
    assert third_outcome.trace[0].compute_cost_usd == 0.2
    assert third_outcome.final_result is not None
    assert "funnel_result_reuse" not in third_outcome.final_result.feedback
    payload = _serialize_funnel_outcome(third_outcome)
    assert payload["ticket_id"] == third.ticket_id
    assert payload.get("parent_ticket_id") is None
    assert payload.get("result_reuse_source_ticket_id") is None
    assert payload["compute_cost_usd"] == 0.2


@pytest.mark.parametrize(
    "public_path", ["get_outcome", "advance", "evaluate", "stage_a", "stage_b"]
)
def test_fresh_score_reconciliation_cannot_change_the_original_attempt(public_path: str) -> None:
    stage = _CountingScoreStage()
    runtime = FunnelOrchestrator([stage])
    candidate: dict[str, Any] = {"candidate_id": "history"}
    first = runtime.submit(candidate, {})
    runtime.advance(first)
    historical_trace = deepcopy(first.trace)
    stage.tamper_source = True

    if public_path in {"get_outcome", "advance"}:
        second = runtime.submit(candidate, {})
        refused = runtime.advance(second)
        if public_path == "get_outcome":
            refused = runtime.get_outcome(second)
        assert refused.final_action == "reject"
        assert refused.final_result is not None
        assert refused.final_result.score_status is ObjectiveScoreStatus.INVALID
        assert refused.trace[0].score_status is ObjectiveScoreStatus.INVALID
    elif public_path == "evaluate":
        result = runtime.evaluate(candidate, {})
        assert result.score_status is ObjectiveScoreStatus.INVALID
        assert result.feedback["funnel_action"] == "reject"
        assert result.feedback["verdict"] == "REJECT"
    elif public_path == "stage_a":
        bundle = runtime.as_stage_a_callable()(candidate, {})
        assert bundle.score_status is ObjectiveScoreStatus.INVALID
        assert bundle.stage_a_passed is False
        assert bundle.metadata["funnel_action"] == "reject"
    else:
        payload = runtime.as_stage_b_callable()(candidate, {})
        assert payload["_funnel_result"].score_status is ObjectiveScoreStatus.INVALID
        assert payload["feedback"]["verdict"] == "REJECT"
        assert payload["_funnel_outcome"].trace[0].score_status is ObjectiveScoreStatus.INVALID

    assert first.trace == historical_trace
    assert first.stage_results[0].simulation_results["gdp_change"] == 0.0
    assert stage.calls == 2


def test_owner_bound_live_split_rechecks_early_gates_on_the_existing_ticket() -> None:
    early = _CountingScoreStage(0)
    later = _CountingScoreStage(1)
    runtime = FunnelOrchestrator([early, later], stage_a_max_level=0)
    candidate = {"candidate_id": "split-subject"}
    context = {"dataset_version": "dataset-v1"}

    ticket = runtime.submit(candidate, context)
    partial = runtime.advance(ticket, policy="stage_a")
    stage_b = runtime.as_stage_b_callable()
    completed = stage_b.with_proposal(candidate, context, None, ticket.ticket_id)["_funnel_outcome"]

    assert partial.evaluation_status == "partial"
    assert completed.ticket_id == ticket.ticket_id
    assert completed.result_reuse_source_ticket_id is None
    assert completed.lineage == (ticket.ticket_id,)
    assert completed.continuation_reason == "live_split_gates_rechecked"
    assert [step.fidelity_level for step in completed.trace] == [0, 0, 1]
    assert early.calls == 2 and later.calls == 1


@pytest.mark.parametrize("basis_change", [None, "selected_profile", "opaque_model"])
def test_owner_bound_live_split_binds_declared_typed_benchmark_inputs(
    basis_change: str | None,
) -> None:
    early = _CountingScoreStage(0)
    later = _CountingScoreStage(1)
    runtime = FunnelOrchestrator([early, later], stage_a_max_level=0)
    candidate = {"candidate_id": "typed-split-subject"}
    candidate_ref = ArtifactRef(
        artifact_id="sha256:" + "1" * 64,
        kind="scientist.policy_design.candidate",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "2" * 64,
    )
    rotating_ref = ArtifactRef(
        artifact_id="sha256:" + "3" * 64,
        kind="scientist.benchmark_evaluation",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "4" * 64,
    )
    selection = BenchmarkEvaluation(
        loop_id="test-loop",
        suite_id="selection",
        candidate_ref=candidate_ref,
        runtime_split_type=BenchmarkSplit.SELECTION,
    )
    hidden = selection.model_copy(
        update={"suite_id": "hidden", "runtime_split_type": BenchmarkSplit.HIDDEN_HOLDOUT}
    )
    platform = PlatformMetaEvaluator().evaluate(
        PlatformMetaEvaluationInput(selection_evaluation=selection)
    )
    context = {
        "policy_candidate_ref": candidate_ref,
        "selection_evaluation": selection,
        "hidden_holdout_evaluation": hidden,
        "phase_d4_selected_evaluation_refs": [rotating_ref],
        "platform_meta_evaluation_report": platform,
    }
    if basis_change == "opaque_model":
        context["arbitrary_context"] = selection
    stage_a = runtime.as_stage_a_callable()(candidate, context)
    assert stage_a.stage_a_passed
    ticket_id = stage_a.metadata["funnel_ticket_id"]
    stage_b_context = deepcopy(context)
    if basis_change == "selected_profile":
        stage_b_context["phase_d4_selected_evaluation_refs"] = [
            rotating_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "5" * 64})
        ]
    stage_b = runtime.as_stage_b_callable().with_proposal(
        candidate, stage_b_context, None, ticket_id
    )["_funnel_outcome"]

    assert stage_b.final_action == "complete"
    assert early.calls == 2 and later.calls == 1
    if basis_change is None:
        assert stage_b.ticket_id == ticket_id
        assert stage_b.continuation_reason == "live_split_gates_rechecked"
        assert [step.fidelity_level for step in stage_b.trace] == [0, 0, 1]
        assert stage_b.compute_cost_usd == pytest.approx(0.6)
    else:
        assert stage_b.ticket_id != ticket_id
        assert stage_b.parent_ticket_id == ticket_id
        assert [step.fidelity_level for step in stage_b.trace] == [0, 1]
        assert stage_b.compute_cost_usd == pytest.approx(0.4)


def test_unexecuted_empty_and_capped_results_stay_unavailable_in_the_native_projection() -> None:
    empty_runtime = FunnelOrchestrator([])
    empty = empty_runtime.advance(empty_runtime.submit({}, {}))
    stage = _CountingScoreStage(4)
    capped_runtime = FunnelOrchestrator([stage], max_level=2)
    capped = capped_runtime.advance(capped_runtime.submit({}, {}))

    for runtime, outcome in ((empty_runtime, empty), (capped_runtime, capped)):
        result = runtime._compatibility_result(outcome, runtime._empty_result({}))
        assert result.objective_value is None
        assert result.is_promising is False
        assert result.feedback["verdict"] == "NOT_EVALUATED"
        assert outcome.compute_cost_usd is None
        payload = _serialize_funnel_outcome(outcome)
        assert payload["stage_results"] == {}
        assert payload["final_action"] == "defer"
        assert payload["compute_cost_usd"] is None
    assert stage.calls == 0


def test_partial_native_projection_keeps_the_stage_verdict_below_the_final_decision() -> None:
    early, later = _CountingScoreStage(0), _CountingScoreStage(1)
    runtime = FunnelOrchestrator([early, later], stage_a_max_level=0)
    partial = runtime.advance(runtime.submit({}, {}), policy="stage_a")
    assert partial.final_result is not None
    projected = runtime._compatibility_result(partial, partial.final_result)

    assert projected.objective_value == 0.0
    assert projected.feedback["stage_verdict"] == "APPROVE"
    assert projected.feedback["verdict"] == "DEFER"
    assert projected.feedback["funnel_evaluation_status"] == "partial"
    assert projected.is_promising is False
    assert early.calls == 1
    assert later.calls == 0


@pytest.mark.parametrize(
    "changed_key", ["dataset_version", "model_version", "access_scope", "replicate_id"]
)
def test_completed_result_reuse_keeps_effective_context_boundaries(changed_key: str) -> None:
    stage = _CountingScoreStage()
    runtime = FunnelOrchestrator([stage])
    candidate = {"candidate_id": "effective-context"}
    context = {
        "dataset_version": "data-v1",
        "model_version": "model-v1",
        "access_scope": "access-v1",
        "replicate_id": "replica-v1",
    }
    first = runtime.submit(candidate, context)
    runtime.advance(first)
    changed = runtime.submit(candidate, {**context, changed_key: "new-selection"})
    runtime.advance(changed)

    assert changed.ticket_id != first.ticket_id
    assert changed.result_reuse_source_ticket_id is None
    assert first.context == context
    assert stage.calls == 2


def test_sentinel_request_executes_without_relabeling_ordinary_history() -> None:
    stage = _CountingScoreStage()
    runtime = FunnelOrchestrator([stage])
    candidate = {"candidate_id": "same-subject"}
    ordinary = runtime.submit(candidate, {"dataset_version": "data-v1"})
    runtime.advance(ordinary)
    ordinary_results = deepcopy(ordinary.stage_results)
    sentinel = runtime.submit(
        {**candidate, SENTINEL_METADATA_KEY: {"sentinel_id": "independent-control"}},
        {"dataset_version": "data-v1"},
    )
    runtime.advance(sentinel)

    assert sentinel.ticket_id != ordinary.ticket_id
    assert sentinel.result_reuse_source_ticket_id is None
    assert sentinel.context["is_sentinel"] is True
    assert "is_sentinel" not in ordinary.context
    assert ordinary.stage_results == ordinary_results
    assert stage.calls == 2


def test_split_api_checks_the_existing_budget_edge_before_the_next_stage() -> None:
    def route(split: bool):
        early, later = _CountingScoreStage(2), _CountingScoreStage(3)
        budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("0"))})
        runtime = FunnelOrchestrator([early, later], budget_state=budget)
        ticket = runtime.submit({"candidate": "budget-edge"}, {})
        if split:
            runtime.advance(ticket, policy="stage_a")
        outcome = runtime.advance(ticket)
        return early, later, outcome, budget

    full_early, full_later, full, full_budget = route(False)
    split_early, split_later, split, split_budget = route(True)

    assert full.final_action == split.final_action
    assert full.final_action in {"defer", "retry_cheaper", "reject"}
    assert full_early.calls == split_early.calls == 1
    assert full_later.calls == split_later.calls == 0
    assert [step.fidelity_level for step in full.trace] == [2]
    assert [step.fidelity_level for step in split.trace] == [2]
    assert full.last_scheduling_decision is not None
    assert split.last_scheduling_decision is not None
    assert (
        full.last_scheduling_decision.next_level == split.last_scheduling_decision.next_level == 3
    )
    # This is the existing scheduling snapshot, not a durable fiscal receipt.
    assert full_budget.spent == split_budget.spent == {}


def test_bound_stage_b_retains_terminal_attempt_until_explicit_owner_successor() -> None:
    early, later = _CountingScoreStage(2), _CountingScoreStage(3)
    budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("0"))})
    runtime = FunnelOrchestrator([early, later], budget_state=budget)
    candidate, context = {"candidate": "budget-continuation"}, {"dataset_version": "v1"}
    first = runtime.submit(candidate, context)
    deferred = runtime.advance(first, policy="full")
    assert deferred.final_action == "defer"
    original_trace = deepcopy(first.trace)
    original_basis = first.terminal_basis
    assert original_basis is not None
    budget.limits["run"] = BudgetLimit(key="run", max_usd=Decimal("1"))

    stage_b = runtime.as_stage_b_callable()
    repeated = stage_b.with_proposal(candidate, context, None, first.ticket_id)["_funnel_outcome"]
    assert repeated.ticket_id == first.ticket_id
    assert repeated.final_action == "defer"
    assert first.trace == original_trace
    assert first.terminal_basis == original_basis
    assert early.calls == 1 and later.calls == 0


def test_unchanged_budget_does_not_resume_but_changed_basis_has_a_linked_successor() -> None:
    early, later = _CountingScoreStage(2), _CountingScoreStage(3)
    budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("0"))})
    runtime = FunnelOrchestrator([early, later], budget_state=budget)
    candidate, context = {"candidate": "budget-continuation"}, {"dataset_version": "v1"}
    first = runtime.submit(candidate, context)
    before = runtime.advance(first)
    original_trace = deepcopy(first.trace)
    original_results = deepcopy(first.stage_results)
    assert first.terminal_basis is not None
    request = FunnelContinuationRequest(
        parent_ticket_id=first.ticket_id, terminal_basis=first.terminal_basis, basis_change="budget"
    )
    repeated = runtime.submit(candidate, context, continuation=request)
    unchanged = runtime.advance(repeated)

    assert repeated is first
    assert unchanged.final_action == before.final_action
    assert first.trace == original_trace
    assert early.calls == 1
    assert later.calls == 0
    budget.limits["unrelated"] = BudgetLimit(key="unrelated", max_usd=Decimal("1"))
    assert runtime.submit(candidate, context, continuation=request) is first
    with pytest.raises(ValueError, match="funnel_continuation_source_context_mismatch"):
        runtime.submit(candidate, {**context, "caller_budget": 1}, continuation=request)
    with pytest.raises(ValueError, match="funnel_continuation_terminal_basis_mismatch"):
        runtime.submit(
            candidate, context, continuation=request.model_copy(update={"terminal_basis": "a" * 64})
        )
    budget.limits["run"] = BudgetLimit(key="run", max_usd=Decimal("1"))
    successor = runtime.submit(candidate, context, continuation=request)
    assert runtime.submit(candidate, context, continuation=request) is successor
    resumed = runtime.advance(successor)

    assert successor.ticket_id != first.ticket_id
    assert successor.parent_ticket_id == first.ticket_id
    assert successor.lineage == (first.ticket_id, successor.ticket_id)
    assert successor.result_reuse_source_ticket_id is None
    assert resumed.continuation_reason == "budget_basis_changed"
    assert first.stage_results == original_results
    assert first.trace == original_trace
    assert early.calls == 2 and later.calls == 1
    assert resumed.final_action == "complete"
    assert [step.fidelity_level for step in resumed.trace] == [2, 3]
    assert [item.trace for item in resumed.prior_attempt_history] == [original_trace]
    assert before.compute_cost_usd == 0.2
    assert resumed.compute_cost_usd == 0.4


def test_frozen_attempt_requires_live_owner_thaw_and_keeps_immutable_history() -> None:
    stage = _CountingScoreStage()
    runtime = FunnelOrchestrator([stage])
    candidate: dict[str, Any] = {"candidate": "frozen"}
    runtime.set_frontier_frozen(True)
    parent = runtime.submit(candidate, {})
    before = runtime.advance(parent)
    assert parent.terminal_basis is not None
    request = FunnelContinuationRequest(
        parent_ticket_id=parent.ticket_id,
        terminal_basis=parent.terminal_basis,
        basis_change="freeze",
    )
    assert before.final_action == "defer"
    assert runtime.submit(candidate, {}, continuation=request) is parent
    assert stage.calls == 0

    runtime.set_frontier_frozen(False)
    assert runtime.advance(parent).degradation_mode == before.degradation_mode == "freeze_frontier"
    resumed = runtime.advance(runtime.submit(candidate, {}, continuation=request))
    assert resumed.continuation_reason == "freeze_basis_changed"
    assert resumed.parent_ticket_id == parent.ticket_id
    assert resumed.final_action == "complete"
    assert resumed.prior_attempt_history[0].trace == before.trace == []
    assert stage.calls == 1


def test_terminal_rejection_does_not_become_resumable_after_budget_or_freeze_changes() -> None:
    early, later = _CountingScoreStage(2), _CountingScoreStage(3)
    budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("0"))})
    candidate: dict[str, Any] = {"candidate": "rejected"}
    frontier = ParetoSnapshot(
        assessment_status="complete",
        dominated_candidate_hashes=frozenset({policy_candidate_hash(candidate)}),
    )
    runtime = FunnelOrchestrator([early, later], budget_state=budget, frontier=frontier)
    parent = runtime.submit(candidate, {})
    # Once the actual frontier has rejected a candidate, current limits cannot restore it.
    terminal = runtime.advance(parent)
    assert terminal.final_action == "reject"
    budget.limits["run"] = BudgetLimit(key="run", max_usd=Decimal("1"))
    runtime.set_frontier_frozen(False)
    request = FunnelContinuationRequest(
        parent_ticket_id=parent.ticket_id, terminal_basis="a" * 64, basis_change="budget"
    )
    with pytest.raises(ValueError, match="funnel_continuation_parent_not_resumable"):
        runtime.submit(candidate, {}, continuation=request)
    assert runtime.advance(parent).final_action == terminal.final_action
    assert early.calls == 1 and later.calls == 0


@pytest.mark.parametrize("cheaper_cost", [0.1, 1.0])
def test_retry_cheaper_admits_only_a_distinct_affordable_plan(cheaper_cost: float) -> None:
    class FastTrackGate(_CountingScoreStage):
        def evaluate(self, candidate: dict[str, Any], context: dict[str, Any]) -> FunnelStageResult:
            result = super().evaluate(candidate, context)
            result.feedback["timeout_risk"] = 0.9
            result.cheap_signal = CheapSignalVector(
                expected_value_proxy=0.98,
                feasibility=0.95,
                expected_harm_proxy=0.05,
                positivity_risk=0.05,
                uncertainty_prior=0.1,
            )
            return result

    early = FastTrackGate(2)
    medium, full = _CountingScoreStage(3, cheaper_cost), _CountingScoreStage(4, 0.5)
    budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))})
    runtime = FunnelOrchestrator([early, medium, full], budget_state=budget)
    candidate: dict[str, Any] = {"candidate": "retry-cheaper"}
    parent = runtime.submit(candidate, {})
    terminal = runtime.advance(parent)
    assert terminal.final_action == "retry_cheaper"
    assert terminal.last_scheduling_decision is not None
    assert terminal.last_scheduling_decision.next_level == 4
    assert terminal.last_scheduling_decision.reason == "high_timeout_risk"
    assert parent.terminal_basis is not None
    request = FunnelContinuationRequest(
        parent_ticket_id=parent.ticket_id,
        terminal_basis=parent.terminal_basis,
        basis_change="cheaper_plan",
    )
    successor = runtime.submit(candidate, {}, continuation=request)
    resumed = runtime.advance(successor, target_level=4)
    if cheaper_cost == 0.1:
        assert resumed.parent_ticket_id == parent.ticket_id
        assert resumed.continuation_reason == "cheaper_plan_selected"
        assert [item.fidelity_level for item in resumed.trace] == [2, 3]
        assert resumed.completed and resumed.final_action == "defer"
        assert resumed.prior_attempt_history[0].trace == terminal.trace
        assert runtime.submit(candidate, {}, continuation=request) is successor
        assert runtime.advance(successor, target_level=4).trace == resumed.trace
        assert early.calls == 2 and medium.calls == 1
    else:
        assert successor is parent
        assert resumed.trace == terminal.trace
        assert early.calls == 1 and medium.calls == 0
    assert parent.trace == terminal.trace
    assert full.calls == 0
