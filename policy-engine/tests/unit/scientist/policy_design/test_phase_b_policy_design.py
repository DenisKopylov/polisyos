from __future__ import annotations

from decimal import Decimal, localcontext
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.canonical_profile import read_core_manifest_profile
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal.did import StandardDifferenceInDifferences
from polisyos.foundry.methods.catalog.causal.kernel_methods import KernelTransportEstimator
from polisyos.foundry.methods.catalog.optimization.protocols import (
    AmbiguityCertificate,
    ConstraintCertificate,
)
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    DiagnosticTest,
    EstimationStatus,
    RefutationResult,
    RefutationTestType,
)
from polisyos.ir.analytics.cross_graph import (
    CrossGraphEvidenceProfile,
    CrossGraphEvidenceSummary,
    EvidenceNeed,
    EvidenceNeedAssessment,
    EvidenceNeedType,
    EvidenceStatus,
    LegalStatus,
    ObservabilityStatus,
    TransportStatus,
)
from polisyos.ir.analytics.distributional import (
    CohortDimension,
    CohortImpact,
    DimensionBreakdown,
    DistributionalReport,
    ImpactDirection,
    MetricUnit,
    WinnersLosersEntry,
    WinnersLosersTable,
)
from polisyos.ir.analytics.uncertainty import (
    UncertaintyEnvelope as IRUncertaintyEnvelope,
)
from polisyos.ir.analytics.uncertainty import (
    UncertaintySource,
    load_uncertainty_envelope,
    persist_uncertainty_envelope,
)
from polisyos.ir.governance.policy_spec import (
    InterventionSpec,
    ParameterSpec,
    PolicySpec,
)
from polisyos.ir.governance.problem_frame import (
    ConstraintSpec,
    ConstraintType,
    KPISpec,
    ObjectiveSpec,
    ProblemDomain,
    ProblemFrame,
)
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.model_spec import AssumptionSpec, AssumptionType, ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection, SelectorOperator
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.methods.search.judge_stack import to_search_uncertainty_envelope
from polisyos.scientist.methods.search.uncertainty import (
    UncertaintyEnvelope,
    UncertaintyEstimate,
    UncertaintyType,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_support import (
    SyntheticPolicyEvaluationBackend,
)
from polisyos.scientist.policy_design import BudgetPeriodCapacity as PublicBudgetPeriodCapacity
from polisyos.scientist.policy_design.objectives import (
    ConstraintStatus,
    ObjectiveStack,
    PolicyEvaluationBundle,
    PolicyEvaluationVector,
)
from polisyos.scientist.policy_design.schema import (
    BudgetAllocationEntry,
    BudgetPeriodCapacity,
    MonitoringSignalSpec,
    ParameterScheduleEntry,
    PolicyCandidateSchema,
    RolloutStep,
    TargetPopulationSpec,
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
)


def _bundle() -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_a",
            domain=ProblemDomain.FISCAL,
            objectives=[
                ObjectiveSpec(
                    objective_id="welfare_objective",
                    metric_id="welfare_metric",
                    direction=OptimizationDirection.MAXIMIZE,
                )
            ],
            kpis=[
                KPISpec(
                    kpi_id="employment_kpi",
                    metric_id="employment_metric",
                    direction=OptimizationDirection.MAXIMIZE,
                )
            ],
            hard_constraints=[
                ConstraintSpec(
                    constraint_id="budget_cap",
                    constraint_type=ConstraintType.HARD,
                    value=MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
                    operator="<=",
                    notes=["budget ceiling"],
                )
            ],
        ),
        policy_spec=PolicySpec(
            policy_id="policy_a",
            interventions=[
                InterventionSpec(
                    intervention_id="tax_cut",
                    kind="tax_policy",
                    target={
                        "kind": "predicate",
                        "field": "id",
                        "operator": SelectorOperator.EQUALS,
                        "value": "all",
                    },
                    schedule={"start_step": 0, "duration_steps": 4},
                    params={"rate": Decimal("0.1")},
                )
            ],
            parameters=[
                ParameterSpec(
                    param_id="tax_rate",
                    intervention_id="tax_cut",
                    param_path="rate",
                    default_value=Decimal("0.1"),
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id="model_a",
            data_snapshot_ref="sha256:" + "1" * 64,
            assumptions=[
                AssumptionSpec(
                    assumption_id="elasticity_constant",
                    assumption_type=AssumptionType.PARAMETRIC,
                    description="Elasticity remains stable in the policy horizon.",
                )
            ],
        ),
    )


def _distributional_report(*, gini_delta: float = 0.01) -> DistributionalReport:
    return DistributionalReport(
        breakdowns=[
            DimensionBreakdown(
                dimension=CohortDimension.INCOME_QUINTILE,
                dimension_label="Income quintiles",
                primary_metric="income",
                primary_metric_unit=MetricUnit.PERCENT,
                cohorts=[
                    CohortImpact(
                        cohort_id="low_income",
                        cohort_label="Low income",
                        population_share=0.5,
                        metric_deltas={"income": 2.0},
                        impact_direction=ImpactDirection.POSITIVE,
                        is_vulnerable=True,
                    ),
                    CohortImpact(
                        cohort_id="high_income",
                        cohort_label="High income",
                        population_share=0.5,
                        metric_deltas={"income": 1.0},
                        impact_direction=ImpactDirection.POSITIVE,
                    ),
                ],
                gini_before=0.30,
                gini_after=0.30 + gini_delta,
            )
        ],
        winners_losers=WinnersLosersTable(
            winners=[
                WinnersLosersEntry(
                    cohort_id="low_income",
                    cohort_label="Low income",
                    dimension=CohortDimension.INCOME_QUINTILE,
                    net_impact=2.0,
                    impact_direction=ImpactDirection.POSITIVE,
                    population_share=0.5,
                    is_vulnerable=True,
                    key_metric="income",
                    key_metric_delta=2.0,
                ),
                WinnersLosersEntry(
                    cohort_id="high_income",
                    cohort_label="High income",
                    dimension=CohortDimension.INCOME_QUINTILE,
                    net_impact=1.0,
                    impact_direction=ImpactDirection.POSITIVE,
                    population_share=0.5,
                    key_metric="income",
                    key_metric_delta=1.0,
                ),
            ]
        ),
        overall_gini_before=0.30,
        overall_gini_after=0.30 + gini_delta,
    )


def _causal_effect_report() -> CausalEffectReport:
    return CausalEffectReport(
        method=CausalMethod.DOWHY_BACKDOOR,
        status=EstimationStatus.SUCCESS,
        estimand="ATE",
        point_estimate=1.0,
        confidence_interval=(0.8, 1.2),
        inference_method="bootstrap",
        diagnostics=[DiagnosticTest(test_name="bootstrap_stability", passed=True)],
        refutation_results=[
            RefutationResult(
                test_type=test_type,
                original_estimate=1.0,
                refuted_estimate=0.95,
                passed=True,
                effect_ratio=0.95,
            )
            for test_type in (
                RefutationTestType.PLACEBO_TREATMENT,
                RefutationTestType.RANDOM_COMMON_CAUSE,
                RefutationTestType.DATA_SUBSET,
                RefutationTestType.BOOTSTRAP,
            )
        ],
        method_params={"source_type": "external"},
        sample_size=200,
        n_treated=100,
        n_control=100,
        pre_periods=1,
        post_periods=1,
    )


def _cross_graph_profile(
    *, transport_status: TransportStatus = TransportStatus.IDENTIFIED
) -> CrossGraphEvidenceProfile:
    need = EvidenceNeed(
        need_id="need_1",
        need_type=EvidenceNeedType.OBJECTIVE_METRIC,
        source_path="problem_frame.objectives[0]",
        metric_id="welfare_metric",
    )
    return CrossGraphEvidenceProfile(
        summary=CrossGraphEvidenceSummary(total_needs=1),
        needs=[
            EvidenceNeedAssessment(
                need=need,
                legal_status=LegalStatus.ALLOWED,
                observability_status=ObservabilityStatus.DIRECT,
                evidence_status=EvidenceStatus.SUPPORTED,
                transport_status=transport_status,
                confidence=0.9,
            )
        ],
    )


def _uncertainty(*, statistical: float, transport: float = 0.2) -> UncertaintyEnvelope:
    return UncertaintyEnvelope.from_partial(
        {
            UncertaintyType.STATISTICAL: UncertaintyEstimate(
                level=statistical,
                source="test",
                quantification_method="manual",
                is_reducible=True,
            ),
            UncertaintyType.TRANSPORT: UncertaintyEstimate(
                level=transport,
                source="test",
                quantification_method="manual",
                is_reducible=True,
            ),
        }
    )


def _persisted_search_uncertainty(
    tmp_path: Path, envelope: IRUncertaintyEnvelope
) -> UncertaintyEnvelope:
    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas"))
    ref = persist_uncertainty_envelope(store, envelope)
    return to_search_uncertainty_envelope(load_uncertainty_envelope(store, ref))


def test_policy_candidate_schema_roundtrip_and_hash() -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="candidate_a")

    assert candidate.to_trinity_bundle().policy_spec.policy_id == "policy_a"
    assert candidate.candidate_hash().startswith("sha256:")
    assert candidate.as_search_payload()["candidate_hash"] == candidate.candidate_hash()


