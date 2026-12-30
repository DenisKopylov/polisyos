"""Level 3 — Medium-Fidelity Evaluation.

Cost: 5 s – 2 min.  The critical neglected middle layer.

Wraps ``WorkflowEngine.run()`` with reduced-data and reduced-bootstrap
configurations.  Produces comparable intermediate metrics for
ASHA / Successive-Halving pruning.

**Cardinal rule**: Level 3 metrics are routing signals, never promotion
evidence.  No candidate may be promoted based solely on Level 3 results.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from polisyos.common.logger import get_logger
from polisyos.ir import TypedFailureCard, UncertaintyType
from polisyos.scientist.methods.search.funnel.types import (
    FunnelStage,
    FunnelStageResult,
    UncertaintyEnvelope,
    UncertaintyEstimate,
    parse_funnel_work_packet_feedback,
    statistical_uncertainty_from_ci_width,
)
from polisyos.scientist.methods.search.objective import (
    ObjectiveScoreStatus,
    _apply_default_search_objective_limitations,
    _assess_default_search_objective,
    reconcile_objective_score_assessment,
)
from polisyos.scientist.methods.search.uncertainty import (
    search_uncertainty_observation_ref,
)
from polisyos.scientist.orchestration.workflows.engine_base import WorkflowEngine

logger = get_logger(__name__)

# Metrics that change meaning at reduced fidelity and MUST NOT be used
# for pruning decisions (blueprint §8.2, Level 3 causal distortion warning).
_FORBIDDEN_PRUNING_METRICS = [
    "ci_width",
    "hte_heterogeneity",
    "subgroup_harm_magnitude",
    "bootstrap_stability",
]
_REDUCED_CONFIG_KEYS = (
    "data_config",
    "estimation_config",
    "scenario_config",
    "subgroup_config",
    "model_config",
)


class Level3MediumFidelity(FunnelStage):
    """Funnel Level 3: reduced-fidelity workflow evaluation."""

    def __init__(
        self,
        workflow_engine: WorkflowEngine,
        subsample_fraction: float = 0.2,
        bootstrap_draws: int = 50,
        estimator_tier: str = "linear",
        scenario_set: str = "coarse",
        top_k_subgroups: int = 3,
        cost_per_second_usd: float = 0.001,
        expected_objective_unit: str | None = None,
    ):
        """
        Args:
            workflow_engine: The ``WorkflowEngine`` to run.
            subsample_fraction: Fraction of data to use (stratified).
            bootstrap_draws: Number of bootstrap draws (vs 500+ at L4).
            estimator_tier: Estimator family — ``"linear"`` or ``"matching"``.
            scenario_set: Scenario grid density — ``"coarse"`` or ``"medium"``.
            top_k_subgroups: Number of subgroups to evaluate (not full HTE).
            cost_per_second_usd: Rough cost estimate per second of wall time.
            expected_objective_unit: Explicit selected unit for the scalar objective.
                When absent, this stage may route candidate work but cannot approve a score.
        """
        self._engine = workflow_engine
        self._subsample_fraction = subsample_fraction
        self._bootstrap_draws = bootstrap_draws
        self._estimator_tier = estimator_tier
        self._scenario_set = scenario_set
        self._top_k_subgroups = top_k_subgroups
        self._cost_per_second = cost_per_second_usd
        self._expected_objective_unit = expected_objective_unit

    # ------------------------------------------------------------------
    # FunnelStage interface
    # ------------------------------------------------------------------

    @property
    def stage_name(self) -> str:
        return "funnel_L3_medium"

    @property
    def fidelity_level(self) -> int:
        return 3

    @property
    def estimated_cost_usd(self) -> float:
        return 0.05

    # ------------------------------------------------------------------
    # Evaluate
    # ------------------------------------------------------------------

    def evaluate(
        self,
        candidate: dict[str, Any],
        context: dict[str, Any],
    ) -> FunnelStageResult:
        start = datetime.now(UTC)
        cards: list[TypedFailureCard] = []

        # Build initial_state with reduced-fidelity configuration.
        initial_state = self._build_reduced_state(candidate, context)

        try:
            result = self._engine.run(initial_state)
        except Exception as exc:
            logger.error("L3 workflow failed: %s", exc)
            duration = (datetime.now(UTC) - start).total_seconds()
            cards.append(
                TypedFailureCard(
                    judge_name="L3_medium",
                    failure_type="workflow_error",
                    severity="warning",
                    description=f"Medium-fidelity workflow failed: {exc}",
                    remediation_hint="Check workflow engine logs for details.",
                )
            )
            return FunnelStageResult(
                policy_candidate=candidate,
                objective_value=None,
                is_promising=False,
                score_status=ObjectiveScoreStatus.UNAVAILABLE,
                stage_name=self.stage_name,
                duration_seconds=duration,
                uncertainty_envelope=UncertaintyEnvelope.unknown(
                    source="L3 workflow error",
                ),
                failure_cards=cards,
                compute_cost_usd=duration * self._cost_per_second,
                compute_cost_origin="estimated",
                fidelity_level=self.fidelity_level,
                feedback={"verdict": "REJECT", "issues": [{"message": str(exc)}]},
            )

        duration = (datetime.now(UTC) - start).total_seconds()

        sim_results = result.get("simulation_results", {})
        selected_period_ref = context.get("selected_period_deficit_projection_ref")
        if (
            selected_period_ref is not None
            and isinstance(sim_results, dict)
            and "selected_period_deficit_projection_ref" not in sim_results
        ):
            sim_results = {
                **sim_results,
                "selected_period_deficit_projection_ref": selected_period_ref.model_dump(
                    mode="json"
                ),
            }
        raw_feedback = result.get("feedback", {})
        feedback = dict(raw_feedback) if isinstance(raw_feedback, Mapping) else {}
        work_packet_ref, work_packet_status = parse_funnel_work_packet_feedback(feedback)
        verdict = feedback.get("verdict", "UNKNOWN")

        # Preserve the old non-AD01 route when no source run was requested. Once
        # requested, a missing completed owner basis cannot fall back to raw aliases.
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            admit_funnel_method_metric_objective_score,
        )

        method_metric_admission = admit_funnel_method_metric_objective_score(context)
        if method_metric_admission is None:
            objective_assessment = _assess_default_search_objective(
                sim_results,
                expected_unit=self._expected_objective_unit,
                selected_period_deficit_projection_ref=selected_period_ref,
                owner_context=context.get("store"),
            )
            candidate_score_assessment = objective_assessment.candidate_score_assessment
            score_admission = (
                reconcile_objective_score_assessment(
                    candidate_score_assessment,
                    sim_results,
                    reported_status=candidate_score_assessment.status,
                    reported_value=candidate_score_assessment.value,
                    owner_context=context.get("store"),
                )
                if candidate_score_assessment.status is ObjectiveScoreStatus.AVAILABLE
                else None
            )
            score_status = (
                candidate_score_assessment.status
                if score_admission is None
                else score_admission.status
            )
            objective = (
                score_admission.recomputed_assessment.value
                if score_admission is not None
                and score_status is ObjectiveScoreStatus.AVAILABLE
                and score_admission.recomputed_assessment is not None
                else None
            )
            _apply_default_search_objective_limitations(feedback, objective_assessment)
            feedback["objective_score_status"] = score_status.value
        else:
            objective_assessment = None
            candidate_score_assessment = method_metric_admission.reported_assessment
            score_admission = method_metric_admission
            score_status = method_metric_admission.status
            objective = (
                method_metric_admission.recomputed_assessment.value
                if score_status is ObjectiveScoreStatus.AVAILABLE
                and method_metric_admission.recomputed_assessment is not None
                else None
            )
            feedback["completed_method_metric_objective_score"] = {
                "status": score_status.value,
                "reason": method_metric_admission.reason,
            }
        is_promising = verdict == "APPROVE" and score_status is ObjectiveScoreStatus.AVAILABLE
        terminal_action = None
        if verdict == "APPROVE" and score_status is not ObjectiveScoreStatus.AVAILABLE:
            terminal_action = "reject" if score_status is ObjectiveScoreStatus.INVALID else "defer"
            feedback["selected_objective_admission"] = score_status.value

        # Keep the interval-width diagnostic separate from its source method.
        envelope = self._build_uncertainty_envelope(sim_results)

        # Enforce cardinal rule: tag output as routing-only.
        feedback = dict(feedback)
        feedback["level3_disclaimer"] = "routing_signal_only"
        feedback["forbidden_for_pruning"] = _FORBIDDEN_PRUNING_METRICS
        feedback["fidelity_config"] = {
            "subsample_fraction": self._subsample_fraction,
            "bootstrap_draws": self._bootstrap_draws,
            "estimator_tier": self._estimator_tier,
            "scenario_set": self._scenario_set,
            "top_k_subgroups": self._top_k_subgroups,
        }

        return FunnelStageResult(
            policy_candidate=candidate,
            objective_value=objective,
            is_promising=is_promising,
            score_status=score_status,
            score_assessment=candidate_score_assessment,
            score_admission=score_admission,
            stage_name=self.stage_name,
            duration_seconds=duration,
            simulation_results=sim_results,
            feedback=feedback,
            uncertainty_envelope=envelope,
            failure_cards=cards,
            compute_cost_usd=duration * self._cost_per_second,
            compute_cost_origin="estimated",
            executed_work_packet_ref=work_packet_ref,
            executed_work_packet_status=work_packet_status,
            fidelity_level=self.fidelity_level,
            actual_score=objective,
            terminal_action=terminal_action,
            uncertainty_observation_ref=search_uncertainty_observation_ref(sim_results),
        )

    # ------------------------------------------------------------------
    # State construction
    # ------------------------------------------------------------------

    def _build_reduced_state(
        self,
        candidate: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Build initial_state with reduced-fidelity config overrides."""
        state: dict[str, Any] = {
            "ir": candidate,
            "user_request": context.get("user_request", ""),
            "optimize": True,
        }

        # Propagate non-reserved context keys.
        for k, v in context.items():
            if k not in ("ir", "user_request") and not k.startswith("_funnel_"):
                state[k] = v

        # Copy only the small configuration mappings that this stage overlays.
        # Dataset/model/CAS handles and future full-fidelity config remain shared
        # references; the caller-owned mapping itself is never mutated.
        for config_key in _REDUCED_CONFIG_KEYS:
            config = context.get(config_key)
            if config is None:
                state[config_key] = {}
            elif isinstance(config, Mapping):
                state[config_key] = dict(config)
            else:
                raise TypeError(f"{config_key} must be a mapping when provided")

        # Inject reduced-fidelity configuration.
        state["data_config"]["subsample_fraction"] = self._subsample_fraction
        state["data_config"]["stratified"] = True

        state["estimation_config"]["estimator"] = self._estimator_tier
        state["estimation_config"]["n_bootstrap"] = self._bootstrap_draws

        state["scenario_config"]["grid"] = self._scenario_set

        state["subgroup_config"]["top_k"] = self._top_k_subgroups

        state["model_config"]["scm_complexity"] = "reduced"

        # Flag that this is a medium-fidelity evaluation.
        state["_fidelity_level"] = self.fidelity_level

        return state

    # ------------------------------------------------------------------
    # Objective computation
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_objective(results: dict[str, Any]) -> float:
        """Same formula as ``ExpensiveStage._compute_default_objective``."""
        return _assess_default_search_objective(results).objective_value

    # ------------------------------------------------------------------
    # Uncertainty envelope
    # ------------------------------------------------------------------

    def _build_uncertainty_envelope(
        self,
        sim_results: dict[str, Any],
    ) -> UncertaintyEnvelope:
        """Build the medium-fidelity routing uncertainty envelope."""
        envelope = UncertaintyEnvelope.unknown(source="L3 medium fidelity")

        envelope = envelope.with_update(
            UncertaintyType.STATISTICAL,
            statistical_uncertainty_from_ci_width(
                sim_results,
                recommended_action="Advance to L4 for source-qualified assessment.",
            ),
        )

        # Model uncertainty from estimator tier.
        envelope = envelope.with_update(
            UncertaintyType.MODEL,
            UncertaintyEstimate(
                level=0.7 if self._estimator_tier == "linear" else 0.5,
                source=f"estimator tier: {self._estimator_tier}",
                quantification_method="estimator_complexity_proxy",
                is_reducible=True,
                recommended_action="Advance to L4 for flagship estimators.",
            ),
        )

        return envelope

    # ------------------------------------------------------------------
    # Adapter for SearchController
    # ------------------------------------------------------------------

    def as_stage_b_callable(self):
        """Return a callable compatible with SearchController's stage_b_evaluator."""

        def _evaluate(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
            result = self.evaluate(candidate, context)
            return {
                "simulation_results": result.simulation_results,
                "feedback": result.feedback,
                "objective_value": result.objective_value,
                "is_promising": result.is_promising,
                "_funnel_result": result,
            }

        return _evaluate
