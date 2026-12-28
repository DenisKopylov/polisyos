from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef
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