def test_policy_candidate_schema_rejects_budget_overflow() -> None:
    bundle = _bundle()

    with pytest.raises(ValueError, match="budget allocation exceeds ProblemFrame budget envelope"):
        PolicyCandidateSchema(
            candidate_id="candidate_a",
            trinity_bundle=bundle,
            target_population=TargetPopulationSpec(
                population_id="population_a",
                description="Default target population",
            ),
            budget_allocation=[
                BudgetAllocationEntry(
                    allocation_id="alloc_1",
                    intervention_id="tax_cut",
                    amount=MoneyValue(amount=Decimal("101"), currency="USD", nominal_year=2026),
                )
            ],
        )


def test_policy_candidate_schema_rejects_rollout_order_schedule_conflict() -> None:
    bundle = _bundle()

    with pytest.raises(ValueError, match="rollout order contradicts schedule ordering"):
        PolicyCandidateSchema(
            candidate_id="candidate_a",
            trinity_bundle=bundle,
            target_population=TargetPopulationSpec(
                population_id="population_a",
                description="Default target population",
            ),
            rollout_plan=[
                RolloutStep(
                    step_id="step_1",
                    intervention_id="tax_cut",
                    order=0,
                    schedule={"start_step": 2, "duration_steps": 1},
                ),
                RolloutStep(
                    step_id="step_2",
                    intervention_id="tax_cut",
                    order=1,
                    schedule={"start_step": 1, "duration_steps": 1},
                ),
            ],
        )


def test_objective_stack_marks_exact_thresholds_as_feasible_near_binding() -> None:
    candidate = PolicyCandidateSchema(
        candidate_id="candidate_a",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="population_a",
            description="Default target population",
        ),
        rollout_plan=[
            RolloutStep(
                step_id="step_1",
                intervention_id="tax_cut",
                order=0,
            )
        ],
        parameter_schedule=[
            ParameterScheduleEntry(
                entry_id="param_1",
                param_id="tax_rate",
                scheduled_value=Decimal("0.1"),
            )
        ],
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="alloc_1",
                intervention_id="tax_cut",
                amount=MoneyValue(amount=Decimal("90"), currency="USD", nominal_year=2026),
            )
        ],
        monitoring_plan=[
            MonitoringSignalSpec(
                monitoring_id="monitor_1",
                metric_id="welfare_metric",
            )
        ],
        metadata={"interpretability_score": 0.75},
    )
    stack = ObjectiveStack(max_statistical_uncertainty=0.5)
    vector = stack.evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={
                "policy_value": 10.0,
                "employment_rate": 0.93,
                "welfare": 12.0,
            },
            distributional_report=_distributional_report(gini_delta=0.01),
            causal_effect_report=_causal_effect_report(),
            cross_graph_profile=_cross_graph_profile(),
            uncertainty_envelope=_uncertainty(statistical=0.5, transport=0.2),
        )
    )

    assert vector.feasible is True
    assert (
        vector.hard_constraints["policy_budget_constraint"].status == ConstraintStatus.NEAR_BINDING
    )
    assert vector.hard_constraints["statistical_constraint"].status == ConstraintStatus.NEAR_BINDING
    assert vector.secondary["transportability"].value == pytest.approx(1.0)


def test_objective_stack_does_not_treat_missing_budget_allocation_as_zero_cost() -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="candidate_a")

    vector = ObjectiveStack().evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={"policy_value": 8.0},
            uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
        )
    )

    assert vector.feasible is False
    assert "budget_assessment_not_established" in vector.blocking_reasons
    assert "policy_budget_constraint" not in vector.hard_constraints
    assert vector.metadata["budget_ratio"] is None
    assert vector.metadata["budget_ratio_status"] == "not_established"
    assert vector.metadata["budget_ratio_reason"] == "budget_allocations_missing"


