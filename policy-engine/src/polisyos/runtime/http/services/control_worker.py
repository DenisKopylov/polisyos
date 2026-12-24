"""Schedule control-plane maintenance and execute jobs owned by an embedded worker."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from time import monotonic
from typing import get_args

from polisyos.common.job_execution_interrupt import (
    JobExecutionInterrupt,
    JobExecutionInterrupted,
    job_execution_interrupt_scope,
)
from polisyos.common.logger import get_logger
from polisyos.core.contracts import ExecutionProfile
from polisyos.core.security import clear_tenant_context
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeDependencyUnavailableError,
)
from polisyos.runtime.quality.diagnostic_events import (
    DIAGNOSTIC_EVENT_SCHEMA_NAME,
    DIAGNOSTIC_EVENT_SCHEMA_VERSION,
    SERIOUS_EXECUTION_PROFILES,
    DiagnosticEvent,
)

from ._control_lease_pulse import _SQLiteLeasePulse, _SQLiteLeasePulseConfig
from .control.dispatch_settlement import (
    LLM_DISPATCH_SETTLEMENT_KEY,
    ControlJobLLMDispatchSettlementReceipt,
    llm_dispatch_settlement_from_error,
    llm_dispatch_settlement_from_progress,
)
from .control_plane_store import ControlJobLeaseLostError, ControlJobRecord, ControlPlaneStore

logger = get_logger(__name__)

JobHandler = Callable[[ControlJobRecord], None]
MaintenanceCallback = Callable[[], object]


def _job_progress_details(job: ControlJobRecord) -> dict[str, object]:
    progress = job.progress if isinstance(job.progress, dict) else {}
    details = progress.get("details")
    return dict(details) if isinstance(details, dict) else {}


def _worker_trace_context(job: ControlJobRecord) -> dict[str, str | None]:
    details = _job_progress_details(job)
    trace_payload = details.get("runtime_trace")
    if not isinstance(trace_payload, dict):
        trace_payload = details.get("_telemetry")
    trace = trace_payload if isinstance(trace_payload, dict) else {}
    trace_id = trace.get("trace_id") or details.get("trace_id") or f"trace_{job.job_id}"
    parent_span_id = (
        trace.get("parent_span_id")
        or details.get("parent_span_id")
        or trace.get("span_id")
        or details.get("span_id")
    )
    return {
        "trace_id": str(trace_id),
        "span_id": f"span_{uuid.uuid4().hex[:16]}",
        "parent_span_id": str(parent_span_id) if parent_span_id else None,
    }


def _worker_tenant_context(job: ControlJobRecord) -> tuple[str, str]:
    del job
    return "tenant-unknown", "cell-unknown"


def _worker_handoff_refs(job: ControlJobRecord) -> tuple[str, ...]:
    progress = job.progress if isinstance(job.progress, dict) else {}
    handoffs = progress.get("evidence_spine_handoffs")
    refs: list[str] = []
    if isinstance(handoffs, list):
        for handoff in handoffs:
            if not isinstance(handoff, dict):
                continue
            for key in ("input_refs", "output_refs", "carrier_ref"):
                value = handoff.get(key)
                values = value if isinstance(value, list) else [value]
                for item in values:
                    text = str(item or "").strip()
                    if text and text not in refs:
                        refs.append(text)
    return tuple(refs)


class ControlWorker:
    """Run maintenance and, with a handler, lease and execute queued jobs."""

    def __init__(
        self,
        *,
        store: ControlPlaneStore,
        handler: JobHandler | None,
        poll_interval_s: float = 0.25,
        lease_seconds: int = 60,
        worker_id: str | None = None,
        execution_profile: ExecutionProfile | None = None,
        maintenance_callback: MaintenanceCallback | None = None,
        maintenance_interval_s: float = 60.0,
        monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        self._store = store
        if execution_profile is not None and execution_profile not in get_args(ExecutionProfile):
            raise ValueError("Unsupported worker execution profile")
        self._execution_profile = execution_profile
        self._handler = handler
        self._poll_interval_s = max(poll_interval_s, 0.05)
        self._lease_seconds = max(lease_seconds, 1)
        self._heartbeat_interval_s = min(max(self._lease_seconds / 3.0, 0.1), 5.0)
        self._worker_id = worker_id or f"ctrl-worker-{uuid.uuid4().hex[:8]}"
        self._maintenance_callback = maintenance_callback
        self._maintenance_interval_s = max(maintenance_interval_s, self._poll_interval_s)
        self._monotonic_clock = monotonic_clock
        self._next_maintenance_at = 0.0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._sqlite_lease_pulse_config = (
            _SQLiteLeasePulseConfig.from_store(store, lease_seconds=self._lease_seconds)
            if handler is not None
            else None
        )
        self._active_sqlite_lease_pulse: _SQLiteLeasePulse | None = None
        self._sqlite_lease_pulse_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()

    @property
    def worker_id(self) -> str:
        """Return the stable worker lease identifier registered in the control store."""
        return self._worker_id

    def start(self) -> None:
        """Start the daemon worker thread if it is not already running."""
        if self._thread is not None and self._thread.is_alive():
            return
        with self._sqlite_lease_pulse_lock:
            if self._active_sqlite_lease_pulse is not None:
                raise RuntimeError("previous independent SQLite lease pulse still present")
            self._stop.clear()
        if self._handler is not None:
            self._heartbeat(state="idle")
        self._thread = threading.Thread(
            target=self._run_loop,
            name=self._worker_id,
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 2.0) -> bool:
        """Request stop and report whether the worker has finished draining."""
        self._stop.set()
        self._wake.set()
        with self._sqlite_lease_pulse_lock:
            if self._active_sqlite_lease_pulse is not None:
                self._active_sqlite_lease_pulse.cancel()
        thread = self._thread
        if thread is not None:
            if thread is threading.current_thread():
                return False
            thread.join(timeout=timeout)
            return not thread.is_alive() and self._active_sqlite_lease_pulse is None
        if not self._dispatch_lock.acquire(blocking=False):
            return False
        try:
            return self._release_worker_lease()
        finally:
            self._dispatch_lock.release()

    def _release_worker_lease(self) -> bool:
        if self._handler is None:
            return True
        if self._active_sqlite_lease_pulse is not None:
            return False
        try:
            self._store.release_worker(worker_id=self._worker_id)
        except (RuntimeDependencyTimeoutError, RuntimeDependencyUnavailableError) as exc:
            logger.debug("Control worker lease release skipped during shutdown: %s", exc)
        return True

    async def wait_for_dispatch_drain(self) -> None:
        """Observe the requested stop until the poll loop and dispatch have finished."""
        thread = self._thread
        while (thread is not None and thread.is_alive()) or self._dispatch_lock.locked():
            await asyncio.sleep(self._poll_interval_s)

    def wake(self) -> None:
        """Wake the polling loop so newly queued jobs are leased immediately."""
        self._wake.set()

    def dispatch_once(self) -> bool:
        """Lease and process one job when enabled and the worker is running."""
        if (
            self._handler is None
            or self._stop.is_set()
            or not self._dispatch_lock.acquire(blocking=False)
        ):
            return False
        try:
            if self._stop.is_set():
                return False
            pulse_config = self._sqlite_lease_pulse_config
            if pulse_config is not None and (
                self._store.sqlite_lease_renewal_path() != pulse_config.path
                or not pulse_config.matches_database()
            ):
                raise ControlJobLeaseLostError("independent SQLite pulse database changed")
            return self._dispatch_once()
        finally:
            try:
                if self._thread is None and self._stop.is_set():
                    self._release_worker_lease()
            finally:
                self._dispatch_lock.release()

    def _dispatch_once(self) -> bool:
        self._heartbeat(state="idle")
        if self._stop.is_set():
            return False
        job = self._store.lease_next_job(
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
            stop_requested=self._stop.is_set,
            execution_profile=self._execution_profile,
        )
        if job is None:
            return False
        if self._stop.is_set():
            self._withdraw_unstarted_job_lease(job)
            return False
        logger.debug("Control worker %s picked job %s", self._worker_id, job.job_id)
        try:
            self._emit_worker_diagnostic_event(
                job=job,
                phase="worker_dispatch",
                state_after="leased",
            )
        except RuntimeError:
            if self._stop.is_set():
                self._withdraw_unstarted_job_lease(job)
            raise
        return self._run_with_lease_heartbeat(job)

    def _withdraw_unstarted_job_lease(self, job: ControlJobRecord) -> None:
        try:
            self._store.withdraw_unstarted_job_lease(
                job_id=job.job_id,
                worker_id=self._worker_id,
                attempt=job.attempt,
            )
        except (RuntimeDependencyTimeoutError, RuntimeDependencyUnavailableError) as exc:
            # A closed guard leaves the original lease expiry in force.
            logger.debug("Control job dispatch withdrawal could not be confirmed: %s", exc)

    def _finalize_llm_dispatch_settlement(
        self,
        *,
        job: ControlJobRecord,
        settlement: ControlJobLLMDispatchSettlementReceipt,
    ) -> bool:
        """Persist an LLM refusal/unknown outcome and fence automatic job replay."""
        current = self._store.get_job(job.job_id)
        if current is None:
            raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_job_missing")
        if current.state == "cancelled":
            return True
        if (
            current.state != "running"
            or current.lease_owner != self._worker_id
            or current.attempt != job.attempt
        ):
            raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_attempt_changed")

        progress = dict(current.progress) if isinstance(current.progress, dict) else {}
        details = progress.get("details")
        details = dict(details) if isinstance(details, dict) else {}
        existing = llm_dispatch_settlement_from_progress(current.progress)
        if existing is not None:
            if (
                existing.status != settlement.status
                or existing.reason_code != settlement.reason_code
            ):
                raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_conflict")
            receipt = existing
        else:
            receipt = settlement
            details[LLM_DISPATCH_SETTLEMENT_KEY] = receipt.to_progress()
            progress["details"] = details

        error_message = receipt.error_message
        try:
            self._store.fail_job(
                job_id=job.job_id,
                error_message=error_message,
                progress=progress,
                expected_lease_owner=self._worker_id,
                expected_attempt=job.attempt,
            )
        except (
            ControlJobLeaseLostError,
            RuntimeDependencyTimeoutError,
            RuntimeDependencyUnavailableError,
        ) as exc:
            # Cancellation and a committed timeout are resolved only by durable readback.
            current = self._store.get_job(job.job_id)
            if current is None:
                raise ControlJobLeaseLostError(
                    "control_job_llm_dispatch_receipt_readback_missing"
                ) from exc
            if current.state == "cancelled":
                return True
            persisted = llm_dispatch_settlement_from_progress(current.progress)
            if current.state == "failed" and persisted == receipt:
                return True
            raise

        current = self._store.get_job(job.job_id)
        if current is None:
            raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_readback_missing")
        if current.state == "cancelled":
            return True
        if (
            current.state != "failed"
            or llm_dispatch_settlement_from_progress(current.progress) != receipt
        ):
            raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_not_persisted")
        return True

    def run_maintenance_once(self) -> bool:
        """Run one due maintenance callback without requiring a queued control request."""

        if self._maintenance_callback is None:
            return False
        now = self._monotonic_clock()
        if now < self._next_maintenance_at:
            return False
        self._next_maintenance_at = now + self._maintenance_interval_s
        self._maintenance_callback()
        return True

    def _run_loop(self) -> None:
        try:
            while not self._stop.is_set():
                ran = False
                try:
                    self.run_maintenance_once()
                    if self._handler is not None:
                        ran = self.dispatch_once()
                except (RuntimeDependencyTimeoutError, RuntimeDependencyUnavailableError) as exc:
                    logger.warning("Control worker dependency unavailable: %s", exc)
                except Exception as exc:  # pragma: no cover - defensive loop guard
                    logger.exception("Control worker loop failed: %s", exc)
                if ran:
                    continue
                self._wake.wait(timeout=self._poll_interval_s)
                self._wake.clear()
        finally:
            with self._dispatch_lock:
                self._release_worker_lease()

    def _run_with_lease_heartbeat(self, job: ControlJobRecord) -> bool:
        handler = self._handler
        if handler is None:
            raise RuntimeError("control worker has no job handler")
        stop_heartbeat = threading.Event()
        lost = threading.Event()
        execution_fence = getattr(self._store, "job_execution_fence", None)
        peer: _SQLiteLeasePulse | None = None
        admitted = False

        def require_current_owner() -> None:
            try:
                if peer is not None and not peer.is_active():
                    raise ControlJobLeaseLostError("independent SQLite lease pulse stopped")
                current = self._store.current_execution_job_record()
                if (
                    current.job_id,
                    current.run_id,
                    current.lease_owner,
                    current.attempt,
                ) != (job.job_id, job.run_id, self._worker_id, job.attempt):
                    raise ControlJobLeaseLostError("control_job_dispatch_owner_changed")
            except (
                ControlJobLeaseLostError,
                RuntimeDependencyTimeoutError,
                RuntimeDependencyUnavailableError,
            ) as error:
                lost.set()
                raise JobExecutionInterrupted(
                    f"lease not established for job {job.job_id} owner {self._worker_id} "
                    f"attempt {job.attempt}"
                ) from error

        interrupt = JobExecutionInterrupt(
            job_id=job.job_id,
            worker_id=self._worker_id,
            attempt=job.attempt,
            lost=lost,
            current_owner_check=require_current_owner,
            run_id=job.run_id,
        )

        def _lease_pulse() -> None:
            while not stop_heartbeat.wait(self._heartbeat_interval_s):
                try:
                    if peer is not None:
                        renewed = peer.is_active()
                    else:
                        renewed = self._store.renew_job_lease(
                            job_id=job.job_id,
                            worker_id=self._worker_id,
                            lease_seconds=self._lease_seconds,
                            expected_attempt=job.attempt,
                        )
                    if renewed is False:
                        interrupt.lost.set()
                        logger.warning(
                            "Control worker %s lost the lease for job %s attempt %s",
                            self._worker_id,
                            job.job_id,
                            job.attempt,
                        )
                        return
                    self._heartbeat(
                        state="running",
                        active_job_id=job.job_id,
                        metadata={"job_kind": job.kind},
                    )
                except (RuntimeDependencyTimeoutError, RuntimeDependencyUnavailableError):
                    if self._stop.is_set() or stop_heartbeat.is_set():
                        interrupt.lost.set()
                        return
                    try:
                        if not callable(execution_fence):
                            raise ControlJobLeaseLostError("worker_execution_fence_unavailable")
                        # A guarded wait can time out after SQL commits. This
                        # factory checks the persisted lease before returning
                        # its scope. The heartbeat only needs that check.
                        execution_fence(
                            job_id=job.job_id,
                            worker_id=self._worker_id,
                            attempt=job.attempt,
                        )
                    except Exception as error:
                        interrupt.lost.set()
                        logger.warning(
                            "Control worker heartbeat stopped for job %s because "
                            "the current lease could not be confirmed: %s",
                            job.job_id,
                            error,
                        )
                        return
                except Exception as exc:  # pragma: no cover - defensive loop guard
                    logger.exception(
                        "Control worker heartbeat failed for job %s: %s",
                        job.job_id,
                        exc,
                    )

        heartbeat_thread = threading.Thread(
            target=_lease_pulse,
            name=f"{self._worker_id}-heartbeat",
            daemon=True,
        )
        try:
            if self._stop.is_set():
                return False
            self._heartbeat(
                state="running",
                active_job_id=job.job_id,
                metadata={"job_kind": job.kind},
            )
            if self._sqlite_lease_pulse_config is not None:
                with self._sqlite_lease_pulse_lock:
                    if self._stop.is_set() or job.lease_expires_at is None:
                        raise ControlJobLeaseLostError("independent SQLite pulse is not admitted")
                    peer = _SQLiteLeasePulse(
                        config=self._sqlite_lease_pulse_config,
                        job_id=job.job_id,
                        worker_id=self._worker_id,
                        attempt=job.attempt,
                        lease_seconds=self._lease_seconds,
                        heartbeat_interval_s=self._heartbeat_interval_s,
                        claimed_expires_at=job.lease_expires_at,
                    )
                    self._active_sqlite_lease_pulse = peer
                peer.require_ready()
            heartbeat_thread.start()
            fence = (
                execution_fence(
                    job_id=job.job_id,
                    worker_id=self._worker_id,
                    attempt=job.attempt,
                    **({"still_active": peer.is_active} if peer is not None else {}),
                )
                if callable(execution_fence)
                else nullcontext()
            )
            with fence, clear_tenant_context(), job_execution_interrupt_scope(interrupt):
                if peer is not None:
                    require_current_owner()
                # The last potentially blocking owner check has finished. A
                # handler admitted here is covered by the existing drain lock.
                if self._stop.is_set():
                    return False
                prior_settlement = llm_dispatch_settlement_from_progress(job.progress)
                if prior_settlement is not None:
                    admitted = True
                    return self._finalize_llm_dispatch_settlement(
                        job=job,
                        settlement=prior_settlement,
                    )
                admitted = True
                handler(job)
        except ControlJobLeaseLostError:
            if admitted or not self._stop.is_set():
                raise
            return False
        except JobExecutionInterrupted:
            if not interrupt.lost.is_set():
                raise
            logger.info(
                "Control worker %s interrupted job %s attempt %s after lease loss",
                self._worker_id,
                job.job_id,
                job.attempt,
            )
        except BaseExceptionGroup as group:
            interrupted, remaining = group.split(JobExecutionInterrupted)
            if interrupted is None or not interrupt.lost.is_set():
                raise
            if remaining is not None:
                # Do not let a legitimate interruption erase a sibling failure.
                raise remaining from group
            logger.info(
                "Control worker %s interrupted job %s attempt %s after lease loss",
                self._worker_id,
                job.job_id,
                job.attempt,
            )
        except Exception as exc:
            settlement = llm_dispatch_settlement_from_error(
                exc,
                job_attempt=job.attempt,
                worker_id=self._worker_id,
            )
            if settlement is None or not admitted:
                raise
            return self._finalize_llm_dispatch_settlement(job=job, settlement=settlement)
        finally:
            stop_heartbeat.set()
            if peer is not None:
                try:
                    peer.close()
                except BaseException:
                    self._stop.set()
                    raise
                with self._sqlite_lease_pulse_lock:
                    self._active_sqlite_lease_pulse = None
            with suppress(RuntimeError):
                heartbeat_thread.join(timeout=max(self._heartbeat_interval_s * 2.0, 0.2))
            if not admitted and self._stop.is_set():
                self._withdraw_unstarted_job_lease(job)
            self._emit_worker_diagnostic_event(
                job=job,
                phase="worker_dispatch",
                state_after="released",
            )
            try:
                if not self._stop.is_set():
                    self._heartbeat(state="idle", metadata={"last_job_id": job.job_id})
            except (RuntimeDependencyTimeoutError, RuntimeDependencyUnavailableError):
                if not self._stop.is_set():
                    raise
        return admitted or not self._stop.is_set()

    def _heartbeat(
        self,
        *,
        state: str,
        active_job_id: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self._store.heartbeat_worker(
            worker_id=self._worker_id,
            state=state,
            backend="embedded",
            active_job_id=active_job_id,
            lease_seconds=self._lease_seconds,
            metadata=(
                {**(metadata or {}), "execution_profile": self._execution_profile}
                if self._execution_profile is not None
                else metadata or {}
            ),
        )

    def _emit_worker_diagnostic_event(
        self,
        *,
        job: ControlJobRecord,
        phase: str,
        state_after: str,
    ) -> None:
        append_event = getattr(self._store, "append_diagnostic_event", None)
        if not callable(append_event):
            return
        trace = _worker_trace_context(job)
        tenant_id, cell_id = _worker_tenant_context(job)
        try:
            append_event(
                event=DiagnosticEvent(
                    event_id=f"evt_worker_{uuid.uuid4().hex[:16]}",
                    event_source="polisyos.runtime.worker",
                    event_type="polisyos.runtime.diagnostic.producer_execution.v1",
                    event_time=datetime.now(UTC).replace(microsecond=0),
                    event_subject=(
                        f"run/{job.run_id or 'run-unknown'}/job/{job.job_id}/phase/{phase}"
                    ),
                    schema_name=DIAGNOSTIC_EVENT_SCHEMA_NAME,
                    schema_version=DIAGNOSTIC_EVENT_SCHEMA_VERSION,
                    trace_id=str(trace["trace_id"]),
                    span_id=str(trace["span_id"]),
                    parent_span_id=(
                        str(trace["parent_span_id"]) if trace.get("parent_span_id") else None
                    ),
                    run_id=str(job.run_id or "run-unknown"),
                    job_id=job.job_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    producer_component="polisyos.runtime.control_worker",
                    producer_version="2026.05.15+hds-phase2.2",
                    execution_profile=job.effective_execution_profile,
                    phase=phase,
                    state_before=job.state,
                    state_after=state_after,
                    payload_ref=None,
                    artifact_refs=(),
                    input_refs=_worker_handoff_refs(job),
                    blocking_status=None,
                    redaction_policy_ref="redaction-policy/runtime-diagnostics-v1",
                    duplicate_of=None,
                    dedupe_key=None,
                    sampling_decision="always_record",
                    sampling_rate=1.0,
                ),
            )
        except Exception as exc:  # pragma: no cover - worker diagnostics are best effort
            if job.effective_execution_profile.strip().casefold() in SERIOUS_EXECUTION_PROFILES:
                raise RuntimeError(
                    f"worker_diagnostic_event_persistence_failed:{job.job_id}:{phase}"
                ) from exc
            logger.debug(
                "Control worker diagnostic event skipped for job %s: %s",
                job.job_id,
                exc,
            )


__all__ = ["ControlWorker"]
