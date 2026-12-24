"""Compare the actual small portfolio with a simple baseline and exact arithmetic."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import pytest

from polisyos.runtime.quality.candidate_mechanism_registry import (
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchRead,
    DesignSearchRequest,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from tests._helpers.design_search_portfolio import (
    ACCESS,
    BURDEN,
    FLOOR,
    build_design_search_case,
)

pytestmark = pytest.mark.integration

_CASE_BASES = {
    "controlled": (Fraction(8), Fraction(16)),
    "rival": (Fraction(79, 10), Fraction(16)),
}
_THRESHOLD = Fraction(54, 5)
_FLOOR = Fraction(48, 5)
_AXES = ((ACCESS, "maximize"), (BURDEN, "minimize"))


def _independent_points() -> dict[str, dict[str, dict[str, Fraction]] | None]:
    """Calculate every candidate's two-world outcomes without search code."""
    points: dict[str, dict[str, dict[str, Fraction]] | None] = {}
    for world_id, (first, second) in _CASE_BASES.items():
        entered = first * Fraction(9, 8)
        rare_joint = entered * (Fraction(5, 4) if entered >= 9 else 1)
        reversed_joint = first * (Fraction(5, 4) if first >= 9 else 1) * Fraction(9, 8)
        incomes = {
            "tax_only": (first - 1, second),
            "joint_reversed": (reversed_joint, second),
            "rare_joint": (rare_joint, second),
            "broad_subsidy": (first * Fraction(5, 4), second * Fraction(5, 4)),
            "small_subsidy": (first * Fraction(21, 16), second),
            "single_high_subsidy": (first * Fraction(11, 8), second),
        }
        for label, pair in incomes.items():
            metrics = {
                ACCESS: Fraction(sum(value >= _THRESHOLD for value in pair), len(pair)),
                BURDEN: Fraction(int(pair[0] >= _THRESHOLD)),
                FLOOR: Fraction(int(pair[0] >= _FLOOR)),
            }
            points.setdefault(label, {})[world_id] = metrics
    points["not_compiled"] = None
    return points


def _reference_frontier(
    labels: set[str],
    points: dict[str, dict[str, dict[str, Fraction]] | None],
) -> set[str]:
    """Exhaustively derive robust feasibility and the four-coordinate frontier."""
    vectors: dict[str, tuple[Fraction, ...]] = {}
    for label in labels:
        model_values = points[label]
        if model_values is None or any(
            model_values[world_id][FLOOR] < Fraction(1, 2) for world_id in _CASE_BASES
        ):
            continue
        vectors[label] = tuple(
            model_values[world_id][metric_id] * (-1 if direction == "maximize" else 1)
            for world_id in _CASE_BASES
            for metric_id, direction in _AXES
        )
    frontier = set(vectors)
    for candidate, vector in vectors.items():
        if any(
            all(left <= right for left, right in zip(other, vector, strict=True))
            and any(left < right for left, right in zip(other, vector, strict=True))
            for other_label, other in vectors.items()
            if other_label != candidate
        ):
            frontier.remove(candidate)
    return frontier


def _reconcile_result(
    read: DesignSearchRead,
    request: DesignSearchRequest,
    labels_by_id: dict[str, str],
    expected_labels: set[str],
    evaluated_labels: set[str],
    points: dict[str, dict[str, dict[str, Fraction]] | None],
) -> set[str]:
    assert read.request == request
    assert read.model_ids == tuple(_CASE_BASES)
    assert read.request.budget == request.budget
    assert {labels_by_id[row.candidate_id] for row in read.trials} == expected_labels
    by_label = {labels_by_id[row.candidate_id]: row for row in read.trials}
    for label in expected_labels:
        row = by_label[label]
        expected_by_world = points[label]
        if label not in evaluated_labels or expected_by_world is None:
            assert row.status == "limited"
            assert row.model_values == {}
            continue
        expected_model_values = {
            world_id: {
                metric_id: float(value) for metric_id, value in expected_by_world[world_id].items()
            }
            for world_id in _CASE_BASES
        }
        assert row.model_values == expected_model_values
        expected_status = (
            "infeasible"
            if any(expected_by_world[world_id][FLOOR] < Fraction(1, 2) for world_id in _CASE_BASES)
            else "feasible"
        )
        assert row.status == expected_status
    frontier = _reference_frontier(evaluated_labels, points)
    assert {labels_by_id[candidate_id] for candidate_id in read.frontier_ids} == frontier
    return frontier