@pytest.mark.parametrize(
    "allocation_amount",
    [
        MoneyValue(amount=Decimal("101"), currency="EUR", nominal_year=2026),
        MoneyValue(amount=Decimal("101"), currency="USD", nominal_year=2025),
        MoneyValue(amount=Decimal("101"), currency="XXX", nominal_year=2026),
        MoneyValue(amount=Decimal("101"), currency="USD", nominal_year=None),
    ],
    ids=["currency-mismatch", "nominal-year-mismatch", "unknown-currency", "unknown-year"],
)
def test_objective_stack_does_not_compare_incommensurate_budget_values(
    allocation_amount: MoneyValue,
) -> None:
    candidate = PolicyCandidateSchema(
        candidate_id="candidate_a",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="population_a",
            description="Default target population",
        ),
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="alloc_1",
                intervention_id="tax_cut",
                amount=allocation_amount,
            )
        ],
    )

    vector = ObjectiveStack().evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={"policy_value": 8.0},
            uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
        )
    )

    assert vector.feasible is False
    assert "budget_assessment_not_established" in vector.blocking_reasons
    assert vector.metadata["budget_ratio"] is None
    assert vector.metadata["budget_ratio_status"] == "not_established"
    assert vector.metadata["budget_ratio_reason"] in {
        "budget_allocation_currency_mismatch",
        "budget_allocation_year_mismatch",
        "budget_currency_not_established",
        "budget_allocation_year_not_established",
    }
    assert vector.metadata["budget_cap_amount"] is None
    assert vector.metadata["budget_allocated_amount"] is None
    assert vector.metadata["budget_headroom_amount"] is None
    assert vector.metadata["budget_currency"] is None
    assert vector.metadata["budget_nominal_year"] is None


@pytest.mark.parametrize(
    ("currency", "operator", "reason"),
    [
        ("XXX", "<=", "budget_currency_not_established"),
        ("USD", ">=", "budget_operator_is_not_a_cap"),
    ],
)
def test_matching_unknown_currency_or_lower_bound_cannot_establish_a_cost_ceiling(
    currency: str, operator: str, reason: str
) -> None:
    bundle = _bundle()
    cap = bundle.problem_frame.hard_constraints[0].model_copy(
        update={
            "operator": operator,
            "value": MoneyValue(amount=Decimal("100"), currency=currency, nominal_year=2026),
        }
    )
    frame = bundle.problem_frame.model_copy(update={"hard_constraints": [cap]})
    candidate = PolicyCandidateSchema(
        candidate_id="unknown_ceiling",
        trinity_bundle=bundle.model_copy(update={"problem_frame": frame}),
        target_population=TargetPopulationSpec(
            population_id="population_a", description="Default target population"
        ),
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="alloc_1",
                amount=MoneyValue(amount=Decimal("101"), currency=currency, nominal_year=2026),
            )
        ],
    )
    vector = ObjectiveStack().evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={"policy_value": 8.0},
            uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
        )
    )
    assert not vector.feasible
    assert "budget_assessment_not_established" in vector.blocking_reasons
    assert vector.metadata["budget_ratio_reason"] == reason
    assert vector.metadata["budget_headroom_amount"] is None


def test_objective_stack_preserves_strict_budget_cap_operator() -> None:
    bundle = _bundle()
    strict_problem_frame = bundle.problem_frame.model_copy(
        update={
            "hard_constraints": [
                bundle.problem_frame.hard_constraints[0].model_copy(update={"operator": "<"})
            ]
        }
    )
    original = PolicyCandidateSchema(
        candidate_id="candidate_a",
        trinity_bundle=bundle,
        target_population=TargetPopulationSpec(
            population_id="population_a",
            description="Default target population",
        ),
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="alloc_1",
                intervention_id="tax_cut",
                amount=MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            )
        ],
    )

    # A previously admitted candidate still needs reassessment after the rule changes.
    candidate = original.model_copy(
        update={"trinity_bundle": bundle.model_copy(update={"problem_frame": strict_problem_frame})}
    )
    with pytest.raises(ValueError, match="100 >= 100"):
        PolicyCandidateSchema.model_validate(candidate.model_dump())
    initial = PolicyEvaluationBundle(
        candidate=original,
        simulation_metrics={"policy_value": 8.0},
        uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
    )
    revised = initial.model_copy(update={"candidate": candidate})
    with pytest.raises(ValueError, match="100 >= 100"):
        PolicyEvaluationBundle.model_validate(revised.model_dump())
    vector = ObjectiveStack().evaluate(revised)

    assert vector.feasible is False
    assert vector.hard_constraints["policy_budget_constraint"].status is ConstraintStatus.VIOLATED


def _evaluate_period_budget(
    allocations: list[BudgetAllocationEntry],
    capacities: list[BudgetPeriodCapacity],
):
    candidate = PolicyCandidateSchema(
        schema_version="1.1",
        candidate_id="candidate_period_budget",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="population_period_budget",
            description="Declared local period-capacity fixture",
        ),
        budget_allocation=allocations,
        period_capacity_schedule=capacities,
    )
    return ObjectiveStack().evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={"policy_value": 8.0},
            uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
        )
    )


def _period_cost(
    allocation_id: str,
    amount: str,
    *,
    start: int,
    count: int,
    unit: str = "week",
    currency: str = "USD",
    year: int | None = 2026,
    party_ref: str | None = "treasury",
    cost_class: str = "resource_cost",
    cost_category: str = "delivery",
    source_ref: ArtifactRef | None = None,
) -> BudgetAllocationEntry:
    return BudgetAllocationEntry(
        allocation_id=allocation_id,
        amount=MoneyValue(amount=Decimal(amount), currency=currency, nominal_year=year),
        cost_class=cost_class,
        cost_category=cost_category,
        party_ref=party_ref,
        source_ref=source_ref,
        period_unit=unit,
        period_start=start,
        period_count=count,
    )


def _period_cap(
    capacity_id: str,
    amount: str,
    *,
    index: int,
    unit: str = "week",
    currency: str = "USD",
    year: int | None = 2026,
    party_ref: str | None = "treasury",
    capacity_kind: str = "resource_cost",
) -> BudgetPeriodCapacity:
    return BudgetPeriodCapacity(
        capacity_id=capacity_id,
        period_unit=unit,
        period_index=index,
        amount=MoneyValue(amount=Decimal(amount), currency=currency, nominal_year=year),
        capacity_kind=capacity_kind,
        party_ref=party_ref,
    )


