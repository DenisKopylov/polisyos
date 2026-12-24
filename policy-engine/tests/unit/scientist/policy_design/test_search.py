from __future__ import annotations

import pickle
from decimal import Decimal

from polisyos.ir.kernel.values import MoneyValue
from polisyos.scientist.methods.search.contracts import (
    SearchIteration,
    SearchResult,
    SearchStatus,
)
from polisyos.scientist.methods.search.objective import (
    BudgetDeficitObjective,
    ObjectiveScoreStatus,
)
from polisyos.scientist.policy_design.schema import BudgetPeriodCapacity
from polisyos.scientist.policy_design.search import (
    HierarchicalSearchResult,
    HierarchicalSearchState,
    StructureCandidate,
    _canonicalize_structure_candidates,
    policy_evaluation_basis_fingerprint,
    policy_program_fingerprint,
)

from .test_phase_b_output import _candidate


def test_policy_evaluation_basis_binds_period_capacity_schedule() -> None:
    candidate = _candidate().model_copy(
        update={
            "schema_version": "1.1",
            "period_capacity_schedule": [
                BudgetPeriodCapacity(
                    capacity_id="week_capacity",
                    period_unit="week",
                    period_index=0,
                    amount=MoneyValue(amount=Decimal("20"), currency="USD", nominal_year=2026),
                )
            ],
        }
    )
    changed_capacity = candidate.model_copy(
        update={
            "period_capacity_schedule": [
                candidate.period_capacity_schedule[0].model_copy(
                    update={
                        "amount": MoneyValue(
                            amount=Decimal("10"), currency="USD", nominal_year=2026
                        )
                    }
                )
            ]
        }
    )
    assert policy_program_fingerprint(candidate) == policy_program_fingerprint(changed_capacity)
    assert policy_evaluation_basis_fingerprint(candidate) != policy_evaluation_basis_fingerprint(
        changed_capacity
    )


def test_hierarchical_search_models_resolve_nested_projection_contracts() -> None:
    fixture_unit = "fixture-budget-unit"
    objective = BudgetDeficitObjective(expected_unit=fixture_unit).evaluate(
        {
            "budget_deficit": 0.25,
            "metric_units": {"budget_deficit": fixture_unit},
        }
    )
    assessment = objective.score_assessment
    assert assessment is not None
    assert assessment.status is ObjectiveScoreStatus.AVAILABLE
    assert assessment.value is not None

    iteration = SearchIteration(
        iteration=1,
        candidate={"candidate_id": "candidate-search-annotations"},
        objective_value=assessment.value,
        objective_details=[objective],
        is_promising=True,
        stage_a_passed=True,
        stage_b_result={},
        duration_seconds=0.01,
        score_status=assessment.status,
        score_assessment=assessment,
    )
    search_result = SearchResult(
        search_id="search-with-typed-history",
        status=SearchStatus.STOPPED,
        best_candidate={"candidate_id": "candidate-search-annotations"},
        best_objective=assessment.value,
        iterations_completed=1,
        history=[iteration],
        stopping_reason="test",
        total_duration_seconds=0.01,
        stage_a_evaluations=1,
        stage_b_evaluations=1,
    )

    state = HierarchicalSearchState(parameter_search_results={"candidate": search_result})
    result = HierarchicalSearchResult(state=state)

    assert result.state.parameter_search_results["candidate"] is search_result
    assert result.pareto_projection is None
    HierarchicalSearchResult.model_json_schema()

    wire = result.model_dump(mode="json")
    restored = HierarchicalSearchResult.model_validate(wire)
    restored_search_result = restored.state.parameter_search_results["candidate"]
    restored_iteration = restored_search_result.history[0]
    assert isinstance(restored_iteration, SearchIteration)
    assert restored_iteration.objective_details == [objective]
    assert restored_iteration.score_assessment == assessment
    assert pickle.loads(pickle.dumps(iteration)) == iteration  # noqa: S301
    assert pickle.loads(pickle.dumps(search_result)) == search_result  # noqa: S301


def test_program_identity_is_separate_from_full_candidate_and_world_basis() -> None:
    candidate = _candidate()
    policy = candidate.trinity_bundle.policy_spec.model_copy(update={"policy_id": "policy_renamed"})
    renamed = candidate.model_copy(
        update={
            "candidate_id": "candidate_renamed",
            "trinity_bundle": candidate.trinity_bundle.model_copy(update={"policy_spec": policy}),
        }
    )
    model_spec = candidate.trinity_bundle.model_spec.model_copy(update={"model_id": "model_other"})
    other_world = candidate.model_copy(
        update={
            "trinity_bundle": candidate.trinity_bundle.model_copy(update={"model_spec": model_spec})
        }
    )
    other_target = candidate.model_copy(
        update={
            "target_population": candidate.target_population.model_copy(
                update={"description": "A materially different eligible population."}
            )
        }
    )

    assert candidate.candidate_hash() != renamed.candidate_hash()
    assert policy_program_fingerprint(candidate) == policy_program_fingerprint(renamed)
    assert policy_evaluation_basis_fingerprint(candidate) == policy_evaluation_basis_fingerprint(
        renamed
    )
    assert policy_program_fingerprint(candidate) == policy_program_fingerprint(other_world)
    assert policy_evaluation_basis_fingerprint(candidate) != policy_evaluation_basis_fingerprint(
        other_world
    )
    assert policy_program_fingerprint(candidate) != policy_program_fingerprint(other_target)

    structures = _canonicalize_structure_candidates(
        [
            StructureCandidate(
                structure_id="base",
                candidate=candidate,
                candidate_hash=candidate.candidate_hash(),
                policy_family="family",
                source="test",
            ),
            StructureCandidate(
                structure_id="alias",
                candidate=renamed,
                candidate_hash=renamed.candidate_hash(),
                policy_family="family",
                source="test",
            ),
            StructureCandidate(
                structure_id="other_world",
                candidate=other_world,
                candidate_hash=other_world.candidate_hash(),
                policy_family="family",
                source="test",
            ),
        ],
        max_candidates=3,
    )
    assert len(structures) == 2
    assert structures[0].equivalent_candidate_ids == ("candidate_renamed",)
