from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Any, NoReturn

import pytest

from polisyos.common.async_tools import get_shared_executor
from polisyos.fabric.connectors.resilience import with_rate_limit
from polisyos.fabric.connectors.resilience.circuit_breaker import (
    CircuitAttemptLease,
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitLeaseError,
)
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeDependencyUnavailableError,
)
from polisyos.runtime.http.resilience import (
    AsyncDependencyGuard,
    BlockingDependencyGuard,
    GuardedDependencyProxy,
    build_runtime_cas_guard,
    build_runtime_control_store_guard,
)


def test_runtime_control_store_guard_reserves_capacity_from_compute() -> None:
    cas_guard = build_runtime_cas_guard()
    control_store_guard = build_runtime_control_store_guard()

    try:
        assert cas_guard._executor is get_shared_executor()
        assert control_store_guard._executor is not get_shared_executor()
        assert control_store_guard._owns_executor is True
    finally:
        cas_guard.close()
        control_store_guard.close()


class _RecordingCircuitBreaker(CircuitBreaker):
    def __init__(self) -> None:
        super().__init__(
            circuit_id="runtime-lease-witness",
            config=CircuitBreakerConfig(failure_threshold=1, min_throughput=1),
        )
        self.released_lease: CircuitAttemptLease | None = None

    def _release_cancelled_lease(self, lease: CircuitAttemptLease | None) -> None:
        self.released_lease = lease
        super()._release_cancelled_lease(lease)


@pytest.mark.asyncio
async def test_runtime_async_cancellation_retires_closed_lease() -> None:
    breaker = _RecordingCircuitBreaker()
    guard = AsyncDependencyGuard(
        dependency_name="runtime-cancellation",
        timeout_seconds=1.0,
        breaker=breaker,
    )
    started = asyncio.Event()

    async def blocked() -> None:
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(guard.run(blocked))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    lease = breaker.released_lease
    assert lease is not None
    with pytest.raises(CircuitLeaseError):
        breaker.record_success(lease)


class _RejectingExecutor:
    def submit(self, *args: Any, **kwargs: Any) -> NoReturn:
        del args, kwargs
        raise RuntimeError("executor is closed")


def test_runtime_executor_submit_failure_retires_closed_lease() -> None:
    breaker = _RecordingCircuitBreaker()
    guard = BlockingDependencyGuard(
        dependency_name="runtime-submit",
        timeout_seconds=1.0,
        breaker=breaker,
        executor=_RejectingExecutor(),  # type: ignore[arg-type]
    )

    with pytest.raises(RuntimeDependencyUnavailableError):
        guard.run(lambda: None)

    lease = breaker.released_lease
    assert lease is not None
    with pytest.raises(CircuitLeaseError):
        breaker.record_success(lease)


def _half_open_plain_breaker(monkeypatch: pytest.MonkeyPatch) -> CircuitBreaker:
    """Create a plain owner whose next admitted attempt is HALF_OPEN."""
    import polisyos.fabric.connectors.resilience.circuit_breaker as breaker_module

    now = [100.0]
    monkeypatch.setattr(breaker_module, "_monotonic", lambda: now[0])
    breaker = CircuitBreaker(
        circuit_id="runtime-plain-half-open",
        config=CircuitBreakerConfig(
            failure_threshold=1,
            min_throughput=1,
            success_threshold=1,
            half_open_max_calls=1,
            timeout_seconds=1.0,
        ),
    )
    breaker.record_failure()
    assert breaker.is_open()
    now[0] += 2.0
    return breaker


