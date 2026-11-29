"""Per-run state ownership for the legacy search controller."""

from __future__ import annotations

from asyncio import CancelledError
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from polisyos.scientist.methods.search.contracts import (
    GenerationTransition,
    ParetoViewProjection,
    _EvaluationDisposition,
    _EvaluationTransition,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import datetime

    from polisyos.scientist.methods.search.contracts import _GenerationReuse, _SearchWorkPhase


_CANCELLATION_ERRORS = (CancelledError, FutureCancelledError, KeyboardInterrupt)


@dataclass
class _WorkAttempts:
    """Count logical driver operations independently of settlement and saved rows."""

    started: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0

    @classmethod
    def from_completed_payload(cls, payload: Any) -> _WorkAttempts:
        """Decode logical counters with a terminal outcome for every attempt."""
        if (
            type(payload) is not dict
            or payload.keys() != {"started", "completed", "failed", "cancelled"}
            or any(type(count) is not int or count < 0 for count in payload.values())
        ):
            raise ValueError("search_resume_work_attempt_counts_invalid")
        counts = cls(**payload)
        if counts.started != counts.completed + counts.failed + counts.cancelled:
            raise ValueError("search_resume_work_attempts_not_terminal")
        return counts


@dataclass
class SearchRunState:
    """Mutable state owned by exactly one controller run."""

    search_id: str = ""
    status: Enum | None = None
    started_at: datetime | None = None
    stopping_reason: str | None = None
    history: list[Any] = field(default_factory=list)
    best_candidate: dict[str, Any] | None = None
    best_objective: float = float("inf")
    pareto_front: list[dict[str, Any]] = field(default_factory=list)
    pareto_points: list[Any] = field(default_factory=list)
    stage_a_evaluations: int = 0
    stage_b_evaluations: int = 0
    sentinel_stage_b_evaluations: int = 0
    sentinel_evaluations: int = 0
    _generation: _WorkAttempts = field(default_factory=_WorkAttempts)
    _evaluation: _WorkAttempts = field(default_factory=_WorkAttempts)
    interrupted_phase: _SearchWorkPhase | None = None
    empty_generation_attempts: int = 0
    empty_generation_retry_deadline: float | None = None
    empty_generation_retry_at: float | None = None
    empty_generation_retry_expired: bool = False
    evaluation_iterations: int = 0
    training_evaluations: int = 0
    budget_spent: float | None = None
    budget_available: bool = False
    budget_required: bool | None = None
    budget_snapshot: dict[str, float] = field(default_factory=dict)
    policy_evaluation_errors: int = 0
    generation_transition: GenerationTransition | None = None
    generation_terminal_reason: str | None = None
    generation_source_reason: str | None = None
    generation_reuse: _GenerationReuse | None = None
    pareto_projection: ParetoViewProjection | None = None

    @property
    def generation_attempts(self) -> int:
        """Retain the existing completed generator-call counter."""
        return self._generation.completed

    @property
    def evaluation_attempts(self) -> int:
        """Return every entered evaluation, independently of ordinary history."""
        return self._evaluation.started

    @contextmanager
    def track_attempt(self, phase: _SearchWorkPhase) -> Iterator[None]:
        """Record one entered call and classify its actual return or exception."""
        counts = self._generation if phase == "generation" else self._evaluation
        counts.started += 1
        try:
            yield
        except _CANCELLATION_ERRORS:
            counts.cancelled += 1
            self.interrupted_phase = phase
            raise
        except BaseException:
            counts.failed += 1
            self.interrupted_phase = phase
            raise
        else:
            counts.completed += 1

    def work_attempt_payload(self) -> dict[str, dict[str, int]]:
        """Project attempt counters without asserting physical work or spend."""
        return {"generation": asdict(self._generation), "evaluation": asdict(self._evaluation)}

    def restore_work_attempts(self, payload: Any) -> None:
        """Restore reconciled counters once on a detached, newly prepared run."""
        if self._generation.started or self._evaluation.started:
            raise RuntimeError("search_resume_attempts_already_initialized")
        if type(payload) is not dict or payload.keys() != {"generation", "evaluation"}:
            raise ValueError("search_resume_work_attempt_phases_invalid")
        generation = _WorkAttempts.from_completed_payload(payload["generation"])
        evaluation = _WorkAttempts.from_completed_payload(payload["evaluation"])
        self._generation, self._evaluation = generation, evaluation

    @property
    def history_size(self) -> int:
        """Return the number of records available to surrogate consumers."""
        return len(self.history)

    @property
    def new_evaluations(self) -> int:
        """Return ordinary evaluations from the current run.

        Warm-start records and sentinel checks are intentionally not part of
        this stopping counter.  The existing ``evaluation_iterations`` field
        remains the source of truth so a second mutable ledger is not created.
        """
        return self.evaluation_iterations

    @property
    def evaluation_count(self) -> int:
        """Return every Stage B evaluation, including sentinels."""
        return self.stage_b_evaluations

    @property
    def scientific_evaluations(self) -> int:
        """Return non-sentinel Stage B evaluations used by the search signal."""
        return self.stage_b_evaluations - self.sentinel_stage_b_evaluations

    def record_stage_b(self, *, sentinel: bool) -> None:
        """Count real Stage B dispatches using the same denominator."""
        self.stage_b_evaluations += 1
        if sentinel:
            self.sentinel_stage_b_evaluations += 1

    def generation_transition_payload(self) -> dict[str, Any] | None:
        """Return a detached, typed transition payload for a public result."""
        if self.generation_transition is None:
            return None
        payload = {
            "kind": self.generation_transition.value,
            "source_reason": self.generation_source_reason,
            "generation_attempts": self.generation_attempts,
            "evaluation_iterations": self.evaluation_iterations,
            "budget_spent": self.budget_spent,
            "budget_available": self.budget_available,
            "history_size": self.history_size,
            "training_evaluations": self.training_evaluations,
            "new_evaluations": self.new_evaluations,
            "evaluation_count": self.evaluation_count,
            "scientific_evaluations": self.scientific_evaluations,
            "sentinel_evaluations": self.sentinel_evaluations,
            "sentinel_stage_b_evaluations": self.sentinel_stage_b_evaluations,
        }
        if self.generation_reuse is not None:
            payload["reuse"] = self.generation_reuse
        if self.empty_generation_attempts:
            payload["empty_generation_attempts"] = self.empty_generation_attempts
        if self.generation_terminal_reason is not None:
            payload["terminal_reason"] = self.generation_terminal_reason
        return payload

    def apply_evaluation_transition(self, transition: _EvaluationTransition) -> None:
        """Apply one candidate disposition to the sole run-state owner.

        Sentinel evaluations remain observable through their dedicated count but
        do not consume an ordinary evaluation iteration or enter ordinary
        history. Every ordinary transition updates both values together.
        """
        if transition.disposition is _EvaluationDisposition.SENTINEL:
            self.sentinel_evaluations += 1
            return
        self.history.append(transition.record)
        self.evaluation_iterations += 1

    def apply_tell_transition(
        self,
        transition: _EvaluationTransition,
        *,
        stage_a_evaluated: bool,
        stage_b_evaluated: bool = True,
    ) -> None:
        """Apply one externally evaluated candidate through this state owner.

        Ask/tell adapters report evaluator feedback without invoking the
        controller's full loop.  Stage A rejection is a valid terminal path
        for the candidate and therefore must not be counted as a Stage B
        evaluation.  Counters and history still enter through the same
        transition owner used by ``SearchController.run``; adapters must not
        maintain a second mutable ledger.
        """
        if stage_a_evaluated:
            self.stage_a_evaluations += 1
        if stage_b_evaluated:
            self.record_stage_b(sentinel=transition.disposition is _EvaluationDisposition.SENTINEL)
        self._evaluation.started += 1
        self._evaluation.completed += 1
        self.apply_evaluation_transition(transition)

    def snapshot(self) -> SearchRunState:
        """Return a deep snapshot that cannot be changed by a later run."""
        return deepcopy(self)


__all__ = ["GenerationTransition", "SearchRunState"]
