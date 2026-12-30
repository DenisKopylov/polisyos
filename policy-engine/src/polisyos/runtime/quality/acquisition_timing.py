"""Apply the selected candidate acquisition time limits across worker recovery."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.common import async_tools
from polisyos.common.exception_metadata import _bounded_exception_cause_nodes
from polisyos.common.job_execution_interrupt import raise_if_job_execution_interrupted
from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteRecoveryRequired

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator


CANDIDATE_ACQUISITION_TIME_LIMITS_KEY = "candidate_acquisition_time_limits"

AcquisitionTimePhase = Literal[
    "admission",
    "source_acquisition",
    "source_recovery",
    "source_preparation",
    "reentry",
    "terminal_selection",
]


class CandidateAcquisitionTimeLimits(BaseModel):
    """Owner-configured total operation and re-entry budgets in seconds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_timeout_seconds: float = Field(
        default=3600.0, strict=True, gt=0, le=threading.TIMEOUT_MAX - 1.0, allow_inf_nan=False
    )
    reentry_timeout_seconds: float = Field(
        default=1200.0, strict=True, gt=0, le=threading.TIMEOUT_MAX - 1.0, allow_inf_nan=False
    )


class AcquisitionDeadlineExceededError(TimeoutError):
    """A candidate acquisition deadline elapsed without granting late authority."""

    def __init__(self, attempt: CandidateAcquisitionAttemptTime) -> None:
        self.code = "candidate_acquisition_deadline_exceeded"
        self.diagnostic = attempt.diagnostic()
        super().__init__(self.code)


@dataclass
class CandidateAcquisitionAttemptTime:
    """Resolve one operation's fixed UTC budget into this worker's monotonic clock."""

    limits: CandidateAcquisitionTimeLimits
    job_id: str
    attempt: int
    created_at: datetime
    started_at: datetime
    phase: AcquisitionTimePhase = field(init=False, default="admission")
    _operation_deadline: float = field(init=False)
    _operation_elapsed_at_entry: float = field(init=False)
    _entered: float = field(init=False)
    _phase_started: float = field(init=False)
    _phase_deadline: float = field(init=False)
    _elapsed_by_phase: dict[AcquisitionTimePhase, float] = field(init=False, default_factory=dict)
    _reentry_deadline: float | None = field(init=False, default=None)
    _reentry_submitted_at: float | None = field(init=False, default=None)
    _reentry_started_at: float | None = field(init=False, default=None)
    _reentry_exited_at: float | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        now = datetime.now(UTC)
        if (
            not self.job_id
            or self.attempt < 1
            or self.created_at.utcoffset() is None
            or self.started_at.utcoffset() is None
            or not self.created_at <= self.started_at <= now
        ):
            raise ValueError("candidate_acquisition_attempt_time_not_established")
        self._entered = self._phase_started = time.monotonic()
        self._operation_elapsed_at_entry = (now - self.started_at).total_seconds()
        self._operation_deadline = self._phase_deadline = (
            self._entered + self.limits.operation_timeout_seconds - self._operation_elapsed_at_entry
        )

    def enter(self, phase: AcquisitionTimePhase) -> None:
        """Start the next measured phase without extending the overall deadline."""
        self.remaining()
        if phase != self.phase:
            current = time.monotonic()
            self._elapsed_by_phase[self.phase] = self._elapsed(self.phase, current)
            self._phase_started = current
            self.phase = phase
            self._phase_deadline = self._operation_deadline
            if phase == "reentry":
                self._phase_deadline = min(
                    self._operation_deadline, current + self.limits.reentry_timeout_seconds
                )
        self.remaining()

    def remaining(self) -> float:
        """Return the remaining budget and preserve any current lease interruption."""
        raise_if_job_execution_interrupted()
        remaining = self._phase_deadline - time.monotonic()
        if remaining <= 0:
            raise AcquisitionDeadlineExceededError(self)
        return remaining

    def run_reentry[T](self, reenter: Callable[[], Awaitable[T]]) -> T:
        """Carry the remaining elapsed budget across the coroutine adapter."""
        self.enter("reentry")
        remaining = self.remaining()
        self._reentry_deadline = self._phase_deadline
        self._reentry_submitted_at = time.monotonic()

        async def observed_reentry() -> T:
            self.remaining()
            self._reentry_started_at = time.monotonic()
            try:
                return await reenter()
            finally:
                self._reentry_exited_at = time.monotonic()

        try:
            result = async_tools.run_coro_sync(observed_reentry(), timeout_seconds=remaining)
        except AcquisitionDeadlineExceededError:
            raise
        except TimeoutError as exc:
            try:
                self.remaining()
            except AcquisitionDeadlineExceededError as deadline:
                raise deadline from exc
            raise
        self.remaining()
        return result

    def _elapsed(self, phase: AcquisitionTimePhase, now: float) -> float:
        elapsed = self._elapsed_by_phase.get(phase, 0.0)
        if phase == self.phase:
            elapsed += now - self._phase_started
        return elapsed

    def diagnostic(self) -> dict[str, object]:
        """Project observed timings for the attempt without asserting worker quiescence."""
        now = time.monotonic()
        elapsed_by_phase = {
            phase: self._elapsed(phase, now) for phase in set(self._elapsed_by_phase) | {self.phase}
        }
        submitted = self._reentry_submitted_at
        started = self._reentry_started_at
        exited = self._reentry_exited_at
        reentry_deadline = self._reentry_deadline
        return {
            "job_id": self.job_id,
            "attempt": self.attempt,
            "phase": self.phase,
            "operation_timeout_seconds": self.limits.operation_timeout_seconds,
            "reentry_timeout_seconds": self.limits.reentry_timeout_seconds,
            "queued_before_first_start_seconds": (
                self.started_at - self.created_at
            ).total_seconds(),
            "elapsed_since_first_start_seconds": self._operation_elapsed_at_entry
            + now
            - self._entered,
            "worker_phase_elapsed_seconds": elapsed_by_phase,
            "reentry_wait_observed_seconds": (
                (started if started is not None else now) - submitted
                if submitted is not None
                else None
            ),
            "reentry_active_observed_seconds": (
                (exited if exited is not None else now) - started if started is not None else None
            ),
            "reentry_coroutine_exit_observed": exited is not None,
            "reentry_drain_after_deadline_seconds": (
                max(0.0, exited - reentry_deadline)
                if exited is not None and reentry_deadline is not None
                else None
            ),
        }