@pytest.mark.asyncio
async def test_runtime_async_plain_breaker_releases_half_open_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker = _half_open_plain_breaker(monkeypatch)
    guard = AsyncDependencyGuard(
        dependency_name="runtime-plain-half-open-cancel",
        timeout_seconds=5.0,
        breaker=breaker,
    )
    started = asyncio.Event()

    async def blocked() -> None:
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(guard.run(blocked))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert breaker.is_half_open()
        assert breaker.get_stats()["half_open_calls"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert breaker.get_stats()["half_open_calls"] == 0
        replacement = breaker.acquire_attempt()
        assert replacement is not None
        breaker.record_success(replacement)
        assert breaker.is_closed()
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


def test_runtime_blocking_plain_breaker_releases_half_open_on_submit_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker = _half_open_plain_breaker(monkeypatch)
    guard = BlockingDependencyGuard(
        dependency_name="runtime-plain-half-open-submit",
        timeout_seconds=1.0,
        breaker=breaker,
        executor=_RejectingExecutor(),  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(RuntimeDependencyUnavailableError):
            guard.run(lambda: pytest.fail("provider must not run"))
        assert breaker.is_half_open()
        assert breaker.get_stats()["half_open_calls"] == 0
        replacement = breaker.acquire_attempt()
        assert replacement is not None
        breaker.record_success(replacement)
        assert breaker.is_closed()
    finally:
        guard.close()


def _half_open_recording_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_RecordingCircuitBreaker, list[float]]:
    """Enter HALF_OPEN through the real breaker and a controlled monotonic clock."""
    import polisyos.fabric.connectors.resilience.circuit_breaker as breaker_module

    now = [100.0]
    monkeypatch.setattr(breaker_module, "_monotonic", lambda: now[0])
    breaker = _RecordingCircuitBreaker()
    breaker.record_failure()
    assert breaker.is_open()
    now[0] += breaker.config.timeout_seconds + 1.0
    return breaker, now


@pytest.mark.asyncio
async def test_runtime_async_cancellation_releases_half_open_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker, _now = _half_open_recording_breaker(monkeypatch)
    guard = AsyncDependencyGuard(
        dependency_name="runtime-half-open-cancel",
        timeout_seconds=5.0,
        breaker=breaker,
    )
    started = asyncio.Event()

    async def blocked() -> None:
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(guard.run(blocked))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert breaker.is_half_open()
        assert breaker.acquire_attempt() is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        retired = breaker.released_lease
        assert retired is not None and retired.owns_half_open_slot
        replacement = breaker.acquire_attempt()
        assert replacement is not None and replacement.owns_half_open_slot
        with pytest.raises(CircuitLeaseError):
            breaker.record_success(retired)
        assert breaker.acquire_attempt() is None
        breaker.record_success(replacement)
        assert breaker.is_half_open()
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_native_breaker_cancellation_notifies_legacy_override() -> None:
    breaker = _RecordingCircuitBreaker()
    started = asyncio.Event()

    async def blocked() -> None:
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(breaker.execute(blocked))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        retired = breaker.released_lease
        assert retired is not None
        with pytest.raises(CircuitLeaseError):
            breaker.record_success(retired)
        assert breaker.can_attempt()
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_local_rate_refusal_does_not_invoke_legacy_cancel_hook() -> None:
    breaker = _RecordingCircuitBreaker()

    @with_rate_limit(rate_limit_rps=0.0)
    async def provider() -> str:
        raise AssertionError("local admission must precede provider")

    with pytest.raises(ValueError, match="rate_limit_rps"):
        await breaker.execute(provider)
    assert breaker.released_lease is None
    assert breaker.is_closed()

    async def healthy() -> str:
        return "healthy"

    assert await breaker.execute(healthy) == "healthy"


class _ObservedThreadPool(ThreadPoolExecutor):
    """Expose the actual Future produced for a queued guard operation."""

    def __init__(self, *, max_workers: int = 1) -> None:
        super().__init__(max_workers=max_workers)
        self.capture = False
        self.submitted = threading.Event()
        self.captured_future: Future[Any] | None = None

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        future = super().submit(fn, *args, **kwargs)
        if self.capture:
            self.captured_future = future
            self.submitted.set()
        return future


def test_blocking_guard_preserves_on_time_backend_timeout_and_breaker_policy() -> None:
    error = TimeoutError("backend timeout; test-only detail")
    breaker = _RecordingCircuitBreaker()
    guard = BlockingDependencyGuard(
        dependency_name="test-backend",
        timeout_seconds=1.0,
        breaker=breaker,
    )

    def backend() -> None:
        raise error

    try:
        with pytest.raises(TimeoutError) as caught:
            guard.run(backend)
        assert caught.value is error
        assert not isinstance(caught.value, RuntimeDependencyTimeoutError)
        assert breaker.is_closed()
    finally:
        guard.close()


def test_blocking_guard_preserves_backend_timeout_unavailability_classification() -> None:
    error = TimeoutError("backend raised its own timeout")
    breaker = _RecordingCircuitBreaker()
    guard = BlockingDependencyGuard(
        dependency_name="test-backend",
        timeout_seconds=1.0,
        breaker=breaker,
        unavailable_exception_types=(OSError,),
    )

    def backend() -> None:
        raise error

    try:
        with pytest.raises(RuntimeDependencyUnavailableError) as caught:
            guard.run(backend)
        assert caught.value.__cause__ is error
        assert breaker.is_open()
    finally:
        guard.close()


@pytest.mark.parametrize("raises_timeout", [False, True])
def test_blocking_guard_accepts_finished_outcome_before_delayed_future_delivery(
    raises_timeout: bool,
) -> None:
    """A completed callable, not the delayed Future publication, owns timing."""
    published = threading.Event()
    release = threading.Event()
    error = TimeoutError("completed before deadline")
    returned = object()
    callbacks: list[Future[Any]] = []

    class DelayedFuturePublication(ThreadPoolExecutor):
        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
            def invoke() -> Any:
                try:
                    return fn(*args, **kwargs)
                finally:
                    published.set()
                    release.wait(timeout=5)

            return super().submit(invoke)

    executor = DelayedFuturePublication(max_workers=1)
    breaker = _RecordingCircuitBreaker()
    guard = BlockingDependencyGuard(
        dependency_name="test-delayed-publication",
        timeout_seconds=0.15,
        breaker=breaker,
        executor=executor,
    )

    def backend() -> object:
        if raises_timeout:
            raise error
        return returned

    try:
        snapshot = replace(guard._snapshot(), on_timeout=callbacks.append)
        if raises_timeout:
            with pytest.raises(TimeoutError) as caught:
                guard._run_snapshot(snapshot, backend)
            assert caught.value is error
        else:
            assert guard._run_snapshot(snapshot, backend) is returned
        assert published.is_set()
        assert callbacks == []
        assert breaker.is_closed()
    finally:
        release.set()
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)


def test_blocking_guard_queued_deadline_cancels_without_late_callback() -> None:
    executor = _ObservedThreadPool()
    entered = threading.Event()
    release = threading.Event()
    callbacks: list[Future[Any]] = []
    breaker = _RecordingCircuitBreaker()
    guard = BlockingDependencyGuard(
        dependency_name="test-queued",
        timeout_seconds=0.15,
        breaker=breaker,
        executor=executor,
    )

    def occupy() -> None:
        entered.set()
        release.wait(timeout=5)

    try:
        executor.submit(occupy)
        assert entered.wait(timeout=2)
        executor.capture = True
        snapshot = replace(guard._snapshot(), on_timeout=callbacks.append)
        with pytest.raises(RuntimeDependencyTimeoutError) as caught:
            guard._run_snapshot(snapshot, lambda: pytest.fail("queued call ran"))
        diagnostic = caught.value.diagnostic()  # type: ignore[attr-defined]
        assert diagnostic["wait_disposition"] == "cancelled_before_start"
        assert diagnostic["queue_wait_seconds"] is None
        assert executor.captured_future is not None and executor.captured_future.cancelled()
        assert callbacks == []
        assert breaker.is_open()
    finally:
        release.set()
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)