def test_legacy_budget_allocation_serialization_omits_new_default_fields() -> None:
    allocation = BudgetAllocationEntry(
        allocation_id="legacy_allocation",
        amount=MoneyValue(amount=Decimal("10"), currency="USD", nominal_year=2026),
    )
    candidate = PolicyCandidateSchema(
        candidate_id="legacy_candidate",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="legacy_population",
            description="Legacy candidate shape",
        ),
        budget_allocation=[allocation],
    )

    allocation_payload = allocation.model_dump(mode="json")
    candidate_payload = candidate.model_dump(mode="json")
    assert set(allocation_payload) == {
        "allocation_id",
        "intervention_id",
        "constraint_id",
        "amount",
        "notes",
    }
    assert "period_capacity_schedule" not in candidate_payload
    assert PublicBudgetPeriodCapacity is BudgetPeriodCapacity


def test_legacy_v1_candidate_round_trips_and_new_costs_require_v1_1(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    legacy = PolicyCandidateSchema(
        candidate_id="legacy_versioned_budget",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="legacy_versioned_population", description="Stored v1.0 candidate"
        ),
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="legacy_one_off",
                amount=MoneyValue(amount=Decimal("10"), currency="USD", nominal_year=2026),
            )
        ],
    )
    legacy_hash = legacy.candidate_hash()
    legacy_ref = persist_policy_candidate_schema(store, legacy)
    legacy_manifest, _ = read_core_manifest_profile(store, legacy_ref)
    restored_legacy = load_policy_candidate_schema(store, legacy_ref)
    assert legacy_manifest.artifact_schema is not None
    assert legacy_manifest.artifact_schema.version == "1.0"
    assert restored_legacy.schema_version == "1.0"
    assert restored_legacy.candidate_hash() == legacy_hash

    recurring = _period_cost("three_weeks", "10", start=0, count=3)
    mislabeled = legacy.model_copy(update={"budget_allocation": [recurring]})
    with pytest.raises(ValueError, match="schema version 1.0 cannot encode"):
        persist_policy_candidate_schema(store, mislabeled)

    upgraded = PolicyCandidateSchema.model_validate(
        legacy.model_copy(
            update={
                "schema_version": "1.1",
                "budget_allocation": [recurring],
                "period_capacity_schedule": [
                    _period_cap("week_0", "15", index=0),
                    _period_cap("week_1", "15", index=1),
                    _period_cap("week_2", "15", index=2),
                ],
            }
        ).model_dump(mode="python")
    )
    upgraded_ref = persist_policy_candidate_schema(store, upgraded)
    upgraded_manifest, _ = read_core_manifest_profile(store, upgraded_ref)
    restored_upgraded = load_policy_candidate_schema(store, upgraded_ref)
    assert upgraded_manifest.artifact_schema is not None
    assert upgraded_manifest.artifact_schema.version == "1.1"
    assert restored_upgraded.schema_version == "1.1"
    assert restored_upgraded.budget_allocation[0].period_count == 3


def test_period_capacity_without_costs_is_not_zero_load() -> None:
    vector = _evaluate_period_budget([], [_period_cap("unused_week", "20", index=0)])
    assert vector.metadata["period_capacity_status"] == "not_established"
    assert vector.metadata["period_capacity_reason"] == "budget_allocations_missing"
    assert vector.feasible is False


def test_budget_period_counts_are_strict_bounded_integers() -> None:
    with pytest.raises(ValueError):
        _period_cost("bool_start", "10", start=True, count=1)
    with pytest.raises(ValueError):
        _period_cost("bool_count", "10", start=0, count=True)
    with pytest.raises(ValueError):
        _period_cost("oversized_count", "10", start=0, count=10_001)
    with pytest.raises(ValueError):
        _period_cap("bool_period", "20", index=True)
    with pytest.raises(ValueError):
        _period_cost("unknown_unit", "10", start=0, count=1, unit="fortnight")
    with pytest.raises(ValueError):
        _period_cost("unbounded_start", "10", start=10_001, count=1)
    with pytest.raises(ValueError):
        _period_cap("infinite_capacity", "Infinity", index=0)
    with pytest.raises(ValueError):
        _period_cost("nonfinite_cost", "NaN", start=0, count=1)


def test_period_capacity_refuses_a_span_larger_than_named_denominator() -> None:
    vector = _evaluate_period_budget(
        [_period_cost("long_span", "10", start=0, count=5)],
        [_period_cap("only_named_week", "20", index=0)],
    )
    assert vector.metadata["period_capacity_status"] == "not_established"
    assert (
        vector.metadata["period_capacity_reason"]
        == "period_span_exceeds_named_capacity_denominator"
    )
    assert vector.feasible is False


def test_policy_budget_sums_recurring_periods_and_reports_transfer_separately() -> None:
    vector = _evaluate_period_budget(
        [
            _period_cost(
                "monthly_delivery",
                "10",
                start=0,
                count=3,
                source_ref=ArtifactRef(
                    artifact_id=ArtifactID.from_sha256_hex("a" * 64),
                    kind="evidence.cost_estimate",
                    media_type="application/json",
                ),
            ),
            _period_cost(
                "participant_transfer",
                "50",
                start=0,
                count=1,
                cost_class="cash_transfer",
                cost_category="benefit_transfer",
                party_ref="participants",
            ),
        ],
        [
            _period_cap("week_0", "15", index=0),
            _period_cap("week_1", "15", index=1),
            _period_cap("week_2", "15", index=2),
        ],
    )

    assert vector.metadata["budget_ratio"] == pytest.approx(0.8)
    assert vector.metadata["budget_resource_cost_total"] == "30"
    assert vector.metadata["budget_cash_transfer_total"] == "50"
    assert vector.metadata["budget_cap_amount"] == "100"
    assert vector.metadata["budget_allocated_amount"] == "80"
    assert vector.metadata["budget_headroom_amount"] == "20"
    assert vector.metadata["budget_currency"] == "USD"
    assert vector.metadata["budget_nominal_year"] == 2026
    assert Decimal(vector.metadata["budget_resource_cost_total"]) + Decimal(
        vector.metadata["budget_cash_transfer_total"]
    ) == Decimal(vector.metadata["budget_allocated_amount"])
    assert vector.metadata["budget_party_totals"] == [
        {
            "party_ref": "participants",
            "cost_class": "cash_transfer",
            "cost_category": "benefit_transfer",
            "currency": "USD",
            "nominal_year": 2026,
            "amount": "50",
        },
        {
            "party_ref": "treasury",
            "cost_class": "resource_cost",
            "cost_category": "delivery",
            "currency": "USD",
            "nominal_year": 2026,
            "amount": "30",
        },
    ]
    assert vector.metadata["budget_unreferenced_allocation_count"] == 1
    assert vector.metadata["budget_source_refs"] == [
        {
            "allocation_id": "monthly_delivery",
            "source_ref": {
                "artifact_id": "sha256:" + "a" * 64,
                "kind": "evidence.cost_estimate",
                "media_type": "application/json",
            },
        }
    ]
    assert vector.metadata["period_capacity_ratio"] == pytest.approx(10 / 15)
    assert vector.metadata["period_capacity_status"] == "established"
    assert vector.feasible is True


