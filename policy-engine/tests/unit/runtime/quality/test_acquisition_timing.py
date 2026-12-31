"""Controls for the real candidate acquisition wait and recovery budget."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from polisyos.common import async_tools
from polisyos.common.job_execution_interrupt import (
    JobExecutionInterrupt,
    JobExecutionInterrupted,
    job_execution_interrupt_scope,
)
from polisyos.runtime.quality import acquisition_timing as timing
from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteRecoveryRequired


def _attempt(
    operation: float = 5.0,
    reentry: float = 2.0,
    *,
    age: float = 0.0,
    attempt: int = 1,
) -> timing.CandidateAcquisitionAttemptTime:
    started_at = datetime.now(UTC) - timedelta(seconds=age)
    return timing.CandidateAcquisitionAttemptTime(
        limits=timing.CandidateAcquisitionTimeLimits(
            operation_timeout_seconds=operation, reentry_timeout_seconds=reentry
        ),
        job_id="acquisition",
        attempt=attempt,
        created_at=started_at - timedelta(seconds=4),
        started_at=started_at,
    )


@pytest.mark.parametrize("source", ["GDP", "CPI"])
def test_candidate_reentry_uses_owned_time_instead_of_bridge_default(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Exercise the real async adapter with an input-agnostic execution window."""
    monkeypatch.setattr(async_tools, "_DEFAULT_TIMEOUT_SECONDS", 0.005)

    async def reenter() -> str:
        await asyncio.sleep(0.03)
        return source

    with pytest.raises(TimeoutError):
        timing.run_candidate_acquisition_reentry(reenter)

    attempt = _attempt()
    with timing.candidate_acquisition_attempt_time(attempt):
        timing.require_candidate_acquisition_time("source_preparation")
        assert timing.run_candidate_acquisition_reentry(reenter) == source
        timing.require_candidate_acquisition_time("terminal_selection")
    assert attempt.diagnostic()["queued_before_first_start_seconds"] == 4
    assert set(attempt.diagnostic()["worker_phase_elapsed_seconds"]) == {
        "admission",
        "source_preparation",
        "reentry",
        "terminal_selection",
    }


@pytest.mark.parametrize("synchronous", [False, True])
def test_reentry_expiry_refuses_results_from_yielding_and_nonyielding_work(
    synchronous: bool,
) -> None:
    """Reject a successful return after the deadline and retain the timeout stage."""
    attempt = _attempt(reentry=0.04)
    completed = False

    async def reenter() -> str:
        nonlocal completed
        if synchronous:
            time.sleep(0.08)
        else:
            await asyncio.sleep(30)
        completed = True
        return "late"

    with (
        pytest.raises(AcquisitionRouteRecoveryRequired) as refused,
        timing.candidate_acquisition_attempt_time(attempt),
    ):
        timing.run_candidate_acquisition_reentry(reenter)

    cause = refused.value.__cause__
    assert type(cause) is timing.AcquisitionDeadlineExceededError
    assert cause.code == "candidate_acquisition_deadline_exceeded"
    assert cause.diagnostic["phase"] == "reentry"
    assert cause.diagnostic["reentry_coroutine_exit_observed"] is True
    observed_drain = cause.diagnostic["reentry_drain_after_deadline_seconds"]
    assert isinstance(observed_drain, float)
    if synchronous:
        assert observed_drain >= 0.025
    assert completed is synchronous


def test_reclaimed_attempt_cannot_replenish_total_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attempt acquired late gets only the first start's remaining budget."""
    now = 100.0
    monkeypatch.setattr(timing, "time", SimpleNamespace(monotonic=lambda: now))
    attempt = _attempt(operation=10.0, reentry=8.0, age=7.0, attempt=2)
    entered = False

    async def reenter() -> bool:
        nonlocal entered
        entered = True
        return entered

    def run_after_elapsed_preparation() -> None:
        nonlocal now
        with timing.candidate_acquisition_attempt_time(attempt):
            timing.require_candidate_acquisition_time("source_preparation")
            assert 2.9 < attempt.remaining() <= 3.0
            now += 4
            timing.run_candidate_acquisition_reentry(reenter)

    with pytest.raises(AcquisitionRouteRecoveryRequired) as refused:
        run_after_elapsed_preparation()

    assert not entered
    cause = refused.value.__cause__
    assert type(cause) is timing.AcquisitionDeadlineExceededError
    assert cause.diagnostic["attempt"] == 2
    assert cause.diagnostic["phase"] == "source_preparation"


def test_expired_stage_cannot_be_extended_by_entering_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(timing, "time", SimpleNamespace(monotonic=lambda: now))
    attempt = _attempt(operation=10.0, reentry=2.0)
    attempt.enter("reentry")
    now += 3
    with pytest.raises(timing.AcquisitionDeadlineExceededError) as refused:
        attempt.enter("terminal_selection")
    assert refused.value.diagnostic["phase"] == "reentry"


def test_lost_lease_and_dependency_timeout_keep_their_own_cause() -> None:
    event = threading.Event()
    attempt = _attempt()

    async def refuse() -> str:
        raise TimeoutError("dependency timed out before the operation deadline")

    with (
        timing.candidate_acquisition_attempt_time(attempt),
        job_execution_interrupt_scope(JobExecutionInterrupt(attempt.job_id, "worker", 1, event)),
    ):
        with pytest.raises(TimeoutError, match="dependency timed out") as refused:
            timing.run_candidate_acquisition_reentry(refuse)
        assert type(refused.value) is TimeoutError
        event.set()
        with pytest.raises(JobExecutionInterrupted):
            timing.require_candidate_acquisition_time()