def test_guard_shutdown_seals_only_its_operations_on_a_shared_executor() -> None:
    executor = _ObservedThreadPool(max_workers=2)
    callers = ThreadPoolExecutor(max_workers=3)
    owned = GuardedDependencyProxy(
        target=object(),
        guard=BlockingDependencyGuard(
            dependency_name="owned-dependency",
            timeout_seconds=5,
            breaker=_RecordingCircuitBreaker(),
            executor=executor,
        ),
    )
    sibling = GuardedDependencyProxy(
        target=object(),
        guard=BlockingDependencyGuard(
            dependency_name="other-dependency",
            timeout_seconds=5,
            breaker=_RecordingCircuitBreaker(),
            executor=executor,
        ),
    )
    owner_entered = threading.Event()
    sibling_entered = threading.Event()
    release_owned = threading.Event()
    release_sibling = threading.Event()

    def owned_call() -> int:
        owner_entered.set()
        assert release_owned.wait(5)
        return owned.run_operation(lambda: 17)

    def sibling_call() -> int:
        sibling_entered.set()
        assert release_sibling.wait(5)
        return 21

    try:
        running = callers.submit(owned.run_operation, owned_call)
        unrelated = callers.submit(sibling.run_operation, sibling_call)
        assert owner_entered.wait(2) and sibling_entered.wait(2)
        executor.capture = True
        queued = callers.submit(owned.run_operation, lambda: pytest.fail("sealed queue ran"))
        assert executor.submitted.wait(2)

        admitted = owned.seal_for_shutdown()
        assert len(admitted) == 2
        assert executor.captured_future in admitted
        assert executor.captured_future is not None and executor.captured_future.cancelled()
        assert sum(operation.running() for operation in admitted) == 1
        with pytest.raises(FutureCancelledError):
            queued.result(timeout=2)
        with pytest.raises(RuntimeDependencyUnavailableError, match="guard is draining"):
            owned.run_operation(lambda: pytest.fail("sealed guard admitted new work"))

        release_owned.set()
        assert running.result(timeout=2) == 17
        assert all(operation.done() for operation in admitted)
        assert not unrelated.done()
        owned.close()
        assert sibling.run_operation(lambda: 22) == 22
        release_sibling.set()
        assert unrelated.result(timeout=2) == 21
    finally:
        release_owned.set()
        release_sibling.set()
        owned.close()
        sibling.close()
        callers.shutdown(wait=True, cancel_futures=True)
        executor.shutdown(wait=True, cancel_futures=True)


def test_blocking_guard_running_deadline_retains_future_and_late_backend_exception() -> None:
    entered = threading.Event()
    release = threading.Event()
    callbacks: list[Future[Any]] = []
    backend_error = TimeoutError("late backend timeout")
    breaker = _RecordingCircuitBreaker()
    guard = BlockingDependencyGuard(
        dependency_name="test-running",
        timeout_seconds=0.15,
        breaker=breaker,
    )

    def backend() -> None:
        entered.set()
        release.wait(timeout=5)
        raise backend_error

    try:
        snapshot = replace(guard._snapshot(), on_timeout=callbacks.append)
        with pytest.raises(RuntimeDependencyTimeoutError) as caught:
            guard._run_snapshot(snapshot, backend)
        assert entered.is_set()
        assert len(callbacks) == 1 and callbacks[0].running()
        diagnostic = caught.value.diagnostic()  # type: ignore[attr-defined]
        assert diagnostic["timeout_seconds"] == 0.15
        assert diagnostic["wait_disposition"] == "running_at_observation"
        assert diagnostic["operation"]["qualname"].endswith(".backend")
        assert "late backend timeout" not in str(diagnostic)
        assert breaker.is_open()
        release.set()
        with pytest.raises(TimeoutError) as late:
            callbacks[0].result(timeout=2)
        assert late.value is backend_error
        assert len(callbacks) == 1
    finally:
        release.set()
        guard.close()


def test_blocking_guard_rejects_late_backend_error_even_if_future_has_finished() -> None:
    release = threading.Event()
    error = TimeoutError("backend finished after wait deadline")
    callbacks: list[Future[Any]] = []

    class LateDeliveryExecutor(ThreadPoolExecutor):
        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
            future = super().submit(fn, *args, **kwargs)
            actual_result = future.result

            def after_wait(timeout: float | None = None) -> Any:
                try:
                    return actual_result(timeout=timeout)
                except TimeoutError:
                    # The waiting thread is scheduled only after the deadline;
                    # let the actual callable finish before returning control.
                    release.set()
                    return actual_result(timeout=3)

            future.result = after_wait  # type: ignore[method-assign]
            return future

    executor = LateDeliveryExecutor(max_workers=1)
    guard = BlockingDependencyGuard(
        dependency_name="test-late-finished",
        timeout_seconds=0.15,
        breaker=_RecordingCircuitBreaker(),
        executor=executor,
    )

    def backend() -> None:
        release.wait(timeout=5)
        raise error

    try:
        snapshot = replace(guard._snapshot(), on_timeout=callbacks.append)
        with pytest.raises(RuntimeDependencyTimeoutError) as caught:
            guard._run_snapshot(snapshot, backend)
        diagnostic = caught.value.diagnostic()  # type: ignore[attr-defined]
        assert diagnostic["wait_disposition"] == "finished_after_deadline"
        assert len(callbacks) == 1 and callbacks[0].done()
        with pytest.raises(TimeoutError) as late:
            callbacks[0].result(timeout=1)
        assert late.value is error
    finally:
        release.set()
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)