def test_lifetime_budget_headroom_marks_the_cost_threshold_where_admissibility_changes() -> None:
    def evaluate(resource_cost: str, transfer: str) -> PolicyEvaluationVector:
        candidate = PolicyCandidateSchema(
            schema_version="1.1",
            candidate_id="candidate_cost_threshold",
            trinity_bundle=_bundle(),
            target_population=TargetPopulationSpec(
                population_id="population_cost_threshold",
                description="Point-estimate budget threshold fixture",
            ),
            budget_allocation=[
                BudgetAllocationEntry(
                    allocation_id="delivery_cost",
                    amount=MoneyValue(
                        amount=Decimal(resource_cost), currency="USD", nominal_year=2026
                    ),
                    cost_class="resource_cost",
                    cost_category="delivery",
                    party_ref="treasury",
                ),
                BudgetAllocationEntry(
                    allocation_id="participant_transfer",
                    amount=MoneyValue(amount=Decimal(transfer), currency="USD", nominal_year=2026),
                    cost_class="cash_transfer",
                    cost_category="benefit_transfer",
                    party_ref="participants",
                ),
            ],
        )
        return ObjectiveStack().evaluate(
            PolicyEvaluationBundle(
                candidate=candidate,
                simulation_metrics={"policy_value": 8.0},
                uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
            )
        )

    below_cap = evaluate("30", "50")
    at_cap = evaluate("37.5", "62.5")
    # Fresh proposals are refused by the frame before scoring, even when
    # a float conversion would make the excess disappear.
    for resource, transfer in (("37.8", "63"), ("100.000000000000000001", "0")):
        with pytest.raises(ValueError, match="budget allocation exceeds ProblemFrame"):
            evaluate(resource, transfer)

    assert below_cap.metadata["budget_ratio"] == pytest.approx(0.8)
    assert below_cap.metadata["budget_headroom_amount"] == "20"
    assert below_cap.feasible is True
    assert at_cap.metadata["budget_ratio"] == pytest.approx(1.0)
    assert at_cap.metadata["budget_headroom_amount"] == "0.0"
    assert (
        at_cap.hard_constraints["policy_budget_constraint"].status is ConstraintStatus.NEAR_BINDING
    )
    assert at_cap.feasible is True


def test_budget_rechecks_decimal_excess_when_a_prior_allocation_is_repriced() -> None:
    """An updated amount on a previously admitted plan must not inherit feasibility."""
    from polisyos.scientist.policy_design.objectives import _budget_ratio

    candidate = PolicyCandidateSchema(
        candidate_id="repriced",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="reprice_target", description="Repricing control"
        ),
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="delivery",
                amount=MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            )
        ],
    )
    assert _budget_ratio(candidate).violates_cap is False
    old = candidate.budget_allocation[0]
    for amount in ("100.8", "100.000000000000000001"):
        changed = old.model_copy(
            update={"amount": old.amount.model_copy(update={"amount": Decimal(amount)})}
        )
        # Exercise the lower-level evaluator independently of initial frame admission.
        assessment = _budget_ratio(candidate.model_copy(update={"budget_allocation": [changed]}))
        assert assessment.violates_cap
        assert assessment.ratio is not None and assessment.ratio > 1.0
        assert Decimal(assessment.headroom_amount) == Decimal("100") - Decimal(amount)


def test_budget_ratio_uses_program_budget_identity_and_ignores_unit_cost() -> None:
    from polisyos.scientist.policy_design.objectives import _budget_ratio

    candidate = PolicyCandidateSchema(
        candidate_id="scoped_budget",
        trinity_bundle=_bundle(),
        target_population=TargetPopulationSpec(
            population_id="scoped_budget_target", description="Scope control"
        ),
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="declared_allocation",
                amount=MoneyValue(amount=Decimal("50"), currency="USD", nominal_year=2026),
            )
        ],
    )
    budget_cap = candidate.trinity_bundle.problem_frame.hard_constraints[0]
    unit_cost = ConstraintSpec(
        constraint_id="unit_cost",
        constraint_type=ConstraintType.HARD,
        value=MoneyValue(amount=Decimal("50"), currency="USD", nominal_year=2026),
        operator="<=",
        notes=["budget ceiling"],
    )

    def assess(constraints: list[ConstraintSpec]):
        bundle = candidate.trinity_bundle.model_copy(
            update={
                "problem_frame": candidate.trinity_bundle.problem_frame.model_copy(
                    update={"hard_constraints": constraints}
                )
            }
        )
        return _budget_ratio(candidate.model_copy(update={"trinity_bundle": bundle}))

    shadowed_budget_id = assess([budget_cap.model_copy(update={"slot_id": "unit_cost"})])
    with_unit_cost = assess([budget_cap, unit_cost])

    assert shadowed_budget_id.status == "not_applicable"
    assert with_unit_cost.status == "established"
    assert with_unit_cost.cap_amount == "100"
    assert with_unit_cost.ratio == pytest.approx(0.5)


