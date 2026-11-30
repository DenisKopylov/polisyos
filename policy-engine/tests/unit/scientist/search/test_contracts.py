from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from polisyos.scientist.methods.search.contracts import (
    CandidateProposal,
    EvaluationBundle,
    LegacySearchServiceAdapter,
    OrchestratorFunnelService,
)
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.funnel.types import (
    FunnelStage,
    FunnelStageResult,
    UncertaintyEnvelope,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    GDPGrowthObjective,
    ObjectiveScoreStatus,
)
from polisyos.scientist.methods.search.stopping import MaxIterations


class _Generator:
    def generate(self, history, current_best, context):
        del history, current_best, context
        return {"candidate_id": "candidate_legacy", "x": 1.0, "semantic": {"interventions": []}}


@pytest.mark.parametrize("unit_present", [True, False], ids=["unit-bound", "unit-missing"])
def test_legacy_search_service_adapter_exposes_ask_tell(unit_present: bool) -> None:
    unit = "fixture-gdp-unit"
    objective = CompositeObjective([GDPGrowthObjective(expected_unit=unit)])
    measured_source = {"gdp_change": -1.0, "metric_units": {"gdp_change": unit}}
    assessment = objective.evaluate(measured_source).score_assessment
    assert assessment is not None and assessment.value == 1.0
    simulation_results = measured_source.copy()
    if not unit_present:
        del simulation_results["metric_units"]

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=objective,
        ),
        candidate_generator=_Generator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": simulation_results,
            "feedback": {"verdict": "APPROVE"},
        },
    )
    adapter = LegacySearchServiceAdapter(controller)

    proposals = adapter.ask(goal=None, search_space=None, context={"run_id": "R_contract"})

    assert len(proposals) == 1
    assert proposals[0].candidate_id == "candidate_legacy"

    result = adapter.tell(
        proposals[0].candidate_id,
        EvaluationBundle(
            objective_value=1.0,
            is_promising=True,
            score_assessment=assessment,
            stage_b_result={"simulation_results": simulation_results},
        ),
    )

    assert result.history_length == 1
    assert result.best_candidate == (proposals[0].payload if unit_present else None)
    assert result.best_objective == (1.0 if unit_present else None)
    admission = adapter.snapshot().history[0].score_admission
    assert admission is not None
    assert admission.predicate_status == "recomputed"
    assert admission.status is (
        ObjectiveScoreStatus.AVAILABLE if unit_present else ObjectiveScoreStatus.UNAVAILABLE
    )


@pytest.mark.parametrize("unit_present", [True, False], ids=["unit-bound", "unit-missing"])
def test_orchestrator_funnel_service_submits_and_reads_outcome(unit_present: bool) -> None:
    unit = "fixture-gdp-unit"
    measured_source = {"gdp_change": 0.1, "metric_units": {"gdp_change": unit}}
    assessment = GDPGrowthObjective(expected_unit=unit).evaluate(measured_source).score_assessment
    assert assessment is not None and assessment.value == 0.1
    simulation_results = measured_source.copy()
    if not unit_present:
        del simulation_results["metric_units"]

    stage = MagicMock(spec=FunnelStage)
    stage.fidelity_level = 0
    stage.stage_name = "L0"
    stage.estimated_cost_usd = 0.0
    stage.evaluate.return_value = FunnelStageResult(
        policy_candidate={"candidate_id": "candidate_funnel"},
        objective_value=0.1,
        is_promising=True,
        stage_name="L0",
        uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        score_assessment=assessment,
        simulation_results=simulation_results,
        fidelity_level=0,
    )
    service = OrchestratorFunnelService(FunnelOrchestrator([stage]))

    ticket = service.submit(
        CandidateProposal(
            candidate_id="candidate_funnel",
            payload={"candidate_id": "candidate_funnel"},
        ),
        context={"run_id": "R_contract"},
    )
    outcome = service.get_result(ticket)

    assert outcome.final_result is not None
    assert outcome.final_result.stage_name == "L0"
    assert outcome.final_result.objective_value == (0.1 if unit_present else None)
    assert outcome.final_result.is_promising is unit_present
    admission = outcome.final_result.score_admission
    assert admission is not None
    assert admission.predicate_status == "recomputed"
    assert admission.reported_assessment == assessment
    assert admission.status is (
        ObjectiveScoreStatus.AVAILABLE if unit_present else ObjectiveScoreStatus.INVALID
    )
    assert admission.reason == (
        "selected_score_source_recomputed" if unit_present else "selected_score_source_mismatch"
    )
    assert admission.recomputed_assessment is not None
    assert admission.recomputed_assessment.status is (
        ObjectiveScoreStatus.AVAILABLE if unit_present else ObjectiveScoreStatus.UNAVAILABLE
    )
    stage.evaluate.assert_called_once()


