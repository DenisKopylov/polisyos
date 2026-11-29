"""Tests for FunnelOrchestrator."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.security import AccessScope, reset_current_access_scope, set_current_access_scope
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.governance.report import GovernanceReport
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
)
from polisyos.scientist.methods.doe.designs import (
    AdversarialPlan,
    AdversarialStrategy,
    ParameterSpec,
)
from polisyos.scientist.methods.doe.stress_report import StressTestReport
from polisyos.scientist.methods.search.adversarial import run_stress_test
from polisyos.scientist.methods.search.contracts import EvaluationBundle
from polisyos.scientist.methods.search.controller import (
    SearchConfig,
    SearchController,
    _search_prompt_value,
)
from polisyos.scientist.methods.search.funnel.level0_static import Level0StaticValidator
from polisyos.scientist.methods.search.funnel.level1_heuristic import Level1CheapHeuristic
from polisyos.scientist.methods.search.funnel.level2_causal import Level2CausalPlausibility
from polisyos.scientist.methods.search.funnel.level3_medium import Level3MediumFidelity
from polisyos.scientist.methods.search.funnel.level4_full import Level4FullFidelity
from polisyos.scientist.methods.search.funnel.level5_refutation_governance import (
    Level5RefutationGovernanceStage,
)
from polisyos.scientist.methods.search.funnel.level6_promotion import (
    Level6PromotionStage,
)
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.funnel.types import (
    CheapSignalVector,
    FunnelStage,
    FunnelStageResult,
    TypedFailureCard,
    UncertaintyEnvelope,
)
from polisyos.scientist.methods.search.lessons import (
    LessonQuery,
    LessonRegistry,
    LessonTrustLevel,
    load_lesson_card,
)
from polisyos.scientist.methods.search.objective import (
    BaseObjective,
    CompositeObjective,
    GDPGrowthObjective,
    ObjectiveScoreStatus,
    OptimizationDirection,
)
from polisyos.scientist.methods.search.stages import StageResult
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.methods.search.transfer_context import TransferContext
from polisyos.scientist.methods.search.voi_scheduler import PredictiveVOIScheduler
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)


def _artifact_ref(seed: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=f"sha256:{seed * 64}"[:71],
        kind="scientist.test",
        media_type="application/json",
    )


class _L5FixtureUtilityObjective(BaseObjective):
    """Deterministic objective for a source-bound finite stress fixture."""

    @property
    def name(self) -> str:
        return "utility"

    @property
    def direction(self) -> OptimizationDirection:
        return OptimizationDirection.MINIMIZE

    def _extract_value(self, results: dict[str, object]) -> float:
        raw_value = results["utility"]
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise TypeError("utility must be a numeric fixture result")
        return float(raw_value)


def _persist_l5_l6_candidate(store: FileSystemCAS) -> ArtifactRef:
    bundle = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="problem_funnel_l5_l6", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(policy_id="policy_funnel_l5_l6"),
        model_spec=ModelSpec(model_id="model_funnel_l5_l6", data_snapshot_ref="sha256:" + "3" * 64),
    )
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        bundle, candidate_id="candidate_funnel_l5_l6"
    )
    return persist_policy_candidate_schema(store, candidate, return_selected_profile=True)


def _make_stage(
    level: int,
    name: str,
    is_promising: bool = True,
    has_blockers: bool = False,
    cheap_signal: CheapSignalVector | None = None,
    objective_value: float | None = None,
) -> FunnelStage:
    """Create a scoreless routing-stage mock by default."""
    stage = MagicMock(spec=FunnelStage)
    stage.fidelity_level = level
    stage.stage_name = name
    stage.estimated_cost_usd = 0.0

    cards = []
    if has_blockers:
        cards.append(
            TypedFailureCard(
                judge_name=name,
                failure_type="test_blocker",
                severity="blocker",
                description="test blocker",
            )
        )

    result = FunnelStageResult(
        policy_candidate={},
        objective_value=objective_value,
        is_promising=is_promising,
        score_status=ObjectiveScoreStatus.NOT_ESTABLISHED,
        stage_name=name,
        uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        cheap_signal=cheap_signal,
        failure_cards=cards,
        fidelity_level=level,
    )
    stage.evaluate.return_value = result
    return stage


def _make_available_score_stage(
    level: int,
    name: str,
    objective_value: float = 0.0,
    is_promising: bool = True,
) -> FunnelStage:
    """Create a mock stage with a source-recomputed selected-score basis."""
    unit = "fixture-unit"
    source = {
        "gdp_change": objective_value,
        "budget_deficit": 0.1,
        "metric_units": {"gdp_change": unit, "budget_deficit": unit},
    }
    assessment = GDPGrowthObjective(expected_unit=unit).evaluate(source).score_assessment
    assert assessment is not None

    stage = MagicMock(spec=FunnelStage)
    stage.fidelity_level = level
    stage.stage_name = name
    stage.estimated_cost_usd = 0.0
    stage.evaluate.return_value = FunnelStageResult(
        policy_candidate={},
        objective_value=objective_value,
        is_promising=is_promising,
        stage_name=name,
        score_status=ObjectiveScoreStatus.AVAILABLE,
        score_assessment=assessment,
        simulation_results=source,
        feedback={"verdict": "APPROVE" if is_promising else "DEFER"},
        uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        fidelity_level=level,
    )
    return stage


def _requested_unresolved_ad01_context() -> dict[str, object]:
    """Return a complete requested AD01 owner capsule with no selected source."""
    return {
        "_funnel_method_metric_projection_identity": {
            "request_status": "requested",
            "requested_source_run_id": "unavailable-ad01-fixture",
            "resolved_status": "verification_missing",
        },
        "_funnel_method_metric_projection_basis": None,
        "_funnel_method_metric_score_required": True,
        "_funnel_method_metric_source_request_status": "requested",
    }


class TestFunnelOrchestrator:
    def test_unknown_stage_cost_stays_unknown_in_trace_and_outcome(self):
        stage = _make_stage(0, "L0")
        orchestrator = FunnelOrchestrator([stage])

        ticket = orchestrator.submit({}, {})
        outcome = orchestrator.advance(ticket, target_level=0)

        assert outcome.trace[0].compute_cost_usd is None
        assert outcome.trace[0].compute_cost_origin == "unknown"
        assert outcome.compute_cost_usd is None
        assert outcome.compute_cost_origin == "unknown"
        assert outcome.stage_results[0].compute_cost_usd is None

    def test_unknown_cost_status_survives_policy_runtime_serialization(self):
        from polisyos.scientist.nodes.builtins.decide.run_policy_blueprint_runtime import (
            _serialize_funnel_outcome,
        )

        orchestrator = FunnelOrchestrator([_make_stage(0, "L0")])
        outcome = orchestrator.advance(orchestrator.submit({}, {}), target_level=0)

        payload = _serialize_funnel_outcome(outcome)

        assert payload["compute_cost_usd"] is None
        assert payload["compute_cost_origin"] == "unknown"
        assert payload["trace"][0]["compute_cost_usd"] is None
        assert payload["trace"][0]["compute_cost_origin"] == "unknown"
        assert payload["stage_results"]["0"]["compute_cost_usd"] is None
        assert payload["stage_results"]["0"]["compute_cost_origin"] == "unknown"

    def test_runs_all_stages_on_passing_candidate(self):
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(2, "L2"),
        ]
        orch = FunnelOrchestrator(stages)
        result = orch.evaluate({}, {})

        assert result.stage_name == "L2"
        for s in stages:
            s.evaluate.assert_called_once()

    def test_stops_on_blocker(self):
        stages = [
            _make_stage(0, "L0", has_blockers=True, is_promising=False),
            _make_stage(1, "L1"),
        ]
        orch = FunnelOrchestrator(stages)
        result = orch.evaluate({}, {})

        assert result.stage_name == "L0"
        assert result.has_blockers
        stages[1].evaluate.assert_not_called()

    def test_stops_on_not_promising(self):
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1", is_promising=False),
            _make_stage(2, "L2"),
        ]
        orch = FunnelOrchestrator(stages)
        result = orch.evaluate({}, {})

        assert result.stage_name == "L1"
        stages[2].evaluate.assert_not_called()

    def test_respects_max_level(self):
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(2, "L2"),
            _make_stage(3, "L3"),
        ]
        orch = FunnelOrchestrator(stages, max_level=1)
        result = orch.evaluate({}, {})

        assert result.stage_name == "L1"
        stages[2].evaluate.assert_not_called()
        stages[3].evaluate.assert_not_called()

    def test_fast_track_skips_to_final(self):
        fast_signal = CheapSignalVector(
            structural_validity=1.0,
            causal_identifiability=1.0,
            expected_value_proxy=0.95,
            feasibility=0.9,
            expected_harm_proxy=0.05,
            positivity_risk=0.1,
            uncertainty_prior=0.2,
        )
        assert fast_signal.routing_decision() == "fast_track"

        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1", cheap_signal=fast_signal),
            _make_stage(2, "L2"),  # should be skipped
            _make_stage(3, "L3"),  # final — should be executed
        ]
        orch = FunnelOrchestrator(stages)
        orch.evaluate({}, {})

        # L2 should be skipped, L3 should be executed.
        stages[2].evaluate.assert_not_called()
        stages[3].evaluate.assert_called_once()

    def test_reject_routing_stops_funnel(self):
        reject_signal = CheapSignalVector(
            structural_validity=0.3,  # triggers reject
        )
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1", cheap_signal=reject_signal),
            _make_stage(2, "L2"),
        ]
        orch = FunnelOrchestrator(stages)
        result = orch.evaluate({}, {})

        assert result.is_promising is False
        stages[2].evaluate.assert_not_called()

    def test_stages_sorted_by_fidelity(self):
        """Stages should be sorted regardless of input order."""
        stages = [
            _make_stage(2, "L2"),
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
        ]
        orch = FunnelOrchestrator(stages)
        assert [s.fidelity_level for s in orch.stages] == [0, 1, 2]

    def test_empty_stages_returns_not_evaluated_result(self):
        orch = FunnelOrchestrator([])
        result = orch.evaluate({}, {})
        assert result.is_promising is False
        assert result.objective_value is None
        assert result.score_status is ObjectiveScoreStatus.UNAVAILABLE
        assert result.feedback["verdict"] == "NOT_EVALUATED"

    def test_context_enriched_with_level_results(self):
        """Each stage should receive previous stage results in context."""
        l0 = _make_stage(0, "L0")
        l1 = _make_stage(1, "L1")

        orch = FunnelOrchestrator([l0, l1])
        orch.evaluate({"key": "val"}, {})

        # L1 should have received _funnel_L0_result in context.
        l1_call_ctx = l1.evaluate.call_args[0][1]
        assert "_funnel_L0_result" in l1_call_ctx

    # ------------------------------------------------------------------
    # Adapter tests
    # ------------------------------------------------------------------

    def test_as_stage_a_callable_returns_typed_unestablished_result(self):
        stages = [_make_stage(0, "L0", objective_value=0.42)]
        orch = FunnelOrchestrator(stages)
        fn = orch.as_stage_a_callable()

        result = fn({}, {})
        assert isinstance(result, EvaluationBundle)
        assert result.objective_value is None
        assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert result.is_promising is False
        assert result.stage_a_passed is False

    @pytest.mark.parametrize(
        (
            "metric_units",
            "drop_assessment",
            "expected_stage_a_status",
            "expected_status",
            "expected_action",
            "expected_promising",
            "expected_verdict",
            "expected_l6_status",
        ),
        [
            pytest.param(
                {},
                False,
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                "defer",
                False,
                "DEFER",
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                id="missing-owner-stays-candidate-only",
            ),
            pytest.param(
                {"gdp_change": "fixture-unit", "budget_deficit": "fixture-unit"},
                False,
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                "defer",
                False,
                "DEFER",
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                id="metric-unit-label-is-not-owner-evidence",
            ),
            pytest.param(
                {"gdp_change": "fixture-unit", "budget_deficit": "fixture-unit"},
                True,
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                "defer",
                False,
                "DEFER",
                ObjectiveScoreStatus.NOT_ESTABLISHED,
                id="self-reported-score-without-owner-basis-stays-limited",
            ),
        ],
    )
    def test_l3_candidate_continuation_cannot_launder_score_into_promotion(
        self,
        metric_units,
        drop_assessment,
        expected_stage_a_status,
        expected_status,
        expected_action,
        expected_promising,
        expected_verdict,
        expected_l6_status,
        tmp_path,
    ):
        engine = MagicMock()
        engine.run.return_value = {
            "simulation_results": {
                "gdp_change": 0.0,
                "budget_deficit": 0.0,
                "metric_units": metric_units,
            },
            "feedback": {"verdict": "APPROVE"},
        }
        level3 = Level3MediumFidelity(engine, expected_objective_unit="fixture-unit")

        class Level4ScoreReplay:
            def evaluate(self, candidate, context):
                prior = context["_funnel_L3_result"]
                feedback = dict(prior.feedback)
                feedback["verdict"] = "APPROVE"
                return StageResult(
                    policy_candidate=candidate,
                    objective_value=prior.objective_value,
                    # Deliberately self-assert the result; the outer funnel must
                    # reconcile it against the retained selected-score source.
                    is_promising=True,
                    stage_name="fixture_L4_score_replay",
                    score_status=(
                        ObjectiveScoreStatus.AVAILABLE if drop_assessment else prior.score_status
                    ),
                    score_assessment=None if drop_assessment else prior.score_assessment,
                    simulation_results=prior.simulation_results,
                    feedback=feedback,
                )

        lesson_registry = LessonRegistry(
            root=tmp_path / "registry" / "lessons",
            store=FileSystemCAS(tmp_path / "lesson-cas"),
        )
        orchestrator = FunnelOrchestrator(
            [
                level3,
                Level4FullFidelity(expensive_stage=Level4ScoreReplay()),
                Level6PromotionStage(),
            ],
            stage_a_max_level=3,
            lesson_registry=lesson_registry,
        )
        context = {"promotion_result": {"decision": "complete", "promoted": True}}
        if metric_units:
            context.update(_requested_unresolved_ad01_context())
        candidate = {"semantic": {"interventions": [], "objectives": []}}

        stage_a = orchestrator.as_stage_a_callable()(candidate, context)
        assert stage_a.score_status is expected_stage_a_status
        assert stage_a.objective_value == (
            0.0 if expected_stage_a_status is ObjectiveScoreStatus.AVAILABLE else None
        )
        assert stage_a.is_promising is (expected_stage_a_status is ObjectiveScoreStatus.AVAILABLE)
        assert stage_a.stage_a_passed is True

        stage_b = orchestrator.as_stage_b_callable().with_proposal(
            candidate, context, None, stage_a.metadata["funnel_ticket_id"]
        )
        outcome = stage_b["_funnel_outcome"]
        assert outcome.final_action == expected_action
        assert outcome.final_action == "defer"
        assert outcome.lesson_refs == []
        assert stage_b["feedback"]["verdict"] == expected_verdict
        assert stage_b["objective_value"] == (0.0 if expected_promising else None)
        assert stage_b["is_promising"] is expected_promising
        assert outcome.stage_results[4].score_status is expected_status
        assert outcome.stage_results[4].is_promising is True
        # A stage may describe candidate promise, but the terminal action still
        # requires a source-recomputed score admission.
        if expected_l6_status is None:
            assert 6 not in outcome.stage_results
        else:
            assert outcome.stage_results[6].score_status is expected_l6_status

    @pytest.mark.parametrize("remove_l4_assessment", [False, True])
    def test_real_early_funnel_stages_continue_candidate_until_l4_source_score(
        self, remove_l4_assessment
    ):
        candidate = {
            "candidate_id": "real-early-stage-candidate",
            "semantic": {
                "interventions": [{"type": "tax_reform", "parameters": {"income_tax_rate": 0.25}}],
                "objectives": [{"name": "gdp_growth", "variable": "gdp"}],
            },
        }

        class _ControlledWorkflow:
            def __init__(self, simulation_results):
                self.simulation_results = simulation_results
                self.calls = 0

            def run(self, initial_state):
                self.calls += 1
                return {
                    "simulation_results": dict(self.simulation_results),
                    "feedback": {"verdict": "APPROVE"},
                }

        medium_workflow = _ControlledWorkflow({"gdp_change": 0.0, "budget_deficit": 0.1})
        full_workflow = _ControlledWorkflow(
            {
                "gdp_change": 0.0,
                "budget_deficit": 0.0,
                "metric_units": {
                    "gdp_change": "fixture-unit",
                    "budget_deficit": "fixture-unit",
                },
            }
        )
        level4: FunnelStage = Level4FullFidelity(
            workflow_engine=full_workflow,
            expected_objective_unit="fixture-unit",
        )
        if remove_l4_assessment:
            source_bound_level4 = level4

            class _AssessmentRemovingLevel4(FunnelStage):
                @property
                def stage_name(self):
                    return source_bound_level4.stage_name

                @property
                def fidelity_level(self):
                    return source_bound_level4.fidelity_level

                @property
                def estimated_cost_usd(self):
                    return source_bound_level4.estimated_cost_usd

                def evaluate(self, candidate, context):
                    result = source_bound_level4.evaluate(candidate, context)
                    assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
                    assert result.objective_value is None
                    assert result.feedback["verdict"] == "APPROVE"
                    # Removing the explicit limitation cannot make a caller-provided
                    # verdict into selected-source evidence.
                    result.score_assessment = None
                    assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
                    assert result.objective_value is None
                    return result

            level4 = _AssessmentRemovingLevel4()

        stages = [
            Level0StaticValidator(),
            Level1CheapHeuristic(),
            Level2CausalPlausibility(),
            Level3MediumFidelity(medium_workflow, expected_objective_unit="fixture-unit"),
            level4,
        ]
        orchestrator = FunnelOrchestrator(stages)
        outcome = orchestrator.advance(
            orchestrator.submit(candidate, _requested_unresolved_ad01_context()), policy="full"
        )

        assert set(range(5)).issubset(outcome.stage_results)
        for level in range(3):
            result = outcome.stage_results[level]
            assert result.objective_value is None
            assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
            assert result.score_assessment is None
        assert outcome.stage_results[0].is_promising is True
        assert outcome.stage_results[0].feedback["static_validation_penalty"] == 0.0
        assert outcome.stage_results[1].cheap_signal is not None
        assert "plausibility_rank" in outcome.stage_results[2].feedback

        medium = outcome.stage_results[3]
        assert medium.objective_value is None
        assert medium.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert medium.is_promising is False
        assert medium.feedback["selected_objective_admission"] == "not_established"

        full = outcome.stage_results[4]
        assert full.feedback["verdict"] == "APPROVE"
        assert full.objective_value is None
        assert full.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert full.is_promising is False
        assert outcome.final_action != "complete"
        assert full.score_assessment is not None
        assert full.score_assessment.status is ObjectiveScoreStatus.NOT_ESTABLISHED

        assert medium_workflow.calls == 1
        assert full_workflow.calls == 1

    def test_stage_complete_action_cannot_bypass_unavailable_selected_score(self):
        source = {"gdp_change": 0.0, "metric_units": {}}
        assessment = (
            GDPGrowthObjective(expected_unit="fixture-unit").evaluate(source).score_assessment
        )
        assert assessment is not None
        stage = _make_stage(6, "score-required-terminal", is_promising=True)
        stage.evaluate.return_value = FunnelStageResult(
            policy_candidate={},
            objective_value=None,
            is_promising=True,
            stage_name="self-asserted-complete",
            score_status=ObjectiveScoreStatus.UNAVAILABLE,
            score_assessment=assessment,
            simulation_results=source,
            feedback={"verdict": "APPROVE"},
            terminal_action="complete",
        )
        orchestrator = FunnelOrchestrator([stage])

        outcome = orchestrator.advance(orchestrator.submit({}, {}))
        assert outcome.final_result is not None
        compatibility = orchestrator._compatibility_result(outcome, outcome.final_result)

        assert outcome.final_action == "defer"
        assert outcome.evaluation_status == "partial"
        assert outcome.final_result.is_promising is False
        assert outcome.final_result.terminal_action == "defer"
        assert outcome.final_result.score_status is ObjectiveScoreStatus.UNAVAILABLE
        assert outcome.final_result.score_assessment == assessment
        assert outcome.final_result.simulation_results == source
        assert compatibility.feedback["verdict"] == "DEFER"
        assert compatibility.objective_value is None

    def test_stage_complete_without_assessment_is_deferred(self):
        stage = _make_stage(6, "missing-score-terminal")
        stage.evaluate.return_value = FunnelStageResult(
            policy_candidate={},
            objective_value=None,
            is_promising=False,
            stage_name="unbound-complete",
            score_status=ObjectiveScoreStatus.NOT_ESTABLISHED,
            score_assessment=None,
            simulation_results={},
            feedback={"verdict": "APPROVE"},
            terminal_action="complete",
        )
        orchestrator = FunnelOrchestrator([stage])

        outcome = orchestrator.advance(orchestrator.submit({}, {}))
        assert outcome.final_result is not None
        compatibility = orchestrator._compatibility_result(outcome, outcome.final_result)

        assert outcome.final_action == "defer"
        assert outcome.evaluation_status == "partial"
        assert outcome.final_result.score_assessment is None
        assert outcome.final_result.objective_value is None
        assert compatibility.feedback["verdict"] == "DEFER"
        assert compatibility.is_promising is False

    def test_level6_complete_payload_without_admitted_score_is_deferred(self):
        result = Level6PromotionStage().evaluate(
            {"candidate_id": "candidate-without-score"},
            {"promotion_result": {"decision": "complete", "promoted": True}},
        )

        assert result.terminal_action == "defer"
        assert result.score_status is ObjectiveScoreStatus.UNAVAILABLE
        assert result.objective_value is None
        assert result.is_promising is False

    def test_as_stage_b_callable(self):
        stages = [_make_stage(0, "L0")]
        orch = FunnelOrchestrator(stages)
        fn = orch.as_stage_b_callable()

        result = fn({}, {})
        assert "objective_value" in result
        assert "is_promising" in result

    def test_stage_b_rechecks_gates_for_explicit_stage_a_attempt(self):
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(2, "L2"),
            _make_stage(3, "L3"),
        ]
        orch = FunnelOrchestrator(stages)
        stage_a = orch.as_stage_a_callable()
        stage_b = orch.as_stage_b_callable()

        stage_a_result = stage_a({"candidate": 1}, {})
        assert stage_a_result.stage_a_passed is True
        assert stage_a_result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert stage_a_result.is_promising is False
        assert stage_a_result.objective_value is None
        assert stages[0].evaluate.call_count == 1
        assert stages[1].evaluate.call_count == 1
        assert stages[2].evaluate.call_count == 1
        assert stages[3].evaluate.call_count == 0

        prior_ticket_id = stage_a_result.metadata["funnel_ticket_id"]
        result = stage_b.with_proposal({"candidate": 1}, {}, None, prior_ticket_id)
        assert result["_funnel_outcome"].ticket_id == prior_ticket_id
        assert result["feedback"]["funnel_cache"] == "hit"
        assert stages[0].evaluate.call_count == 2
        assert stages[1].evaluate.call_count == 2
        assert stages[2].evaluate.call_count == 2
        assert stages[3].evaluate.call_count == 1

    def test_stage_b_cache_miss_falls_back_to_full_execution(self):
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(2, "L2"),
            _make_stage(3, "L3"),
        ]
        orch = FunnelOrchestrator(stages)
        stage_b = orch.as_stage_b_callable()

        result = stage_b({"candidate": 99}, {})
        assert result["feedback"]["funnel_cache"] == "miss"
        for stage in stages:
            stage.evaluate.assert_called_once()

    def test_context_distinct_independent_submits_do_not_reuse_aggregate_results(self):
        stage = _make_stage(0, "L0")

        def evaluate(candidate, context):
            dataset_diagnostics = {"dataset-v1": 1.0, "dataset-v2": 2.0}
            return FunnelStageResult(
                policy_candidate=dict(candidate),
                objective_value=None,
                is_promising=True,
                stage_name="L0",
                score_status=ObjectiveScoreStatus.NOT_ESTABLISHED,
                feedback={
                    "dataset_score_diagnostic": dataset_diagnostics[context["dataset_version"]]
                },
                uncertainty_envelope=UncertaintyEnvelope.deterministic(),
                fidelity_level=0,
            )

        stage.evaluate.side_effect = evaluate
        orch = FunnelOrchestrator([stage])
        candidate = {"candidate_id": "same-candidate"}
        context_v1 = {
            "dataset_version": "dataset-v1",
            "model_version": "model-v1",
            "evaluation_role": "ordinary",
        }
        context_v2 = {
            "dataset_version": "dataset-v2",
            "model_version": "model-v1",
            "evaluation_role": "ordinary",
        }

        ticket_v1 = orch.submit(candidate, context_v1)
        outcome_v1 = orch.advance(ticket_v1, policy="full")
        ticket_v2 = orch.submit(candidate, context_v2)
        outcome_v2 = orch.advance(ticket_v2, policy="full")

        assert ticket_v2 is not ticket_v1
        assert outcome_v2.ticket_id != outcome_v1.ticket_id
        assert outcome_v1.final_result is not None
        assert outcome_v2.final_result is not None
        assert outcome_v1.final_result.objective_value is None
        assert outcome_v2.final_result.objective_value is None
        assert outcome_v1.final_result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert outcome_v2.final_result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert outcome_v1.final_result.feedback["dataset_score_diagnostic"] == 1.0
        assert outcome_v2.final_result.feedback["dataset_score_diagnostic"] == 2.0

        fresh_ticket = orch.submit(candidate, context_v1)
        assert fresh_ticket is not ticket_v1
        assert fresh_ticket is not ticket_v2
        assert fresh_ticket.submitted_via_cache is False
        assert fresh_ticket.parent_ticket_id is None
        assert fresh_ticket.stage_results == {}
        assert fresh_ticket.trace == []
        fresh_outcome = orch.advance(fresh_ticket, policy="full")
        assert fresh_outcome.final_result is not None
        assert fresh_outcome.final_result.feedback["dataset_score_diagnostic"] == 1.0
        assert stage.evaluate.call_count == 3

    def test_route_freeze_does_not_implicitly_resume_prior_budget_defer(self):
        class _Tracker:
            mode = "normal"

            def routing_mode(self) -> str:
                return self.mode

            def compute_metrics(self) -> dict[str, object]:
                return {"routing_mode": self.mode}

        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(
                2,
                "L2",
                cheap_signal=CheapSignalVector(expected_value_proxy=0.8),
            ),
            _make_stage(3, "L3"),
        ]
        for stage, cost in zip(stages[:3], (0.1, 0.2, 0.3), strict=True):
            stage.evaluate.return_value.compute_cost_usd = cost
            stage.evaluate.return_value.compute_cost_origin = "estimated"
        stages[3].estimated_cost_usd = 1.0
        tracker = _Tracker()
        budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("0.5"))})
        orch = FunnelOrchestrator(
            stages,
            budget_state=budget,
            correlation_tracker=tracker,
        )
        candidate = {"candidate_id": "freeze-continuation"}
        context = {"dataset_version": "dataset-v1"}

        ticket = orch.submit(candidate, context)
        outcome = orch.advance(ticket, policy="full")

        assert outcome.final_action == "defer"
        assert ticket.last_scheduling_decision is not None
        assert ticket.last_scheduling_decision.recommended_action == "defer"
        prior_stage_results = dict(ticket.stage_results)
        prior_trace = list(ticket.trace)

        tracker.mode = "freeze_frontier"
        repeated = orch.as_stage_b_callable().with_proposal(
            candidate, context, None, ticket.ticket_id
        )
        assert repeated["_funnel_outcome"].ticket_id == ticket.ticket_id
        assert repeated["_funnel_outcome"].final_action == outcome.final_action
        fresh = orch.submit(candidate, context)

        assert fresh is not ticket
        assert fresh.parent_ticket_id is None
        assert fresh.lineage == (fresh.ticket_id,)
        assert fresh.continuation_reason is None
        assert fresh.submitted_via_cache is False
        assert fresh.stage_results == {}
        assert fresh.trace == []
        assert ticket.stage_results == prior_stage_results
        assert ticket.trace == prior_trace

    def test_direct_submit_after_retry_cheaper_starts_a_fresh_attempt(self):
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(
                2,
                "L2",
                cheap_signal=CheapSignalVector(expected_value_proxy=0.8),
            ),
            _make_stage(4, "L4"),
        ]
        for stage, cost in zip(stages[:3], (0.1, 0.2, 0.3), strict=True):
            stage.evaluate.return_value.compute_cost_usd = cost
            stage.evaluate.return_value.compute_cost_origin = "estimated"
        stages[2].evaluate.return_value.feedback["timeout_risk"] = 0.9
        budget = BudgetState(spent={"run": Decimal("0")})
        orch = FunnelOrchestrator(stages, budget_state=budget)
        candidate = {"candidate_id": "retry-continuation"}
        context = {"dataset_version": "dataset-v1"}

        ticket = orch.submit(candidate, context)
        outcome = orch.advance(ticket, policy="full")

        assert outcome.final_action == "retry_cheaper"
        assert ticket.last_scheduling_decision is not None
        assert ticket.last_scheduling_decision.recommended_action == "retry_cheaper"
        prior_stage_results = dict(ticket.stage_results)
        prior_trace = list(ticket.trace)

        budget.record_spend("run", Decimal("0.01"))
        repeated = orch.as_stage_b_callable().with_proposal(
            candidate, context, None, ticket.ticket_id
        )
        assert repeated["_funnel_outcome"].ticket_id == ticket.ticket_id
        assert repeated["_funnel_outcome"].final_action == "retry_cheaper"
        fresh = orch.submit(candidate, context)

        assert fresh is not ticket
        assert fresh.parent_ticket_id is None
        assert fresh.lineage == (fresh.ticket_id,)
        assert fresh.continuation_reason is None
        assert fresh.submitted_via_cache is False
        assert fresh.stage_results == {}
        assert fresh.trace == []
        assert ticket.stage_results == prior_stage_results
        assert ticket.trace == prior_trace

    def test_direct_submit_after_stage_owned_defer_starts_a_fresh_attempt(self):
        stages = [_make_stage(0, "L0"), _make_stage(1, "L1"), _make_stage(2, "L2")]
        for stage, cost in zip(stages[:2], (0.1, 0.2), strict=True):
            stage.evaluate.return_value.compute_cost_usd = cost
            stage.evaluate.return_value.compute_cost_origin = "estimated"
        stages[1].evaluate.return_value.terminal_action = "defer"
        budget = BudgetState(spent={"run": Decimal("0")})
        orch = FunnelOrchestrator(stages, budget_state=budget)
        candidate = {"candidate_id": "stage-defer-continuation"}
        context = {"dataset_version": "dataset-v1"}

        ticket = orch.submit(candidate, context)
        outcome = orch.advance(ticket, policy="full")

        assert outcome.final_action == "defer"
        assert ticket.last_scheduling_decision is None
        prior_stage_results = dict(ticket.stage_results)
        prior_trace = list(ticket.trace)

        budget.record_spend("run", Decimal("0.01"))
        repeated = orch.as_stage_b_callable().with_proposal(
            candidate, context, None, ticket.ticket_id
        )
        assert repeated["_funnel_outcome"].ticket_id == ticket.ticket_id
        assert repeated["_funnel_outcome"].final_action == "defer"
        fresh = orch.submit(candidate, context)

        assert ticket.last_scheduling_decision is None
        assert fresh is not ticket
        assert fresh.parent_ticket_id is None
        assert fresh.lineage == (fresh.ticket_id,)
        assert fresh.continuation_reason is None
        assert fresh.submitted_via_cache is False
        assert fresh.stage_results == {}
        assert fresh.trace == []
        assert ticket.stage_results == prior_stage_results
        assert ticket.trace == prior_trace

    def test_interleaved_stage_owned_defers_start_fresh_context_bound_attempts(self):
        stages = [_make_stage(0, "L0"), _make_stage(1, "L1"), _make_stage(2, "L2")]

        def evaluate_stage(candidate, context, *, level):
            is_context_a = context["dataset_version"] == "dataset-a"
            return FunnelStageResult(
                policy_candidate=dict(candidate),
                objective_value=None,
                is_promising=True,
                stage_name=f"{context['dataset_version']}-L{level}",
                score_status=ObjectiveScoreStatus.NOT_ESTABLISHED,
                feedback={"context_score_diagnostic": 1.0 if is_context_a else 2.0},
                uncertainty_envelope=UncertaintyEnvelope.deterministic(),
                compute_cost_usd=0.1 if is_context_a else 0.2,
                compute_cost_origin="estimated",
                fidelity_level=level,
                terminal_action="defer" if level == 1 else None,
            )

        stages[0].evaluate.side_effect = lambda candidate, context: evaluate_stage(
            candidate, context, level=0
        )
        stages[1].evaluate.side_effect = lambda candidate, context: evaluate_stage(
            candidate, context, level=1
        )
        budget = BudgetState(spent={"run": Decimal("0")})
        orch = FunnelOrchestrator(stages, budget_state=budget)
        candidate = {"candidate_id": "interleaved-continuation"}
        context_a = {"dataset_version": "dataset-a"}
        context_b = {"dataset_version": "dataset-b"}

        ticket_a = orch.submit(candidate, context_a)
        outcome_a = orch.advance(ticket_a, policy="full")
        assert outcome_a.final_action == "defer"
        prior_a_results = dict(ticket_a.stage_results)
        prior_a_trace = list(ticket_a.trace)

        ticket_b = orch.submit(candidate, context_b)
        outcome_b = orch.advance(ticket_b, policy="full")
        assert outcome_b.final_action == "defer"
        assert ticket_b.stage_results[1].objective_value is None
        assert ticket_b.stage_results[1].feedback["context_score_diagnostic"] == 2.0

        budget.record_spend("run", Decimal("0.01"))
        repeated_a = orch.as_stage_b_callable().with_proposal(
            candidate, context_a, None, ticket_a.ticket_id
        )
        assert repeated_a["_funnel_outcome"].ticket_id == ticket_a.ticket_id
        assert repeated_a["_funnel_outcome"].final_action == outcome_a.final_action
        fresh_a = orch.submit(candidate, context_a)

        assert fresh_a is not ticket_a
        assert fresh_a.parent_ticket_id is None
        assert fresh_a.parent_ticket_id != ticket_b.ticket_id
        assert fresh_a.lineage == (fresh_a.ticket_id,)
        assert fresh_a.context["dataset_version"] == "dataset-a"
        assert fresh_a.submitted_via_cache is False
        assert fresh_a.stage_results == {}
        assert fresh_a.trace == []
        assert ticket_a.stage_results == prior_a_results
        assert ticket_a.trace == prior_a_trace

    def test_burn_in_policy_bypasses_cheap_rejection_until_level4(self):
        reject_signal = CheapSignalVector(structural_validity=0.3)
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1", is_promising=False, cheap_signal=reject_signal),
            _make_stage(2, "L2"),
            _make_stage(4, "L4"),
        ]
        orch = FunnelOrchestrator(stages)
        ticket = orch.submit(
            {"semantic": {"interventions": [], "objectives": []}},
            {"burn_in_cohort": "calibration"},
        )
        result = orch.advance(ticket, policy="burn_in")

        assert result.final_result is not None
        assert result.final_result.stage_name == "L4"
        stages[3].evaluate.assert_called_once()

    def test_records_failure_lessons_on_terminal_reject(self, tmp_path):
        store = FileSystemCAS(tmp_path / ".polisyos")
        lesson_registry = LessonRegistry(root=tmp_path / "registry" / "lessons", store=store)
        stages = [_make_stage(0, "L0", has_blockers=True, is_promising=False)]
        orch = FunnelOrchestrator(stages, lesson_registry=lesson_registry)

        outcome = orch.advance(
            orch.submit(
                {"semantic": {"interventions": [], "objectives": []}},
                {"source_run_id": "run-1"},
            ),
            policy="full",
        )
        assert outcome.lesson_refs
        assert lesson_registry.top_patterns(limit=5)

    def test_records_success_lesson_on_level4_success(self, tmp_path):
        store = FileSystemCAS(tmp_path / ".polisyos")
        lesson_registry = LessonRegistry(root=tmp_path / "registry" / "lessons", store=store)
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(2, "L2"),
            _make_available_score_stage(4, "L4"),
        ]
        orch = FunnelOrchestrator(stages, lesson_registry=lesson_registry)

        outcome = orch.advance(
            orch.submit(
                {
                    "semantic": {
                        "interventions": [{"type": "tax_reform"}],
                        "objectives": [{"name": "gdp_growth"}],
                    }
                },
                {"source_run_id": "run-1"},
            ),
            policy="full",
        )
        assert outcome.lesson_refs
        assert lesson_registry.top_patterns(limit=5)[0].kind.value == "success"

    @pytest.mark.parametrize("typed_context", [False, True], ids=["json-subject", "typed-subject"])
    def test_persisted_funnel_lesson_reaches_native_generator_with_live_scope(
        self, tmp_path, typed_context
    ):
        store_root = tmp_path / ".polisyos"
        registry_root = tmp_path / "lessons"
        store = FileSystemCAS(store_root)
        registry = LessonRegistry(root=registry_root, store=store)
        funnel = FunnelOrchestrator([Level0StaticValidator()], lesson_registry=registry)
        token = set_current_access_scope(
            AccessScope.for_service(
                tenant_id="fiscal-team", cell_id=None, spiffe_id="spiffe://test/search"
            )
        )
        try:

            def record_failure(run_id, interventions):
                context = TransferContext(task_family="policy", domain="fiscal", run_id=run_id)
                result = funnel.advance(
                    funnel.submit(
                        {
                            "semantic": {
                                "interventions": [{"type": item} for item in interventions],
                                "objectives": [{"name": "shared-objective"}],
                            },
                        },
                        {"transfer_context": context},
                    ),
                    policy="full",
                )
                assert result.final_action == "reject"
                assert len(result.lesson_refs) == 1
                return load_lesson_card(store, result.lesson_refs[0])

            source = record_failure("chosen-source", ("carbon_tax", "fossil_subsidy"))
            other = record_failure("later-source", ("price_cap", "market_deregulation"))
            assert source.trace_refs and source.candidate_hash != other.candidate_hash
            assert other.created_at >= source.created_at
            assert source.confidence == 1.0

            def read_generator_context(target, selector, *, caller_hint=False):
                observed = []

                class RecordingGenerator:
                    def generate(self, history, current_best, context):
                        del history, current_best
                        observed.append(context)
                        return {"candidate_id": "next-candidate"}

                controller = SearchController(
                    SearchConfig(
                        stopping=MaxIterations(1),
                        objective=CompositeObjective([GDPGrowthObjective()]),
                    ),
                    candidate_generator=RecordingGenerator(),
                    stage_a_evaluator=lambda _candidate, _context: (0.0, False),
                    stage_b_evaluator=lambda _candidate, _context: {},
                )
                context = {
                    "transfer_context": (
                        target
                        if typed_context
                        else target.model_dump(mode="json", exclude_unset=True)
                    ),
                    "lesson_registry": LessonRegistry(
                        root=registry_root, store=FileSystemCAS(store_root)
                    ),
                    "lesson_query": selector,
                }
                if caller_hint:
                    context["lesson_hints"] = [{"source_run_id": "caller-forged"}]
                controller.run(context)
                assert len(observed) == 1
                return observed[0]

            def contents(root):
                return {
                    path.relative_to(root): path.read_bytes()
                    for path in root.rglob("*")
                    if path.is_file()
                }

            target = TransferContext(task_family="policy", domain="labor", run_id="target-search")
            selector = LessonQuery(
                domain="fiscal",
                stage_name="funnel_L0_static",
                source_run_id="chosen-source",
                tags=["shared-objective"],
                trust_levels=[LessonTrustLevel.TRANSFERRED],
                min_confidence=0.8,
                limit=1,
            )
            unrestricted = registry.find_transfer_candidates(
                selector.model_copy(update={"source_run_id": None}), target_context=target
            )
            assert [card.source_run_id for card in unrestricted.candidates] == ["later-source"]

            before_reject = contents(store_root), contents(registry_root)
            for change in (
                {"source_run_id": "wrong"},
                {"stage_name": "wrong"},
                {"tags": ["wrong"]},
                {"domain": "wrong"},
                {"trust_levels": ["local"]},
                {"min_confidence": 2.0},
            ):
                declared = {**selector.model_dump(mode="json", exclude_unset=True), **change}
                rejected = read_generator_context(target, declared, caller_hint=True)
                assert not rejected.get("lesson_hints")
                assert (contents(store_root), contents(registry_root)) == before_reject

            received = read_generator_context(target, selector)
            assert "lesson_registry" not in received and "lesson_query" not in received
            prompt_context = _search_prompt_value(received)
            (hint,) = prompt_context["lesson_hints"]
            assert hint["source_run_id"] == "chosen-source"
            assert hint["origin_domain"] == "fiscal" and hint["domain"] == "labor"
            assert hint["stage_name"] == "funnel_L0_static"
            assert "shared-objective" in hint["tags"]
            assert hint["confidence"] == 1.0 and hint["trust_level"] == "transferred"
            assert hint["provenance_weight"] == 0.65

            after_first_cas = contents(store_root)
            after_first_registry = contents(registry_root)
            for _ in range(2):
                repeated = read_generator_context(target, selector)
                assert repeated["lesson_hints"] == [hint]
            assert contents(store_root) == after_first_cas
            after_reads = contents(registry_root)
            changed = {
                path
                for path in after_first_registry.keys() | after_reads.keys()
                if after_first_registry.get(path) != after_reads.get(path)
            }
            assert len(changed) <= 1 and all(path.parent.name == "access" for path in changed)

            stable = contents(store_root), contents(registry_root)
            wrong_source = selector.model_copy(update={"domain": "labor"})
            assert not read_generator_context(target, wrong_source).get("lesson_hints")
            foreign = set_current_access_scope(
                AccessScope.for_service(
                    tenant_id="foreign-team", cell_id=None, spiffe_id="spiffe://test/search"
                )
            )
            try:
                assert not read_generator_context(target, selector).get("lesson_hints")
            finally:
                reset_current_access_scope(foreign)
            assert (contents(store_root), contents(registry_root)) == stable

            snapshot = registry.index_snapshot(context=target)
            [target_entry] = snapshot.entries
            selected_ref = target_entry.artifact_ref
            manifest = store.get_manifest(selected_ref)
            assert len(manifest.inputs) == 1 and manifest.inputs[0].manifest_profile_sha256
            assert manifest.inputs[0].role == "lesson_transfer_source"
            stored = load_lesson_card(store, selected_ref)
            unbound_ref = store.put_json(
                stored,
                PutOptions(
                    kind=selected_ref.kind,
                    media_type=selected_ref.media_type,
                    schema=manifest.artifact_schema,
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            assert unbound_ref.artifact_id == selected_ref.artifact_id
            assert unbound_ref.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
            assert load_lesson_card(store, unbound_ref) == stored
            [target_index] = [
                path
                for path in registry_root.rglob("index.json")
                if str(selected_ref.artifact_id) in path.read_text(encoding="utf-8")
            ]
            selected_bytes = target_index.read_bytes()
            target_entry.artifact_ref = unbound_ref
            target_index.write_text(snapshot.model_dump_json(), encoding="utf-8")
            fresh_registry = LessonRegistry(root=registry_root, store=FileSystemCAS(store_root))
            assert not fresh_registry.query(LessonQuery(domain="labor", tags=selector.tags))
            target_index.write_bytes(selected_bytes)

            later = TransferContext(
                task_family="policy",
                domain="old-labor",
                run_id="later-search",
                timestamp=source.created_at + timedelta(days=100),
            )
            assert not read_generator_context(later, selector).get("lesson_hints")
            aged_selector = selector.model_copy(
                update={
                    "min_confidence": 0.5,
                    "trust_levels": [LessonTrustLevel.LOW_CONFIDENCE],
                }
            )
            [aged] = read_generator_context(later, aged_selector)["lesson_hints"]
            assert aged["trust_level"] == "low_confidence" and aged["confidence"] == 0.5
            assert aged["provenance_weight"] == 0.325

            aged_target = target.model_copy(update={"timestamp": later.timestamp})
            before_age_read = contents(store_root)
            [retained] = read_generator_context(aged_target, aged_selector)["lesson_hints"]
            assert retained["trust_level"] == aged["trust_level"]
            assert retained["confidence"] == aged["confidence"]
            assert retained["provenance_weight"] == aged["provenance_weight"]
            [pattern] = registry.top_patterns(context=aged_target, as_of=later.timestamp)
            assert pattern.grade_basis == "current_effective"
            assert pattern.artifact_ref == selected_ref
            assert pattern.evidence_anchor == source.created_at
            assert pattern.provenance_weight == retained["provenance_weight"]
            assert load_lesson_card(store, selected_ref).provenance_weight == 0.65

            expired_at = source.created_at + timedelta(days=181)
            expired = target.model_copy(update={"timestamp": expired_at})
            assert not read_generator_context(expired, aged_selector).get("lesson_hints")
            [historical] = registry.top_patterns(context=expired, as_of=expired_at)
            assert historical.grade_basis == "historical" and historical.provenance_weight == 0.65
            assert contents(store_root) == before_age_read

            assert registry.invalidate(source.lesson_id, "withdrawn-source")
            before_invalidated_read = contents(store_root), contents(registry_root)
            assert not read_generator_context(target, selector).get("lesson_hints")
            assert (contents(store_root), contents(registry_root)) == before_invalidated_read
        finally:
            reset_current_access_scope(token)

    def test_predictive_scheduler_receives_unestablished_score_without_owner_source(self):
        fixture_unit = "fixture-unit"
        source = {
            "gdp_change": 0.0,
            "budget_deficit": 0.0,
            "metric_units": {
                "gdp_change": fixture_unit,
                "budget_deficit": fixture_unit,
            },
        }

        class _ControlledWorkflow:
            def run(self, initial_state):
                del initial_state
                return {"simulation_results": dict(source), "feedback": {"verdict": "APPROVE"}}

        scheduler = PredictiveVOIScheduler()
        stage = Level4FullFidelity(
            workflow_engine=_ControlledWorkflow(),
            expected_objective_unit=fixture_unit,
            estimated_cost_usd=0.2,
        )
        orchestrator = FunnelOrchestrator([stage], voi_scheduler=scheduler)
        scheduler_context = {
            "run_id": "run-controlled-voi",
            "task_family": "policy",
            "domain": "fiscal",
            **_requested_unresolved_ad01_context(),
        }
        ticket = orchestrator.submit({}, scheduler_context)

        outcome = orchestrator.advance(ticket, target_level=4)
        result = outcome.stage_results[4]
        observations = scheduler.snapshot().observations

        assert result.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        assert result.objective_value is None
        assert result.executed_work_packet_ref is None
        assert result.executed_work_packet_status == "unavailable"
        assert observations == []

    @pytest.mark.parametrize("prepared", [False, True])
    def test_level5_and_level6_runtime_generalization_collects_audit_refs(self, tmp_path, prepared):
        store = FileSystemCAS(tmp_path / ".polisyos")
        candidate_ref = _persist_l5_l6_candidate(store)
        candidate = {
            "candidate_id": "cand-1",
            "semantic": {"interventions": [], "objectives": []},
        }
        plan = AdversarialPlan(
            parameter_specs=[
                ParameterSpec(name=f"p{index}", lower_bound=-1.0, upper_bound=1.0)
                for index in range(4)
            ],
            strategy=AdversarialStrategy.GRID_EXTREME,
            max_iterations=10,
            vulnerability_threshold=0.0,
            stop_on_first_vulnerability=False,
            collect_top_k=1,
        )
        stress_report = run_stress_test(
            adversarial_plan=plan,
            base_objective=CompositeObjective([_L5FixtureUtilityObjective()]),
            stage_b_evaluator=lambda _candidate, _context: {
                "simulation_results": {"utility": -1.0}
            },
            context={"policy_candidate_ref": candidate_ref},
            cas=store,
        )
        stress_report_ref = stress_report.cas_artifact_ref
        assert stress_report_ref is not None
        assert stress_report_ref.manifest_profile_sha256 is not None
        assert stress_report.score_status == "unbound"
        assert stress_report.score_profile == "finite_binary_scenario_v1"
        assert stress_report.robustness_score is None
        assert stress_report.score_reason == "objective_rule_not_declared"

        selection = BenchmarkEvaluation(
            loop_id="loop",
            suite_id="selection",
            candidate_ref=candidate_ref,
            selection_metrics={"score": 1.0},
            holdout_metrics={"score": 1.0},
            promotable=True,
            runtime_split_type=BenchmarkSplit.SELECTION,
        )
        hidden_holdout = BenchmarkEvaluation(
            loop_id="loop",
            suite_id="policy_hidden_holdout",
            candidate_ref=candidate_ref,
            selection_metrics={"score": 1.0},
            holdout_metrics={"score": 0.96},
            promotable=True,
            runtime_split_type=BenchmarkSplit.HIDDEN_HOLDOUT,
        )
        unbound_summary = Level5RefutationGovernanceStage(require_hidden_holdout=True).evaluate(
            candidate,
            {
                "store": store,
                "policy_candidate_ref": candidate_ref,
                "selection_evaluation": selection,
                "hidden_holdout_evaluation": hidden_holdout,
                "stress_test_report": StressTestReport(
                    report_id="unbound_score_only",
                    score_profile="finite_binary_scenario_v1",
                    score_status="available",
                    score_predicate_status="recomputed",
                    robustness_score=1.0,
                ),
            },
        )
        assert unbound_summary.feedback["stress_score_status"] == "unbound"
        assert unbound_summary.feedback["stress_score_value"] is None
        assert unbound_summary.terminal_action == "defer_to_human"

        runner_calls = []
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(
                2,
                "L2",
                cheap_signal=CheapSignalVector(
                    expected_value_proxy=0.8,
                    expected_information_gain=0.3,
                ),
            ),
            _make_available_score_stage(4, "L4", objective_value=0.8),
            Level5RefutationGovernanceStage(require_hidden_holdout=True),
            Level6PromotionStage(
                promotion_runner=lambda candidate, context: runner_calls.append(candidate)
                or {
                    "decision": "complete",
                    "reason": "promoted_for_test",
                },
            ),
        ]
        orch = FunnelOrchestrator(stages)
        context = {
            "store": store,
            "policy_candidate_ref": candidate_ref,
            "selection_evaluation": selection,
            "hidden_holdout_evaluation": hidden_holdout,
            "stress_test_report_ref": stress_report_ref,
            "governance_report": GovernanceReport(verdict="approve"),
            **(
                {
                    "promotion_result": {
                        "decision": "complete",
                        "reason": "already_prepared",
                    }
                }
                if prepared
                else {}
            ),
        }

        outcome = orch.advance(orch.submit(candidate, context), policy="full")

        assert outcome.completed is True
        assert outcome.final_action == "defer_to_human"
        assert runner_calls == []
        assert outcome.final_result is not None
        assert outcome.final_result.stage_name == "funnel_L5_refutation_governance"
        level5_result = outcome.final_result
        assert level5_result.terminal_action == "defer_to_human"
        assert level5_result.feedback["stress_score_status"] == "unbound"
        assert level5_result.feedback["stress_score_profile"] == "finite_binary_scenario_v1"
        assert level5_result.feedback["stress_score_predicate_status"] == "not_established"
        assert level5_result.feedback["stress_score_value"] is None
        assert level5_result.feedback["stress_robust"] is None
        assert any(
            card.failure_type == "stress_score_unavailable" for card in level5_result.failure_cards
        )
        assert not any(
            card.failure_type == "stress_test_failed" and card.is_blocker
            for card in level5_result.failure_cards
        )
        assert "promotion_result" not in level5_result.feedback
        assert "promotion_result_read_only" not in level5_result.feedback
        assert outcome.audit_refs
        assert outcome.actionable_side_information_refs

    def test_level6_respects_no_promotion_degraded_mode(self, tmp_path):
        store = FileSystemCAS(tmp_path / ".polisyos")

        class _Tracker:
            def routing_mode(self) -> str:
                return "no_promotion"

            def compute_metrics(self) -> dict[str, object]:
                return {"routing_mode": "no_promotion", "promotion_ban_active": True}

        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(
                2,
                "L2",
                cheap_signal=CheapSignalVector(
                    expected_value_proxy=0.9,
                    expected_information_gain=0.2,
                ),
            ),
            _make_available_score_stage(4, "L4", objective_value=0.7),
            Level5RefutationGovernanceStage(require_hidden_holdout=False),
            Level6PromotionStage(allow_noop_complete=True),
        ]
        orch = FunnelOrchestrator(stages, correlation_tracker=_Tracker())

        outcome = orch.advance(
            orch.submit({"candidate_id": "cand-2"}, {"store": store}),
            policy="full",
        )

        assert outcome.completed is True
        assert outcome.final_action == "defer_to_human"
        assert outcome.final_result is not None
        assert outcome.final_result.feedback["funnel_action"] == "defer_to_human"

    def test_level5_blocks_runtime_split_type_mismatch(self, tmp_path):
        store = FileSystemCAS(tmp_path / ".polisyos")
        stages = [
            _make_stage(0, "L0"),
            _make_stage(1, "L1"),
            _make_stage(2, "L2"),
            _make_available_score_stage(4, "L4", objective_value=0.6),
            Level5RefutationGovernanceStage(require_hidden_holdout=True),
        ]
        orch = FunnelOrchestrator(stages)
        selection = BenchmarkEvaluation(
            loop_id="loop",
            suite_id="selection",
            candidate_ref=_artifact_ref("c"),
            selection_metrics={"score": 1.0},
            holdout_metrics={"score": 1.0},
            promotable=True,
            runtime_split_type=BenchmarkSplit.SELECTION,
        )
        hidden_holdout = BenchmarkEvaluation(
            loop_id="loop",
            suite_id="rotation_suite",
            candidate_ref=_artifact_ref("d"),
            selection_metrics={"score": 1.0},
            holdout_metrics={"score": 0.98},
            promotable=True,
            runtime_split_type=BenchmarkSplit.ROTATING_CHALLENGE,
        )

        outcome = orch.advance(
            orch.submit(
                {
                    "candidate_id": "cand-3",
                    "semantic": {"interventions": [], "objectives": []},
                },
                {
                    "store": store,
                    "selection_evaluation": selection,
                    "hidden_holdout_evaluation": hidden_holdout,
                },
            ),
            policy="full",
        )

        assert outcome.final_result is not None
        assert outcome.final_result.stage_name == "funnel_L5_refutation_governance"
        assert any(
            card.failure_type == "benchmark_split_type_mismatch" for card in outcome.failure_cards
        )

    def test_ticket_fallback_does_not_override_declared_transfer_run(self) -> None:
        stage = _make_stage(0, "L0")
        orchestrator = FunnelOrchestrator([stage])
        declared = TransferContext(
            task_family="policy", domain="fiscal", run_id="source-declared-run"
        )

        ticket = orchestrator.submit(
            {"candidate_id": "candidate-a"}, {"transfer_context": declared}
        )
        orchestrator.advance(ticket, target_level=0)

        stage_context = stage.evaluate.call_args.args[1]
        assert stage_context["transfer_context"].run_id == "source-declared-run"
        assert stage_context["policy_runtime_work_identity"]["run_id"] == "source-declared-run"

    @pytest.mark.parametrize(
        "mode",
        [
            "normal",
            "conservative_routing",
            "no_promotion",
            "reduced_judge",
            "freeze_frontier",
            "prior_free",
            "auto_cap",
        ],
    )
    def test_routing_mode_accepts_supported_context_modes(self, mode: str) -> None:
        orchestrator = FunnelOrchestrator([])
        assert orchestrator._routing_mode({"funnel_degradation_mode": mode}) == mode

    @pytest.mark.parametrize("mode", [None, "future_mode"])
    def test_routing_mode_unknown_hashable_modes_keep_existing_fallback(self, mode: object) -> None:
        orchestrator = FunnelOrchestrator([])
        assert orchestrator._routing_mode({"funnel_degradation_mode": mode}) == "normal"

    @pytest.mark.parametrize("mode", [[], {}])
    def test_routing_mode_unhashable_mode_remains_malformed_input(self, mode: object) -> None:
        orchestrator = FunnelOrchestrator([])
        with pytest.raises(TypeError):
            orchestrator._routing_mode({"funnel_degradation_mode": mode})

    def test_routing_mode_validates_metrics_and_preserves_fallbacks(self) -> None:
        orchestrator = FunnelOrchestrator([])
        assert (
            orchestrator._routing_mode(
                {
                    "funnel_degradation_mode": "future_mode",
                    "correlation_metrics": {"routing_mode": "no_promotion"},
                }
            )
            == "no_promotion"
        )
        assert (
            orchestrator._routing_mode(
                {
                    "correlation_metrics": {
                        "routing_mode": "future_mode",
                        "promotion_ban_active": False,
                    }
                }
            )
            == "normal"
        )
        assert (
            orchestrator._routing_mode(
                {
                    "correlation_metrics": {
                        "routing_mode": "future_mode",
                        "promotion_ban_active": True,
                    }
                }
            )
            == "no_promotion"
        )

        class _TrackerWithFallback:
            def routing_mode(self) -> object:
                return "future_mode"

            def compute_metrics(self) -> dict[str, object]:
                return {"routing_mode": "auto_cap"}

        assert (
            FunnelOrchestrator([], correlation_tracker=_TrackerWithFallback())._routing_mode()
            == "auto_cap"
        )

        class _MetricsOnlyTracker:
            def compute_metrics(self) -> dict[str, object]:
                return {"routing_mode": "future_mode"}

        assert (
            FunnelOrchestrator([], correlation_tracker=_MetricsOnlyTracker())._routing_mode()
            == "normal"
        )