def test_annual_source_timing_profile_is_scoped_and_reports_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A longer integration window cannot replenish an expired worker or alter production."""
    from pydantic import ValidationError

    from tests._helpers.candidate_experiment_served_execution import (
        _candidate_experiment_dispatch_failure,
        annual_source_time_limits,
    )

    key = "POLISYOS_TEST_ANNUAL_SOURCE_TIME_LIMITS"
    baseline = timing.CandidateAcquisitionTimeLimits()
    monkeypatch.delenv(key, raising=False)
    selected = annual_source_time_limits()
    assert selected.operation_timeout_seconds == 14400.0
    assert selected.reentry_timeout_seconds == 5400.0
    assert baseline.operation_timeout_seconds == 3600.0
    assert baseline.reentry_timeout_seconds == 1200.0
    monkeypatch.setenv(key, '{"operation_timeout_seconds":1,"reentry_timeout_seconds":0.5}')
    limits = annual_source_time_limits()
    assert limits.reentry_timeout_seconds == 0.5
    expired = _attempt(limits.operation_timeout_seconds, limits.reentry_timeout_seconds, age=2.0)
    with pytest.raises(timing.AcquisitionDeadlineExceededError) as caught:
        expired.enter("reentry")
    (failure,) = _candidate_experiment_dispatch_failure(caught.value).chain
    assert failure.code == "candidate_acquisition_deadline_exceeded"
    assert dict(failure.deadline_phase_seconds).keys() == {"admission"}
    assert timing.CandidateAcquisitionTimeLimits() == baseline
    monkeypatch.setenv(key, '{"operation_timeout_seconds":0}')
    with pytest.raises(ValidationError):
        annual_source_time_limits()


def test_terminal_verification_timing_is_bounded_and_preserves_operation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Print primitive timings while returning or re-raising the original outcome."""
    from tests._helpers import candidate_experiment_served_execution as served_execution

    wall = iter((1.0, 3.0, 4.0, 7.0))
    cpu = iter((10.0, 12.0, 15.0, 16.0))
    monkeypatch.setattr(served_execution, "perf_counter", lambda: next(wall))
    monkeypatch.setattr(served_execution, "process_time", lambda: next(cpu))
    stats = served_execution.CandidateExperimentTerminalVerificationStats()

    success = served_execution._observe_candidate_terminal_verification_stage(
        "owner_full_revalidation", lambda: "same-result", stats
    )
    assert success() == "same-result"

    marker = ValueError("preserve exact failure")

    def fail() -> object:
        raise marker

    refused = served_execution._observe_candidate_terminal_verification_stage(
        "owner_full_revalidation", fail, stats
    )
    with pytest.raises(ValueError) as caught:
        refused()
    assert caught.value is marker

    payload = served_execution._candidate_terminal_verification_timing_payload(stats)
    assert payload["nested_spans_overlap"] is True
    assert payload["stages"] == {
        "owner_full_revalidation": {
            "calls": 2,
            "failures": 1,
            "wall_seconds": 5.0,
            "cpu_seconds": 3.0,
            "max_wall_seconds": 3.0,
        }
    }
    served_execution._emit_candidate_terminal_verification_timing(stats)
    output = capsys.readouterr().out
    assert output.startswith("CANDIDATE_TERMINAL_VERIFICATION_TIMING ")
    assert "same-result" not in output
    assert "preserve exact failure" not in output


@pytest.mark.parametrize("guarded", [False, True])
def test_delivery_timing_includes_head_write_after_catalog_return(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    guarded: bool,
    request: pytest.FixtureRequest,
) -> None:
    """Exercise installation on real owner methods and the delivery boundary."""
    import json

    from tests._helpers import candidate_experiment_served_execution as served

    class ProbeStore:
        def get_acquisition_action_head(self) -> int:
            return 17

        def _execute(self, sql: str, params: tuple[object, ...]) -> int:
            return 1

        def advance_acquisition_action_head(self) -> int:
            self.executed_on = threading.get_ident()
            assert self.get_acquisition_action_head() == 17
            self._execute("INSERT INTO runtime_acquisition_action_heads", ())
            return self.get_acquisition_action_head()

    from polisyos.runtime.http.resilience import guard_runtime_control_store

    target = ProbeStore()
    store = guard_runtime_control_store(target) if guarded else target
    original = ProbeStore.advance_acquisition_action_head
    if guarded:
        request.addfinalizer(store.close)

    def dispatch() -> str:
        assert ProbeStore().advance_acquisition_action_head() == 17
        assert store.advance_acquisition_action_head() == 17
        return "retained"

    with monkeypatch.context() as scope:
        assert (
            served._dispatch_with_terminal_timing(scope, control_store=store, dispatch=dispatch)
            == "retained"
        )
    assert ProbeStore.advance_acquisition_action_head is original
    assert (target.executed_on != threading.get_ident()) is guarded
    payload = json.loads(
        capsys.readouterr().out.split("CANDIDATE_TERMINAL_VERIFICATION_TIMING ")[-1]
    )
    for name in ("control_store_advance", "control_store_insert", "control_store_head_readback"):
        assert payload["stages"][name]["calls"] == 1