def test_shared_run_types_preserve_the_legacy_import_identity() -> None:
    from polisyos.scientist.methods.search.contracts import (
        GenerationTransition,
        SearchIteration,
        SearchResult,
        SearchStatus,
        _EvaluationDisposition,
        _EvaluationTransition,
    )
    from polisyos.scientist.methods.search.controller import (
        SearchIteration as ControllerSearchIteration,
    )
    from polisyos.scientist.methods.search.controller import (
        SearchResult as ControllerSearchResult,
    )
    from polisyos.scientist.methods.search.controller import (
        SearchStatus as ControllerSearchStatus,
    )
    from polisyos.scientist.methods.search.run_state import (
        GenerationTransition as RunStateGenerationTransition,
    )
    from polisyos.scientist.methods.search.run_state import (
        _EvaluationDisposition as RunStateEvaluationDisposition,
    )
    from polisyos.scientist.methods.search.run_state import (
        _EvaluationTransition as RunStateEvaluationTransition,
    )

    assert SearchStatus is ControllerSearchStatus
    assert SearchIteration is ControllerSearchIteration
    assert SearchResult is ControllerSearchResult
    assert GenerationTransition is RunStateGenerationTransition
    assert _EvaluationDisposition is RunStateEvaluationDisposition
    assert _EvaluationTransition is RunStateEvaluationTransition
    assert SearchStatus.__module__ == "polisyos.scientist.methods.search.controller"
    assert GenerationTransition.__module__ == "polisyos.scientist.methods.search.run_state"


