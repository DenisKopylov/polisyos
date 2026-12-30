"""Budgeted finite policy programs through the native Scientist search service."""

from __future__ import annotations

from collections import Counter
from itertools import combinations
from time import monotonic_ns
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core.artifacts import ArtifactRef
from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.frontier import dominates
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    OptimizationDirection,
    RawMetricObjective,
)
from polisyos.scientist.methods.search.stopping import (
    CompositeStoppingCriterion,
    MaxIterations,
    MaxWallTime,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from polisyos.scientist.methods.search.contracts import SearchIteration

type FiniteProgramStrategy = Literal["approximation_first", "coverage_reserved"]
type TrialStatus = Literal["feasible", "infeasible", "excluded", "limited", "open"]
_Text = Annotated[str, Field(min_length=1)]
_Units = Annotated[int, Field(strict=True, ge=0)]
_Positive = Annotated[int, Field(strict=True, gt=0)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FiniteProgramAxis(_Record):
    """Compare a measured axis independently in each admitted model."""

    metric_id: _Text
    unit: _Text
    direction: Literal["minimize", "maximize"]


class FiniteProgramCandidate(_Record):
    """Describe one pre-screened program and the exposure that needs real evaluation."""

    candidate_id: _Text
    mechanism_id: _Text
    cheap_score: FiniteFloat | None = None
    effort_limit: _Positive
    protected_exposures: tuple[_Text, ...] = ()
    exclusion_reasons: tuple[_Text, ...] = ()


class FiniteProgramBudget(_Record):
    """Cap joint invocations and reserved work before starting a trial."""

    joint_trials: _Positive
    work_units: _Positive
    protected_trials: _Units = 0
    wall_seconds: Annotated[FiniteFloat, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def _validate_reservation(self) -> Self:
        if self.protected_trials > self.joint_trials:
            raise ValueError("protected_reservation_exceeds_trial_budget")
        return self


class FiniteProgramOutcome(_Record):
    """Native evaluator disposition with exact output identity and performed work."""

    status: Literal["feasible", "infeasible", "limited"]
    joint_result_ref: ArtifactRef | None
    model_values: dict[_Text, dict[_Text, FiniteFloat]] = Field(default_factory=dict)
    work_units: _Units = 0
    cache_hit: bool = False
    reasons: tuple[_Text, ...] = ()

    @model_validator(mode="after")
    def _validate_outcome(self) -> Self:
        if self.status in {"feasible", "infeasible"} and (
            not self.model_values
            or self.joint_result_ref is None
            or self.joint_result_ref.manifest_profile_sha256 is None
            or (not self.cache_hit and self.work_units == 0)
        ):
            code = (
                "finite_program_feasibility_requires_selected_native_result"
                if self.status == "feasible"
                else "finite_program_infeasibility_requires_selected_native_result"
            )
            raise ValueError(code)
        if self.cache_hit and (self.work_units or self.joint_result_ref is None):
            raise ValueError("finite_program_cache_hit_requires_only_exact_reused_work")
        if self.status != "feasible" and not self.reasons:
            raise ValueError("finite_program_unavailable_trial_needs_reason")
        return self


class FiniteProgramTrial(_Record):
    """Keep both the cheap claim and the native result of one finite trial."""

    candidate_id: _Text
    mechanism_id: _Text
    cheap_score: FiniteFloat | None
    protected_exposures: tuple[_Text, ...]
    status: TrialStatus
    reasons: tuple[_Text, ...] = ()
    joint_result_ref: ArtifactRef | None = None
    model_values: dict[_Text, dict[_Text, FiniteFloat]] = Field(default_factory=dict)
    work_units: _Units = 0
    cache_hit: bool = False
    duration_ns: _Units = 0
    completed_ns: _Units | None = None

    @model_validator(mode="after")
    def _validate_trial(self) -> Self:
        if self.status in {"feasible", "infeasible"} and (
            not self.model_values
            or self.joint_result_ref is None
            or self.joint_result_ref.manifest_profile_sha256 is None
            or (not self.cache_hit and self.work_units == 0)
        ):
            code = (
                "finite_program_feasibility_requires_selected_native_result"
                if self.status == "feasible"
                else "finite_program_infeasibility_requires_selected_native_result"
            )
            raise ValueError(code)
        if self.cache_hit and (self.work_units or self.joint_result_ref is None):
            raise ValueError("finite_program_cache_hit_requires_only_exact_reused_work")
        if self.status == "excluded" and (
            self.joint_result_ref is not None
            or self.model_values
            or self.work_units
            or self.cache_hit
        ):
            raise ValueError("finite_program_exclusion_cannot_claim_native_execution")
        if self.status != "feasible" and not self.reasons:
            raise ValueError("finite_program_unavailable_trial_needs_reason")
        return self


class FiniteProgramRun(_Record):
    """Recall the admitted work plan, actual trials and why search stopped."""

    strategy: FiniteProgramStrategy
    budget: FiniteProgramBudget
    cheap_order: tuple[str, ...]
    scheduled: tuple[str, ...]
    trials: tuple[FiniteProgramTrial, ...]
    stopping_reason: _Text
    elapsed_ns: _Units
    native_stage_a: _Units
    native_stage_b: _Units


class FiniteProgramLegacyHistory(_Record):
    """Preserve a prior serialized run without interpreting its trial labels."""

    source_schema: _Text
    artifact_payload: dict[str, Any]
    authority: Literal["history_only"] = "history_only"


def _cheap_order(candidates: Sequence[FiniteProgramCandidate]) -> list[FiniteProgramCandidate]:
    def rank(candidate: FiniteProgramCandidate) -> tuple[bool, float, str]:
        score = candidate.cheap_score
        return score is None, -(score or 0.0), candidate.candidate_id

    return sorted(candidates, key=rank)


def finite_program_schedule(
    candidates: Sequence[FiniteProgramCandidate],
    budget: FiniteProgramBudget,
    strategy: FiniteProgramStrategy,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Recompute the full cheap order and bounded planned joint prefix."""
    if len({candidate.candidate_id for candidate in candidates}) != len(candidates):
        raise ValueError("finite_program_candidate_id_repeated")
    cheap = _cheap_order(candidates)
    runnable = [candidate for candidate in cheap if not candidate.exclusion_reasons]
    if strategy == "coverage_reserved":
        exposures = Counter(value for row in runnable for value in set(row.protected_exposures))
        rare = sorted(
            (item for item in runnable if item.protected_exposures),
            key=lambda item: (
                min(exposures[value] for value in item.protected_exposures),
                item.effort_limit,
                item.cheap_score is not None,
                item.cheap_score or 0.0,
                item.candidate_id,
            ),
        )
        reserved: list[FiniteProgramCandidate] = []
        covered: set[str] = set()
        work = 0
        for item in rare:
            if len(reserved) >= budget.protected_trials:
                break
            if (
                set(item.protected_exposures) <= covered
                or work + item.effort_limit > budget.work_units
            ):
                continue
            work += item.effort_limit
            covered.update(item.protected_exposures)
            reserved.append(item)

        reserved_ids = {item.candidate_id for item in reserved}
        remaining = [item for item in runnable if item.candidate_id not in reserved_ids]
        # Within unreserved capacity prefer expected progress per unit of work
        # and consider each mechanism once before refining prior mechanisms.
        remaining.sort(
            key=lambda item: (
                item.cheap_score is None,
                -(item.cheap_score or 0.0) / item.effort_limit,
                item.candidate_id,
            )
        )
        first: list[FiniteProgramCandidate] = []
        additional: list[FiniteProgramCandidate] = []
        seen = {item.mechanism_id for item in reserved}
        for item in remaining:
            (additional if item.mechanism_id in seen else first).append(item)
            seen.add(item.mechanism_id)
        runnable = [*reserved, *first, *additional]

    planned: list[str] = []
    balance = budget.work_units
    for item in runnable:
        if len(planned) == budget.joint_trials:
            break
        if item.effort_limit <= balance:
            planned.append(item.candidate_id)
            balance -= item.effort_limit
    return tuple(item.candidate_id for item in cheap), tuple(planned)


class _SelectedPrograms:
    def __init__(self, selected: tuple[str, ...]) -> None:
        self._selected = iter(selected)

    def generate(
        self,
        history: list[SearchIteration],
        current_best: dict[str, object] | None,
        context: dict[str, object],
    ) -> dict[str, object]:
        del history, current_best, context
        return {"candidate_id": next(self._selected)}


def run_finite_program_search(
    candidates: Sequence[FiniteProgramCandidate],
    budget: FiniteProgramBudget,
    strategy: FiniteProgramStrategy,
    evaluate: Callable[[FiniteProgramCandidate], FiniteProgramOutcome],
) -> FiniteProgramRun:
    """Drive scheduled programs with the canonical Scientist controller and native evaluator."""
    cheap_order, scheduled = finite_program_schedule(candidates, budget, strategy)
    by_id = {item.candidate_id: item for item in candidates}
    observed: dict[str, FiniteProgramTrial] = {}
    started = monotonic_ns()

    def stage_a(payload: dict[str, object], _: dict[str, object]) -> tuple[float | None, bool]:
        candidate = by_id[str(payload["candidate_id"])]
        return candidate.cheap_score, True

    def stage_b(payload: dict[str, object], _: dict[str, object]) -> dict[str, object]:
        candidate = by_id[str(payload["candidate_id"])]
        before = monotonic_ns()
        outcome = evaluate(candidate)
        completed = monotonic_ns()
        if outcome.work_units > candidate.effort_limit:
            raise ValueError("finite_program_evaluator_exceeded_reserved_work")
        observed[candidate.candidate_id] = _trial(
            candidate,
            status=outcome.status,
            reasons=outcome.reasons,
            joint_result_ref=outcome.joint_result_ref,
            model_values=outcome.model_values,
            work_units=outcome.work_units,
            cache_hit=outcome.cache_hit,
            duration_ns=completed - before,
            completed_ns=completed - started,
        )
        return {
            "simulation_results": {
                "completed_trial": 1,
                "metric_units": {"completed_trial": "count"},
            }
        }

    a_count = b_count = 0
    if scheduled:
        stopping = MaxIterations(len(scheduled))
        # The controller's scalar measures work completion only. Policy value
        # selection uses the independently qualified model/metric coordinates.
        completion = RawMetricObjective(
            "completed_trial", expected_unit="count", direction=OptimizationDirection.MAXIMIZE
        )
        controller = SearchController(
            config=SearchConfig(
                stopping=(
                    stopping
                    if budget.wall_seconds is None
                    else CompositeStoppingCriterion([stopping, MaxWallTime(budget.wall_seconds)])
                ),
                objective=CompositeObjective([completion]),
                max_iterations_hard_limit=len(scheduled),
                max_evaluation_attempts=len(scheduled),
            ),
            candidate_generator=_SelectedPrograms(scheduled),
            stage_a_evaluator=stage_a,
            stage_b_evaluator=stage_b,
        )
        result = LegacySearchServiceAdapter(controller).run_search(initial_context={})
        a_count, b_count = result.stage_a_evaluations, result.stage_b_evaluations
        if b_count != len(observed):
            raise ValueError("finite_program_execution_history_mismatch")
    pending_reason = (
        "wall_time_limit"
        if len(observed) < len(scheduled)
        else "joint_trial_limit"
        if len(scheduled) == budget.joint_trials
        else "reserved_work_limit"
    )
    trials = tuple(
        observed[item.candidate_id]
        if item.candidate_id in observed
        else _trial(
            item,
            status="excluded" if item.exclusion_reasons else "open",
            reasons=item.exclusion_reasons or (pending_reason,),
        )
        for item in candidates
    )
    reason = (
        "wall_time_limit"
        if len(observed) < len(scheduled)
        else pending_reason
        if any(row.status == "open" for row in trials)
        else "evaluator_limited"
        if any(row.status == "limited" for row in trials)
        else "finite_space_examined"
    )
    return FiniteProgramRun(
        strategy=strategy,
        budget=budget,
        cheap_order=cheap_order,
        scheduled=scheduled,
        trials=trials,
        stopping_reason=reason,
        elapsed_ns=monotonic_ns() - started,
        native_stage_a=a_count,
        native_stage_b=b_count,
    )


def _trial(
    item: FiniteProgramCandidate,
    *,
    status: TrialStatus,
    reasons: tuple[str, ...],
    joint_result_ref: ArtifactRef | None = None,
    model_values: dict[str, dict[str, float]] | None = None,
    work_units: int = 0,
    cache_hit: bool = False,
    duration_ns: int = 0,
    completed_ns: int | None = None,
) -> FiniteProgramTrial:
    return FiniteProgramTrial(
        candidate_id=item.candidate_id,
        mechanism_id=item.mechanism_id,
        cheap_score=item.cheap_score,
        protected_exposures=item.protected_exposures,
        status=status,
        reasons=reasons,
        joint_result_ref=joint_result_ref,
        model_values=model_values or {},
        work_units=work_units,
        cache_hit=cache_hit,
        duration_ns=duration_ns,
        completed_ns=completed_ns,
    )


def frontier_for_trials(
    axes: Sequence[FiniteProgramAxis],
    model_ids: Sequence[str],
    trials: Sequence[FiniteProgramTrial],
) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    """Recompute Pareto facts without applying weights or ranking incomplete points."""
    values: dict[str, tuple[float, ...]] = {}
    metric_ids = {axis.metric_id for axis in axes}
    if not axes or not model_ids or len(metric_ids) != len(axes):
        raise ValueError("finite_program_invalid_frontier_axes")
    model_id_set = set(model_ids)
    if len(model_id_set) != len(model_ids) or any(not model_id for model_id in model_ids):
        raise ValueError("finite_program_model_denominator_invalid")
    seen_ids: set[str] = set()
    for row in trials:
        if row.candidate_id in seen_ids:
            raise ValueError("finite_program_trial_candidate_id_repeated")
        seen_ids.add(row.candidate_id)
        if row.status != "feasible":
            continue
        if row.model_values.keys() != model_id_set:
            raise ValueError("finite_program_incomplete_model_denominator")
        if any(row.model_values[model_id].keys() != metric_ids for model_id in model_ids):
            raise ValueError("finite_program_incomplete_metric_denominator")
        values[row.candidate_id] = tuple(
            row.model_values[model][axis.metric_id]
            * (1 if axis.direction == OptimizationDirection.MINIMIZE else -1)
            for model in model_ids
            for axis in axes
        )
    # Equal values are neither a reason to discard a candidate nor a reason
    # to repeat its dominance comparisons. Share the calculations while
    # preserving all witness IDs and their ordering in the selected trials.
    candidate_ids = tuple(values)
    positions: dict[tuple[float, ...], list[int]] = {}
    for index, coordinates in enumerate(values.values()):
        positions.setdefault(coordinates, []).append(index)
    witnessing_positions: dict[tuple[float, ...], list[int]] = {}
    for left, right in combinations(positions, 2):
        if dominates(left, right):
            witnessing_positions.setdefault(right, []).extend(positions[left])
        elif dominates(right, left):
            witnessing_positions.setdefault(left, []).extend(positions[right])
    witnesses = {
        coordinates: tuple(candidate_ids[index] for index in sorted(indexes))
        for coordinates, indexes in witnessing_positions.items()
    }
    dominated = {
        candidate: witnesses[coordinates]
        for candidate, coordinates in values.items()
        if coordinates in witnesses
    }
    return tuple(key for key in values if key not in dominated), dominated