def test_nested_guard_preserves_on_time_backend_timeout() -> None:
    guard = build_runtime_control_store_guard()
    error = TimeoutError("nested backend timeout")

    def backend() -> None:
        raise error

    try:
        with pytest.raises(RuntimeDependencyUnavailableError) as caught:
            guard.run(lambda: guard.run(backend))
        assert caught.value.__cause__ is error
    finally:
        guard.close()


def test_blocking_guard_forwards_dependency_keyword_named_guard() -> None:
    owner = build_runtime_control_store_guard()

    def read(*, guard: str) -> tuple[str, int]:
        return guard, threading.get_ident()

    try:
        value, worker = owner.run(read, guard="dependency value")
        assert value == "dependency value"
        assert worker != threading.get_ident()
    finally:
        owner.close()


def test_blocking_guard_cancelled_future_releases_half_open_before_late_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker, _now = _half_open_recording_breaker(monkeypatch)
    executor = _ObservedThreadPool()
    worker_started = threading.Event()
    release_worker = threading.Event()
    guard_finished = threading.Event()
    outcomes: list[BaseException] = []

    def hold_worker() -> None:
        worker_started.set()
        release_worker.wait(timeout=5)

    guard = BlockingDependencyGuard(
        dependency_name="runtime-half-open-future",
        timeout_seconds=5.0,
        breaker=breaker,
        executor=executor,
    )

    def run_guard() -> None:
        try:
            guard.run(lambda: "must-not-start")
        except BaseException as error:
            outcomes.append(error)
        finally:
            guard_finished.set()

    thread = threading.Thread(target=run_guard)
    try:
        executor.submit(hold_worker)
        assert worker_started.wait(timeout=2)
        executor.capture = True
        thread.start()
        assert executor.submitted.wait(timeout=2)
        future = executor.captured_future
        assert future is not None
        assert future.cancel()
        assert guard_finished.wait(timeout=2)
        assert len(outcomes) == 1 and isinstance(outcomes[0], FutureCancelledError)

        retired = breaker.released_lease
        assert retired is not None and retired.owns_half_open_slot
        replacement = breaker.acquire_attempt()
        assert replacement is not None and replacement.owns_half_open_slot
        callbacks: list[tuple[bool, int, bool]] = []
        caller_thread = threading.get_ident()

        def late_callback(completed: Future[Any]) -> None:
            try:
                breaker.record_success(retired)
            except CircuitLeaseError:
                rejected = True
            else:
                rejected = False
            callbacks.append((completed.cancelled(), threading.get_ident(), rejected))

        future.add_done_callback(late_callback)
        assert callbacks == [(True, caller_thread, True)]
        assert breaker.acquire_attempt() is None
        breaker.record_success(replacement)
        next_probe = breaker.acquire_attempt()
        assert next_probe is not None
        breaker._release_cancelled_lease(next_probe)
    finally:
        release_worker.set()
        if thread.ident is not None:
            thread.join(timeout=5)
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)
    assert not thread.is_alive()


def test_guard_late_shared_future_callback_keeps_new_half_open_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.common.async_tools import _SharedExecutor

    breaker, now = _half_open_recording_breaker(monkeypatch)
    owner = _SharedExecutor(max_workers=1, max_queued=2)
    submitted: list[Future[Any]] = []
    original_submit = owner.submit

    def capture_submit(*args: Any, **kwargs: Any) -> Future[Any]:
        future = original_submit(*args, **kwargs)
        submitted.append(future)
        return future

    monkeypatch.setattr(owner, "submit", capture_submit)
    guard = BlockingDependencyGuard(
        dependency_name="runtime-late-shared-future",
        timeout_seconds=2.0,
        breaker=breaker,
        executor=owner,
    )
    entered = threading.Event()
    release = threading.Event()

    def producer() -> str:
        entered.set()
        if not release.wait(timeout=8):
            raise RuntimeError("late producer test watchdog expired")
        return "late-result"

    try:
        with ThreadPoolExecutor(max_workers=1) as caller:
            guarded = caller.submit(guard.run, producer)
            assert entered.wait(timeout=3)
            with pytest.raises(RuntimeDependencyTimeoutError):
                guarded.result(timeout=5)
        assert breaker.is_open()
        assert len(submitted) == 1
        now[0] += breaker.config.timeout_seconds + 1.0
        replacement = breaker.acquire_attempt()
        assert replacement is not None and replacement.owns_half_open_slot
        assert breaker.acquire_attempt() is None

        release.set()
        owner_future = submitted[0]
        assert owner_future.result(timeout=3) == "late-result"
        observed: list[tuple[str, int]] = []

        def late_callback(done: Future[Any]) -> None:
            observed.append((done.result(), breaker.get_stats()["half_open_calls"]))

        # The test installs this observer after actual producer completion.
        owner_future.add_done_callback(late_callback)
        assert observed == [("late-result", 1)]
        assert breaker.is_half_open()
        assert breaker.acquire_attempt() is None
        breaker.record_success(replacement)
    finally:
        release.set()
        guard.close()
        owner.shutdown(wait=True, cancel_futures=True)


def test_nested_guarded_operation_keeps_one_worker_and_context() -> None:
    guard = build_runtime_control_store_guard()
    caller = threading.get_ident()
    try:
        outer, nested = guard.run(lambda: (threading.get_ident(), guard.run(threading.get_ident)))
        assert outer == nested
        assert outer != caller
    finally:
        guard.close()


