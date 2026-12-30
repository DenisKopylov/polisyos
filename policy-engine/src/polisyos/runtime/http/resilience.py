"""Dependency guards for runtime slow/unavailable CAS, OPA, and control-store paths."""

from __future__ import annotations

import asyncio
import contextvars
import math
import os
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import (
    CancelledError as FutureCancelledError,
)
from concurrent.futures import (
    Future,
    ThreadPoolExecutor,
)
from concurrent.futures import (
    TimeoutError as FutureTimeoutError,
)
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from types import FunctionType, MethodType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.common.canonical_profile import CanonicalProfileRead
    from polisyos.core.artifacts import (
        ArtifactID,
        ArtifactManifest,
        ArtifactRef,
        ArtifactStore,
        CASManifestInventorySnapshot,
        Ed25519Verifier,
        SchemaInfo,
        SignatureVerificationResult,
        SignatureVerifyingArtifactStore,
    )
    from polisyos.scientist.validation.source_admission_owner import _RegisteredSourceAdmissionOwner

from polisyos.common import logger as common_logger
from polisyos.common.async_tools import get_shared_executor
from polisyos.core.artifacts import (
    ArtifactUnavailableError,
    FileSystemCAS,
    InventoryResourceProfile,
    _register_runtime_cas_port_accessor,
)
from polisyos.fabric.connectors.resilience.circuit_breaker import (
    CircuitAttemptLease,
    CircuitBreaker,
    CircuitBreakerConfig,
)
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeDependencyUnavailableError,
)

T = TypeVar("T")
_RuntimeCasGuardFailureKind = Literal["timeout", "os_error", "dependency_unavailable"]
_MIN_BLOCKING_TIMEOUT_SECONDS = 0.1
logger = common_logger.get_logger(__name__)
_STOCK_ARTIFACT_PROFILE_CENSUS = FileSystemCAS.apply_if_unprotected_artifact
_STOCK_ARTIFACT_PROFILE_CENSUS_WITH_DECLARED_DESTINATION = (
    FileSystemCAS._apply_if_unprotected_artifact_with_declared_destination
)
_STOCK_FOR_TENANT = FileSystemCAS.for_tenant
_STOCK_MANIFEST_INVENTORY_SNAPSHOT = FileSystemCAS.manifest_inventory_snapshot
_STOCK_OWNERSHIP_SCOPE_EVIDENCE = FileSystemCAS.ownership_scope_evidence
_STOCK_OWNERSHIP_EVIDENCE = FileSystemCAS.ownership_evidence
_STOCK_HAS_SCOPED_READ_OWNER = FileSystemCAS.has_scoped_read_owner
_STOCK_MANIFEST_OWNED_ONLY_OUTSIDE_SCOPE = FileSystemCAS.manifest_owned_only_outside_scope
_STOCK_VERIFIED_INVENTORY_CURSOR = FileSystemCAS._iter_verified_artifact_ids
_CAS_OPERATION_METHOD_LABELS = {
    "get_bytes": "cas_get_bytes",
    "get_manifest": "cas_get_manifest",
    "get_manifest_by_profile": "cas_get_manifest_by_profile",
    "get_raw_manifest_bytes": "cas_get_raw_manifest_bytes",
    "get_raw_manifest_bytes_bounded": "cas_get_raw_manifest_bytes_bounded",
    "get_raw_manifest_bytes_bounded_for_input": "cas_get_raw_manifest_bytes_bounded_for_input",
    "get_manifest_bytes": "cas_get_manifest_bytes",
    "read_selected_core_json_snapshot": "cas_read_selected_core_json_snapshot",
}
_CAS_ERROR_LABELS: tuple[tuple[type[BaseException], _RuntimeCasGuardFailureKind, str], ...] = (
    (NotADirectoryError, "os_error", "not_a_directory"),
    (IsADirectoryError, "os_error", "is_a_directory"),
    (PermissionError, "os_error", "permission_denied"),
    (FileNotFoundError, "os_error", "file_not_found"),
    (ConnectionError, "os_error", "connection_error"),
    (TimeoutError, "os_error", "os_timeout"),
    (OSError, "os_error", "os_error"),
    (RuntimeDependencyUnavailableError, "dependency_unavailable", "runtime_dependency_unavailable"),
    (RuntimeDependencyTimeoutError, "timeout", "runtime_dependency_timeout"),
)
_CAS_WRITE_PHASE_LABELS = frozenset(
    {
        "json_canonicalization",
        "content_hash_and_owner_check",
        "artifact_lease_wait",
        "manifest_and_intent_prepare",
        "transaction_stage_and_sync",
        "publication_and_directory_sync",
        "ownership_claim_and_commit",
        "write_finalize",
    }
)


@dataclass
class _BlockingAttempt:
    unavailable: bool = False
    started_at: float | None = None
    completion: _BlockingCompletion | None = None
    write_observation: object | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True, slots=True)
class _BlockingCompletion:
    completed_at: float
    value: Any = None
    error: BaseException | None = None


def _safe_symbol(value: object) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > 160
        or not all(ch.isascii() and (ch.isalnum() or ch in "._<>") for ch in value)
    ):
        return "not_established"
    return value


def _safe_operation_identity(func: object) -> dict[str, str]:
    target = func.__func__ if type(func) is MethodType else func
    if type(target) is not FunctionType:
        return {"module": "not_established", "qualname": "not_established"}
    return {
        "module": _safe_symbol(target.__module__),
        "qualname": _safe_symbol(target.__qualname__),
    }


def _safe_guard_timeout_seconds(value: object) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or value > 604_800:
        return None
    return round(float(value), 3)


def _runtime_cas_operation_label(func: object) -> str:
    """Label only a method identified by the defining Core owner."""
    from polisyos.core.artifacts.store import (
        _filesystem_cas_read_method_name,
        _filesystem_cas_write_method_name,
    )

    if _filesystem_cas_write_method_name(func) == "put_json":
        return "cas_put_json"
    method = _filesystem_cas_read_method_name(func, _CAS_OPERATION_METHOD_LABELS)
    return _CAS_OPERATION_METHOD_LABELS[method] if method is not None else "not_established"


def _runtime_cas_write_phase_details(observer: object | None) -> dict[str, object] | None:
    """Return only fixed, bounded phase timing details from the stock CAS writer."""
    with suppress(Exception):
        from polisyos.core.artifacts.store import _filesystem_cas_write_phase_snapshot

        observed = _filesystem_cas_write_phase_snapshot(observer)
        if type(observed) is not dict:
            return None
        active_phase = observed.get("active_phase")
        if active_phase is not None and (
            type(active_phase) is not str or active_phase not in _CAS_WRITE_PHASE_LABELS
        ):
            return None
        active_elapsed = observed.get("active_elapsed_seconds")
        if (
            type(active_elapsed) not in (int, float)
            or not math.isfinite(active_elapsed)
            or active_elapsed < 0
            or active_elapsed > 86_400
        ):
            active_elapsed = None
        completed = observed.get("completed_phases")
        if type(completed) is not tuple or len(completed) > 8:
            return None
        safe_completed: list[tuple[str, float]] = []
        for item in completed:
            if type(item) is not tuple or len(item) != 2:
                return None
            phase, elapsed = item
            if (
                type(phase) is not str
                or phase not in _CAS_WRITE_PHASE_LABELS
                or type(elapsed) not in (int, float)
                or not math.isfinite(elapsed)
                or elapsed < 0
                or elapsed > 86_400
            ):
                return None
            safe_completed.append((phase, round(float(elapsed), 3)))
        failed_phase = observed.get("failed_phase")
        if failed_phase is not None and (
            type(failed_phase) is not str or failed_phase not in _CAS_WRITE_PHASE_LABELS
        ):
            return None
        failed_elapsed = observed.get("failed_elapsed_seconds")
        if (
            type(failed_elapsed) not in (int, float)
            or not math.isfinite(failed_elapsed)
            or failed_elapsed < 0
            or failed_elapsed > 86_400
        ):
            failed_elapsed = None
        state = observed.get("state")
        if type(state) is not str or state not in {
            "not_started",
            "active",
            "finished",
            "failed",
        }:
            return None
        if state == "active" and active_phase is None:
            return None
        if state != "active" and (active_phase is not None or active_elapsed is not None):
            return None
        if state == "failed" and failed_phase is None and failed_elapsed is not None:
            return None
        if state != "failed" and (failed_phase is not None or failed_elapsed is not None):
            return None
        phase_label = (
            active_phase
            if state == "active"
            else failed_phase or "not_established"
            if state == "failed"
            else "write_finished"
            if state == "finished"
            else "not_started"
        )
        return {
            "write_phase_status": state,
            "write_phase": phase_label,
            "write_phase_elapsed_seconds": (
                round(float(active_elapsed), 3)
                if state == "active" and active_elapsed is not None
                else round(float(failed_elapsed), 3)
                if state == "failed" and failed_elapsed is not None
                else None
            ),
            "write_completed_phases": tuple(safe_completed),
        }
    return None