def test_offline_search_matches_simple_baseline_in_two_held_world_cases(tmp_path: Path) -> None:
    """Reconcile the current portfolio, one-step baseline, and removal via CAS APIs."""
    case = build_design_search_case(tmp_path, include_rival=True)
    assert tuple(case.request.model_worlds) == tuple(_CASE_BASES)
    registry = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    one_step_ids = {
        candidate.candidate_id for candidate in registry.candidates if len(candidate.actions) == 1
    }
    baseline_labels = {"broad_subsidy", "single_high_subsidy"}
    baseline_ids = {case.ids[label] for label in baseline_labels}
    assert baseline_ids <= one_step_ids

    full_request = case.request
    baseline_request = full_request.model_copy(
        update={
            "programs": tuple(
                program.model_copy(
                    update={
                        "compile_reports": (
                            program.compile_reports if program.candidate_id in baseline_ids else {}
                        )
                    }
                )
                for program in full_request.programs
            )
        }
    )
    removed_request = baseline_request.model_copy(
        update={
            "programs": tuple(
                program.model_copy(update={"compile_reports": {}})
                if program.candidate_id == case.ids["single_high_subsidy"]
                else program
                for program in baseline_request.programs
            )
        }
    )
    assert full_request.budget == baseline_request.budget == removed_request.budget
    assert full_request.model_dump(
        mode="json", exclude={"programs"}
    ) == baseline_request.model_dump(mode="json", exclude={"programs"})
    assert baseline_request.model_dump(
        mode="json", exclude={"programs"}
    ) == removed_request.model_dump(mode="json", exclude={"programs"})
    assert (
        tuple(row.candidate_id for row in full_request.programs)
        == tuple(row.candidate_id for row in baseline_request.programs)
        == tuple(row.candidate_id for row in removed_request.programs)
    )

    full_ref = execute_design_search_portfolio(case.store, full_request, trust=case.trust)
    full = read_design_search_portfolio(case.store, full_ref, trust=case.trust)
    baseline_ref = execute_design_search_portfolio(case.store, baseline_request, trust=case.trust)
    baseline = read_design_search_portfolio(case.store, baseline_ref, trust=case.trust)
    removed_ref = execute_design_search_portfolio(case.store, removed_request, trust=case.trust)
    removed = read_design_search_portfolio(case.store, removed_ref, trust=case.trust)
    assert full_ref != baseline_ref and baseline_ref != removed_ref and full_ref != removed_ref

    labels_by_id = {candidate_id: label for label, candidate_id in case.ids.items()}
    reference = _independent_points()
    full_labels = set(case.ids)
    full_evaluated = full_labels - {"not_compiled"}
    baseline_frontier = _reconcile_result(
        baseline,
        baseline_request,
        labels_by_id,
        full_labels,
        baseline_labels,
        reference,
    )
    full_frontier = _reconcile_result(
        full,
        full_request,
        labels_by_id,
        full_labels,
        full_evaluated,
        reference,
    )
    removed_frontier = _reconcile_result(
        removed,
        removed_request,
        labels_by_id,
        full_labels,
        {"broad_subsidy"},
        reference,
    )

    assert full_frontier == {"broad_subsidy", "small_subsidy", "single_high_subsidy"}
    assert baseline_frontier == {"broad_subsidy", "single_high_subsidy"}
    assert removed_frontier == {"broad_subsidy"}
    assert removed.coverage == "open_selected_finite_space"
    assert removed.trials[0].candidate_id in case.ids.values()
    removed_high = next(
        row for row in removed.trials if row.candidate_id == case.ids["single_high_subsidy"]
    )
    assert removed_high.status == "limited"
    assert removed_high.model_values == {}
    assert removed.native_result_refs.get(case.ids["single_high_subsidy"], {}) == {}
    assert case.ids["single_high_subsidy"] not in removed.value_sets
    assert full.checked_constraints[case.ids["rare_joint"]]["controlled"][0].status == "compliant"
    assert full.checked_constraints[case.ids["rare_joint"]]["rival"][0].status == "violated"