def test_nested_guarded_operation_retains_outer_deadline() -> None:
    guard = build_runtime_control_store_guard()
    guard._timeout_seconds = 0.1
    entered = threading.Event()
    release = threading.Event()

    def _blocked() -> None:
        entered.set()
        release.wait(timeout=5)

    try:
        with pytest.raises(RuntimeDependencyTimeoutError):
            guard.run(lambda: guard.run(_blocked))
        assert entered.is_set()
    finally:
        release.set()
        guard.close()


def test_other_threads_cannot_inherit_inline_guard_execution() -> None:
    guard = build_runtime_control_store_guard()
    try:

        def _outer() -> tuple[int, int]:
            with ThreadPoolExecutor(max_workers=1) as other:

                def _other() -> tuple[int, int]:
                    return threading.get_ident(), guard.run(threading.get_ident)

                return other.submit(_other).result(timeout=5)

        submitting_thread, guarded_thread = guard.run(_outer)
        assert submitting_thread != guarded_thread
    finally:
        guard.close()


@pytest.mark.parametrize("caught", [False, True])
def test_nested_dependency_failure_counts_once_even_when_recovered(caught: bool) -> None:
    guard = build_runtime_control_store_guard()
    outcomes: list[str] = []
    success = guard._breaker.record_success
    failure = guard._breaker.record_failure

    def _success(*args, **kwargs) -> None:
        outcomes.append("success")
        success(*args, **kwargs)

    def _failure(*args, **kwargs) -> None:
        outcomes.append("failure")
        failure(*args, **kwargs)

    guard._breaker.record_success = _success
    guard._breaker.record_failure = _failure

    def _unavailable() -> None:
        raise sqlite3.OperationalError("actual nested store failure")

    def _operation() -> None:
        if caught:
            with pytest.raises(RuntimeDependencyUnavailableError) as error:
                guard.run(_unavailable)
            assert isinstance(error.value.__cause__, sqlite3.OperationalError)
        else:
            guard.run(_unavailable)

    try:
        if caught:
            guard.run(_operation)
        else:
            with pytest.raises(RuntimeDependencyUnavailableError):
                guard.run(_operation)
        assert outcomes == ["failure"]
    finally:
        guard.close()


def test_guarded_store_ambient_enforcement_retains_runtime_guard(tmp_path) -> None:
    from polisyos.core.artifacts.backends.config import (
        with_ambient_ownership_enforcement_if_supported,
    )
    from polisyos.core.artifacts.ownership import ArtifactOwnershipError
    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.resilience import GuardedDependencyProxy, guard_runtime_cas

    raw_store = FileSystemCAS(tmp_path / "guarded-cas")
    guarded_store = guard_runtime_cas(raw_store)
    active_store = with_ambient_ownership_enforcement_if_supported(guarded_store)

    assert isinstance(active_store, GuardedDependencyProxy)
    assert active_store is not guarded_store
    assert active_store._guard is guarded_store._guard
    with tenant_scope(None, tenant_id="tenant-a"):
        artifact_ref = active_store.put_bytes(
            b"tenant-a guard-bound artifact",
            PutOptions(kind="test.guard_bound_custody", media_type="text/plain"),
        )
        assert active_store.get_bytes(artifact_ref) == b"tenant-a guard-bound artifact"
    with tenant_scope(None, tenant_id="tenant-b"):
        with pytest.raises(ArtifactOwnershipError):
            active_store.get_bytes(artifact_ref)
        assert raw_store.get_bytes(artifact_ref) == b"tenant-a guard-bound artifact"

    ambient_store = FileSystemCAS(tmp_path / "idempotent-cas").with_ambient_ownership_enforcement()
    ambient_guard = guard_runtime_cas(ambient_store)
    assert with_ambient_ownership_enforcement_if_supported(ambient_guard) is ambient_guard