@pytest.mark.parametrize("precision", [28, 130])
def test_budget_admission_and_scoring_are_independent_of_decimal_context(precision: int) -> None:
    cap = Decimal("1E64")
    base_bundle = _bundle()
    cap_constraint = base_bundle.problem_frame.hard_constraints[0].model_copy(
        update={
            "value": MoneyValue(amount=cap, currency="USD", nominal_year=2026),
        }
    )
    budget_bundle = base_bundle.model_copy(
        update={
            "problem_frame": base_bundle.problem_frame.model_copy(
                update={"hard_constraints": [cap_constraint]}
            )
        }
    )

    with localcontext() as decimal_context:
        decimal_context.prec = precision
        scored_candidate = PolicyCandidateSchema(
            candidate_id="context_stable_budget",
            trinity_bundle=budget_bundle,
            target_population=TargetPopulationSpec(
                population_id="context_stable_target",
                description="Exact monetary arithmetic fixture",
            ),
            budget_allocation=[
                BudgetAllocationEntry(
                    allocation_id="large_cost",
                    amount=MoneyValue(amount=Decimal("5E63"), currency="USD", nominal_year=2026),
                ),
                BudgetAllocationEntry(
                    allocation_id="small_cost",
                    amount=MoneyValue(amount=Decimal("1E-64"), currency="USD", nominal_year=2026),
                ),
            ],
        )
        vector = ObjectiveStack().evaluate(
            PolicyEvaluationBundle(
                candidate=scored_candidate,
                simulation_metrics={"policy_value": 8.0},
                uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
            )
        )
        with localcontext() as exact_context:
            exact_context.prec = 130
            expected_allocated = Decimal("5E63") + Decimal("1E-64")
            expected_headroom = cap - expected_allocated
        assert vector.metadata["budget_allocated_amount"] == str(expected_allocated)
        assert vector.metadata["budget_headroom_amount"] == str(expected_headroom)
        assert vector.metadata["budget_ratio"] == pytest.approx(0.5)

        with pytest.raises(ValueError, match="budget allocation exceeds ProblemFrame"):
            PolicyCandidateSchema(
                candidate_id="context_stable_overrun",
                trinity_bundle=budget_bundle,
                target_population=TargetPopulationSpec(
                    population_id="context_stable_overrun_target",
                    description="One unit above a large cap",
                ),
                budget_allocation=[
                    BudgetAllocationEntry(
                        allocation_id="at_cap",
                        amount=MoneyValue(amount=cap, currency="USD", nominal_year=2026),
                    ),
                    BudgetAllocationEntry(
                        allocation_id="one_over",
                        amount=MoneyValue(
                            amount=Decimal("1E-64"), currency="USD", nominal_year=2026
                        ),
                    ),
                ],
            )


def test_budget_amount_rejects_pathological_decimal_exponent_before_arithmetic() -> None:
    with pytest.raises(ValueError, match="budget_amount_out_of_supported_bounds"):
        BudgetAllocationEntry(
            allocation_id="oversized_amount",
            amount=MoneyValue(amount=Decimal("1E65"), currency="USD", nominal_year=2026),
        )


def test_programme_period_capacity_can_separately_bound_fiscal_transfers() -> None:
    vector = _evaluate_period_budget(
        [
            _period_cost("delivery", "10", start=1, count=1),
            _period_cost(
                "benefit",
                "20",
                start=1,
                count=1,
                cost_class="cash_transfer",
                cost_category="benefit_transfer",
            ),
        ],
        [
            _period_cap("resource_week_1", "12", index=1),
            _period_cap("fiscal_week_1", "25", index=1, capacity_kind="fiscal_spend"),
        ],
    )
    assert vector.metadata["period_capacity_ratio"] == pytest.approx(30 / 25)
    assert vector.metadata["period_capacity_kind"] == "fiscal_spend"
    assert vector.metadata["period_capacity_peak_load"] == "30"
    assert vector.metadata["period_capacity_peak_limit"] == "25"
    assert vector.feasible is False


def test_three_costs_must_fit_both_the_selected_week_and_the_year(tmp_path: Path) -> None:
    """Reopen the same three commitments under a shared weekly and annual ceiling."""
    store = FileSystemCAS(tmp_path / "plans")
    bundle = _bundle()
    annual = bundle.problem_frame.hard_constraints[0].model_copy(
        update={"value": MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026)}
    )
    frame = bundle.problem_frame.model_copy(update={"hard_constraints": [annual]})
    bundle = bundle.model_copy(update={"problem_frame": frame})
    capacities = [_period_cap(f"week_{i}", "84", index=i) for i in range(4)]
    # A spare allocation for another party must not cover the Treasury peak.
    capacities.append(_period_cap("district_week", "84", index=0, party_ref="district"))

    def evaluate(
        amounts: tuple[str, str, str], starts: tuple[int, int, int]
    ) -> PolicyEvaluationVector:
        candidate = PolicyCandidateSchema(
            schema_version="1.1",
            candidate_id="shared_weekly_cap",
            trinity_bundle=bundle,
            target_population=TargetPopulationSpec(
                population_id="three_groups", description="Three delivery commitments"
            ),
            budget_allocation=[
                _period_cost(f"group_{i}", amount, start=period, count=1)
                for i, (amount, period) in enumerate(zip(amounts, starts, strict=True))
            ],
            period_capacity_schedule=capacities,
        )
        ref = persist_policy_candidate_schema(store, candidate)
        restored = load_policy_candidate_schema(
            FileSystemCAS.open_existing_read_only(store.root), ref
        )
        assert restored.candidate_hash() == candidate.candidate_hash()
        return ObjectiveStack().evaluate(
            PolicyEvaluationBundle(
                candidate=restored,
                simulation_metrics={"policy_value": 8.0},
                uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
            )
        )

    simultaneous = (0, 0, 0)
    assert evaluate(("28", "28", "28"), simultaneous).feasible
    amounts = ("28", "28", "28.000000000000000001")
    overloaded = evaluate(amounts, simultaneous)
    shifted = evaluate(amounts, (0, 0, 1))
    assert overloaded.metadata["budget_ratio"] == shifted.metadata["budget_ratio"]
    assert overloaded.metadata["period_capacity_peak_load"] == "84.000000000000000001"
    assert not overloaded.feasible and shifted.feasible
    assert "program_period_capacity_constraint" in overloaded.blocking_reasons

    # Three individually valid weeks can still violate the annual constraint.
    assert evaluate(("84", "84", "82"), (0, 1, 2)).feasible
    with pytest.raises(
        ValueError, match=r"budget allocation exceeds ProblemFrame budget envelope: 252 > 250"
    ):
        evaluate(("84", "84", "84"), (0, 1, 2))


def test_overlapping_recurring_costs_can_exceed_weekly_capacity_without_exceeding_total_cap() -> (
    None
):
    vector = _evaluate_period_budget(
        [
            _period_cost("course_delivery", "20", start=0, count=2),
            _period_cost("staff_time", "25", start=1, count=1),
        ],
        [
            _period_cap("week_0", "40", index=0),
            _period_cap("week_1", "40", index=1),
        ],
    )

    assert vector.metadata["budget_ratio"] == pytest.approx(0.65)
    assert vector.metadata["period_capacity_ratio"] == pytest.approx(45 / 40)
    assert (
        vector.hard_constraints["program_period_capacity_constraint"].status
        is ConstraintStatus.VIOLATED
    )
    assert "program_period_capacity_constraint" in vector.blocking_reasons
    assert vector.feasible is False