def _runtime_cas_error_details(
    error: BaseException | None,
) -> tuple[_RuntimeCasGuardFailureKind, str]:
    """Classify exact known error types without reading exception metadata."""
    if error is None:
        return "dependency_unavailable", "not_established"
    error_type = type(error)
    for known_type, failure_kind, error_label in _CAS_ERROR_LABELS:
        if error_type is known_type:
            return failure_kind, error_label
    return "dependency_unavailable", "other_exception"


def _log_runtime_cas_guard_failure(
    snapshot: _BlockingGuardSnapshot,
    func: object,
    *,
    error: BaseException | None = None,
    timed_out: bool = False,
    write_observation: object | None = None,
) -> None:
    """Log bounded CAS guard evidence without asserting a breaker count."""
    # Keep every diagnostic step best-effort and leave dependency/breaker behavior authoritative.
    with suppress(Exception):
        if type(snapshot) is not _BlockingGuardSnapshot:
            return
        dependency_name = snapshot.dependency_name
        if type(dependency_name) is not str or dependency_name != "content_addressed_storage":
            return

        operation_label = _runtime_cas_operation_label(func)
        policy_timeout = _safe_guard_timeout_seconds(snapshot.timeout_seconds)
        if timed_out:
            failure_kind: _RuntimeCasGuardFailureKind = "timeout"
            error_label = "wait_timeout"
        else:
            failure_kind, error_label = _runtime_cas_error_details(error)
        fields: dict[str, object] = {
            "event": "runtime_dependency_guard_failure_observed",
            "dependency": "content_addressed_storage",
            "failure_kind": failure_kind,
            "operation_label": operation_label,
            "policy_timeout_seconds": policy_timeout,
            "error_kind": error_label,
        }
        write_phase_details = (
            _runtime_cas_write_phase_details(write_observation) if timed_out else None
        )
        if write_phase_details is not None:
            fields.update(write_phase_details)
        parts = [
            "runtime_dependency_guard_failure_observed",
            "dependency=content_addressed_storage",
            f"failure_kind={failure_kind}",
            f"operation_label={operation_label}",
            f"policy_timeout_seconds={policy_timeout}",
            f"error_kind={error_label}",
        ]
        if write_phase_details is not None:
            completed_parts = ",".join(
                f"{phase}:{elapsed:.3f}"
                for phase, elapsed in cast(
                    "tuple[tuple[str, float], ...]",
                    write_phase_details["write_completed_phases"],
                )
            )
            parts.extend(
                (
                    f"write_phase_status={write_phase_details['write_phase_status']}",
                    f"write_phase={write_phase_details['write_phase']}",
                    f"write_phase_elapsed_seconds={write_phase_details['write_phase_elapsed_seconds']}",
                    f"write_completed_phases={completed_parts or 'none'}",
                )
            )
        logger.bind(**fields).warning(" ".join(parts))


def _safe_guard_caller() -> dict[str, str]:
    # Read code identity only; never retain frames, arguments or exception text.
    try:
        frame = sys._getframe(1)
    except ValueError:
        return {"module": "not_established", "qualname": "not_established"}
    for _ in range(16):
        module = frame.f_globals.get("__name__")
        if module != __name__:
            return {
                "module": _safe_symbol(module),
                "qualname": _safe_symbol(frame.f_code.co_qualname),
            }
        if frame.f_back is None:
            break
        frame = frame.f_back
    return {"module": "not_established", "qualname": "not_established"}


class _BlockingDependencyWaitTimeoutError(RuntimeDependencyTimeoutError):
    """A dependency deadline expired; the underlying work may still be running."""

    def __init__(self, dependency_name: str, *, diagnostic: dict[str, object]) -> None:
        super().__init__(dependency_name)
        self._diagnostic = diagnostic

    def diagnostic(self) -> dict[str, object]:
        """Return bounded, non-authoritative wait details without caller payloads."""
        values = self._diagnostic if type(self._diagnostic) is dict else {}

        def seconds(name: str) -> float | None:
            value = values.get(name)
            if (
                type(value) not in (int, float)
                or value < 0
                or value > 604_800
                or not math.isfinite(value)
            ):
                return None
            return float(value)

        def identity(name: str) -> dict[str, str]:
            value = values.get(name)
            if type(value) is not dict:
                value = {}
            return {
                "module": _safe_symbol(value.get("module")),
                "qualname": _safe_symbol(value.get("qualname")),
            }

        disposition = values.get("wait_disposition")
        if type(disposition) is not str or disposition not in {
            "cancelled_before_start",
            "finished_after_deadline",
            "running_at_observation",
            "start_not_observed",
        }:
            disposition = "not_established"
        return {
            "timeout_seconds": seconds("timeout_seconds"),
            "wait_elapsed_seconds": seconds("wait_elapsed_seconds"),
            "queue_wait_seconds": seconds("queue_wait_seconds"),
            "operation_elapsed_seconds": seconds("operation_elapsed_seconds"),
            "wait_disposition": disposition,
            "operation": identity("operation"),
            "caller": identity("caller"),
        }


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class _BlockingGuardSnapshot:
    """The actual guard dependencies and timeout for one attempt."""

    dependency_name: str
    timeout_seconds: float
    breaker: CircuitBreaker
    executor: ThreadPoolExecutor
    execution: threading.local
    unavailable_exception_types: tuple[type[BaseException], ...]
    unavailable_exception_predicate: Callable[[BaseException], bool] | None
    on_timeout: Callable[[Future[Any]], None] | None = None