def test_registered_snapshot_read_never_dispatches_to_an_instance_shadow(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import MethodType

    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.runtime.http import resilience

    backend = FileSystemCAS(tmp_path / "cas", tenant_id="tenant-a", cell_id="cell-a")
    ref = backend.put_json(
        {"observation": 1},
        PutOptions(kind="test.guarded_snapshot", media_type="application/json"),
        return_selected_profile=True,
    )
    expected = backend.read_selected_core_json_snapshot(ref)
    assert expected is not None
    guarded = resilience.guard_runtime_cas(backend)
    calls = []

    def substituted_reader(self, selector):
        calls.append(selector)
        return None

    try:
        monkeypatch.setattr(
            backend, "read_selected_core_json_snapshot", MethodType(substituted_reader, backend)
        )
        assert resilience._read_guarded_selected_core_json_snapshot(guarded, ref) == expected
        assert calls == []
    finally:
        guarded.close()


@pytest.mark.parametrize("changed_owner", [False, True])
def test_stock_cas_read_retries_only_with_the_same_effective_owner(
    tmp_path, monkeypatch: pytest.MonkeyPatch, changed_owner: bool
) -> None:
    """Time out one actual CAS read, then observe the rechecked caller scope."""
    from polisyos.core.artifacts import ArtifactWriteOptions
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.core.security.tenant_context import (
        clear_tenant_context,
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )
    from polisyos.runtime.http import resilience

    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.75")
    backend = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    guarded = resilience.guard_runtime_cas(backend)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    reads: list[None] = []
    owner_tokens = []
    original_read = backend._read_verified_blob
    original_log = resilience._log_runtime_cas_guard_failure

    def hold_first_read(*args: Any, **kwargs: Any) -> bytes:
        reads.append(None)
        first = len(reads) == 1
        try:
            if first:
                started.set()
                assert release.wait(5)
            return original_read(*args, **kwargs)
        finally:
            if first:
                finished.set()

    def observe_timeout(snapshot, func, *, error=None, timed_out=False) -> None:
        original_log(snapshot, func, error=error, timed_out=timed_out)
        if timed_out:
            assert started.is_set()
            if changed_owner:
                owner_tokens.append(
                    set_current_access_scope(
                        AccessScope.for_service(
                            tenant_id="tenant-b", cell_id="cell-b", spiffe_id="spiffe://test/read"
                        )
                    )
                )
            release.set()

    monkeypatch.setattr(backend, "_read_verified_blob", hold_first_read)
    monkeypatch.setattr(resilience, "_log_runtime_cas_guard_failure", observe_timeout)
    with clear_tenant_context(), tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        ref = backend.put_bytes(
            b"owned by A",
            ArtifactWriteOptions(kind="test.ambient_retry", media_type="text/plain"),
            return_selected_profile=True,
        )
        try:
            if changed_owner:
                with pytest.raises(RuntimeDependencyTimeoutError) as refused:
                    guarded.get_bytes(ref)
                assert refused.value.code == "content_addressed_storage_timeout"
                assert len(reads) == 1
            else:
                assert guarded.get_bytes(ref) == b"owned by A"
                assert len(reads) == 2
        finally:
            release.set()
            for token in reversed(owner_tokens):
                reset_current_access_scope(token)
            guarded.close()
            if started.is_set():
                assert finished.wait(5)


def test_runtime_cas_guard_logs_bounded_failures_and_ignores_missing_artifact(tmp_path) -> None:
    import shutil
    from io import StringIO

    from loguru import logger as loguru_logger

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.runtime.http.resilience import BlockingDependencyGuard

    broken_root = tmp_path / "private-cas-root"
    store = FileSystemCAS(broken_root)
    shutil.rmtree(broken_root)
    broken_root.write_text("not-a-directory", encoding="utf-8")
    healthy_store = FileSystemCAS(tmp_path / "healthy-cas")
    artifact_id = "sha256:" + "a" * 64

    output = StringIO()
    captured_records: list[dict[str, Any]] = []
    failure_counts_at_log: list[int] = []
    breaker = CircuitBreaker(
        circuit_id="test-runtime-cas-observability",
        config=CircuitBreakerConfig(failure_threshold=3, min_throughput=1),
    )

    def capture(message: Any) -> None:
        output.write(str(message))
        captured_records.append(dict(message.record))
        if message.record["extra"].get("event") == "runtime_dependency_guard_failure_observed":
            failure_counts_at_log.append(len(breaker._failure_timestamps))

    sink_id = loguru_logger.add(capture, level="WARNING", format="{message}")
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cas-guard-test")
    guard = BlockingDependencyGuard(
        dependency_name="content_addressed_storage",
        timeout_seconds=0.3,
        breaker=breaker,
        executor=executor,
        unavailable_exception_predicate=lambda error: isinstance(error, OSError)
        and not isinstance(error, FileNotFoundError | PermissionError),
    )
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_read() -> None:
        started.set()
        try:
            release.wait(timeout=5)
        finally:
            finished.set()

    try:
        with pytest.raises(RuntimeDependencyTimeoutError):
            guard.run(blocked_read)
        assert started.wait(timeout=1)
        release.set()
        assert finished.wait(timeout=2)

        with pytest.raises(RuntimeDependencyUnavailableError) as unavailable:
            guard.run(store.get_bytes, artifact_id)
        assert isinstance(unavailable.value.__cause__, NotADirectoryError)

        with pytest.raises(FileNotFoundError):
            guard.run(healthy_store.get_bytes, artifact_id)

        assert breaker.is_closed()
        assert len(breaker._failure_timestamps) == 2

        events = [
            record
            for record in captured_records
            if record["extra"].get("event") == "runtime_dependency_guard_failure_observed"
        ]
        assert len(events) == 2
        timeout_event = next(
            record for record in events if record["extra"]["failure_kind"] == "timeout"
        )
        os_error_event = next(
            record for record in events if record["extra"]["failure_kind"] == "os_error"
        )
        assert timeout_event["extra"]["dependency"] == "content_addressed_storage"
        assert timeout_event["extra"]["policy_timeout_seconds"] == 0.3
        assert timeout_event["extra"]["operation_label"] == "not_established"
        assert timeout_event["extra"]["error_kind"] == "wait_timeout"
        assert os_error_event["extra"]["operation_label"] == "cas_get_bytes"
        assert os_error_event["extra"]["error_kind"] == "not_a_directory"
        assert failure_counts_at_log == [1, 2]

        message_text = output.getvalue()
        assert "failure_kind=timeout" in message_text
        assert "policy_timeout_seconds=0.3" in message_text
        assert "failure_kind=os_error" in message_text
        assert "operation_label=cas_get_bytes" in message_text
        assert "error_kind=not_a_directory" in message_text
        assert str(broken_root) not in message_text
        assert "not-a-directory" not in message_text
        structured_text = repr([record["extra"] for record in events])
        assert str(broken_root) not in structured_text
        assert "not-a-directory" not in structured_text
    finally:
        release.set()
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)
        loguru_logger.remove(sink_id)
    assert finished.is_set()


