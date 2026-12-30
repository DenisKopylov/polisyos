from __future__ import annotations

from itertools import permutations
from math import perm
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.scientist.methods.search import finite_programs as owner
from polisyos.scientist.methods.search.finite_programs import (
    FiniteProgramAxis,
    FiniteProgramBudget,
    FiniteProgramCandidate,
    FiniteProgramOutcome,
    FiniteProgramTrial,
    finite_program_schedule,
    frontier_for_trials,
    run_finite_program_search,
)

if TYPE_CHECKING:
    from pathlib import Path


def _ref(index: int) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=f"sha256:{index:064x}",
        kind="scientist.search.finite_program_fixture",
        media_type="application/json",
        manifest_profile_sha256=f"sha256:{index + 1000:064x}",
    )


def _trial(
    candidate_id: str,
    index: int,
    model_values: dict[str, dict[str, float]],
    *,
    status: str = "feasible",
    reasons: tuple[str, ...] = (),
) -> FiniteProgramTrial:
    return FiniteProgramTrial(
        candidate_id=candidate_id,
        mechanism_id=f"mechanism:{candidate_id}",
        cheap_score=None,
        protected_exposures=(),
        status=status,
        reasons=reasons,
        joint_result_ref=_ref(index) if status in {"feasible", "infeasible"} else None,
        model_values=model_values,
        work_units=1 if status in {"feasible", "infeasible"} else 0,
    )


def _axes() -> tuple[FiniteProgramAxis, ...]:
    return (
        FiniteProgramAxis(metric_id="coverage", unit="households", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="USD", direction="minimize"),
        FiniteProgramAxis(metric_id="harm", unit="share", direction="minimize"),
    )


def _independent_oracle(
    axes: tuple[FiniteProgramAxis, ...],
    model_ids: tuple[str, ...],
    trials: tuple[FiniteProgramTrial, ...],
) -> tuple[set[str], dict[str, set[str]]]:
    points = {row.candidate_id: row for row in trials if row.status == "feasible"}

    def dominates(left_id: str, right_id: str) -> bool:
        strictly_better = False
        for model_id in model_ids:
            for axis in axes:
                left = points[left_id].model_values[model_id][axis.metric_id]
                right = points[right_id].model_values[model_id][axis.metric_id]
                if axis.direction == "maximize":
                    if left < right:
                        return False
                    strictly_better |= left > right
                else:
                    if left > right:
                        return False
                    strictly_better |= left < right
        return strictly_better

    dominated = {
        candidate_id: {
            other_id
            for other_id in points
            if other_id != candidate_id and dominates(other_id, candidate_id)
        }
        for candidate_id in points
    }
    return (
        {candidate_id for candidate_id, owners in dominated.items() if not owners},
        {candidate_id: owners for candidate_id, owners in dominated.items() if owners},
    )


def test_frontier_matches_independent_pairwise_oracle_for_42_candidates_and_two_worlds() -> None:
    axes = _axes()
    model_ids = ("baseline", "shifted")
    trials = tuple(
        _trial(
            f"candidate-{index:02d}",
            index + 1,
            {
                model_id: {
                    "coverage": float((index * 7 + world_index * 9) % 29),
                    "cost": float((index * 11 + world_index * 5) % 37),
                    "harm": float((index * 13 + world_index * 3) % 17),
                }
                for world_index, model_id in enumerate(model_ids)
            },
        )
        for index in range(42)
    )
    expected_frontier, expected_dominated = _independent_oracle(axes, model_ids, trials)

    frontier, dominated = frontier_for_trials(axes, model_ids, trials)
    shuffled_frontier, shuffled_dominated = frontier_for_trials(axes, model_ids, trials[::-1])

    assert set(frontier) == expected_frontier
    assert {key: set(value) for key, value in dominated.items()} == expected_dominated
    assert set(shuffled_frontier) == expected_frontier
    assert {key: set(value) for key, value in shuffled_dominated.items()} == expected_dominated