def test_funnel_contract_keeps_full_historical_dto_surface_and_pickle_identity() -> None:
    import pickle
    from dataclasses import fields
    from importlib import import_module

    from polisyos.scientist.methods.search.contracts import FunnelService
    from polisyos.scientist.methods.search.funnel.orchestrator import (
        FunnelAttemptHistory,
        FunnelOutcome,
        FunnelTicket,
        FunnelTraceStep,
    )
    from polisyos.scientist.methods.search.stage_contracts import (
        SearchStage as SharedSearchStage,
    )
    from polisyos.scientist.methods.search.stage_contracts import (
        StageResult as SharedStageResult,
    )
    from polisyos.scientist.methods.search.stages import SearchStage, StageResult

    historical_module = import_module("polisyos.scientist.methods.search.funnel.orchestrator")
    assert historical_module.FunnelTicket is FunnelTicket
    assert historical_module.FunnelOutcome is FunnelOutcome
    assert historical_module.FunnelTraceStep is FunnelTraceStep
    assert historical_module.FunnelAttemptHistory is FunnelAttemptHistory
    assert FunnelTicket.__module__ == historical_module.__name__
    assert FunnelOutcome.__module__ == historical_module.__name__
    assert FunnelTraceStep.__module__ == historical_module.__name__
    assert SharedSearchStage is SearchStage
    assert SharedStageResult is StageResult
    assert SearchStage.__module__ == "polisyos.scientist.methods.search.stages"
    assert StageResult.__module__ == "polisyos.scientist.methods.search.stages"
    assert FunnelService.submit.__annotations__["return"] == "FunnelTicket"
    assert FunnelService.get_result.__annotations__["return"] == "FunnelOutcome"

    expected_fields = {
        FunnelTicket: (
            "ticket_id",
            "candidate_hash",
            "candidate",
            "context",
            "submitted_via_cache",
            "stage_results",
            "trace",
            "current_level",
            "next_level",
            "final_action",
            "degradation_mode",
            "is_terminal",
            "last_scheduling_decision",
            "lesson_refs",
            "correlation_recorded",
            "lessons_finalized",
            "cache_key",
            "parent_ticket_id",
            "lineage",
            "continuation_reason",
            "terminal_basis",
            "search_uncertainty_ticket_id",
            "search_uncertainty_generation",
            "search_uncertainty_task_binding_ref",
            "result_reuse_source_ticket_id",
            "candidate_proposal",
            "prior_attempt_ticket_id",
        ),
        FunnelOutcome: (
            "ticket_id",
            "candidate_hash",
            "trace",
            "stage_results",
            "final_result",
            "failure_cards",
            "uncertainty_envelope",
            "compute_cost_usd",
            "compute_cost_origin",
            "degradation_mode",
            "final_action",
            "completed",
            "last_scheduling_decision",
            "lesson_refs",
            "audit_refs",
            "actionable_side_information_refs",
            "parent_ticket_id",
            "lineage",
            "continuation_reason",
            "evaluation_status",
            "current_uncertainty_envelope",
            "uncertainty_observation_refs",
            "uncertainty_intake_failures",
            "search_uncertainty_current_read",
            "result_reuse_source_ticket_id",
            "prior_attempt_ticket_id",
            "prior_attempt_trace",
            "prior_attempt_history",
            "prior_attempt_history_status",
        ),
        FunnelTraceStep: (
            "fidelity_level",
            "stage_name",
            "objective_value",
            "is_promising",
            "duration_seconds",
            "compute_cost_usd",
            "compute_cost_origin",
            "score_status",
            "score_assessment",
            "score_admission",
            "executed_work_packet_ref",
            "executed_work_packet_status",
            "routing_decision",
            "voi_action",
            "voi_priority",
            "failure_count",
            "blocker_count",
        ),
    }
    assert {
        dto_type: tuple(field.name for field in fields(dto_type)) for dto_type in expected_fields
    } == expected_fields

    ticket = FunnelTicket(ticket_id="t", candidate_hash="h", candidate={}, context={})
    assert pickle.loads(pickle.dumps(FunnelTicket)) is FunnelTicket  # noqa: S301
    with pytest.raises(TypeError, match="explicit bounded work-packet serializer"):
        pickle.dumps(ticket)

    trace_step = FunnelTraceStep(
        fidelity_level=0,
        stage_name="L0",
        objective_value=0.0,
        is_promising=False,
        duration_seconds=0.0,
        compute_cost_usd=None,
        compute_cost_origin="unknown",
    )
    outcome = FunnelOutcome(
        ticket_id="t",
        candidate_hash="h",
        trace=[],
        stage_results={},
        final_result=None,
        failure_cards=[],
        uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        compute_cost_usd=None,
        compute_cost_origin="unknown",
        degradation_mode="normal",
        final_action="advance",
        completed=False,
        prior_attempt_ticket_id="previous",
        prior_attempt_trace=[trace_step],
        prior_attempt_history=[FunnelAttemptHistory(ticket_id="previous", trace=[trace_step])],
    )
    stage_result = StageResult(
        policy_candidate={"candidate_id": "stage-contract"},
        objective_value=0.0,
        is_promising=True,
        stage_name="contract-test",
    )
    for instance in (outcome, trace_step, stage_result):
        serialized = pickle.dumps(instance)
        restored = pickle.loads(serialized)  # noqa: S301 -- locally built DTO round-trip
        assert type(restored) is type(instance)
        assert restored == instance