class BlockingDependencyGuard:
    """Protect one blocking dependency with timeout and a circuit breaker."""

    def __init__(
        self,
        *,
        dependency_name: str,
        timeout_seconds: float,
        breaker: CircuitBreaker,
        executor_max_workers: int = 4,
        executor: ThreadPoolExecutor | None = None,
        unavailable_exception_types: tuple[type[BaseException], ...] = (),
        unavailable_exception_predicate: Callable[[BaseException], bool] | None = None,
    ) -> None:
        self._dependency_name = dependency_name
        # Blocking dependencies routinely pay thread handoff + filesystem/SQLite
        # scheduling overhead, so a 50ms floor is too aggressive and can trip the
        # breaker on healthy startup paths under suite or production load.
        self._timeout_seconds = max(timeout_seconds, _MIN_BLOCKING_TIMEOUT_SECONDS)
        self._breaker = breaker
        self._closed = False
        self._owns_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(
            max_workers=max(executor_max_workers, 1),
            thread_name_prefix=f"runtime-{dependency_name}",
        )
        self._unavailable_exception_types = unavailable_exception_types
        self._unavailable_exception_predicate = unavailable_exception_predicate
        self._execution = threading.local()
        self._attempts_lock = threading.Lock()
        self._attempts: set[Future[Any]] = set()
        self._sealed_for_shutdown = False

    def _snapshot(self) -> _BlockingGuardSnapshot:
        return _BlockingGuardSnapshot(
            dependency_name=self._dependency_name,
            timeout_seconds=self._timeout_seconds,
            breaker=self._breaker,
            executor=self._executor,
            execution=self._execution,
            unavailable_exception_types=self._unavailable_exception_types,
            unavailable_exception_predicate=self._unavailable_exception_predicate,
        )

    def run(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        return self._run_snapshot(self._snapshot(), func, *args, **kwargs)

    def _run_snapshot(
        self,
        snapshot: _BlockingGuardSnapshot,
        func: Callable[..., T],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        return _run_blocking_snapshot(self, snapshot, func, *args, **kwargs)

    def _release_cancelled_lease(self, lease: CircuitAttemptLease | None) -> None:
        if lease is None:
            return
        release = getattr(self._breaker, "_release_cancelled_lease", None)
        if callable(release):
            release(lease)

    def record_failure(self) -> None:
        self._breaker.record_failure()

    def _seal_for_shutdown(self) -> tuple[Future[Any], ...]:
        with self._attempts_lock:
            self._sealed_for_shutdown = True
            attempts = tuple(self._attempts)
        for attempt in attempts:
            attempt.cancel()
        return attempts

    def _forget_attempt(self, attempt: Future[Any]) -> None:
        with self._attempts_lock:
            self._attempts.discard(attempt)

    def close(self) -> None:
        self._closed = True
        if self._owns_executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _is_unavailable_exception(self, exc: BaseException) -> bool:
        if self._unavailable_exception_types and isinstance(exc, self._unavailable_exception_types):
            return True
        if self._unavailable_exception_predicate is not None:
            return self._unavailable_exception_predicate(exc)
        return False


def _run_blocking_snapshot[T](
    guard: BlockingDependencyGuard,
    snapshot: _BlockingGuardSnapshot,
    func: Callable[..., T],
    /,
    *args: Any,
    **kwargs: Any,
) -> T:
    """Execute one attempt with its bound timeout and dependencies."""

    def unavailable(exc: BaseException) -> bool:
        return bool(
            (
                snapshot.unavailable_exception_types
                and isinstance(exc, snapshot.unavailable_exception_types)
            )
            or (
                snapshot.unavailable_exception_predicate is not None
                and snapshot.unavailable_exception_predicate(exc)
            )
        )

    def release_cancelled(lease: CircuitAttemptLease | None) -> None:
        if lease is None:
            return
        release = getattr(snapshot.breaker, "_release_cancelled_lease", None)
        if callable(release):
            release(lease)

    if guard._closed:
        raise RuntimeDependencyUnavailableError(
            snapshot.dependency_name,
            detail=f"{snapshot.dependency_name} dependency guard is closed",
        )
    active = getattr(snapshot.execution, "attempt", None)
    if active is not None:
        # The outer attempt owns the deadline and breaker lease. Keep nested
        # transaction operations on its worker; copied contexts on another
        # worker must not inherit this thread-affine permission.
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            if unavailable(exc):
                active.unavailable = True
                raise RuntimeDependencyUnavailableError(
                    snapshot.dependency_name,
                    detail=str(exc) or f"{snapshot.dependency_name} is temporarily unavailable",
                ) from exc
            raise
    lease = snapshot.breaker.acquire_attempt()
    if lease is None:
        raise RuntimeDependencyUnavailableError(
            snapshot.dependency_name,
            detail=f"{snapshot.dependency_name} circuit breaker is open",
        )
    try:
        write_observation: object | None = None
        context: contextvars.Context | None = None
        if snapshot.dependency_name == "content_addressed_storage":
            with suppress(Exception):
                from polisyos.core.artifacts.store import (
                    _filesystem_cas_write_phase_observer,
                )

                write_observation = _filesystem_cas_write_phase_observer(func)
        if write_observation is not None:
            try:
                from polisyos.core.artifacts.store import (
                    _filesystem_cas_write_observation_scope,
                )

                with _filesystem_cas_write_observation_scope(func, write_observation):
                    context = contextvars.copy_context()
            except Exception:
                write_observation = None
        if context is None:
            context = contextvars.copy_context()
        attempt = _BlockingAttempt(write_observation=write_observation)

        def finish_write_observation(*, failed: bool) -> None:
            if attempt.write_observation is None:
                return
            with suppress(Exception):
                from polisyos.core.artifacts.store import (
                    _filesystem_cas_write_phase_finalize,
                )

                _filesystem_cas_write_phase_finalize(
                    attempt.write_observation,
                    failed=failed,
                )

        def _invoke() -> T:
            with attempt.lock:
                attempt.started_at = time.monotonic()
            snapshot.execution.attempt = attempt

            try:
                value = func(*args, **kwargs)
            except BaseException as error:
                completed_at = time.monotonic()
                with attempt.lock:
                    attempt.completion = _BlockingCompletion(completed_at=completed_at, error=error)
                finish_write_observation(failed=True)
                raise
            else:
                completed_at = time.monotonic()
                with attempt.lock:
                    attempt.completion = _BlockingCompletion(completed_at=completed_at, value=value)
                finish_write_observation(failed=False)
                return value
            finally:
                snapshot.execution.attempt = None

        with guard._attempts_lock:
            if guard._sealed_for_shutdown:
                raise RuntimeDependencyUnavailableError(
                    snapshot.dependency_name,
                    detail=f"{snapshot.dependency_name} dependency guard is draining",
                )
            submitted_at = time.monotonic()
            future = snapshot.executor.submit(context.run, _invoke)
            guard._attempts.add(future)
        future.add_done_callback(guard._forget_attempt)
    except RuntimeDependencyUnavailableError:
        release_cancelled(lease)
        raise
    except RuntimeError as exc:
        release_cancelled(lease)
        raise RuntimeDependencyUnavailableError(
            snapshot.dependency_name,
            detail=f"{snapshot.dependency_name} executor is unavailable",
        ) from exc
    wait_started_at = time.monotonic()
    deadline = wait_started_at + snapshot.timeout_seconds
    operation_error: BaseException | None = None
    wait_timeout: FutureTimeoutError | None = None
    try:
        result = future.result(timeout=snapshot.timeout_seconds)
    except (FutureCancelledError, asyncio.CancelledError):
        release_cancelled(lease)
        raise
    except FutureTimeoutError as exc:
        wait_timeout = exc
    except Exception as exc:
        operation_error = exc

    # Future.result uses the same TimeoutError class as an operation, and
    # the worker may finish before its Future publishes that outcome. Use
    # the operation's own timestamp, including when a late worker finishes
    # before the waiting thread gets scheduled again.
    with attempt.lock:
        completion = attempt.completion
    expired = (
        completion.completed_at > deadline if completion is not None else wait_timeout is not None
    )
    if expired:
        cancelled = future.cancel()
        if not cancelled and snapshot.on_timeout is not None:
            snapshot.on_timeout(future)
        observed_at = time.monotonic()
        with attempt.lock:
            started_at = attempt.started_at
            observed_completion = attempt.completion
        if observed_completion is not None:
            finish_write_observation(failed=observed_completion.error is not None)
        if cancelled:
            disposition = "cancelled_before_start"
        elif observed_completion is not None:
            disposition = "finished_after_deadline"
        elif started_at is not None:
            disposition = "running_at_observation"
        else:
            disposition = "start_not_observed"
        diagnostic: dict[str, object] = {
            "timeout_seconds": snapshot.timeout_seconds,
            "wait_elapsed_seconds": max(0.0, observed_at - wait_started_at),
            "queue_wait_seconds": (
                max(0.0, started_at - submitted_at) if started_at is not None else None
            ),
            "operation_elapsed_seconds": (
                max(
                    0.0,
                    (observed_completion.completed_at if observed_completion else observed_at)
                    - started_at,
                )
                if started_at is not None
                else None
            ),
            "wait_disposition": disposition,
            "operation": _safe_operation_identity(func),
            "caller": _safe_guard_caller(),
        }
        snapshot.breaker.record_failure(lease)
        if attempt.write_observation is None:
            _log_runtime_cas_guard_failure(snapshot, func, timed_out=True)
        else:
            _log_runtime_cas_guard_failure(
                snapshot,
                func,
                timed_out=True,
                write_observation=attempt.write_observation,
            )
        raise _BlockingDependencyWaitTimeoutError(
            snapshot.dependency_name, diagnostic=diagnostic
        ) from wait_timeout
    if wait_timeout is not None and completion is not None:
        result = cast("T", completion.value)
        operation_error = completion.error
    if operation_error is not None:
        if isinstance(operation_error, FutureCancelledError | asyncio.CancelledError):
            release_cancelled(lease)
            raise operation_error
        if not isinstance(operation_error, Exception):
            raise operation_error
        if attempt.unavailable:
            snapshot.breaker.record_failure(lease)
            _log_runtime_cas_guard_failure(snapshot, func, error=operation_error)
            raise operation_error
        if unavailable(operation_error):
            snapshot.breaker.record_failure(lease)
            _log_runtime_cas_guard_failure(snapshot, func, error=operation_error)
            raise RuntimeDependencyUnavailableError(
                snapshot.dependency_name,
                detail=str(operation_error)
                or f"{snapshot.dependency_name} is temporarily unavailable",
            ) from operation_error
        snapshot.breaker.record_success(lease)
        raise operation_error
    if attempt.unavailable:
        snapshot.breaker.record_failure(lease)
        _log_runtime_cas_guard_failure(snapshot, func)
    else:
        snapshot.breaker.record_success(lease)
    return result


class AsyncDependencyGuard:
    """Protect one async dependency with timeout and a circuit breaker."""

    def __init__(
        self,
        *,
        dependency_name: str,
        timeout_seconds: float,
        breaker: CircuitBreaker,
        unavailable_exception_types: tuple[type[BaseException], ...] = (),
        unavailable_exception_predicate: Callable[[BaseException], bool] | None = None,
    ) -> None:
        self._dependency_name = dependency_name
        self._timeout_seconds = max(timeout_seconds, 0.05)
        self._breaker = breaker
        self._unavailable_exception_types = unavailable_exception_types
        self._unavailable_exception_predicate = unavailable_exception_predicate

    async def run(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        lease = self._breaker.acquire_attempt()
        if lease is None:
            raise RuntimeDependencyUnavailableError(
                self._dependency_name,
                detail=f"{self._dependency_name} circuit breaker is open",
            )
        try:
            result = await asyncio.wait_for(
                func(*args, **kwargs),
                timeout=self._timeout_seconds,
            )
        except TimeoutError as exc:
            self._breaker.record_failure(lease)
            raise RuntimeDependencyTimeoutError(self._dependency_name) from exc
        except asyncio.CancelledError:
            self._release_cancelled_lease(lease)
            raise
        except Exception as exc:
            if self._is_unavailable_exception(exc):
                self._breaker.record_failure(lease)
                raise RuntimeDependencyUnavailableError(
                    self._dependency_name,
                    detail=str(exc) or f"{self._dependency_name} is temporarily unavailable",
                ) from exc
            self._breaker.record_success(lease)
            raise
        self._breaker.record_success(lease)
        return result

    def record_failure(self) -> None:
        self._breaker.record_failure()

    def _is_unavailable_exception(self, exc: BaseException) -> bool:
        if self._unavailable_exception_types and isinstance(exc, self._unavailable_exception_types):
            return True
        if self._unavailable_exception_predicate is not None:
            return self._unavailable_exception_predicate(exc)
        return False

    def _release_cancelled_lease(self, lease: CircuitAttemptLease | None) -> None:
        if lease is None:
            return
        release = getattr(self._breaker, "_release_cancelled_lease", None)
        if callable(release):
            release(lease)


class GuardedDependencyProxy:
    """Wrap a dependency object so each callable is guarded by timeout/breaker policy."""

    def __init__(self, *, target: Any, guard: BlockingDependencyGuard) -> None:
        self._target = target
        self._guard = guard

    def run_operation(self, operation: Callable[[], T]) -> T:
        """Run a complete operation, including its transaction, on one worker."""

        return _run_guarded_dependency(self._guard, operation)

    def consume_verified_inventory_cursor(self, request: object) -> int:
        """Consume a bounded stock inventory through this registered CAS guard."""
        return _consume_guarded_verified_inventory_cursor(self, request)

    def manifest_inventory_snapshot(self, *, kind: str) -> CASManifestInventorySnapshot:
        """Read a stock filesystem manifest inventory through this registered CAS guard."""
        try:
            binding = _require_runtime_filesystem_guard(self)
        except ValueError as exc:
            raise ArtifactUnavailableError("artifact_unavailable") from exc
        if (
            type(binding.backend) is not FileSystemCAS
            or FileSystemCAS.manifest_inventory_snapshot is not _STOCK_MANIFEST_INVENTORY_SNAPSHOT
            or "manifest_inventory_snapshot" in vars(binding.backend)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        return _run_blocking_snapshot(
            binding.guard,
            binding.snapshot,
            _STOCK_MANIFEST_INVENTORY_SNAPSHOT,
            binding.backend,
            kind=kind,
        )

    def ownership_evidence(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
    ) -> dict[str, object]:
        """Read stock ownership evidence through this registered runtime guard."""
        try:
            binding = _require_runtime_filesystem_guard(self)
        except ValueError as exc:
            raise ArtifactUnavailableError("artifact_unavailable") from exc
        if (
            type(binding.backend) is not FileSystemCAS
            or FileSystemCAS.ownership_evidence is not _STOCK_OWNERSHIP_EVIDENCE
            or "ownership_evidence" in vars(binding.backend)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        return _run_blocking_snapshot(
            binding.guard,
            binding.snapshot,
            _STOCK_OWNERSHIP_EVIDENCE,
            binding.backend,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def has_scoped_read_owner(self, *, tenant_id: str, cell_id: str | None) -> bool:
        """Check stock read ownership through this registered runtime guard."""
        try:
            binding = _require_runtime_filesystem_guard(self)
        except ValueError as exc:
            raise ArtifactUnavailableError("artifact_unavailable") from exc
        if (
            type(binding.backend) is not FileSystemCAS
            or FileSystemCAS.has_scoped_read_owner is not _STOCK_HAS_SCOPED_READ_OWNER
            or "has_scoped_read_owner" in vars(binding.backend)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        return _run_blocking_snapshot(
            binding.guard,
            binding.snapshot,
            _STOCK_HAS_SCOPED_READ_OWNER,
            binding.backend,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def manifest_owned_only_outside_scope(
        self,
        artifact_id: ArtifactID,
        *,
        manifest_profile_sha256: str | None,
    ) -> bool:
        """Check foreign-only ownership through this registered runtime guard."""
        try:
            binding = _require_runtime_filesystem_guard(self)
        except ValueError as exc:
            raise ArtifactUnavailableError("artifact_unavailable") from exc
        if (
            type(binding.backend) is not FileSystemCAS
            or FileSystemCAS.manifest_owned_only_outside_scope
            is not _STOCK_MANIFEST_OWNED_ONLY_OUTSIDE_SCOPE
            or "manifest_owned_only_outside_scope" in vars(binding.backend)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        return _run_blocking_snapshot(
            binding.guard,
            binding.snapshot,
            _STOCK_MANIFEST_OWNED_ONLY_OUTSIDE_SCOPE,
            binding.backend,
            artifact_id,
            manifest_profile_sha256=manifest_profile_sha256,
        )

    def _registered_cas_port(self) -> None:
        """Validate this receiver through the existing runtime guard registry."""
        try:
            _require_runtime_filesystem_guard(self)
        except ValueError as exc:
            raise ArtifactUnavailableError("artifact_unavailable") from exc

    def ownership_scope_evidence(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
    ) -> dict[str, object]:
        """Read stock CAS ownership scope only from this registered runtime CAS guard."""
        try:
            binding = _require_runtime_filesystem_guard(self)
        except ValueError as exc:
            raise ArtifactUnavailableError("artifact_unavailable") from exc
        if (
            type(binding.backend) is not FileSystemCAS
            or FileSystemCAS.ownership_scope_evidence is not _STOCK_OWNERSHIP_SCOPE_EVIDENCE
            or "ownership_scope_evidence" in vars(binding.backend)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        return _run_blocking_snapshot(
            binding.guard,
            binding.snapshot,
            _STOCK_OWNERSHIP_SCOPE_EVIDENCE,
            binding.backend,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def scan_epoch_owner_index(self, request: object) -> object:
        """Run a provisional epoch-index scan through this registered CAS guard."""
        return _scan_guarded_epoch_owner_index(self, request)

    def seal_for_shutdown(self) -> tuple[Future[Any], ...]:
        """Stop this guard accepting calls and return the operations already admitted."""
        return self._guard._seal_for_shutdown()

    def _run_registered_stock_scoped_read(
        self, operation: str, reader: Callable[..., Any], selector: Any, *args: Any, **kwargs: Any
    ) -> Any:
        """Retry one registered ambient CAS read after its exact guard timeout."""
        from polisyos.core.artifacts import ArtifactID, ArtifactRef, artifact_reference_parts
        from polisyos.core.artifacts.store import _filesystem_cas_ambient_read_scope

        def ordinary() -> Any:
            return _run_guarded_dependency(self._guard, reader, selector, *args, **kwargs)

        profile = args[0] if args else kwargs.get("manifest_profile_sha256")
        if (
            type(selector) not in (str, ArtifactID, ArtifactRef)
            or (
                operation == "get_manifest_by_profile"
                and (type(selector) is ArtifactRef or profile is None)
            )
            or (
                profile is not None
                and (
                    type(profile) is not str
                    or re.fullmatch(r"sha256:[0-9a-f]{64}", profile) is None
                )
            )
            or getattr(self._guard._execution, "attempt", None) is not None
        ):
            return ordinary()
        try:
            binding = _require_runtime_filesystem_guard(self)
        except Exception:
            binding = None
        if binding is None:
            return ordinary()
        backend = binding.backend
        try:
            aid, selector_profile, ref = artifact_reference_parts(selector)
        except (TypeError, ValueError):
            return ordinary()
        if type(aid) is not ArtifactID or (
            profile is not None and selector_profile is not None and profile != selector_profile
        ):
            return ordinary()
        if type(selector) is ArtifactRef and type(ref) is not ArtifactRef:
            return ordinary()
        snapshot = ref or aid
        return_text = type(selector) is str

        scope = _filesystem_cas_ambient_read_scope(backend, operation, reader)
        if scope is None:
            return ordinary()

        @wraps(reader)
        def read() -> Any:
            selected_id, _selected_profile, selected_ref = artifact_reference_parts(snapshot)
            try:
                return reader(
                    str(selected_id) if return_text else selected_ref or selected_id,
                    *args,
                    **kwargs,
                )
            except _BlockingDependencyWaitTimeoutError as target_error:
                return target_error

        try:
            result = _run_guarded_dependency(binding.guard, read)
        except _BlockingDependencyWaitTimeoutError as error:
            if (
                type(error) is not _BlockingDependencyWaitTimeoutError
                or error.dependency != "content_addressed_storage"
                or error.code != "content_addressed_storage_timeout"
            ):
                raise
            try:
                if (
                    _require_runtime_filesystem_guard(self) is not binding
                    or _filesystem_cas_ambient_read_scope(backend, operation, reader) != scope
                ):
                    raise error
            except Exception:
                raise error from None
            result = _run_guarded_dependency(binding.guard, read)
        if isinstance(result, _BlockingDependencyWaitTimeoutError):
            raise result
        return result

    def with_ambient_ownership_enforcement(self) -> GuardedDependencyProxy:
        """Retain this runtime guard while selecting a tenant-enforced store view."""
        enforcer = getattr(self._target, "with_ambient_ownership_enforcement", None)
        if not callable(enforcer):
            return self
        enforced_target = _run_guarded_dependency(self._guard, enforcer)
        if enforced_target is self._target:
            return self
        return GuardedDependencyProxy(target=enforced_target, guard=self._guard)

    def __getattr__(self, name: str) -> Any:
        if name == "close":
            return self.close
        attr = getattr(self._target, name)
        if not callable(attr):
            return attr

        @wraps(attr)
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            if (
                (
                    name in {"get_bytes", "get_manifest", "has", "verify"}
                    and len(args) == 1
                    and not kwargs
                )
                or (name == "get_manifest_by_profile" and len(args) == 2 and not kwargs)
                or (
                    name == "get_raw_manifest_bytes"
                    and len(args) == 1
                    and kwargs.keys() <= {"manifest_profile_sha256"}
                )
            ):
                return self._run_registered_stock_scoped_read(name, attr, *args, **kwargs)
            return _run_guarded_dependency(self._guard, attr, *args, **kwargs)

        return _wrapped

    def close(self) -> None:
        try:
            target_close = getattr(self._target, "close", None)
            if callable(target_close):
                target_close()
        finally:
            self._guard.close()


_register_runtime_cas_port_accessor(
    GuardedDependencyProxy,
    accessor_name="_registered_cas_port",
    operation_names=(
        "consume_verified_inventory_cursor",
        "manifest_inventory_snapshot",
        "ownership_scope_evidence",
        "ownership_evidence",
        "has_scoped_read_owner",
        "manifest_owned_only_outside_scope",
        "scan_epoch_owner_index",
    ),
)


@dataclass(frozen=True)
class _GuardedStoreSignatureVerifier:
    """Expose signature verification through the exact guarded CAS handle."""

    guarded_store: ArtifactStore

    def verify_signature(
        self,
        artifact_id: ArtifactID,
        verifier: Ed25519Verifier,
        *,
        strict_identity: bool | None = None,
    ) -> SignatureVerificationResult:
        store = cast("SignatureVerifyingArtifactStore", self.guarded_store)
        return store.verify_signature(artifact_id, verifier, strict_identity=strict_identity)


def build_guarded_signature_verifier(
    *, backend: str, guarded_store: ArtifactStore
) -> SignatureVerifyingArtifactStore | None:
    """Select filesystem signature verification without unwrapping its guard.

    Other configured backends do not currently own a detached-signature
    verifier and therefore remain explicitly unavailable. Callers that inject
    their own store must supply a separately typed capability.
    """

    if backend != "filesystem":
        return None
    return _GuardedStoreSignatureVerifier(guarded_store=guarded_store)


def run_guarded_dependency_operation[T](dependency: object, operation: Callable[[], T]) -> T:
    """Keep a complete operation within its configured dependency guard."""

    if isinstance(dependency, GuardedDependencyProxy):
        return dependency.run_operation(operation)
    return operation()


def _build_breaker(*, circuit_id: str, env_prefix: str) -> CircuitBreaker:
    return CircuitBreaker(
        circuit_id=circuit_id,
        config=CircuitBreakerConfig(
            failure_threshold=max(_env_int(f"{env_prefix}_BREAKER_FAILURE_THRESHOLD", 3), 1),
            success_threshold=1,
            timeout_seconds=max(_env_float(f"{env_prefix}_BREAKER_TIMEOUT_SECONDS", 30.0), 1.0),
            half_open_max_calls=1,
            window_size_seconds=max(_env_float(f"{env_prefix}_BREAKER_WINDOW_SECONDS", 60.0), 1.0),
            min_throughput=1,
        ),
    )


def build_runtime_cas_guard() -> BlockingDependencyGuard:
    return _build_runtime_cas_guard()


def _build_runtime_cas_guard() -> BlockingDependencyGuard:
    return BlockingDependencyGuard(
        dependency_name="content_addressed_storage",
        timeout_seconds=_env_float("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", 1.5),
        breaker=_build_breaker(circuit_id="runtime.cas", env_prefix="POLISYOS_RUNTIME_CAS"),
        executor_max_workers=_env_int("POLISYOS_RUNTIME_CAS_EXECUTOR_MAX_WORKERS", 4),
        executor=get_shared_executor(),
        unavailable_exception_types=(),
        unavailable_exception_predicate=lambda exc: isinstance(exc, OSError)
        and not isinstance(exc, FileNotFoundError | PermissionError),
    )


def build_runtime_control_store_guard() -> BlockingDependencyGuard:
    """Build the control-store guard with capacity reserved from compute work.

    Lease renewal and fencing are control-plane operations: placing them behind
    the candidate compute executor lets a saturated worker plus its queued item
    consume the entire service path.  The guard therefore owns its existing
    bounded dependency executor.  This does not add compute admission capacity;
    it only preserves the control path which decides who may publish results.
    """
    return BlockingDependencyGuard(
        dependency_name="control_plane_store",
        timeout_seconds=_env_float("POLISYOS_RUNTIME_CONTROL_STORE_TIMEOUT_SECONDS", 1.5),
        breaker=_build_breaker(
            circuit_id="runtime.control_store",
            env_prefix="POLISYOS_RUNTIME_CONTROL_STORE",
        ),
        executor_max_workers=_env_int("POLISYOS_RUNTIME_CONTROL_STORE_EXECUTOR_MAX_WORKERS", 4),
        unavailable_exception_types=(sqlite3.Error, OSError, ConnectionError),
        unavailable_exception_predicate=lambda exc: isinstance(exc, RuntimeError)
        and (
            "control-plane store" in str(exc).lower()
            or "psycopg" in str(exc).lower()
            or "postgres" in str(exc).lower()
        ),
    )


def build_runtime_opa_async_guard() -> AsyncDependencyGuard:
    return AsyncDependencyGuard(
        dependency_name="authorization_dependency",
        timeout_seconds=_env_float("POLISYOS_RUNTIME_OPA_TIMEOUT_SECONDS", 1.5),
        breaker=_build_breaker(circuit_id="runtime.review_opa", env_prefix="POLISYOS_RUNTIME_OPA"),
    )


@dataclass(frozen=True, slots=True)
class _RuntimeFilesystemGuardBinding:
    backend: ArtifactStore
    guard: BlockingDependencyGuard
    snapshot: _BlockingGuardSnapshot
    breaker: object
    executor: object
    execution: object
    timeout_seconds: float
    unavailable_exception_types: tuple[type[BaseException], ...]
    unavailable_exception_predicate: object


# A substitute public factory may produce an ordinary guard.
_RUNTIME_CAS_GUARD_FACTORY = build_runtime_cas_guard
_ACTIVE_REGISTERED_ACQUISITION_GUARD: contextvars.ContextVar[
    tuple[BlockingDependencyGuard, _BlockingGuardSnapshot, Callable[[Future[Any]], None]] | None
] = contextvars.ContextVar("registered_acquisition_guard", default=None)


def _run_guarded_dependency[T](
    guard: BlockingDependencyGuard, func: Callable[..., T], *args: Any, **kwargs: Any
) -> T:
    active = _ACTIVE_REGISTERED_ACQUISITION_GUARD.get()
    if active is None or active[0] is not guard:
        return guard.run(func, *args, **kwargs)
    snapshot = replace(active[1], on_timeout=active[2])
    return _run_blocking_snapshot(guard, snapshot, func, *args, **kwargs)


_RUNTIME_FILESYSTEM_GUARDS: WeakKeyDictionary[
    GuardedDependencyProxy, _RuntimeFilesystemGuardBinding
] = WeakKeyDictionary()
_RUNTIME_FILESYSTEM_GUARDS_LOCK = threading.RLock()


def _require_runtime_filesystem_guard(
    guarded_store: object,
) -> _RuntimeFilesystemGuardBinding:
    from polisyos.core.artifacts.store import _is_exact_filesystem_cas

    if type(guarded_store) is not GuardedDependencyProxy:
        raise ValueError("registered_sql_guard_binding_not_established")
    with _RUNTIME_FILESYSTEM_GUARDS_LOCK:
        binding = _RUNTIME_FILESYSTEM_GUARDS.get(guarded_store)
    if binding is None:
        raise ValueError("registered_sql_guard_binding_not_established")
    if (
        not _is_exact_filesystem_cas(binding.backend)
        or type(binding.guard) is not BlockingDependencyGuard
        or guarded_store._target is not binding.backend
        or guarded_store._guard is not binding.guard
        or binding.guard._dependency_name != binding.snapshot.dependency_name
        or binding.guard._breaker is not binding.breaker
        or binding.guard._executor is not binding.executor
        or binding.guard._execution is not binding.execution
        or binding.guard._timeout_seconds != binding.timeout_seconds
        or binding.guard._unavailable_exception_types != binding.unavailable_exception_types
        or binding.guard._unavailable_exception_predicate
        is not binding.unavailable_exception_predicate
    ):
        raise ValueError("registered_sql_guard_binding_changed")
    return binding


def _scoped_runtime_artifact_store(
    store: ArtifactStore, *, tenant_id: str, cell_id: str | None
) -> ArtifactStore:
    """Select one writer view without detaching its timeout, breaker or inventory owner."""
    selector = getattr(store, "for_tenant", None)
    if not callable(selector):
        raise RuntimeError("tenant_scoped_artifact_writer_unavailable")
    if not isinstance(store, GuardedDependencyProxy):
        return selector(tenant_id, cell_id)

    try:
        binding = _require_runtime_filesystem_guard(store)
    except ValueError as exc:
        raise ArtifactUnavailableError("tenant_scoped_artifact_guard_unavailable") from exc
    backend = binding.backend
    if (
        type(backend) is not FileSystemCAS
        or FileSystemCAS.for_tenant is not _STOCK_FOR_TENANT
        or "for_tenant" in vars(backend)
    ):
        raise ArtifactUnavailableError("tenant_scoped_artifact_guard_unavailable")
    selected = _run_blocking_snapshot(
        binding.guard, binding.snapshot, _STOCK_FOR_TENANT, backend, tenant_id, cell_id
    )
    if (
        type(selected) is not FileSystemCAS
        or _require_runtime_filesystem_guard(store) is not binding
    ):
        raise ArtifactUnavailableError("tenant_scoped_artifact_guard_unavailable")
    # A borrowed view never creates a new breaker or owns the executor. Keep
    # inventory reads bound to this exact scoped backend and the parent snapshot.
    view = GuardedDependencyProxy(target=selected, guard=binding.guard)
    with _RUNTIME_FILESYSTEM_GUARDS_LOCK:
        _RUNTIME_FILESYSTEM_GUARDS[view] = replace(binding, backend=selected)
    return cast("ArtifactStore", view)


def _apply_guarded_artifact_profile_census[T](
    guarded_store: object,
    ref: ArtifactRef,
    *,
    protected_kinds: frozenset[str],
    allowed_protected_ref: ArtifactRef | None,
    allowed_same_kind_schema: SchemaInfo | None,
    max_manifest_bytes: int,
    max_total_manifest_bytes: int,
    max_scanned_entries: int,
    stop_probe: Callable[[], None],
    apply: Callable[[], T],
    destination_artifact_id: object | None = None,
) -> T:
    """Invoke the registered stock CAS census under its bound dependency guard.

    The owner itself holds the selected artifact lease until ``apply`` returns.
    A caller which performs an external effect must independently cancel and
    join that effect if the dependency guard returns before its worker exits.
    """
    try:
        binding = _require_runtime_filesystem_guard(guarded_store)
    except ValueError as exc:
        raise ArtifactUnavailableError("artifact_unavailable") from exc
    census = _STOCK_ARTIFACT_PROFILE_CENSUS
    census_kwargs: dict[str, object] = {}
    if destination_artifact_id is not None:
        from polisyos.core.artifacts import ArtifactID

        if (
            type(binding.backend) is not FileSystemCAS
            or type(destination_artifact_id) is not ArtifactID
            or FileSystemCAS._apply_if_unprotected_artifact_with_declared_destination
            is not _STOCK_ARTIFACT_PROFILE_CENSUS_WITH_DECLARED_DESTINATION
            or "_apply_if_unprotected_artifact_with_declared_destination" in vars(binding.backend)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        census = _STOCK_ARTIFACT_PROFILE_CENSUS_WITH_DECLARED_DESTINATION
        census_kwargs["destination_artifact_id"] = destination_artifact_id
    if (
        type(binding.backend) is not FileSystemCAS
        or FileSystemCAS.apply_if_unprotected_artifact is not _STOCK_ARTIFACT_PROFILE_CENSUS
        or "apply_if_unprotected_artifact" in vars(binding.backend)
    ):
        raise ArtifactUnavailableError("artifact_unavailable")
    return _run_blocking_snapshot(
        binding.guard,
        binding.snapshot,
        census,
        binding.backend,
        ref,
        **census_kwargs,
        protected_kinds=protected_kinds,
        allowed_protected_ref=allowed_protected_ref,
        allowed_same_kind_schema=allowed_same_kind_schema,
        max_manifest_bytes=max_manifest_bytes,
        max_total_manifest_bytes=max_total_manifest_bytes,
        max_scanned_entries=max_scanned_entries,
        stop_probe=stop_probe,
        apply=apply,
    )


def _consume_guarded_verified_inventory_cursor(
    guarded_store: object,
    request: object,
) -> int:
    """Consume a typed Claim scan only through the registered stock inventory owner.

    The cursor and every per-ID staging callback run on the bound guard worker.
    The callback must keep its state provisional; this function returns only
    after cursor exhaustion verifies the complete inventory snapshot.
    """
    from polisyos.scientist.evidence.claims import GuardedClaimInventoryScanRequest

    if type(request) is not GuardedClaimInventoryScanRequest:
        raise ArtifactUnavailableError("artifact_unavailable")
    try:
        binding = _require_runtime_filesystem_guard(guarded_store)
    except ValueError as exc:
        raise ArtifactUnavailableError("artifact_unavailable") from exc
    if (
        type(binding.backend) is not FileSystemCAS
        or FileSystemCAS._iter_verified_artifact_ids is not _STOCK_VERIFIED_INVENTORY_CURSOR
        or "_iter_verified_artifact_ids" in vars(binding.backend)
        or not isinstance(request.scratch_directory, Path | type(None))
        or (
            request.scratch_max_bytes is not None
            and (type(request.scratch_max_bytes) is not int or request.scratch_max_bytes < 1)
        )
        or type(request.scratch_slot_id) is not str
        or not request.scratch_slot_id
        or (
            request.max_manifest_bytes is not None
            and (type(request.max_manifest_bytes) is not int or request.max_manifest_bytes < 1)
        )
        or (
            request.resource_profile is not None
            and type(request.resource_profile) is not InventoryResourceProfile
        )
        or (request.stop_probe is not None and not callable(request.stop_probe))
        or not callable(request.consume_artifact_id)
    ):
        raise ArtifactUnavailableError("artifact_unavailable")

    def consume() -> int:
        cursor = _STOCK_VERIFIED_INVENTORY_CURSOR(
            binding.backend,
            stop_probe=request.stop_probe,
            scratch_directory=request.scratch_directory,
            scratch_max_bytes=request.scratch_max_bytes,
            scratch_slot_id=request.scratch_slot_id,
            max_manifest_bytes=request.max_manifest_bytes,
            resource_profile=request.resource_profile,
        )
        count = 0
        for artifact_id in cursor:
            request.consume_artifact_id(artifact_id)
            count += 1
        return count

    return _run_blocking_snapshot(binding.guard, binding.snapshot, consume)


def _scan_guarded_epoch_owner_index(guarded_store: object, request: object) -> object:
    """Run the typed epoch scan against only the stock backend bound to this guard."""
    from polisyos.scientist import (
        EpochIndexScanRequest,
        scan_epoch_owner_index,
    )

    if type(request) is not EpochIndexScanRequest:
        raise ArtifactUnavailableError("artifact_unavailable")
    try:
        binding = _require_runtime_filesystem_guard(guarded_store)
    except ValueError as exc:
        raise ArtifactUnavailableError("artifact_unavailable") from exc
    if (
        type(binding.backend) is not FileSystemCAS
        or not isinstance(request.owner_root, Path)
        or not isinstance(request.scratch_directory, Path)
        or type(request.scratch_slot_id) is not str
        or not request.scratch_slot_id
        or (
            request.scratch_max_bytes is not None
            and (type(request.scratch_max_bytes) is not int or request.scratch_max_bytes < 1)
        )
        or type(request.resource_profile) is not InventoryResourceProfile
        or type(request.max_record_bytes) is not int
        or request.max_record_bytes < 1
        or not callable(request.capture_owner_token)
        or not callable(request.process_record)
        or (request.stop_probe is not None and not callable(request.stop_probe))
    ):
        raise ArtifactUnavailableError("artifact_unavailable")
    return _run_blocking_snapshot(
        binding.guard,
        binding.snapshot,
        scan_epoch_owner_index,
        owner_root=request.owner_root,
        scratch_owner=binding.backend,
        scratch_directory=request.scratch_directory,
        scratch_slot_id=request.scratch_slot_id,
        scratch_max_bytes=request.scratch_max_bytes,
        resource_profile=request.resource_profile,
        max_record_bytes=request.max_record_bytes,
        capture_owner_token=request.capture_owner_token,
        process_record=request.process_record,
        stop_probe=request.stop_probe,
    )


def _read_guarded_selected_core_json_snapshot(
    guarded_store: object, ref: ArtifactRef
) -> tuple[CanonicalProfileRead, ArtifactManifest] | None:
    """Read an exact JSON artifact through the registered filesystem CAS guard."""
    try:
        binding = _require_runtime_filesystem_guard(guarded_store)
    except ValueError:
        return None
    # The binding above establishes the exact backend type. Resolve on that
    # type so an instance override cannot supply the selected snapshot.
    method = getattr(type(binding.backend), "read_selected_core_json_snapshot", None)
    if not callable(method):
        raise ValueError("registered_sql_stock_reader_not_established")
    reader = MethodType(method, binding.backend)
    return cast(
        "tuple[CanonicalProfileRead, ArtifactManifest] | None",
        GuardedDependencyProxy._run_registered_stock_scoped_read(
            cast("GuardedDependencyProxy", guarded_store),
            "read_selected_core_json_snapshot",
            reader,
            ref,
        ),
    )


def _require_runtime_ambient_ownership(guarded_store: object) -> None:
    """Require the installed exact CAS to enforce the caller's tenant context."""
    from polisyos.core.artifacts.store import _has_ambient_filesystem_cas_ownership

    binding = _require_runtime_filesystem_guard(guarded_store)
    if not _has_ambient_filesystem_cas_ownership(binding.backend):
        raise ValueError("registered_sql_ambient_ownership_not_established")


def _has_runtime_filesystem_guard(guarded_store: object) -> bool:
    if type(guarded_store) is not GuardedDependencyProxy:
        return False
    with _RUNTIME_FILESYSTEM_GUARDS_LOCK:
        return guarded_store in _RUNTIME_FILESYSTEM_GUARDS


class _GuardedRegisteredSourceOwner:
    """Guard complete source-owner operations using the installed CAS guard."""

    _OPERATIONS = frozenset(
        {
            "register",
            "admit",
            "transition",
            "event_receipt",
            "materialization_event",
            "scope_head",
            "carrier_history",
            "read",
            "run_serialized_acquisition",
            "install_issuer_verifier",
            "require_issuer_verifier",
        }
    )

    def __init__(
        self,
        *,
        guarded_store: GuardedDependencyProxy,
        source_owner: object,
        decision_owner: object,
    ) -> None:
        from polisyos.scientist.validation.source_admission_owner import (
            _RegisteredSourceAdmissionOwner,
        )

        binding = _require_runtime_filesystem_guard(guarded_store)
        if type(source_owner) is not _RegisteredSourceAdmissionOwner:
            raise ValueError("registered_sql_source_owner_not_established")
        _RegisteredSourceAdmissionOwner._require_runtime_binding(
            source_owner,
            binding.backend,
            decision_owner=decision_owner,
            guarded_store=guarded_store,
        )
        self._guarded_store = guarded_store
        self._binding = binding
        self._source_owner = cast("_RegisteredSourceAdmissionOwner", source_owner)
        self._decision_owner = decision_owner
        self._check_backend = _RegisteredSourceAdmissionOwner._require_runtime_binding
        self._methods = {
            name: getattr(_RegisteredSourceAdmissionOwner, name) for name in self._OPERATIONS
        }

    def __getattr__(self, name: str) -> Any:
        if name not in self._OPERATIONS:
            raise AttributeError(name)
        method = self._methods[name]

        def execute(*args: Any, **kwargs: Any) -> Any:
            binding = _require_runtime_filesystem_guard(self._guarded_store)
            if binding is not self._binding:
                raise ValueError("registered_sql_guard_binding_changed")

            def invoke() -> Any:
                if _require_runtime_filesystem_guard(self._guarded_store) is not binding:
                    raise ValueError("registered_sql_guard_binding_changed")
                self._check_backend(
                    self._source_owner,
                    binding.backend,
                    decision_owner=self._decision_owner,
                    guarded_store=self._guarded_store,
                )
                result = method(self._source_owner, *args, **kwargs)
                if _require_runtime_filesystem_guard(self._guarded_store) is not binding:
                    raise ValueError("registered_sql_guard_binding_changed")
                return result

            if name == "run_serialized_acquisition":
                # Acquisition includes SQL and must not occupy the shared CAS
                # executor. Its actual owner/CAS calls enter the guard below;
                # a busy source stripe fails without waiting for another caller.
                # Ordinary guarded CAS calls inside the action need the same
                # in-flight completion retention as source-owner operations.
                from polisyos.scientist.validation.source_admission_owner import (
                    _retain_source_acquisition_until_complete,
                )

                token = _ACTIVE_REGISTERED_ACQUISITION_GUARD.set(
                    (binding.guard, binding.snapshot, _retain_source_acquisition_until_complete)
                )
                try:
                    return invoke()
                finally:
                    _ACTIVE_REGISTERED_ACQUISITION_GUARD.reset(token)
            # Use the owned implementation and this attempt's factory snapshot.
            # The ordinary guard method remains a compatibility entry point.
            from polisyos.scientist.validation.source_admission_owner import (
                _retain_source_acquisition_until_complete,
            )

            snapshot = replace(
                binding.snapshot, on_timeout=_retain_source_acquisition_until_complete
            )
            return _run_blocking_snapshot(binding.guard, snapshot, invoke)

        return execute


def _bind_registered_source_owner(*, owner: object, guarded_store: object) -> None:
    """Install one attested local backend under the existing validity owner.

    Only this trusted Runtime factory sees the exact backend; no caller-supplied
    callback, backend identity string, or proxy unwrapping acts as evidence.
    """
    from polisyos.scientist.validation.decision_validity import DecisionValidityService
    from polisyos.scientist.validation.source_admission_owner import _RegisteredSourceAdmissionOwner

    binding = _require_runtime_filesystem_guard(guarded_store)
    if type(owner) is not DecisionValidityService or owner._store is not guarded_store:
        raise ValueError("registered_sql_source_owner_not_established")
    existing = owner._source_admission
    if type(existing) is _GuardedRegisteredSourceOwner:
        if (
            existing._guarded_store is not guarded_store
            or existing._binding is not binding
            or existing._decision_owner is not owner
        ):
            raise ValueError("registered_sql_guard_binding_changed")
        existing._check_backend(
            existing._source_owner,
            binding.backend,
            decision_owner=owner,
            guarded_store=guarded_store,
        )
        return
    if type(existing) is not _RegisteredSourceAdmissionOwner:
        raise ValueError("registered_sql_source_owner_not_established")
    source_owner = _RegisteredSourceAdmissionOwner(
        binding.backend,
        owner._state._base,
        owner._state.owner_transaction,
        runtime_decision_owner=owner,
        runtime_guarded_store=guarded_store,
    )
    _RegisteredSourceAdmissionOwner._require_runtime_binding(
        source_owner, binding.backend, decision_owner=owner, guarded_store=guarded_store
    )
    wrapped = _GuardedRegisteredSourceOwner(
        guarded_store=cast("GuardedDependencyProxy", guarded_store),
        source_owner=source_owner,
        decision_owner=owner,
    )
    owner._source_admission = cast("Any", wrapped)


def guard_runtime_cas(target: Any) -> GuardedDependencyProxy:
    from polisyos.core.artifacts.store import _is_exact_filesystem_cas

    factory = build_runtime_cas_guard
    uses_owned_factory = factory is _RUNTIME_CAS_GUARD_FACTORY
    # Carry the producer selection through registration even if the public alias
    # changes while the selected factory is running.
    guard = _build_runtime_cas_guard() if uses_owned_factory else factory()
    proxy = GuardedDependencyProxy(target=target, guard=guard)
    if (
        _is_exact_filesystem_cas(target)
        and uses_owned_factory
        and type(guard) is BlockingDependencyGuard
        and type(guard._breaker) is CircuitBreaker
    ):
        binding = _RuntimeFilesystemGuardBinding(
            backend=target,
            guard=guard,
            snapshot=_BlockingGuardSnapshot(
                dependency_name=guard._dependency_name,
                timeout_seconds=guard._timeout_seconds,
                breaker=guard._breaker,
                executor=guard._executor,
                execution=guard._execution,
                unavailable_exception_types=guard._unavailable_exception_types,
                unavailable_exception_predicate=guard._unavailable_exception_predicate,
            ),
            breaker=guard._breaker,
            executor=guard._executor,
            execution=guard._execution,
            timeout_seconds=guard._timeout_seconds,
            unavailable_exception_types=guard._unavailable_exception_types,
            unavailable_exception_predicate=guard._unavailable_exception_predicate,
        )
        with _RUNTIME_FILESYSTEM_GUARDS_LOCK:
            _RUNTIME_FILESYSTEM_GUARDS[proxy] = binding
    return proxy


def guard_runtime_control_store(target: Any) -> GuardedDependencyProxy:
    return GuardedDependencyProxy(target=target, guard=build_runtime_control_store_guard())


__all__ = [
    "AsyncDependencyGuard",
    "BlockingDependencyGuard",
    "GuardedDependencyProxy",
    "build_guarded_signature_verifier",
    "build_runtime_opa_async_guard",
    "guard_runtime_cas",
    "guard_runtime_control_store",
    "run_guarded_dependency_operation",
]
