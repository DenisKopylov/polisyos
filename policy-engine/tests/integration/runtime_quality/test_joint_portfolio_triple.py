"""Distinguish one joint native outcome from all singleton and pair outcomes."""

from __future__ import annotations

import asyncio
from itertools import combinations
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import load_core_json_artifact
from polisyos.ir.governance import PolicySpec, SelectorAll, SelectorPredicate
from polisyos.ir.loading.portfolio import (
    PolicyPortfolio,
    PortfolioResourceCapacity,
    PortfolioResourceDemand,
    PortfolioResourceDimension,
    PortfolioResourcePlan,
    PortfolioResourcePool,
)
from polisyos.ir.model_layer import SelectorOperator
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanism,
    _compose_policy_sequence,
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    JointPortfolioComparisonRequest,
    JointSubsetSelection,
    execute_design_search_portfolio,
    execute_joint_portfolio_comparison,
    persist_candidate_policy_portfolio,
    read_joint_portfolio_comparison,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import FiniteProgramAxis, FiniteProgramBudget
from tests._helpers.candidate_mechanism_registry import (
    build_candidate_mechanism_case,
    district_funding_action,
    district_funding_policy,
)
from tests._helpers.design_search_portfolio import (
    ACCESS,
    BURDEN,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def test_three_step_effect_differs_from_every_pair_and_replays(tmp_path: Path) -> None:
    case = build_candidate_mechanism_case(
        tmp_path,
        incomes=(8.0, 16.0),
        additional_objectives=(
            {
                "objective_id": "burden",
                "description": "Limit burden.",
                "metric_id": BURDEN,
                "direction": "minimize",
            },
        ),
    )
    store = case.store
    baseline = read_temporal_policy_baseline(store, case.request.baseline_ref, trust=case.trust)
    world_ref = baseline.request.world_ref
    world = load_world_model_record(store, world_ref)
    views = world_model_artifact_views(world)
    model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))

    def action(identifier: str, rate: str, minimum: int | None):
        result = district_funding_action(identifier, rate=rate)
        if minimum is None:
            return result
        return result.model_copy(
            update={
                "target": SelectorAll(
                    clauses=[
                        result.target,
                        SelectorPredicate(
                            field="income", operator=SelectorOperator.GREATER_EQUAL, value=minimum
                        ),
                    ]
                )
            }
        )

    original = (
        district_funding_policy("policy_a", action("a", ".125", None)),
        district_funding_policy("policy_b", action("b", ".25", 9)),
        district_funding_policy("policy_c", action("c", ".1", 11)),
    )
    refs = tuple(case.persist_grammar(item) for item in original)
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            case.request.model_copy(update={"grammar_refs": refs}),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=case.trust)
    atomic = {candidate.policy.policy_id: candidate for candidate in registry.candidates}
    assert set(atomic) == {"policy_a", "policy_b", "policy_c"}
    ids = ("policy_a", "policy_b", "policy_c")
    subsets = [*combinations(ids, 2), ids]
    composed = {
        subset: _compose_policy_sequence(tuple(atomic[item] for item in subset))
        for subset in subsets
    }
    all_refs = (*refs, *(case.persist_grammar(policy) for policy in composed.values()))
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            case.request.model_copy(update={"grammar_refs": all_refs}),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=case.trust)
    by_policy = {candidate.policy.policy_id: candidate for candidate in registry.candidates}
    assert len(registry.candidates) == 7

    definitions = {
        metric: _measurement(store, metric, baseline.measurement_version)
        for metric in (ACCESS, BURDEN, FLOOR)
    }
    decision_ref = _decision(case, definitions, scenario_worlds=(world_ref,))
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = tuple(
        DesignSearchMetric(
            metric_id=metric,
            definition_ref=definitions[metric],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=positions,
            threshold=threshold,
        )
        for metric, positions, threshold in (
            (ACCESS, (), 11.5),
            (BURDEN, (0,), 10.8),
            (FLOOR, (0,), 9.6),
        )
    )
    request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=world_ref,
        decision_ref=decision_ref,
        model_worlds={"controlled": world_ref},
        axes=(
            FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),
            FiniteProgramAxis(metric_id=BURDEN, unit="ratio", direction="minimize"),
        ),
        metrics=metrics,
        programs=tuple(
            DesignSearchProgram(
                candidate_id=item.candidate_id,
                compile_reports={"controlled": _compile_program(case, item.policy, views, model)},
            )
            for item in registry.candidates
        ),
        budget=FiniteProgramBudget(joint_trials=7, work_units=7),
    )
    search_ref = execute_design_search_portfolio(store, request, trust=case.trust)

    dimension = PortfolioResourceDimension(kind="quantity", unit="places")
    pool = PortfolioResourcePool(
        resource_ref="counter",
        owner_ref="district",
        resource_kind="renewable",
        dimension=dimension,
        period_unit="month",
        period_origin_ref="2026-02",
        capacities=[PortfolioResourceCapacity(period_index=0, amount="100")],
    )
    plan = PortfolioResourcePlan(
        covered_policy_ids=list(ids),
        pools=[pool],
        demands=[
            PortfolioResourceDemand(
                demand_id=f"demand-{identifier}",
                policy_id=identifier,
                resource_ref="counter",
                owner_ref="district",
                dimension=dimension,
                period_unit="month",
                period_origin_ref="2026-02",
                period_start=0,
                period_count=1,
                amount_per_period="40",
            )
            for identifier in ids
        ],
    )
    portfolio = PolicyPortfolio(
        portfolio_id="three_programs",
        policies=[by_policy[item].policy for item in ids],
        resource_plan=plan,
    )
    assert all(
        portfolio.assess_combination(set(pair)).status == "valid" for pair in combinations(ids, 2)
    )
    assert portfolio.assess_combination(set(ids)).resources.shortage == 20
    portfolio_ref = persist_candidate_policy_portfolio(store, portfolio)
    selections = (
        *(
            JointSubsetSelection(policy_ids=(item,), candidate_id=by_policy[item].candidate_id)
            for item in ids
        ),
        *(
            JointSubsetSelection(
                policy_ids=pair, candidate_id=by_policy[composed[pair].policy_id].candidate_id
            )
            for pair in combinations(ids, 2)
        ),
    )
    comparison_request = JointPortfolioComparisonRequest(
        portfolio_ref=portfolio_ref,
        search_ref=search_ref,
        ordered_policy_ids=ids,
        joint_candidate_id=by_policy[composed[ids].policy_id].candidate_id,
        subset_candidates=selections,
        metric_id=ACCESS,
    )
    result_ref = execute_joint_portfolio_comparison(store, comparison_request, trust=case.trust)
    result = read_joint_portfolio_comparison(store, result_ref, trust=case.trust)
    result_model = result.model_comparisons["controlled"]
    assert result.resource_status == "exceeded" and result.resource_shortage == 20
    assert result_model.status == "compared"
    assert (result_model.baseline, result_model.pairwise_prediction, result_model.joint_value) == (
        0.5,
        0.5,
        1.0,
    )
    assert result_model.joint_residual == 0.5

    partial_request = comparison_request.model_copy(update={"subset_candidates": selections[:-1]})
    partial_ref = execute_joint_portfolio_comparison(store, partial_request, trust=case.trust)
    partial = read_joint_portfolio_comparison(
        store, partial_ref, trust=case.trust
    ).model_comparisons["controlled"]
    assert partial.status == "partial" and partial.pairwise_prediction is None
    assert "pairwise_native_results_incomplete" in partial.limitations