def test_shifting_same_recurring_cost_away_from_a_capacity_deficit_changes_feasibility() -> None:
    allocations = [_period_cost("weekly_delivery", "30", start=0, count=3)]
    capacities = [
        _period_cap("week_0", "40", index=0),
        _period_cap("week_1", "20", index=1),
        _period_cap("week_2", "40", index=2),
        _period_cap("week_3", "40", index=3),
        _period_cap("week_4", "40", index=4),
    ]
    constrained = _evaluate_period_budget(allocations, capacities)
    shifted = _evaluate_period_budget(
        [_period_cost("weekly_delivery", "30", start=2, count=3)], capacities
    )

    assert constrained.metadata["budget_ratio"] == shifted.metadata["budget_ratio"]
    assert constrained.feasible is False
    assert constrained.metadata["period_capacity_peak"] == 1
    assert constrained.metadata["period_capacity_ratio"] == pytest.approx(1.5)
    assert shifted.feasible is True
    assert shifted.metadata["period_capacity_ratio"] == pytest.approx(0.75)


@pytest.mark.parametrize(
    ("unit", "currency", "year", "reason"),
    [
        ("month", "USD", 2026, "period_capacity_unit_mismatch"),
        ("week", "EUR", 2026, "period_capacity_dimension_mismatch"),
        ("week", "USD", 2025, "period_capacity_dimension_mismatch"),
        ("week", "XXX", 2026, "period_capacity_dimension_not_established"),
        ("week", "USD", None, "period_capacity_dimension_not_established"),
    ],
)
def test_period_capacity_requires_matching_unit_currency_and_price_year(
    unit: str, currency: str, year: int, reason: str
) -> None:
    vector = _evaluate_period_budget(
        [_period_cost("weekly_delivery", "10", start=2, count=1)],
        [_period_cap("capacity", "20", index=2, unit=unit, currency=currency, year=year)],
    )

    assert vector.feasible is False
    assert vector.metadata["period_capacity_status"] == "not_established"
    assert vector.metadata["period_capacity_reason"] == reason
    assert vector.metadata["period_capacity_ratio"] is None
    assert "period_capacity_assessment_not_established" in vector.blocking_reasons


def test_period_capacity_refuses_missing_cost_timing_and_overlapping_capacity_records() -> None:
    with pytest.raises(ValueError, match="period fields require period_unit"):
        BudgetAllocationEntry(
            allocation_id="untimed_period",
            amount=MoneyValue(amount=Decimal("10"), currency="USD", nominal_year=2026),
            period_start=1,
            period_count=2,
        )
    with pytest.raises(ValueError, match="capacity keys must be unique"):
        _evaluate_period_budget(
            [_period_cost("weekly_delivery", "10", start=0, count=1)],
            [
                _period_cap("first_capacity", "20", index=0),
                _period_cap("duplicate_capacity", "25", index=0),
            ],
        )
    vector = _evaluate_period_budget(
        [
            BudgetAllocationEntry(
                allocation_id="untimed_resource",
                amount=MoneyValue(amount=Decimal("10"), currency="USD", nominal_year=2026),
            )
        ],
        [_period_cap("week_0", "20", index=0)],
    )
    assert vector.metadata["period_capacity_status"] == "not_established"
    assert vector.metadata["period_capacity_reason"] == "periodized_allocation_missing"
    assert vector.feasible is False


def test_objective_stack_extracts_blockers_from_uncertainty_and_equity() -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="candidate_a")
    stack = ObjectiveStack(max_statistical_uncertainty=0.5)
    vector = stack.evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={"policy_value": 8.0, "employment_rate": 0.8},
            distributional_report=_distributional_report(gini_delta=0.05),
            causal_effect_report=_causal_effect_report(),
            cross_graph_profile=_cross_graph_profile(transport_status=TransportStatus.UNSUPPORTED),
            uncertainty_envelope=_uncertainty(statistical=0.51, transport=0.6),
        )
    )

    assert vector.feasible is False
    assert "statistical_constraint" in vector.blocking_reasons
    assert "equity_constraint" in vector.blocking_reasons
    assert "transport_constraint" in vector.blocking_reasons
    assert vector.secondary["evidence_depth"].value >= 0.0


def test_objective_stack_excludes_a_transport_norm_interval_from_policy_uncertainty(
    tmp_path: Path,
) -> None:
    report = KernelTransportEstimator.pure_step(
        {
            "outcome": [0.0, 0.0, 2.0, 2.0],
            "treatment": [0, 0, 1, 1],
            "covariates": [[-1.0], [1.0], [-1.0], [1.0]],
            "target_covariates": [[1.0]],
        },
        {
            "kernel_spec": {
                "estimand_hash": "objective-transport",
                "template": "transport_cme",
                "target_representation": "mean_embedding",
                "variable_roles": {"treatment": ("treatment",), "outcome": ("outcome",)},
                "output_kernel": {"name": "rbf"},
            }
        },
    )["report"]
    assert report.status is EstimationStatus.SUCCESS
    point = report.point_estimate
    assert point is not None and point > 0.0
    assert report.confidence_interval == (point, point)
    report.refutation_results.append(
        RefutationResult(
            test_type=RefutationTestType.DATA_SUBSET,
            original_estimate=point,
            refuted_estimate=point,
            passed=True,
            p_value=1.0,
            effect_ratio=1.0,
            details={
                "rule": "refuter_target.v2",
                "effect_tolerance": 0.0,
                "p_value_threshold": 0.05,
                "reference_effect": point,
            },
        )
    )

    stack = ObjectiveStack()
    fallback = stack.evaluate(PolicyEvaluationBundle(causal_effect_report=report))
    assert fallback.hard_constraints["statistical_constraint"].status is ConstraintStatus.VIOLATED
    assert fallback.hard_constraints["transport_constraint"].status is ConstraintStatus.VIOLATED
    assert fallback.secondary["robustness"].value == 1.0

    envelope = report.to_uncertainty_envelope()
    assert envelope is not None
    without_method = envelope.model_copy(
        update={
            "metadata": {
                key: value for key, value in envelope.metadata.items() if key != "causal_method"
            }
        }
    )
    for report_interval in (envelope, without_method):
        persisted = stack.evaluate(
            PolicyEvaluationBundle(
                causal_effect_report=report,
                uncertainty_envelope=_persisted_search_uncertainty(tmp_path, report_interval),
            )
        )
        assert (
            persisted.hard_constraints["statistical_constraint"].status is ConstraintStatus.VIOLATED
        )
        assert (
            persisted.hard_constraints["transport_constraint"].status is ConstraintStatus.VIOLATED
        )
        assert persisted.secondary["robustness"].value == 1.0

    independent = IRUncertaintyEnvelope(
        point_estimate=2.0, confidence_interval=(1.8, 2.2), source=UncertaintySource.MANUAL
    )
    supplied = stack.evaluate(
        PolicyEvaluationBundle(
            causal_effect_report=report,
            uncertainty_envelope=_persisted_search_uncertainty(tmp_path, independent),
        )
    )
    assert supplied.hard_constraints["statistical_constraint"].value == pytest.approx(0.2)
    assert supplied.hard_constraints["transport_constraint"].value == pytest.approx(0.2)