def test_frontier_shares_identical_comparisons_and_keeps_distinct_witnesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    axes = _axes()
    models = ("today", "shift")
    # Six incomparable outcome vectors, their six dominated counterparts and
    # five distinct programs per vector, interleaved in candidate order.
    trials = tuple(
        _trial(
            f"program:{copy}:{inferior}:{tradeoff}",
            index + 1,
            {
                model: {
                    "coverage": float(12 + tradeoff - 2 * inferior - shift),
                    "cost": float(1 + tradeoff + 4 * inferior + shift),
                    "harm": float(4 + inferior),
                }
                for shift, model in enumerate(models)
            },
        )
        for index, (copy, inferior, tradeoff) in enumerate(
            (copy, inferior, tradeoff)
            for copy in range(5)
            for inferior in range(2)
            for tradeoff in range(6)
        )
    )
    unseen = _trial("unseen", 999, {}, status="open", reasons=("joint_trial_limit",))
    expected_frontier, expected_dominated = _independent_oracle(axes, models, (*trials, unseen))
    assert len(expected_frontier) == 30
    ordered_ids = tuple(trial.candidate_id for trial in trials)
    actual_dominates = owner.dominates
    comparisons = 0

    def count_comparison(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
        nonlocal comparisons
        comparisons += 1
        return actual_dominates(left, right)

    monkeypatch.setattr(owner, "dominates", count_comparison)
    frontier, dominated = frontier_for_trials(axes, models, (*trials, unseen))
    assert frontier == tuple(key for key in ordered_ids if key in expected_frontier)
    assert dominated == {
        key: tuple(item for item in ordered_ids if item in candidates)
        for key, candidates in expected_dominated.items()
    }
    assert comparisons <= perm(12, 2)
    assert "unseen" not in dominated

    # Removing one high-coverage program leaves its equally valued siblings
    # as independent candidates and witnesses.
    last = "program:4:0:5"
    dropped = tuple(trial for trial in trials if trial.candidate_id != last)
    after_front, after_dominated = frontier_for_trials(axes, models, dropped)
    assert after_front == tuple(key for key in frontier if key != last)
    assert after_dominated == {
        key: tuple(item for item in from_all if item != last) for key, from_all in dominated.items()
    }


def test_unknown_cost_stays_open_until_measurement_changes_the_frontier() -> None:
    axes = (
        FiniteProgramAxis(metric_id="benefit", unit="points", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="USD", direction="minimize"),
    )
    strong = _trial("strong", 1, {"world": {"benefit": 0.8, "cost": 7.0}})
    unknown = _trial(
        "unknown-cost",
        2,
        {"world": {"benefit": 0.35}},
        status="open",
        reasons=("cost_not_measured",),
    )

    frontier, dominated = frontier_for_trials(axes, ("world",), (strong, unknown))
    assert frontier == ("strong",)
    assert dominated == {}
    assert unknown.status == "open" and unknown.reasons == ("cost_not_measured",)

    measured_low = _trial("unknown-cost", 3, {"world": {"benefit": 0.35, "cost": 1.0}})
    low_frontier, low_dominated = frontier_for_trials(axes, ("world",), (strong, measured_low))
    assert set(low_frontier) == {"strong", "unknown-cost"}
    assert low_dominated == {}

    measured_high = _trial("unknown-cost", 4, {"world": {"benefit": 0.35, "cost": 9.0}})
    high_frontier, high_dominated = frontier_for_trials(axes, ("world",), (strong, measured_high))
    assert high_frontier == ("strong",)
    assert high_dominated == {"unknown-cost": ("strong",)}


def test_world_specific_values_are_compared_without_averaging_or_world_weights() -> None:
    axes = (
        FiniteProgramAxis(metric_id="coverage", unit="people", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="USD", direction="minimize"),
    )
    first = _trial(
        "first",
        1,
        {"world-a": {"coverage": 10.0, "cost": 10.0}, "world-b": {"coverage": 0.0, "cost": 0.0}},
    )
    second = _trial(
        "second",
        2,
        {"world-a": {"coverage": 0.0, "cost": 0.0}, "world-b": {"coverage": 10.0, "cost": 10.0}},
    )

    frontier, dominated = frontier_for_trials(axes, ("world-a", "world-b"), (first, second))

    assert set(frontier) == {"first", "second"}
    assert dominated == {}


def test_frontier_rejects_duplicate_candidate_ids_even_if_first_is_open() -> None:
    axes = (FiniteProgramAxis(metric_id="benefit", unit="points", direction="maximize"),)
    opened = _trial(
        "same-id",
        1,
        {},
        status="open",
        reasons=("not_dispatched",),
    )
    feasible = _trial("same-id", 2, {"world": {"benefit": 1.0}})

    with pytest.raises(ValueError, match="finite_program_trial_candidate_id_repeated"):
        frontier_for_trials(axes, ("world",), (opened, feasible))


@pytest.mark.parametrize(
    "model_values",
    [
        {"world": {"benefit": 0.5}},
        {"world": {"benefit": 0.5, "cost": 1.0, "unexpected": 2.0}},
    ],
)
def test_frontier_rejects_missing_or_extra_axis_values(
    model_values: dict[str, dict[str, float]],
) -> None:
    axes = (
        FiniteProgramAxis(metric_id="benefit", unit="points", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="USD", direction="minimize"),
    )
    row = _trial("candidate", 1, model_values)

    with pytest.raises(ValueError, match="finite_program_incomplete_metric_denominator"):
        frontier_for_trials(axes, ("world",), (row,))


def test_frontier_rejects_duplicate_model_denominator() -> None:
    row = _trial("candidate", 1, {"world": {"benefit": 1.0}})
    axis = (FiniteProgramAxis(metric_id="benefit", unit="points", direction="maximize"),)

    with pytest.raises(ValueError, match="finite_program_model_denominator_invalid"):
        frontier_for_trials(axis, ("world", "world"), (row,))


def test_feasible_trial_requires_selected_native_output_and_actual_work_or_cache() -> None:
    with pytest.raises(
        ValidationError,
        match="finite_program_feasibility_requires_selected_native_result",
    ):
        FiniteProgramTrial(
            candidate_id="candidate",
            mechanism_id="mechanism",
            cheap_score=None,
            protected_exposures=(),
            status="feasible",
            model_values={"world": {"benefit": 1.0}},
            work_units=1,
        )


def test_infeasibility_requires_selected_native_result_and_exclusion_has_no_execution() -> None:
    with pytest.raises(
        ValidationError,
        match="finite_program_infeasibility_requires_selected_native_result",
    ):
        FiniteProgramOutcome(
            status="infeasible",
            joint_result_ref=None,
            reasons=("protected_limit_claimed_without_native_result",),
        )

    with pytest.raises(
        ValidationError,
        match="finite_program_exclusion_cannot_claim_native_execution",
    ):
        FiniteProgramTrial(
            candidate_id="excluded",
            mechanism_id="mechanism:excluded",
            cheap_score=None,
            protected_exposures=(),
            status="excluded",
            reasons=("source_path_missing",),
            joint_result_ref=_ref(90),
            model_values={"world": {"benefit": 0.0}},
            work_units=1,
        )


def test_native_infeasible_trial_retains_verified_result_without_global_claim() -> None:
    candidate = FiniteProgramCandidate(
        candidate_id="evaluated-below-threshold",
        mechanism_id="mechanism:test",
        effort_limit=1,
    )

    run = run_finite_program_search(
        (candidate,),
        FiniteProgramBudget(joint_trials=1, work_units=1),
        "approximation_first",
        lambda _candidate: FiniteProgramOutcome(
            status="infeasible",
            joint_result_ref=_ref(91),
            model_values={"world": {"benefit": 480.0}},
            work_units=1,
            reasons=("target_not_met_in_this_program",),
        ),
    )

    assert run.trials[0].status == "infeasible"
    assert run.trials[0].joint_result_ref == _ref(91)
    assert run.trials[0].model_values == {"world": {"benefit": 480.0}}
    assert run.stopping_reason == "finite_space_examined"


def test_dispatch_budget_keeps_unstarted_programs_open() -> None:
    candidates = tuple(
        FiniteProgramCandidate(
            candidate_id=f"candidate-{index}",
            mechanism_id=f"mechanism-{index}",
            cheap_score=float(index),
            effort_limit=1,
        )
        for index in range(4)
    )
    budget = FiniteProgramBudget(joint_trials=3, work_units=3)
    calls: list[str] = []

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        calls.append(candidate.candidate_id)
        index = int(candidate.candidate_id.rsplit("-", 1)[1])
        return FiniteProgramOutcome(
            status="feasible",
            joint_result_ref=_ref(index + 1),
            model_values={"world": {"value": float(index)}},
            work_units=1,
        )

    result = run_finite_program_search(candidates, budget, "approximation_first", evaluate)
    by_id = {row.candidate_id: row for row in result.trials}
    open_rows = [row for row in result.trials if row.status == "open"]

    assert len(calls) == result.native_stage_b == 3
    assert len(set(calls)) == 3
    assert sum(row.work_units for row in result.trials) == 3
    assert len(open_rows) == 1
    assert open_rows[0].candidate_id not in calls
    assert result.stopping_reason == "joint_trial_limit"
    assert all(by_id[candidate_id].joint_result_ref is not None for candidate_id in calls)


def test_cheap_score_does_not_turn_an_unrun_hidden_winner_into_a_loser() -> None:
    axes = (FiniteProgramAxis(metric_id="benefit", unit="points", direction="maximize"),)
    expected_values = {
        "candidate-0": 1.0,
        "candidate-1": 2.0,
        "candidate-2": 3.0,
        "candidate-3": 100.0,
    }
    candidates = tuple(
        FiniteProgramCandidate(
            candidate_id=candidate_id,
            mechanism_id=f"mechanism:{candidate_id}",
            cheap_score=3.0 - index,
            effort_limit=1,
        )
        for index, candidate_id in enumerate(expected_values)
    )
    budget = FiniteProgramBudget(joint_trials=3, work_units=3)
    calls: list[str] = []

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        calls.append(candidate.candidate_id)
        return FiniteProgramOutcome(
            status="feasible",
            joint_result_ref=_ref(60 + len(calls)),
            model_values={"world": {"benefit": expected_values[candidate.candidate_id]}},
            work_units=1,
        )

    run = run_finite_program_search(candidates, budget, "approximation_first", evaluate)
    exact_trials = tuple(
        _trial(candidate_id, 70 + index, {"world": {"benefit": value}})
        for index, (candidate_id, value) in enumerate(expected_values.items())
    )
    exact_frontier, _ = _independent_oracle(axes, ("world",), exact_trials)
    partial_frontier, partial_dominated = frontier_for_trials(axes, ("world",), run.trials)
    hidden = next(row for row in run.trials if row.candidate_id == "candidate-3")

    assert exact_frontier == {"candidate-3"}
    assert calls == ["candidate-0", "candidate-1", "candidate-2"]
    assert partial_frontier == ("candidate-2",)
    assert "candidate-3" not in partial_dominated
    assert hidden.status == "open"
    assert hidden.reasons == ("joint_trial_limit",)
    assert run.stopping_reason == "joint_trial_limit"


def test_exact_and_bounded_search_share_registry_and_mark_unseen_winner_open() -> None:
    axes = (
        FiniteProgramAxis(metric_id="coverage", unit="households", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="USD", direction="minimize"),
    )
    model_ids = ("baseline", "capacity_shift")
    outcome_values = {
        "program-a": {
            "baseline": {"coverage": 20.0, "cost": 10.0},
            "capacity_shift": {"coverage": 18.0, "cost": 11.0},
        },
        "program-b": {
            "baseline": {"coverage": 40.0, "cost": 12.0},
            "capacity_shift": {"coverage": 37.0, "cost": 13.0},
        },
        "program-c": {
            "baseline": {"coverage": 60.0, "cost": 14.0},
            "capacity_shift": {"coverage": 57.0, "cost": 15.0},
        },
        "program-d": {
            "baseline": {"coverage": 100.0, "cost": 4.0},
            "capacity_shift": {"coverage": 91.0, "cost": 5.0},
        },
    }
    candidates = tuple(
        FiniteProgramCandidate(
            candidate_id=candidate_id,
            mechanism_id=f"mechanism:{candidate_id}",
            cheap_score=float(4 - index),
            effort_limit=1,
        )
        for index, candidate_id in enumerate(outcome_values)
    )

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        return FiniteProgramOutcome(
            status="feasible",
            joint_result_ref=_ref(130 + tuple(outcome_values).index(candidate.candidate_id)),
            model_values=outcome_values[candidate.candidate_id],
            work_units=1,
        )

    exact = run_finite_program_search(
        candidates,
        FiniteProgramBudget(joint_trials=4, work_units=4),
        "approximation_first",
        evaluate,
    )
    limited = run_finite_program_search(
        candidates,
        FiniteProgramBudget(joint_trials=3, work_units=3),
        "approximation_first",
        evaluate,
    )

    exact_frontier, exact_dominated = frontier_for_trials(axes, model_ids, exact.trials)
    oracle_frontier, oracle_dominated = _independent_oracle(axes, model_ids, exact.trials)
    limited_frontier, limited_dominated = frontier_for_trials(axes, model_ids, limited.trials)
    assert exact_frontier == ("program-d",)
    assert set(exact_frontier) == oracle_frontier
    assert {candidate_id: set(owners) for candidate_id, owners in exact_dominated.items()} == (
        oracle_dominated
    )
    assert set(exact_dominated) == {"program-a", "program-b", "program-c"}
    assert set(limited_frontier) == {"program-a", "program-b", "program-c"}
    assert limited_dominated == {}
    unseen_winner = next(row for row in limited.trials if row.candidate_id == "program-d")
    assert unseen_winner.status == "open"
    assert unseen_winner.reasons == ("joint_trial_limit",)
    assert limited.stopping_reason == "joint_trial_limit"
    assert limited.scheduled == exact.scheduled[:3]
    assert tuple(row.candidate_id for row in exact.trials) == tuple(
        row.candidate_id for row in limited.trials
    )

    restored = type(limited).model_validate_json(limited.model_dump_json())
    restored_frontier, _ = frontier_for_trials(axes, model_ids, restored.trials)
    assert restored_frontier == limited_frontier
    assert next(row for row in restored.trials if row.candidate_id == "program-d").status == "open"


def test_work_limit_has_distinct_reason_when_trial_count_is_not_full() -> None:
    candidates = (
        FiniteProgramCandidate(
            candidate_id="too-expensive",
            mechanism_id="mechanism-expensive",
            cheap_score=1.0,
            effort_limit=3,
        ),
        FiniteProgramCandidate(
            candidate_id="fits",
            mechanism_id="mechanism-fits",
            cheap_score=0.0,
            effort_limit=1,
        ),
    )
    calls: list[str] = []

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        calls.append(candidate.candidate_id)
        return FiniteProgramOutcome(
            status="feasible",
            joint_result_ref=_ref(50),
            model_values={"world": {"value": 1.0}},
            work_units=1,
        )

    result = run_finite_program_search(
        candidates,
        FiniteProgramBudget(joint_trials=3, work_units=1),
        "approximation_first",
        evaluate,
    )
    open_row = next(row for row in result.trials if row.status == "open")

    assert calls == ["fits"]
    assert open_row.candidate_id == "too-expensive"
    assert open_row.reasons == ("reserved_work_limit",)
    assert result.stopping_reason == "reserved_work_limit"


def test_schedule_is_unchanged_by_input_permutation_at_the_same_budget() -> None:
    candidates = (
        FiniteProgramCandidate(
            candidate_id="common-a",
            mechanism_id="mechanism-a",
            cheap_score=0.5,
            effort_limit=1,
            protected_exposures=("common",),
        ),
        FiniteProgramCandidate(
            candidate_id="rare-b",
            mechanism_id="mechanism-b",
            cheap_score=0.5,
            effort_limit=1,
            protected_exposures=("rare",),
        ),
        FiniteProgramCandidate(
            candidate_id="common-c",
            mechanism_id="mechanism-c",
            cheap_score=0.5,
            effort_limit=1,
            protected_exposures=("common",),
        ),
    )
    budget = FiniteProgramBudget(joint_trials=2, work_units=2, protected_trials=1)

    for strategy in ("approximation_first", "coverage_reserved"):
        assert finite_program_schedule(candidates, budget, strategy) == finite_program_schedule(
            candidates[::-1], budget, strategy
        )


def test_three_action_order_search_matches_exact_oracle_and_preserves_open_remainder() -> None:
    axes = (
        FiniteProgramAxis(metric_id="coverage", unit="points", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="USD", direction="minimize"),
        FiniteProgramAxis(metric_id="harm", unit="points", direction="minimize"),
    )
    orders = (
        "program:A>B>C",
        "program:B>A>C",
        "program:A>C>B",
        "program:B>C>A",
        "program:C>A>B",
        "program:C>B>A",
    )
    incompatible = "program:A>B>X"
    missing_required = "program:B>C"
    limited = "program:limited:A>X>C"
    base_effect = {"A": 2.0, "B": 3.0, "C": 1.0}
    synergy_bonus = 5.0
    exact_values = {
        "program:A>B>C": {
            "coverage": sum(base_effect.values()) + synergy_bonus,
            "cost": 8.0,
            "harm": 3.0,
        },
        "program:B>A>C": {"coverage": 8.0, "cost": 6.0, "harm": 2.0},
        "program:A>C>B": {"coverage": 7.0, "cost": 4.0, "harm": 1.0},
        "program:B>C>A": {"coverage": 9.0, "cost": 9.0, "harm": 4.0},
        "program:C>A>B": {"coverage": 6.0, "cost": 5.0, "harm": 2.0},
        "program:C>B>A": {"coverage": 10.0, "cost": 10.0, "harm": 4.0},
    }
    candidates = tuple(
        FiniteProgramCandidate(
            candidate_id=candidate_id,
            mechanism_id=f"mechanism:{candidate_id}",
            cheap_score=0.5,
            effort_limit=1,
            exclusion_reasons=(
                ("incompatible_action_pair:B+X",)
                if candidate_id == incompatible
                else ("required_action_missing:A",)
                if candidate_id == missing_required
                else ()
            ),
        )
        for candidate_id in (*orders, incompatible, missing_required, limited)
    )

    def run(rows: tuple[FiniteProgramCandidate, ...], budget: FiniteProgramBudget):
        calls: list[str] = []

        def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
            calls.append(candidate.candidate_id)
            if candidate.candidate_id == limited:
                return FiniteProgramOutcome(
                    status="limited",
                    joint_result_ref=None,
                    model_values={"world": {"coverage": 14.0, "harm": 0.0}},
                    work_units=1,
                    reasons=("cost_not_measured",),
                )
            index = orders.index(candidate.candidate_id) + 1
            return FiniteProgramOutcome(
                status="feasible",
                joint_result_ref=_ref(index + 100),
                model_values={"world": exact_values[candidate.candidate_id]},
                work_units=1,
            )

        result = run_finite_program_search(rows, budget, "approximation_first", evaluate)
        return result, calls

    full_budget = FiniteProgramBudget(joint_trials=7, work_units=7)
    full, calls = run(candidates, full_budget)
    assert exact_values["program:A>B>C"]["coverage"] == 11.0
    assert exact_values["program:A>B>C"]["coverage"] > sum(base_effect.values())
    assert full.scheduled == tuple(sorted((*orders, limited)))
    assert full.native_stage_b == len(orders) + 1
    assert set(calls) == set(orders) | {limited}
    assert incompatible not in calls
    assert full.stopping_reason == "evaluator_limited"
    full_by_id = {row.candidate_id: row for row in full.trials}
    assert full_by_id[incompatible].status == "excluded"
    assert full_by_id[incompatible].reasons == ("incompatible_action_pair:B+X",)
    assert full_by_id[missing_required].status == "excluded"
    assert full_by_id[missing_required].reasons == ("required_action_missing:A",)
    assert full_by_id[limited].status == "limited"
    assert full_by_id[limited].reasons == ("cost_not_measured",)

    exact_trials = tuple(
        _trial(candidate_id, index + 200, {"world": values})
        for index, (candidate_id, values) in enumerate(exact_values.items())
    )
    expected_frontier, expected_dominated = _independent_oracle(axes, ("world",), exact_trials)
    actual_frontier, actual_dominated = frontier_for_trials(axes, ("world",), full.trials)
    assert expected_frontier == {
        "program:A>B>C",
        "program:B>A>C",
        "program:A>C>B",
    }
    assert set(actual_frontier) == expected_frontier
    assert {key: set(value) for key, value in actual_dominated.items()} == (expected_dominated)
    assert limited not in actual_frontier
    assert all(limited not in owners for owners in actual_dominated.values())

    permuted, permuted_calls = run(candidates[::-1], full_budget)
    permuted_frontier, permuted_dominated = frontier_for_trials(axes, ("world",), permuted.trials)
    assert permuted.scheduled == full.scheduled
    assert set(permuted_calls) == set(calls)
    assert set(permuted_frontier) == expected_frontier
    assert {key: set(value) for key, value in permuted_dominated.items()} == (expected_dominated)

    early_budget = FiniteProgramBudget(joint_trials=2, work_units=2)
    early, early_calls = run(candidates, early_budget)
    early_by_id = {row.candidate_id: row for row in early.trials}
    assert early.scheduled == tuple(sorted((*orders, limited))[:2])
    assert early_calls == list(early.scheduled)
    assert early.stopping_reason == "joint_trial_limit"
    early_frontier, _ = frontier_for_trials(axes, ("world",), early.trials)
    assert set(early_frontier) == {"program:A>B>C", "program:A>C>B"}
    assert set(early_frontier) != expected_frontier
    for candidate_id in (set(orders) | {limited}) - set(early_calls):
        assert early_by_id[candidate_id].status == "open"
        assert early_by_id[candidate_id].reasons == ("joint_trial_limit",)
    assert early_by_id[incompatible].status == "excluded"
    assert early_by_id[missing_required].status == "excluded"


def test_budget_and_capacity_move_the_frontier_for_executed_ordered_programs(
    tmp_path: Path,
) -> None:
    """Compare executed synthetic programs against an exact two-group oracle."""
    orders = tuple(sorted("".join(order) for order in permutations("GTS")))
    programs = (*orders, "GT", "GTT", "GTSS", "GTTS")
    cases = ("world",)
    axes = (
        FiniteProgramAxis(metric_id="protected", unit="points", direction="maximize"),
        FiniteProgramAxis(metric_id="broader", unit="points", direction="maximize"),
        FiniteProgramAxis(metric_id="cost", unit="slots", direction="minimize"),
    )
    store = FileSystemCAS(tmp_path)
    options = PutOptions(
        kind="scientist.search.finite_program_fixture",
        media_type="application/json",
        schema=SchemaInfo(name="policyos.test.OrderedProgramOutcome", version="1.0"),
        producer=ProducerInfo(component=__name__, version="1"),
    )
    metrics = ("protected", "broader", "cost")

    def execute(program: str) -> tuple[int, int, int]:
        protected = broader = cost = 0
        for action in program:
            if action == "G":
                protected += 1
                cost += 1
            elif action == "T":
                if protected:
                    protected += 3
                    cost += 2
                else:
                    broader += 2
                    cost += 3
            elif action == "S":
                broader += 3 if protected >= 4 else 1
                cost += 2
        return protected, broader, cost

    def exact(program: str) -> tuple[int, int, int]:
        before, after = program.split("G")
        before_training, _, after_training = after.partition("T")
        protected = 1 + 3 * after.count("T")
        broader = (
            2 * before.count("T")
            + before.count("S")
            + before_training.count("S")
            + 3 * after_training.count("S")
        )
        cost = 1 + 3 * before.count("T") + 2 * (after.count("T") + program.count("S"))
        return protected, broader, cost

    def run(
        selected: tuple[str, ...],
        capacity: int,
        count: int,
        strategy: owner.FiniteProgramStrategy = "coverage_reserved",
    ) -> owner.FiniteProgramRun:
        candidates = tuple(
            FiniteProgramCandidate(
                candidate_id=program,
                mechanism_id="".join(sorted(program)),
                cheap_score=float(program.startswith("T")),
                effort_limit=1,
                protected_exposures=("rare_high_reach",) if program == "GTTS" else (),
            )
            for program in selected
        )

        def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
            protected, broader, cost = execute(candidate.candidate_id)
            values = dict(zip(metrics, (protected, broader, cost), strict=True))
            reason = "protected_floor" if protected < 4 else "capacity" if cost > capacity else None
            ref = store.put_json(
                {"program": candidate.candidate_id, "capacity": capacity, "measured": values},
                options,
                return_selected_profile=True,
            )
            return FiniteProgramOutcome(
                status="infeasible" if reason else "feasible",
                reasons=(reason,) if reason else (),
                joint_result_ref=ref,
                model_values={"world": values},
                work_units=1,
            )

        result = run_finite_program_search(
            candidates,
            FiniteProgramBudget(joint_trials=count, work_units=count, protected_trials=1),
            strategy,
            evaluate,
        )
        assert tuple(row.candidate_id for row in result.trials) == selected
        return result

    def compare(
        run: owner.FiniteProgramRun, capacity: int
    ) -> tuple[set[str], set[tuple[int, int, int]]]:
        oracle = []
        for index, row in enumerate(run.trials):
            point = exact(row.candidate_id)
            if point[0] >= 4 and point[2] <= capacity:
                exact_values = dict(zip(metrics, point, strict=True))
                oracle.append(_trial(row.candidate_id, index + 1, {"world": exact_values}))
        winners, _ = _independent_oracle(axes, cases, tuple(oracle))
        seen = {row.candidate_id for row in run.trials if row.work_units}
        expected, _ = _independent_oracle(
            axes, cases, tuple(row for row in oracle if row.candidate_id in seen)
        )
        observed, _ = frontier_for_trials(axes, cases, run.trials)
        assert set(observed) == expected
        assert len(seen) == run.native_stage_b == len(run.scheduled)
        reader = FileSystemCAS(store.root)
        for row in run.trials:
            if row.candidate_id in seen:
                assert row.joint_result_ref is not None
                receipt = load_core_json_artifact(reader, row.joint_result_ref)
                assert receipt["program"] == row.candidate_id
                assert receipt["capacity"] == capacity
                observed_point = tuple(receipt["measured"][key] for key in metrics)
                expected_point = exact(row.candidate_id)
                assert observed_point == expected_point
                protected, _, cost = expected_point
                reason = (
                    "protected_floor" if protected < 4 else "capacity" if cost > capacity else None
                )
                assert row.status == ("infeasible" if reason else "feasible")
                assert row.reasons == ((reason,) if reason else ())
                assert receipt["measured"] == row.model_values["world"]
            else:
                assert row.status == "open" and row.joint_result_ref is None
        return set(observed), {exact(key) for key in winners} - {exact(key) for key in observed}

    full, full_gap = compare(run(programs, 7, len(programs)), 7)
    assert full == {"GTS", "GT", "GTT", "GTSS", "GTTS"} and not full_gap
    # These five distinct points preserve opposing protected-population,
    # broader-population, and cost outcomes instead of reducing selection to one score.
    full_points = {exact(program) for program in full}
    assert len(full_points) == 5
    assert exact("GTTS")[0] == max(exact(program)[0] for program in full)
    assert exact("GTSS")[1] == max(exact(program)[1] for program in full)
    assert min(full, key=lambda program: exact(program)[2]) == "GT"

    # Equal-work baseline and coverage reservation expose frontier misses explicitly.
    baseline = run(programs, 7, 2, "approximation_first")
    reserved = run(programs, 7, 2)
    assert baseline.native_stage_b == reserved.native_stage_b == 2
    assert baseline.budget.work_units == reserved.budget.work_units == 2
    observed_base, base_gap = compare(baseline, 7)
    observed_reserved, reserve_gap = compare(reserved, 7)
    assert not observed_base and observed_reserved == {"GTTS"}
    assert len(base_gap) == 5 and len(reserve_gap) == 4
    assert reserved.scheduled[0] == "GTTS"  # the single rare-exposure candidate

    expanded = run(programs, 7, 4)
    observed_expanded, expanded_gap = compare(expanded, 7)
    assert expanded.native_stage_b == expanded.budget.work_units == 4
    assert observed_expanded == {"GT", "GTSS", "GTTS"}
    assert len(expanded_gap) == 2 < len(reserve_gap)
    assert len(expanded_gap) < len(base_gap)

    low_capacity, low_capacity_gap = compare(run(programs, 5, len(programs)), 5)
    assert low_capacity == {"GT", "GTT", "GTS"} and not low_capacity_gap
    best = max(full, key=lambda key: (*exact(key)[:2], -exact(key)[2]))
    assert best == "GTTS"
    shortened = tuple(program for program in programs if program != best)
    after_removal, after_removal_gap = compare(run(shortened, 7, len(shortened)), 7)
    assert after_removal == full - {best} and not after_removal_gap
    assert max(after_removal, key=lambda key: (*exact(key)[:2], -exact(key)[2])) == "GTT"