def test_registry_produces_21_singletons_all_pairs_and_joint_candidate(tmp_path: Path) -> None:
    """Prove the real N4 producer admits the full 232-program comparison basis."""
    case = build_candidate_mechanism_case(tmp_path, incomes=(8.0, 16.0))
    policies = tuple(
        district_funding_policy(
            f"policy_{index:02}",
            district_funding_action(f"action_{index:02}", rate=f".{index + 1:03}"),
        )
        for index in range(21)
    )
    refs = tuple(case.persist_grammar(policy) for policy in policies)
    base_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            case.store,
            case.request.model_copy(update={"grammar_refs": refs}),
            trust=case.trust,
        )
    )
    base = read_candidate_mechanism_registry(case.store, base_ref, trust=case.trust)
    atomics = {
        candidate.policy.policy_id: candidate
        for candidate in base.candidates
        if len(candidate.policy.interventions) == 1 and candidate.policy.interventions[0].enabled
    }
    ids = tuple(policy.policy_id for policy in policies)
    assert set(atomics) == set(ids)
    joint_policy = _compose_policy_sequence(tuple(atomics[item] for item in ids))
    joint_ref = case.persist_grammar(joint_policy)
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            case.store,
            case.request.model_copy(
                update={"grammar_refs": (*refs, joint_ref), "composition_depth": 2}
            ),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)

    def selected_policy(policy: PolicySpec) -> CandidateMechanism:
        matches = [candidate for candidate in registry.candidates if candidate.policy == policy]
        assert len(matches) == 1
        return matches[0]

    singleton_candidates = tuple(selected_policy(atomics[item].policy) for item in ids)
    pair_candidates = tuple(
        selected_policy(_compose_policy_sequence((atomics[left], atomics[right])))
        for left, right in combinations(ids, 2)
    )
    joint_candidate = selected_policy(joint_policy)
    assert len(singleton_candidates) == 21
    assert len(pair_candidates) == 210
    assert (
        len(
            {
                item.candidate_id
                for item in (*singleton_candidates, *pair_candidates, joint_candidate)
            }
        )
        == 232
    )