@pytest.mark.parametrize("late_failure", [False, True])
def test_runtime_cas_guard_logs_stock_json_write_phase_on_timeout(
    tmp_path, monkeypatch: pytest.MonkeyPatch, late_failure: bool
) -> None:
    from io import StringIO

    from loguru import logger as loguru_logger

    from polisyos.core.artifacts import store as store_module
    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.core.canon.canon_json import CanonSpec

    output = StringIO()
    captured_records: list[dict[str, Any]] = []

    def capture(message: Any) -> None:
        output.write(str(message))
        captured_records.append(dict(message.record))

    sink_id = loguru_logger.add(capture, level="WARNING", format="{message}")
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    class ControlledWriterExecutor(ThreadPoolExecutor):
        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
            future = super().submit(fn, *args, **kwargs)
            if not entered.wait(timeout=2):
                release.set()
                raise RuntimeError("controlled writer did not reach the phase latch")
            if late_failure:
                actual_result = future.result

                def deliver_late_failure(timeout: float | None = None) -> Any:
                    try:
                        return actual_result(timeout=timeout)
                    except TimeoutError:
                        release.set()
                        return actual_result(timeout=3)

                future.result = deliver_late_failure  # type: ignore[method-assign]
            return future

    executor = ControlledWriterExecutor(max_workers=1, thread_name_prefix="cas-write-phase-test")
    breaker = CircuitBreaker(
        circuit_id="test-runtime-cas-write-phase",
        config=CircuitBreakerConfig(failure_threshold=2, min_throughput=1),
    )
    guard = BlockingDependencyGuard(
        dependency_name="content_addressed_storage",
        timeout_seconds=0.1,
        breaker=breaker,
        executor=executor,
    )
    store = FileSystemCAS(tmp_path / "write-phase-cas")
    original_canonicalize = store_module._encode_core_canonical_bytes_raw

    def delayed_canonicalize(obj: object, canon_spec: CanonSpec) -> bytes:
        entered.set()
        try:
            if not release.wait(timeout=5):
                raise RuntimeError("controlled CAS phase wait expired")
            if late_failure:
                raise RuntimeError("controlled late CAS failure")
            return original_canonicalize(obj, canon_spec)
        finally:
            completed.set()

    monkeypatch.setattr(store_module, "_encode_core_canonical_bytes_raw", delayed_canonicalize)
    try:
        with pytest.raises(RuntimeDependencyTimeoutError) as caught:
            guard.run(
                store.put_json,
                {"payload": "diagnostic-payload-must-not-appear"},
                PutOptions(kind="test.cas_write_phase", media_type="application/json"),
            )
        assert entered.wait(timeout=1)
        assert caught.value.code == "content_addressed_storage_timeout"

        events = [
            record
            for record in captured_records
            if record["extra"].get("event") == "runtime_dependency_guard_failure_observed"
        ]
        assert len(events) == 1
        event = events[0]["extra"]
        assert event["failure_kind"] == "timeout"
        assert event["operation_label"] == "cas_put_json"
        assert event["policy_timeout_seconds"] == 0.1
        assert event["write_phase"] == "json_canonicalization"
        assert event["write_phase_status"] == ("failed" if late_failure else "active")
        assert event["write_phase_elapsed_seconds"] >= 0.08
        assert event["write_completed_phases"] == ()
        assert len(breaker._failure_timestamps) == 1
        assert breaker.is_closed()

        message_text = output.getvalue()
        assert "write_phase=json_canonicalization" in message_text
        assert "write_phase_elapsed_seconds=" in message_text
        assert "diagnostic-payload-must-not-appear" not in message_text
        assert str(tmp_path) not in message_text
    finally:
        release.set()
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)
        loguru_logger.remove(sink_id)
    assert completed.is_set()


def test_runtime_cas_guard_logs_stock_json_writer_cancelled_before_start(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO
    from types import MethodType

    from loguru import logger as loguru_logger

    from polisyos.core.artifacts import store as store_module
    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions

    output = StringIO()
    captured_records: list[dict[str, Any]] = []

    def capture(message: Any) -> None:
        output.write(str(message))
        captured_records.append(dict(message.record))

    sink_id = loguru_logger.add(capture, level="WARNING", format="{message}")
    executor = _ObservedThreadPool()
    breaker = CircuitBreaker(
        circuit_id="test-runtime-cas-write-queued",
        config=CircuitBreakerConfig(failure_threshold=2, min_throughput=1),
    )
    guard = BlockingDependencyGuard(
        dependency_name="content_addressed_storage",
        timeout_seconds=0.15,
        breaker=breaker,
        executor=executor,
    )
    store = FileSystemCAS(tmp_path / "queued-write-cas")
    assert store_module._filesystem_cas_write_phase_observer(store.put_json) is not None
    assert store_module._filesystem_cas_write_phase_observer(store.put_bytes) is None

    def replacement_put_json(self: FileSystemCAS, *args: Any, **kwargs: Any) -> None:
        del self, args, kwargs

    with monkeypatch.context() as replacement:
        replacement.setattr(FileSystemCAS, "put_json", replacement_put_json)
        assert store_module._filesystem_cas_write_phase_observer(store.put_json) is None
    assert store_module._filesystem_cas_write_phase_observer(store.put_json) is not None

    with monkeypatch.context() as replacement:
        replacement.setattr(
            store,
            "put_json",
            MethodType(replacement_put_json, store),
        )
        assert store_module._filesystem_cas_write_phase_observer(store.put_json) is None
    assert store_module._filesystem_cas_write_phase_observer(store.put_json) is None
    delattr(store, "put_json")
    assert store_module._filesystem_cas_write_phase_observer(store.put_json) is not None
    for downstream_method in ("put_bytes", "_put_blob_and_manifest_once"):
        with monkeypatch.context() as replacement:
            replacement.setattr(FileSystemCAS, downstream_method, replacement_put_json)
            assert store_module._filesystem_cas_write_phase_observer(store.put_json) is None
        assert store_module._filesystem_cas_write_phase_observer(store.put_json) is not None

        with monkeypatch.context() as replacement:
            replacement.setattr(
                store,
                downstream_method,
                MethodType(replacement_put_json, store),
            )
            assert store_module._filesystem_cas_write_phase_observer(store.put_json) is None
        assert store_module._filesystem_cas_write_phase_observer(store.put_json) is None
        delattr(store, downstream_method)
        assert store_module._filesystem_cas_write_phase_observer(store.put_json) is not None

    occupant_started = threading.Event()
    release_occupant = threading.Event()

    def occupy_worker() -> None:
        occupant_started.set()
        release_occupant.wait(timeout=5)

    try:
        executor.submit(occupy_worker)
        assert occupant_started.wait(timeout=2)
        executor.capture = True
        with pytest.raises(RuntimeDependencyTimeoutError) as caught:
            guard.run(
                store.put_json,
                {"payload": "queued-write-must-not-run"},
                PutOptions(kind="test.cas_write_queued", media_type="application/json"),
            )
        assert caught.value.code == "content_addressed_storage_timeout"
        assert executor.submitted.wait(timeout=1)
        assert executor.captured_future is not None and executor.captured_future.cancelled()

        events = [
            record
            for record in captured_records
            if record["extra"].get("event") == "runtime_dependency_guard_failure_observed"
        ]
        assert len(events) == 1
        event = events[0]["extra"]
        assert event["operation_label"] == "cas_put_json"
        assert event["write_phase_status"] == "not_started"
        assert event["write_phase"] == "not_started"
        assert event["write_phase_elapsed_seconds"] is None
        assert event["write_completed_phases"] == ()
        assert len(breaker._failure_timestamps) == 1
        assert breaker.is_closed()
        assert "queued-write-must-not-run" not in output.getvalue()
        assert str(tmp_path) not in output.getvalue()
    finally:
        release_occupant.set()
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)
        loguru_logger.remove(sink_id)