def test_objective_stack_uses_a_signed_did_interval_for_policy_uncertainty(tmp_path: Path) -> None:
    panel = np.zeros((8, 10), dtype=float)
    panel[:, 5:] = 3.0
    panel[:3, 5:] -= np.array([[2.0], [2.1], [1.9]])
    report = StandardDifferenceInDifferences.pure_step(
        {"outcome": panel, "treatment": [1, 1, 1, 0, 0, 0, 0, 0], "time_treatment": 5}, {}
    )["report"]
    assert report.status is EstimationStatus.SUCCESS
    assert report.point_estimate == pytest.approx(-2.0)
    assert report.confidence_interval is not None
    low, high = report.confidence_interval
    expected_uncertainty = (high - low) / 2.0
    assert 0.0 < expected_uncertainty < 0.4

    envelope = report.to_uncertainty_envelope()
    assert envelope is not None
    persisted = _persisted_search_uncertainty(tmp_path, envelope)
    for uncertainty in (None, persisted):
        vector = ObjectiveStack().evaluate(
            PolicyEvaluationBundle(causal_effect_report=report, uncertainty_envelope=uncertainty)
        )
        statistical = vector.hard_constraints["statistical_constraint"]
        assert statistical.value == pytest.approx(expected_uncertainty)
        assert statistical.status is ConstraintStatus.FEASIBLE

    failed_report = report.model_copy(update={"status": EstimationStatus.ASSUMPTION_FAILED})
    failure_envelope = failed_report.to_uncertainty_envelope()
    assert failure_envelope is not None
    failed = _persisted_search_uncertainty(tmp_path, failure_envelope)
    assert failed.uncertainties[UncertaintyType.STATISTICAL].quantification_method == "not_assessed"


def test_objective_stack_uses_ambiguity_certificate_for_budget_equity_and_robustness() -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="candidate_a")
    certificate = AmbiguityCertificate(
        ambiguity_set_type="moment_mean_cov_support",
        confidence_level=0.95,
        overall_status="warn",
        per_constraint=(
            ConstraintCertificate(
                name="budget",
                constraint_class="budget",
                formulation="dr_chance_scalar_moment",
                exactness="conservative_exact_for_scalarized_moments",
                worst_case_bound=97.0,
                threshold=100.0,
                slack=3.0,
                solver_family="SOCP",
                epsilon=0.05,
                violation_probability_bound=0.031,
            ),
            ConstraintCertificate(
                name="equity_low_vs_high",
                constraint_class="equity",
                formulation="dr_chance_scalar_moment",
                exactness="conservative_exact_for_scalarized_moments",
                worst_case_bound=-0.01,
                threshold=0.0,
                slack=0.01,
                solver_family="SOCP",
                epsilon=0.05,
                violation_probability_bound=0.046,
            ),
        ),
        price_of_ambiguity=4.2,
    )

    stack = ObjectiveStack(max_statistical_uncertainty=0.5)
    vector = stack.evaluate(
        PolicyEvaluationBundle(
            candidate=candidate,
            simulation_metrics={"policy_value": 11.0, "employment_rate": 0.91},
            distributional_report=_distributional_report(gini_delta=0.01),
            causal_effect_report=_causal_effect_report(),
            cross_graph_profile=_cross_graph_profile(),
            uncertainty_envelope=_uncertainty(statistical=0.2, transport=0.2),
            ambiguity_certificate=certificate,
        )
    )

    assert vector.hard_constraints["policy_budget_constraint"].source == "ambiguity_certificate"
    assert (
        vector.hard_constraints["policy_budget_constraint"].status == ConstraintStatus.NEAR_BINDING
    )
    assert vector.hard_constraints["equity_constraint"].source == "ambiguity_certificate"
    assert vector.hard_constraints["equity_constraint"].status == ConstraintStatus.NEAR_BINDING
    assert (
        vector.hard_constraints["statistical_constraint"].source
        == "uncertainty_envelope+ambiguity_certificate"
    )
    assert vector.secondary["robustness"].source == "causal_effect_report+ambiguity_certificate"
    assert vector.metadata["ambiguity_certificate_status"] == "warn"


def test_policy_runtime_propagates_ambiguity_certificate_into_outputs() -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="candidate_a")
    certificate = AmbiguityCertificate(
        ambiguity_set_type="moment_mean_cov_support",
        confidence_level=0.95,
        overall_status="pass",
        per_constraint=(
            ConstraintCertificate(
                name="budget",
                constraint_class="budget",
                formulation="dr_chance_scalar_moment",
                exactness="conservative_exact_for_scalarized_moments",
                worst_case_bound=92.0,
                threshold=100.0,
                slack=8.0,
                solver_family="SOCP",
                epsilon=0.05,
                violation_probability_bound=0.02,
            ),
        ),
    )

    artifact = SyntheticPolicyEvaluationBackend().evaluate(
        candidate,
        fidelity="selection",
        simulation_metrics={"policy_value": 9.0, "employment_rate": 0.84},
        uncertainty=_uncertainty(statistical=0.2, transport=0.2),
        distributional_report=None,
        causal_effect_report=None,
        cross_graph_profile=None,
        governance_report=None,
        ambiguity_certificate=certificate,
    )

    assert "ambiguity_certificate" in artifact.provenance.source_components
    assert artifact.simulation_results["ambiguity_certificate"]["overall_status"] == "pass"
    assert artifact.evaluation_vector.metadata["ambiguity_certificate_status"] == "pass"
    assert (
        artifact.evaluation_vector.hard_constraints["policy_budget_constraint"].source
        == "ambiguity_certificate"
    )
    assert artifact.provenance.promotable_source is False
    assert artifact.provenance.degradation_mode == "research_only"