_CURRENT_ATTEMPT_TIME: ContextVar[CandidateAcquisitionAttemptTime | None] = ContextVar(
    "candidate_acquisition_attempt_time", default=None
)


@contextmanager
def candidate_acquisition_attempt_time(
    attempt: CandidateAcquisitionAttemptTime,
) -> Iterator[None]:
    """Propagate the exact worker budget and preserve timeout recovery diagnostics."""
    if _CURRENT_ATTEMPT_TIME.get() is not None:
        raise ValueError("candidate_acquisition_attempt_time_already_bound")
    token = _CURRENT_ATTEMPT_TIME.set(attempt)
    try:
        yield
    except AcquisitionRouteRecoveryRequired:
        raise
    except Exception as exc:
        causes, _ = _bounded_exception_cause_nodes(exc)
        for cause in causes:
            if type(cause.error) is AcquisitionDeadlineExceededError:
                raise AcquisitionRouteRecoveryRequired(cause.error.code) from exc
        raise
    finally:
        _CURRENT_ATTEMPT_TIME.reset(token)


def require_candidate_acquisition_time(
    phase: AcquisitionTimePhase | None = None, *, job_id: str | None = None
) -> None:
    """Check the owner-bound budget at a candidate acquisition work boundary."""
    attempt = _CURRENT_ATTEMPT_TIME.get()
    if attempt is None:
        return
    if job_id is not None and attempt.job_id != job_id:
        raise ValueError("candidate_acquisition_time_job_mismatch")
    if phase is not None:
        attempt.enter(phase)
    else:
        attempt.remaining()


def candidate_acquisition_remaining_seconds() -> float | None:
    """Return the remaining live owner budget when a candidate acquisition is active."""
    attempt = _CURRENT_ATTEMPT_TIME.get()
    return None if attempt is None else attempt.remaining()


def run_candidate_acquisition_reentry[T](reenter: Callable[[], Awaitable[T]]) -> T:
    """Run candidate re-entry under its remaining owner-selected time."""
    attempt = _CURRENT_ATTEMPT_TIME.get()
    if attempt is None:
        return async_tools.run_coro_sync(reenter())
    return attempt.run_reentry(reenter)