@pytest.mark.parametrize(
    ("dependency_name", "expects_cas_event"),
    [("content_addressed_storage", True), ("control_plane_store", False)],
)
def test_runtime_guard_diagnostic_ignores_hostile_nested_exception_and_symbols(
    dependency_name: str,
    expects_cas_event: bool,
) -> None:
    from io import StringIO

    from loguru import logger as loguru_logger

    from polisyos.runtime.http.resilience import BlockingDependencyGuard

    class HostileNestedError(Exception):
        def __init__(self) -> None:
            super().__init__()
            self.cause_accesses = 0

        def __getattribute__(self, name: str) -> Any:
            if name == "__cause__":
                accesses = object.__getattribute__(self, "cause_accesses")
                object.__setattr__(self, "cause_accesses", accesses + 1)
                raise AssertionError("hostile-cause-token")
            return super().__getattribute__(name)

        def __str__(self) -> str:
            return "hostile-message-token"

    hostile_error = HostileNestedError()

    def nested_unavailable_operation() -> None:
        raise hostile_error

    def outer_operation() -> None:
        guard.run(nested_unavailable_operation)

    original_module = outer_operation.__module__
    original_qualname = outer_operation.__qualname__
    outer_operation.__module__ = "private.token.module"
    outer_operation.__qualname__ = "private.token.qualname"

    output = StringIO()
    captured_records: list[dict[str, Any]] = []
    failure_counts_at_log: list[int] = []
    breaker = CircuitBreaker(
        circuit_id=f"test-runtime-hostile-observability-{dependency_name}",
        config=CircuitBreakerConfig(failure_threshold=3, min_throughput=1),
    )

    def capture(message: Any) -> None:
        output.write(str(message))
        captured_records.append(dict(message.record))
        if message.record["extra"].get("event") == "runtime_dependency_guard_failure_observed":
            failure_counts_at_log.append(len(breaker._failure_timestamps))

    sink_id = loguru_logger.add(capture, level="WARNING", format="{message}")
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cas-hostile-guard-test")
    guard = BlockingDependencyGuard(
        dependency_name=dependency_name,
        timeout_seconds=1.0,
        breaker=breaker,
        executor=executor,
        unavailable_exception_types=(HostileNestedError,),
    )

    try:
        with pytest.raises(RuntimeDependencyUnavailableError) as caught:
            guard.run(outer_operation)

        assert caught.value.code == f"{dependency_name}_unavailable"
        assert breaker.is_closed()
        assert len(breaker._failure_timestamps) == 1
        assert failure_counts_at_log == ([1] if expects_cas_event else [])
        assert object.__getattribute__(hostile_error, "cause_accesses") == 0

        events = [
            record
            for record in captured_records
            if record["extra"].get("event") == "runtime_dependency_guard_failure_observed"
        ]
        assert len(events) == (1 if expects_cas_event else 0)
        if expects_cas_event:
            assert events[0]["extra"]["failure_kind"] == "dependency_unavailable"
            assert events[0]["extra"]["operation_label"] == "not_established"
            assert events[0]["extra"]["error_kind"] == "runtime_dependency_unavailable"

        diagnostic_text = output.getvalue() + repr([record["extra"] for record in events])
        for private_token in (
            "private.token.module",
            "private.token.qualname",
            "hostile-cause-token",
            "hostile-message-token",
        ):
            assert private_token not in diagnostic_text
    finally:
        guard.close()
        executor.shutdown(wait=True, cancel_futures=True)
        loguru_logger.remove(sink_id)
        outer_operation.__module__ = original_module
        outer_operation.__qualname__ = original_qualname
