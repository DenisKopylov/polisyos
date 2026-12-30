"""Async workflow executor with parallel DAG tier execution.

Uses :func:`topo_sort_tiers` to group nodes into topological levels, then
executes each tier in parallel via ``asyncio.TaskGroup`` +
``asyncio.to_thread`` (nodes remain sync — no need to rewrite 35+ nodes).

Feature-flagged via ``POLISYOS_ASYNC_EXECUTOR=1`` and opt-in through
``run_selected_workflow``.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from polisyos.common.async_tools import run_blocking_async
from polisyos.common.logger import get_logger
from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.artifacts.async_store import (
    AsyncArtifactStoreAdapter,
    AsyncFileSystemArtifactStore,
    ensure_async_artifact_store,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    SchemaInfo,
    WarningRecord,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.resources import (
    ResourceReservationError,
    WorkResourceProfile,
    async_reserve_work,
)
from polisyos.scientist.orchestration.engine.budget import BudgetExhaustedError
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerSettlementOutcomeUnknownError,
)
from polisyos.scientist.orchestration.engine.checkpoint import (
    CheckpointError,
    CheckpointPublicationBudget,
    _checkpoint_publication_scope,
    _run_checkpoint_blocking,
    compute_workflow_fingerprint,
)
from polisyos.scientist.orchestration.engine.component_identity import (
    capture_engine_component_identity,
)
from polisyos.scientist.orchestration.engine.condition import (
    ConditionSyntaxError,
    evaluate_condition,
)
from polisyos.scientist.orchestration.engine.context import _EngineInvocationBinding
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path
from polisyos.scientist.orchestration.engine.errors import (
    NodeTimeoutError,
    RetryExhaustedError,
    WorkflowTimeoutError,
)
from polisyos.scientist.orchestration.engine.executor import (
    _CACHE_BYPASS_CACHE_HIT_VALIDATION,
    _CACHE_BYPASS_PREPARED_READ,
    _CACHE_BYPASS_PREPARED_READ_TIMEOUT,
    _CACHE_BYPASS_REPLAY_INCOMPATIBLE,
    _EXECUTOR_DEGRADED_ERRORS,
    NodeBindError,
    NodeRunRecord,
    WorkflowExecutionResult,
    WorkflowExecutionStatus,
    WorkflowReport,
    _admit_workflow_research_dag,
    _attach_prepared_read_success,
    _bind_retained_workflow_input,
    _bind_workflow_finalization_outputs,
    _emit_workflow_memory_authority,
    _ensure_memory_authority_for_serious_output,
    _is_duckdb_error,
    _log_node_events,
    _merge_cached_outcome_state,
    _outcome_skip_reason,
    _persist_prepared_read_receipt,
    _persist_workflow_research_dag,
    _prepare_prepared_read_success,
    _prepared_read_selector_version,
    _reconcile_prepared_read_cache_hit,
    _requires_workflow_memory_authority,
    _retained_snapshot_directory,
    _selected_successful_node_output_refs,
    _should_cache,
    _skip_blocker_for_engine_skip,
    _skip_blocker_for_outcome,
    _validate_aliases,
    _validate_cached_node_hit,
    _validate_dependencies,
    _validate_required_binds,
    _workflow_selects_research_dag,
    bind_node_params,
)
from polisyos.scientist.orchestration.engine.finalization import (
    FINALIZATION_KIND,
    FINALIZATION_SCHEMA_NAME,
    FINALIZATION_SCHEMA_VERSION,
    WorkflowStateFinalization,
)
from polisyos.scientist.orchestration.engine.idempotency import (
    NodeResultCache,
    compute_idempotency_key,
)
from polisyos.scientist.orchestration.engine.protocol import (
    CacheHitValidator,
    CacheInputPreparer,
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
    decode_node_outcome,
)
from polisyos.scientist.orchestration.engine.retry import (
    RetryPolicy,
    _node_facing_context,
    _require_node_outcome,
    _run_pinned_callable,
    execute_with_retry_async,
)
from polisyos.scientist.orchestration.engine.skg_snapshot import (
    SNAPSHOT_INPUT_KEY,
    RetainedSKGSnapshotError,
    prepare_retained_skg_read,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    StateMutation,
    StateMutationJournal,
    _completed_producer_state,
    _completed_producer_value,
    _validate_producer_state,
    branch_state,
    mutation_journal_for_state,
    mutation_journal_from_operations,
    snapshot_state,
)
from polisyos.scientist.orchestration.engine.state_merge import (
    _MISSING,
    MergeConflict,
    MergeConflictPolicy,
    StateReplayIncompatible,
    _get_path,
    _mutation_is_declared,
    _state_paths_may_overlap,
    merge_parallel_outcomes,
)
from polisyos.scientist.orchestration.engine.telemetry import set_span_attribute
from polisyos.scientist.orchestration.engine.topo import topo_sort_tiers
from polisyos.scientist.orchestration.engine.trace_attributes import (
    build_node_span_attributes,
    enrich_node_span_result,
)

if TYPE_CHECKING:
    from polisyos.scientist.evidence.provenance.run_dag import RunProvenanceDAG
    from polisyos.scientist.orchestration.engine.checkpoint import (
        AsyncCheckpointHook,
        CheckpointHook,
    )
    from polisyos.scientist.orchestration.engine.compensation import RollbackCompensationHook
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec

_module_logger = get_logger(__name__)
_READINESS_MISSING = _MISSING


def _executor_degraded(
    *,
    operation: str,
    reason: str,
    exc: BaseException,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return emit_degraded_path(
        component="engine.async_executor",
        operation=operation,
        reason=reason,
        exc=exc,
        details=details,
        log=_module_logger,
    )


class _PreparedReaderOwner:
    """Close a prepared reader only after every physical user has returned."""

    def __init__(self, resource_pins: _PhysicalWorkPins | None = None) -> None:
        self._lock = threading.Lock()
        self._reader: Any = None
        self._closed = False
        self._pins = 0
        self._resource_pins = resource_pins

    def attach(self, reader: Any) -> Any:
        with self._lock:
            if not self._closed:
                self._reader = reader
                return reader
        if reader is not None:
            reader.close()
        return None

    def pin(self) -> Callable[[], None]:
        release_resource = self._resource_pins.pin() if self._resource_pins is not None else None
        try:
            with self._lock:
                if self._closed or self._reader is None:
                    raise RuntimeError("prepared_reader_owner_not_active")
                self._pins += 1
        except BaseException:
            if release_resource is not None:
                release_resource()
            raise
        released = False

        def release() -> None:
            nonlocal released
            reader = None
            with self._lock:
                if released:
                    return
                released = True
                self._pins -= 1
                if self._closed and not self._pins:
                    reader, self._reader = self._reader, None
            try:
                if reader is not None:
                    reader.close()
            finally:
                if release_resource is not None:
                    release_resource()

        return release

    def drop(self) -> None:
        with self._lock:
            if self._closed or self._pins:
                raise RuntimeError("prepared_reader_owner_busy")
            reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()

    def close(self) -> None:
        reader = None
        with self._lock:
            self._closed = True
            if not self._pins:
                reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()


class _PhysicalWorkPins:
    """Join physical synchronous node invocations before releasing a lease."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._idle = asyncio.Event()
        self._idle.set()
        self._lock = threading.Lock()
        self._count = 0

    def pin(self) -> Callable[[], None]:
        with self._lock:
            self._count += 1
            self._idle.clear()
        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                self._count -= 1
            self._loop.call_soon_threadsafe(self._signal_if_idle)

        return release

    def _signal_if_idle(self) -> None:
        with self._lock:
            if self._count == 0:
                self._idle.set()

    async def drain(self) -> None:
        """Wait for all physical callables, including after repeated cancellation."""
        waiter = asyncio.create_task(self._idle.wait())
        interrupted = False
        while not waiter.done():
            try:
                await asyncio.shield(waiter)
            except asyncio.CancelledError:
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError


class AsyncWorkflowExecutor:
    """Async workflow executor with parallel DAG branches."""

    def __init__(
        self,
        ctx: ExecutionContext,
        registry: NodeRegistry,
        *,
        checkpoint_hook: CheckpointHook | AsyncCheckpointHook | None = None,
        checkpoint_cache_seed_refs: list[ArtifactRef] | None = None,
        max_parallelism: int = 4,
        provenance_dag: RunProvenanceDAG | None = None,
        semaphore_timeout_s: float | None = None,
        workflow_timeout_s: float | None = None,
        workflow_deadline_at: datetime | None = None,
        budget_middleware: Any | None = None,
        workflow_execution_admission_ref: ArtifactRef | None = None,
        workflow_execution_admission_origin: tuple[ArtifactRef, WorkflowSpec] | None = None,
        strict_budget_attempts: bool = False,
        capture_workflow_execution_admission: bool = False,
        merge_conflict_policy: MergeConflictPolicy = MergeConflictPolicy.ERROR,
        compensation_hook: RollbackCompensationHook | None = None,
        resource_profile: WorkResourceProfile | None = None,
        reservation_dir: Path | None = None,
        operation_timeout_s: float | None = None,
        resource_deadline_ns: int | None = None,
    ) -> None:
        self._ctx = ctx
        # Workflow ownership supplies the absolute wait budget. An absent
        # workflow budget must not silently inherit the helper's default cap.
        self._async_store = ensure_async_artifact_store(ctx.store, unbounded=True)
        self._registry = registry
        self._cache: NodeResultCache | None = None
        self._cache_seed_owner: object | None = None
        self._checkpoint_hook = checkpoint_hook
        self._checkpoint_cache_seed_refs = list(checkpoint_cache_seed_refs or [])
        self._max_parallelism = max(1, max_parallelism)
        if resource_profile is not None and not isinstance(resource_profile, WorkResourceProfile):
            raise TypeError("resource_profile must be a WorkResourceProfile")
        if reservation_dir is not None and resource_profile is None:
            raise ValueError("reservation_dir requires a resource_profile")
        if resource_profile is not None and operation_timeout_s is None:
            raise ValueError("resource_execution_timeout_required")
        if resource_profile is not None and (
            type(resource_deadline_ns) is not int or resource_deadline_ns <= 0
        ):
            raise ValueError("resource_absolute_deadline_required")
        if resource_profile is None and resource_deadline_ns is not None:
            raise ValueError("resource_absolute_deadline_requires_profile")
        if operation_timeout_s is not None:
            if isinstance(operation_timeout_s, bool) or not isinstance(
                operation_timeout_s, (int, float)
            ):
                raise ValueError("operation_timeout_s must be positive and finite")
            try:
                operation_timeout_s = float(operation_timeout_s)
            except OverflowError as exc:
                raise ValueError("operation_timeout_s must be positive and finite") from exc
            if not math.isfinite(operation_timeout_s) or operation_timeout_s <= 0:
                raise ValueError("operation_timeout_s must be positive and finite")
        self._resource_profile = resource_profile
        self._reservation_dir = reservation_dir
        self._operation_timeout_s = operation_timeout_s
        self._resource_deadline_ns = resource_deadline_ns
        self._execution_guard = threading.Lock()
        self._execution_active = False
        self._provenance_dag = provenance_dag
        self._semaphore_timeout_s = semaphore_timeout_s
        self._workflow_timeout_s = workflow_timeout_s
        if workflow_deadline_at is not None and (
            workflow_deadline_at.tzinfo is None or workflow_deadline_at.utcoffset() != timedelta(0)
        ):
            raise ValueError("workflow deadline must be timezone-aware UTC")
        self._workflow_deadline_at = workflow_deadline_at
        self._admitted_workflow_deadline_at: datetime | None = None
        self._workflow_deadline: float | None = None
        self._checkpoint_publication_budget: CheckpointPublicationBudget | None = None
        self._workflow_publication_operation: str | None = None
        self._workflow_task: asyncio.Task[Any] | None = None
        self._workflow_cancelling = 0
        self._workflow_spec_ref: ArtifactRef | None = None
        self._workflow_spec_payload: str | None = None
        self._budget_middleware = budget_middleware
        self._workflow_execution_admission_ref = workflow_execution_admission_ref
        self._workflow_execution_admission_origin = workflow_execution_admission_origin
        self._capture_workflow_execution_admission = (
            capture_workflow_execution_admission or strict_budget_attempts
        )
        if (workflow_execution_admission_ref is None) != (
            workflow_execution_admission_origin is None
        ):
            raise ValueError("workflow_execution_admission_origin_incomplete")
        self._strict_budget_attempts = strict_budget_attempts
        if strict_budget_attempts and (budget_middleware is None or self._max_parallelism != 1):
            raise ValueError("strict_budget_attempts_require_serial_durable_owner")
        if strict_budget_attempts:
            from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

            if (
                type(budget_middleware) is not BudgetMiddleware
                or budget_middleware.invocation_settlement_profile != "single_owner_local_v1"
            ):
                raise ValueError("strict_budget_attempts_profile_not_established")
        self._merge_conflict_policy = merge_conflict_policy
        self._compensation_hook = compensation_hook
        self._node_outputs: dict[str, list[ArtifactRef]] = {}
        self._pre_node_state_keys: dict[str, set[str]] = {}

    async def execute(
        self,
        workflow: WorkflowSpec,
        state: ExperimentState,
    ) -> WorkflowExecutionResult:
        """Execute one workflow while excluding another owner of the same run.

        An explicitly supplied resource profile admits top-level synchronous
        node work through a durable FIFO queue shared by cooperating runs. Each
        node retains its lease through the physical return of its thread.
        Async, timed and managed child nodes are refused until their physical
        lifetime can be joined. Overall cancellation may wait for cleanup.
        The absolute resource deadline covers all resumptions; the relative
        operation timeout bounds this executor invocation independently.
        Queue reattachment restores ordering, not permission to repeat an
        operation whose previous outcome remains unknown.
        """
        selected_timeout = self._operation_timeout_s
        if self._resource_deadline_ns is not None:
            try:
                remaining = (self._resource_deadline_ns - time.time_ns()) / 1_000_000_000
            except OverflowError:
                remaining = math.inf
            if remaining <= 0:
                raise TimeoutError("workflow_resource_deadline_expired")
            selected_timeout = min(selected_timeout, remaining) if selected_timeout else remaining
        if selected_timeout is None:
            return await self._execute_resource_guarded(workflow, state)
        async with asyncio.timeout(selected_timeout):
            return await self._execute_resource_guarded(workflow, state)

    async def _execute_resource_guarded(
        self,
        workflow: WorkflowSpec,
        state: ExperimentState,
    ) -> WorkflowExecutionResult:
        from polisyos.core import run as core_run

        with self._execution_guard:
            if self._execution_active:
                raise RuntimeError("workflow_executor_already_active")
            self._execution_active = True

        async def run() -> WorkflowExecutionResult:
            if isinstance(self._ctx.run, core_run.RunContext):
                with self._ctx.run._workflow_execution_guard():
                    return await self._execute_workflow_guarded(workflow, state)
            return await self._execute_workflow_guarded(workflow, state)

        try:
            if self._resource_profile is None:
                return await run()
            self._validate_resource_lifetime(workflow)
            capacity = (
                self._resource_profile.memory_capacity_bytes
                // self._resource_profile.memory_bytes_per_unit
            )
            if capacity < 1:
                raise ResourceReservationError("memory_capacity_exhausted")
            previous_parallelism = self._max_parallelism
            self._max_parallelism = min(previous_parallelism, capacity)
            try:
                return await run()
            finally:
                self._max_parallelism = previous_parallelism
        finally:
            with self._execution_guard:
                self._execution_active = False

    def _validate_resource_lifetime(self, workflow: WorkflowSpec) -> None:
        """Reject profiles whose physical worker lifetime is not joinable."""
        from polisyos.scientist.orchestration.engine.checkpoint import CASCheckpointHook
        from polisyos.scientist.orchestration.engine.sub_workflow import SubWorkflowNode

        resource_profile = self._resource_profile
        if resource_profile is None:
            raise ResourceReservationError("workflow_resource_profile_not_established")
        if self._workflow_timeout_s is not None or self._workflow_deadline_at is not None:
            raise ResourceReservationError("workflow_resource_deadline_lifetime_not_established")
        supported_stores = (AsyncArtifactStoreAdapter, AsyncFileSystemArtifactStore)
        if (
            type(self._async_store) not in supported_stores
            or not getattr(self._async_store, "unbounded", False)
            or getattr(self._async_store, "timeout_seconds", None) is not None
        ):
            raise ResourceReservationError("workflow_resource_store_lifetime_not_established")
        if self._checkpoint_hook is not None:
            if type(self._checkpoint_hook) is not CASCheckpointHook:
                raise ResourceReservationError("checkpoint_resource_lifetime_not_established")
            self._checkpoint_hook.bind_resource_execution(
                resource_profile,
                self._reservation_dir,
                self._resource_deadline_ns,
            )
            checkpoint_store = self._checkpoint_hook._async_store
            if (
                type(checkpoint_store) not in supported_stores
                or not getattr(checkpoint_store, "unbounded", False)
                or getattr(checkpoint_store, "timeout_seconds", None) is not None
            ):
                raise ResourceReservationError("checkpoint_resource_store_lifetime_not_established")
        for invocation in workflow.nodes:
            node = self._registry.get(invocation.node_id)
            if invocation.timeout_s is not None:
                raise ResourceReservationError("node_resource_deadline_lifetime_not_established")
            if isinstance(node, SubWorkflowNode):
                raise ResourceReservationError("child_resource_lifetime_not_established")
            if any("execute_async" in cls.__dict__ for cls in type(node).__mro__):
                raise ResourceReservationError("async_node_resource_lifetime_not_established")

    async def _await_profiled_completion[T](self, operation: Awaitable[T]) -> T:
        """Join a known unbounded adapter before releasing a profiled run owner."""
        if self._resource_profile is None:
            return await operation
        task = asyncio.ensure_future(operation)
        try:
            return await asyncio.shield(task)
        except BaseException as primary:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if not task.cancelled():
                try:
                    task.result()
                except BaseException as cleanup:
                    primary.add_note(f"Profiled operation finished with {cleanup!r} during cleanup")
            raise

    async def _execute_workflow_guarded(
        self,
        workflow: WorkflowSpec,
        state: ExperimentState,
    ) -> WorkflowExecutionResult:
        _validate_aliases(workflow.nodes)
        invocations = {inv.alias: inv for inv in workflow.nodes}
        _validate_dependencies(invocations)

        for inv in workflow.nodes:
            self._registry.get(inv.node_id)

        try:
            _validate_producer_state(state)
        except (TypeError, ValueError) as exc:
            # Admission has not copied state, invoked a producer or persisted
            # an unsupported graph. Return the public failure shape directly.
            return WorkflowExecutionResult(
                state=state,
                report=WorkflowReport(
                    workflow_id=workflow.workflow_id,
                    run_id=state.run_id,
                    error_policy=workflow.error_policy,
                    status="fail",
                    nodes=[
                        NodeRunRecord(
                            alias=inv.alias,
                            node_id=str(inv.node_id),
                            status="fail",
                            duration_ms=0,
                            error=NodeError(
                                code="node.state_admission_failed",
                                message=str(exc),
                                details={
                                    "type": type(exc).__name__,
                                    "execution_state": "not_admitted",
                                    "phase": "producer_state_admission",
                                },
                            ),
                        )
                        for inv in workflow.nodes
                    ],
                ),
            )

        try:
            result = await self._execute_admitted(workflow, state, invocations)
        except BaseException as exc:
            try:
                self._ctx.run.suspend_for_resume()
            except BaseException as cleanup:
                exc.add_note(f"run_suspend_after_execution_failed: {cleanup!r}")
            raise
        else:
            # Normal finalization already released the lease; an incomplete
            # result remains explicitly resumable when suspension succeeds.
            self._ctx.run.suspend_for_resume()
            return result

    async def _execute_admitted(
        self,
        workflow: WorkflowSpec,
        state: ExperimentState,
        invocations: dict[str, NodeInvocation],
    ) -> WorkflowExecutionResult:
        tiers = topo_sort_tiers(invocations)
        self._require_atomic_tier_checkpoint(tiers)
        seed_owner = object()
        self._cache_seed_owner = seed_owner
        self._cache = None
        self._workflow_publication_operation = None
        self._workflow_task = asyncio.current_task()
        self._workflow_cancelling = (
            self._workflow_task.cancelling() if self._workflow_task is not None else 0
        )
        workflow_started = time.perf_counter()
        admitted_at = datetime.now(UTC)
        relative_deadline = (
            admitted_at + timedelta(seconds=self._workflow_timeout_s)
            if self._workflow_timeout_s is not None
            else None
        )
        deadlines = [
            deadline
            for deadline in (self._workflow_deadline_at, relative_deadline)
            if deadline is not None
        ]
        execution_deadline_at = min(deadlines) if deadlines else None
        self._admitted_workflow_deadline_at = execution_deadline_at
        remaining = (
            (execution_deadline_at - admitted_at).total_seconds()
            if execution_deadline_at is not None
            else None
        )
        if remaining is not None and remaining <= 0:
            raise WorkflowTimeoutError("Workflow execution deadline expired before dispatch")
        self._workflow_deadline = workflow_started + remaining if remaining is not None else None
        owner_task = self._workflow_task
        owner_cancelling = self._workflow_cancelling
        checkpoint_budget = CheckpointPublicationBudget(
            deadline_monotonic=self._workflow_deadline,
            owner_is_current=lambda: self._cache_seed_owner is seed_owner,
            caller_cancelled=lambda: (
                owner_task is not None and owner_task.cancelling() > owner_cancelling
            ),
            execution_budget_contract="admitted_workflow_budget_v1",
            execution_deadline_at=execution_deadline_at,
        )
        self._checkpoint_publication_budget = checkpoint_budget

        if SNAPSHOT_INPUT_KEY in state.inputs:
            # Reuse the original queued/entered owner budget for this blocking
            # verified input materialization. Timed/async replay does not add a
            # prepared-reader ABI or a retained cache-proof claim.
            state = await self._await_profiled_completion(
                _run_checkpoint_blocking(
                    _bind_retained_workflow_input,
                    self._ctx,
                    state,
                    publication_budget=checkpoint_budget,
                    operation="skg_snapshot_input",
                )
            )

        _validate_required_binds(workflow.required_binds, state)
        if _requires_workflow_memory_authority(state):
            prepared_state, authority_to_record = await self._await_profiled_completion(
                _run_checkpoint_blocking(
                    partial(
                        _ensure_memory_authority_for_serious_output,
                        workflow_id=workflow.workflow_id,
                        publication_budget=checkpoint_budget,
                    ),
                    self._ctx,
                    state,
                    publication_budget=checkpoint_budget,
                    operation="workflow_memory_authority",
                )
            )
            if authority_to_record is not None:
                checkpoint_budget.require_active("workflow_memory_authority_event")
                _emit_workflow_memory_authority(self._ctx, authority_to_record)
                checkpoint_budget.require_active(
                    "workflow_memory_authority_event", execution_state="unknown"
                )
            state = prepared_state

        if self._ctx.metrics is not None:
            self._ctx.metrics.record_workflow_state(
                run_id=state.run_id,
                workflow_id=workflow.workflow_id,
                state="running",
            )

        initial_state = snapshot_state(state)
        workflow_ref = await self._persist_workflow_spec(workflow, return_selected_profile=True)
        self._workflow_spec_ref = workflow_ref
        self._workflow_spec_payload = workflow.model_dump_json()
        self._ctx.run.add_input(workflow_ref)
        if self._workflow_execution_admission_ref is not None:
            existing_attempts = await self._await_profiled_completion(
                _run_checkpoint_blocking(
                    self._ctx.run.read_runtime_invocation_attempts,
                    publication_budget=checkpoint_budget,
                    operation="workflow_execution_admission_binding",
                )
            )
            if (
                not existing_attempts
                or self._workflow_execution_admission_origin is None
                or self._workflow_execution_admission_origin[0]
                != existing_attempts[0].basis.workflow_spec_ref
                or any(
                    attempt.basis.workflow_execution_admission_ref
                    != self._workflow_execution_admission_ref
                    for attempt in existing_attempts
                )
            ):
                raise ValueError("workflow_execution_admission_owner_binding_mismatch")
        if self._workflow_execution_admission_ref is None:
            from polisyos.core import run as core_run

            if (
                isinstance(self._ctx.run, core_run.RunContext)
                and self._checkpoint_hook is not None
                and self._capture_workflow_execution_admission
            ):
                from polisyos.scientist.orchestration.engine.execution_admission import (
                    persist_workflow_execution_admission,
                )

                try:
                    self._workflow_execution_admission_ref = await self._await_profiled_completion(
                        _run_checkpoint_blocking(
                            persist_workflow_execution_admission,
                            self._ctx.store,
                            workflow,
                            self._registry,
                            workflow_ref=workflow_ref,
                            run_id=state.run_id,
                            publication_budget=checkpoint_budget,
                            operation="workflow_execution_admission",
                        )
                    )
                except TimeoutError:
                    raise
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    # Ordinary candidate execution remains available; absent
                    # admission can never qualify strict continuation.
                    emit_degraded_path(
                        component="scientist.execution_admission",
                        operation="capture",
                        reason="workflow_execution_admission_not_established",
                        exc=exc,
                        message="Candidate execution continues without strict continuation admission",
                        retryable=False,
                        details={"run_id": state.run_id},
                        log=self._ctx.logger,
                    )
                    self._workflow_execution_admission_ref = None
        state_input_ref = await self._persist_state(
            initial_state,
            return_selected_profile=True,
        )
        self._ctx.run.add_input(state_input_ref)

        try:
            cache, restored, restored_cp = await self._recover_cache(
                run_id=state.run_id, deadline_monotonic=self._workflow_deadline
            )
            NodeResultCache._check_deadline(self._workflow_deadline)
        except TimeoutError as exc:
            raise WorkflowTimeoutError(
                f"Workflow {workflow.workflow_id} exceeded timeout during cache recovery"
            ) from exc
        # The worker owns its cache until this uncancelled await accepts it.
        # Cancellation cannot stop already-entered backend I/O; that worker's
        # eventual private index must never become the current executor cache.
        if self._cache_seed_owner is not seed_owner:
            raise asyncio.CancelledError("cache recovery superseded")
        self._cache = cache
        if restored:
            self._ctx.logger.info("Recovered %s cached node outcomes", restored)
        if restored_cp:
            self._ctx.logger.info("Recovered %s cached outcomes from checkpoint", restored_cp)

        records: list[NodeRunRecord] = []
        failed: set[str] = set()
        blocked: set[str] = set()
        condition_skipped: set[str] = set()
        completed_nodes: list[str] = []
        workflow_fingerprint = compute_workflow_fingerprint(workflow)
        abort = False

        async def _execute_tiers() -> None:
            nonlocal state, abort
            for tier_index, tier in enumerate(tiers):
                if abort:
                    for alias in tier:
                        records.append(
                            NodeRunRecord(
                                alias=alias,
                                node_id=str(invocations[alias].node_id),
                                status="skip",
                                duration_ms=0,
                                skip_reason="upstream_failed",
                                skip_blocker=_skip_blocker_for_engine_skip(
                                    alias=alias,
                                    node_id=str(invocations[alias].node_id),
                                    skip_reason="upstream_failed",
                                    missing_input="upstream_dependency",
                                    phase="dependency_resolution",
                                ),
                            )
                        )
                        blocked.add(alias)
                    continue

                runnable: list[str] = []
                for alias in tier:
                    inv = invocations[alias]
                    if any(dep in failed or dep in blocked for dep in inv.depends_on):
                        records.append(
                            NodeRunRecord(
                                alias=alias,
                                node_id=str(inv.node_id),
                                status="skip",
                                duration_ms=0,
                                skip_reason="upstream_failed",
                                skip_blocker=_skip_blocker_for_engine_skip(
                                    alias=alias,
                                    node_id=str(inv.node_id),
                                    skip_reason="upstream_failed",
                                    missing_input="upstream_dependency",
                                    phase="dependency_resolution",
                                ),
                            )
                        )
                        blocked.add(alias)
                        self._ctx.run.emit(
                            f"scientist.node.{alias}",
                            "NODE_SKIP",
                            metrics={"duration_ms": 0, "status_ok": 0},
                        )
                        continue

                    if inv.condition is not None:
                        try:
                            cond_result = evaluate_condition(inv.condition.expr, state)
                        except ConditionSyntaxError as exc:
                            self._ctx.logger.error(
                                "Condition syntax error for node %s: %s",
                                alias,
                                exc,
                            )
                            cond_result = False

                        if not cond_result:
                            if inv.condition.on_false == "fail":
                                records.append(
                                    NodeRunRecord(
                                        alias=alias,
                                        node_id=str(inv.node_id),
                                        status="fail",
                                        duration_ms=0,
                                        error=NodeError(
                                            code="node.condition_false",
                                            message=f"Condition not met: {inv.condition.expr}",
                                            details={
                                                "expr": inv.condition.expr,
                                                "on_false": "fail",
                                            },
                                        ),
                                    )
                                )
                                failed.add(alias)
                                self._ctx.run.emit(
                                    f"scientist.node.{alias}",
                                    "NODE_FAIL",
                                    metrics={"duration_ms": 0, "status_ok": 0},
                                )
                            else:
                                records.append(
                                    NodeRunRecord(
                                        alias=alias,
                                        node_id=str(inv.node_id),
                                        status="skip",
                                        duration_ms=0,
                                        skip_reason="condition_false",
                                        skip_blocker=_skip_blocker_for_engine_skip(
                                            alias=alias,
                                            node_id=str(inv.node_id),
                                            skip_reason="condition_false",
                                            missing_input=inv.condition.expr,
                                            phase="condition_evaluation",
                                        ),
                                    )
                                )
                                condition_skipped.add(alias)
                                self._ctx.run.emit(
                                    f"scientist.node.{alias}",
                                    "NODE_SKIP",
                                    metrics={"duration_ms": 0, "status_ok": 0},
                                )
                            continue

                    runnable.append(alias)

                if failed and workflow.error_policy == "fail_fast":
                    abort = True

                if not runnable or abort:
                    continue

                # Tier savepoint for rollback on failure
                tier_savepoint = snapshot_state(state)
                tier_started = time.perf_counter()

                if len(runnable) == 1:
                    alias = runnable[0]
                    record, state, node_failed = await self._run_single_node(
                        alias,
                        invocations[alias],
                        state,
                        workflow,
                        workflow_fingerprint,
                        completed_nodes,
                        tier_index=tier_index,
                        publication_budget=checkpoint_budget,
                    )
                    records.append(record)
                    if node_failed:
                        failed.add(alias)
                        if self._strict_budget_attempts:
                            if workflow.error_policy == "fail_fast":
                                state = self._preserve_verified_run_spend(tier_savepoint, state)
                        if workflow.error_policy == "fail_fast":
                            if not self._strict_budget_attempts:
                                state = tier_savepoint
                            self._emit_rollback_compensation(
                                workflow_id=workflow.workflow_id,
                                run_id=state.run_id,
                                tier_index=tier_index,
                                failed_aliases=(alias,),
                                completed_before_tier=tuple(completed_nodes),
                                restored_state=state,
                                reason="single_node_fail_fast",
                            )
                            abort = True
                    elif record.status == "ok":
                        completed_nodes.append(alias)
                else:
                    # Backpressure metrics
                    if self._ctx.metrics is not None:
                        self._ctx.metrics.record_backpressure(
                            tier_index=tier_index,
                            queued_tasks=len(runnable),
                            active_tasks=0,
                            workflow_id=workflow.workflow_id,
                        )

                    (
                        tier_records,
                        state,
                        tier_failed,
                        tier_cache_entry_refs,
                    ) = await self._run_parallel_tier(
                        runnable,
                        invocations,
                        state,
                        workflow,
                        workflow_fingerprint,
                        completed_nodes,
                        tier_index=tier_index,
                    )
                    records.extend(tier_records)
                    for alias in tier_failed:
                        failed.add(alias)
                    tier_completed = [rec.alias for rec in tier_records if rec.status == "ok"]
                    if tier_failed and workflow.error_policy == "fail_fast":
                        state = (
                            self._preserve_verified_run_spend(tier_savepoint, state)
                            if self._strict_budget_attempts
                            else tier_savepoint
                        )
                        self._emit_rollback_compensation(
                            workflow_id=workflow.workflow_id,
                            run_id=state.run_id,
                            tier_index=tier_index,
                            failed_aliases=tuple(sorted(tier_failed)),
                            completed_before_tier=tuple(completed_nodes),
                            restored_state=state,
                            reason="parallel_tier_fail_fast",
                        )
                        abort = True
                    elif tier_completed:
                        completed_nodes.extend(tier_completed)
                        checkpoint_alias = tier_completed[-1]
                        state = await self._handle_tier_checkpoint(
                            state,
                            aliases=tier_completed,
                            alias=checkpoint_alias,
                            node_id=str(invocations[checkpoint_alias].node_id),
                            completed_nodes=completed_nodes,
                            workflow=workflow,
                            workflow_fingerprint=workflow_fingerprint,
                            cache_entry_refs_by_alias=tier_cache_entry_refs,
                            publication_budget=checkpoint_budget,
                        )

                tier_duration_ms = int((time.perf_counter() - tier_started) * 1000)
                if self._ctx.metrics is not None:
                    self._ctx.metrics.record_tier_completed(
                        tier_index=tier_index,
                        tier_size=len(runnable),
                        duration_ms=tier_duration_ms,
                        workflow_id=workflow.workflow_id,
                    )

        async def _execute_readiness() -> None:
            """Run the bounded, explicit-dependency readiness schedule.

            This path is intentionally narrower than the tier executor.  It
            is selected only for continuation workflows without checkpoint or
            provenance hooks, and only after declared unordered state access
            has been proven disjoint.  Every successful completion is merged
            before its successors are admitted, so a successor observes the
            committed state of its explicit predecessors.
            """
            nonlocal state
            order = list(invocations)
            pending = set(order)
            settled: set[str] = set()
            running: dict[
                str,
                asyncio.Task[tuple[NodeOutcome, int, bool, ArtifactRef | None]],
            ] = {}
            launch_baselines: dict[str, ExperimentState] = {}
            records_by_alias: dict[str, NodeRunRecord] = {}
            tier_by_alias = {
                alias: tier_index for tier_index, tier in enumerate(tiers) for alias in tier
            }
            tier_members = {tier_index: set(tier) for tier_index, tier in enumerate(tiers)}
            tier_started_at: dict[int, float] = {}
            tier_finished_at: dict[int, float] = {}

            def _skip_record(alias: str) -> NodeRunRecord:
                invocation = invocations[alias]
                return NodeRunRecord(
                    alias=alias,
                    node_id=str(invocation.node_id),
                    status="skip",
                    duration_ms=0,
                    skip_reason="upstream_failed",
                    skip_blocker=_skip_blocker_for_engine_skip(
                        alias=alias,
                        node_id=str(invocation.node_id),
                        skip_reason="upstream_failed",
                        missing_input="upstream_dependency",
                        phase="dependency_resolution",
                    ),
                )

            try:
                while pending or running:
                    progressed = False

                    # Resolve known failed branches before admitting any new
                    # work.  A skipped node remains a settled dependency, as
                    # in the existing tier executor; only failures block its
                    # descendants.
                    for alias in order:
                        if alias not in pending:
                            continue
                        if any(
                            dep in failed or dep in blocked for dep in invocations[alias].depends_on
                        ):
                            pending.remove(alias)
                            blocked.add(alias)
                            settled.add(alias)
                            records_by_alias[alias] = _skip_record(alias)
                            self._ctx.run.emit(
                                f"scientist.node.{alias}",
                                "NODE_SKIP",
                                metrics={"duration_ms": 0, "status_ok": 0},
                            )
                            progressed = True

                    ready = [
                        alias
                        for alias in order
                        if alias in pending
                        and all(dep in settled for dep in invocations[alias].depends_on)
                        and not any(
                            dep in failed or dep in blocked for dep in invocations[alias].depends_on
                        )
                    ]
                    for alias in ready:
                        if len(running) >= self._max_parallelism:
                            break
                        pending.remove(alias)
                        tier_index = tier_by_alias[alias]
                        tier_started_at.setdefault(tier_index, time.perf_counter())
                        launch_baseline, execution_input = self._readiness_launch_pair(state)
                        launch_baselines[alias] = launch_baseline
                        running[alias] = asyncio.create_task(
                            self._execute_node(
                                alias,
                                invocations[alias],
                                execution_input,
                                workflow,
                                tier_index=tier_index,
                            )
                        )
                        progressed = True

                    if running:
                        done, _ = await asyncio.wait(
                            tuple(running.values()),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for alias in order:
                            task = running.get(alias)
                            if task is None or task not in done:
                                continue
                            del running[alias]
                            launch_baseline = launch_baselines.pop(alias)
                            outcome, duration_ms, _cache_hit, _cache_entry_ref = task.result()
                            record = NodeRunRecord(
                                alias=alias,
                                node_id=str(invocations[alias].node_id),
                                status=outcome.status,
                                duration_ms=duration_ms,
                                artifacts=list(outcome.artifacts),
                                error=outcome.error,
                                skip_reason=(
                                    _outcome_skip_reason(outcome)
                                    if outcome.status == "skip"
                                    else None
                                ),
                                skip_blocker=_skip_blocker_for_outcome(
                                    alias=alias,
                                    node_id=str(invocations[alias].node_id),
                                    outcome=outcome,
                                ),
                            )
                            records_by_alias[alias] = record

                            if outcome.status == "ok":
                                node = self._registry.get(invocations[alias].node_id)
                                write_specs = list(node.spec.state_writes)
                                try:
                                    merge_outcome, merge_journal = self._prepare_readiness_outcome(
                                        outcome,
                                        launch_baseline,
                                        write_specs,
                                    )
                                except StateReplayIncompatible as exc:
                                    record.status = "fail"
                                    record.error = NodeError(
                                        code="node.readiness_state_write",
                                        message=(
                                            "Readiness completion changed state outside "
                                            "its declared write paths"
                                        ),
                                        details={
                                            "path": exc.path,
                                            "reason": exc.reason,
                                        },
                                    )
                                    failed.add(alias)
                                else:
                                    merge_result = merge_parallel_outcomes(
                                        state,
                                        {alias: merge_outcome},
                                        {alias: write_specs},
                                        conflict_policy=self._merge_conflict_policy,
                                        mutation_journals={alias: merge_journal},
                                    )
                                    if merge_result.conflicts:
                                        conflict_ref = await self._persist_parallel_merge_conflict(
                                            workflow_id=workflow.workflow_id,
                                            tier_index=tier_by_alias[alias],
                                            conflicts=merge_result.conflict_details,
                                            aliases=[alias],
                                        )
                                        record.status = "fail"
                                        record.error = NodeError(
                                            code="node.readiness_merge_conflict",
                                            message=(
                                                "Readiness completion produced a conflicting "
                                                "state write"
                                            ),
                                            details={
                                                "tier_index": tier_by_alias[alias],
                                                "conflict_paths": [
                                                    conflict.path
                                                    for conflict in merge_result.conflict_details
                                                ],
                                                "conflict_policy": self._merge_conflict_policy.value,
                                            },
                                        )
                                        if conflict_ref is not None:
                                            record.artifacts.append(conflict_ref)
                                        failed.add(alias)
                                    else:
                                        state = merge_result.state
                                        settled.add(alias)
                                        completed_nodes.append(alias)
                            elif outcome.status == "fail":
                                failed.add(alias)
                            else:
                                settled.add(alias)
                                condition_skipped.add(alias)
                            progressed = True

                    if not running and pending and not progressed:
                        # topo_sort_tiers already rejects cycles.  Reaching
                        # this branch means a future dependency state was not
                        # represented by the explicit graph, so fail closed.
                        raise RuntimeError("Readiness scheduler made no progress")

                terminal = settled | failed | blocked
                for tier_index, members in tier_members.items():
                    if not members or not members.issubset(terminal):
                        continue
                    started_at = tier_started_at.get(tier_index)
                    if started_at is None:
                        continue
                    tier_finished_at[tier_index] = time.perf_counter()
                if self._ctx.metrics is not None:
                    for tier_index, members in tier_members.items():
                        started_at = tier_started_at.get(tier_index)
                        finished_at = tier_finished_at.get(tier_index)
                        if started_at is None or finished_at is None:
                            continue
                        self._ctx.metrics.record_tier_completed(
                            tier_index=tier_index,
                            tier_size=len(members),
                            duration_ms=int((finished_at - started_at) * 1000),
                            workflow_id=workflow.workflow_id,
                        )
            finally:
                if running:
                    tasks = tuple(running.values())
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

            records.extend(records_by_alias[alias] for alias in order if alias in records_by_alias)

        # Execute tiers with optional workflow-level timeout
        execution_body = (
            _execute_readiness
            if self._can_use_readiness_schedule(workflow, invocations, initial_state)
            else _execute_tiers
        )
        if self._workflow_deadline is not None:
            try:
                remaining = self._workflow_deadline - time.perf_counter()
                if remaining <= 0:
                    raise TimeoutError("workflow deadline exceeded before execution")
                await asyncio.wait_for(execution_body(), timeout=remaining)
            except TimeoutError as exc:
                raise WorkflowTimeoutError(
                    f"Workflow {workflow.workflow_id} exceeded "
                    f"timeout of {self._workflow_timeout_s}s",
                    details={
                        "execution_state": (
                            "unknown" if self._workflow_publication_operation else "interrupted"
                        ),
                        "publication_operation": self._workflow_publication_operation,
                    },
                ) from exc
        else:
            await execution_body()

        overall_status = WorkflowExecutionStatus.from_failures(bool(failed)).value
        if self._ctx.metrics is not None:
            self._ctx.metrics.record_workflow_completed(
                workflow_id=workflow.workflow_id,
                status=overall_status,
                duration_ms=int((time.perf_counter() - workflow_started) * 1000),
                node_count=len(records),
            )
            self._ctx.metrics.record_workflow_state(
                run_id=state.run_id,
                workflow_id=workflow.workflow_id,
                state=overall_status,
            )

        run_manifest = getattr(self._ctx.run, "run_manifest", None)
        registered_outputs = getattr(run_manifest, "outputs", ())
        for output_ref in _selected_successful_node_output_refs(
            records,
            selected_artifacts=state.artifacts_index.values(),
            existing_outputs=registered_outputs,
        ):
            try:
                verification = await self._await_profiled_completion(
                    self._async_store.verify(output_ref)
                )
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                self._ctx.logger.warning(
                    "Skipping unverified selected node output for run_id=%s: %s",
                    state.run_id,
                    exc,
                )
                continue
            if not verification.ok:
                self._ctx.logger.warning(
                    "Skipping selected node output with failed CAS verification for run_id=%s: %s",
                    state.run_id,
                    verification.error,
                )
                continue
            self._ctx.run.add_output(output_ref)

        prior_state_ref = await self._persist_state(state, return_selected_profile=True)
        self._ctx.run.add_output(prior_state_ref)
        report = WorkflowReport(
            workflow_id=workflow.workflow_id,
            run_id=state.run_id,
            error_policy=workflow.error_policy,
            status=overall_status,
            nodes=records,
        )
        report_ref = await self._persist_report(report)
        research_dag_ref = None
        if _workflow_selects_research_dag(workflow, state):
            research_dag_ref = await self._await_profiled_completion(
                _run_checkpoint_blocking(
                    partial(_persist_workflow_research_dag, publication_budget=checkpoint_budget),
                    self._ctx,
                    workflow,
                    state,
                    records,
                    publication_budget=checkpoint_budget,
                    operation="workflow_research_dag",
                )
            )
            if research_dag_ref is not None:
                checkpoint_budget.require_active("workflow_research_dag_output")
                research_dag_ref = _admit_workflow_research_dag(
                    self._ctx, workflow, research_dag_ref
                )
                checkpoint_budget.require_active(
                    "workflow_research_dag_output", execution_state="unknown"
                )
        final_state, output_refs = _bind_workflow_finalization_outputs(
            state, report_ref, research_dag_ref
        )
        final_state_ref = await self._persist_state(final_state, return_selected_profile=True)

        self._ctx.run.add_output(final_state_ref)
        self._ctx.run.add_output(report_ref)
        finalization = WorkflowStateFinalization.create(
            run_id=state.run_id,
            workflow_id=workflow.workflow_id,
            workflow_spec_ref=workflow_ref,
            prior_state_ref=prior_state_ref,
            final_state_ref=final_state_ref,
            output_refs=output_refs,
        )
        finalization_tenant_context = await self._artifact_tenant_context(
            operation="workflow_finalization_tenant_context"
        )
        finalization_ref = await self._put_workflow_artifact(
            finalization.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind=FINALIZATION_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name=FINALIZATION_SCHEMA_NAME,
                    version=FINALIZATION_SCHEMA_VERSION,
                ),
                tenant_context=finalization_tenant_context,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        self._ctx.run.add_output(finalization_ref)

        # Finalize and persist provenance DAG
        if self._provenance_dag is not None:
            try:
                self._provenance_dag.finalize()
                prov_json = self._provenance_dag.to_prov_json()
                prov_ref = await self._put_workflow_artifact(
                    prov_json,
                    ArtifactWriteOptions(
                        kind="scientist.provenance.run_dag",
                        media_type="application/json",
                    ),
                )
                self._ctx.run.add_output(prov_ref)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
                _executor_degraded(
                    operation="finalize_provenance_dag",
                    reason="provenance_finalize_failed",
                    exc=exc,
                    details={"workflow_id": workflow.workflow_id, "run_id": state.run_id},
                )

        errors_payload: list[dict[str, object]] = [
            {"node": r.alias, "code": r.error.code, "message": r.error.message}
            for r in records
            if r.status == "fail" and r.error is not None
        ]
        self._guard_workflow_admission(operation="run.finalize", execution_state="not_admitted")
        run_ref = self._ctx.run.finalize(
            status=overall_status,
            errors=errors_payload or None,
            workflow_finalization_ref=finalization_ref,
        )
        # Finalize owns mutable run journal/manifest publication. Already
        # entered synchronous I/O is not preemptible and may have completed;
        # expiry is an unacknowledged outcome, never an assertion of rollback.
        self._guard_workflow_admission(operation="run.finalize", execution_state="unknown")

        return WorkflowExecutionResult(state=final_state, report=report, run_ref=run_ref)

    def _can_use_readiness_schedule(
        self,
        workflow: WorkflowSpec,
        invocations: dict[str, NodeInvocation],
        admitted_state: ExperimentState,
    ) -> bool:
        """Return whether the conservative readiness path is applicable.

        The existing tier loop remains the authority for workflows whose
        semantics depend on a tier-wide checkpoint, rollback, condition
        evaluation, semaphore timeout, or deterministic provenance order.  A
        readiness schedule is therefore limited to a continuation workflow
        with declared state access and no checkpoint hook.  Pairwise state
        read/write checks reject an otherwise apparently independent node when
        its outcome could depend on an unordered mutable access.
        """
        if workflow.error_policy != "continue":
            return False
        if self._strict_budget_attempts:
            return False
        if self._checkpoint_hook is not None:
            return False
        if self._semaphore_timeout_s is not None:
            return False
        if self._provenance_dag is not None:
            return False
        if self._compensation_hook is not None:
            return False
        if any(inv.condition is not None for inv in invocations.values()):
            return False

        state_access: dict[
            str,
            tuple[
                tuple[tuple[str, ...], ...],
                tuple[tuple[str, ...], ...],
            ],
        ] = {}
        for alias, inv in invocations.items():
            node = self._registry.get(inv.node_id)
            spec = getattr(node, "spec", None)
            if not isinstance(spec, NodeSpec):
                return False
            reads = spec.state_reads
            writes = spec.state_writes
            if not isinstance(reads, (list, tuple)) or not isinstance(writes, (list, tuple)):
                return False
            if any(not isinstance(path, str) or not path for path in (*reads, *writes)):
                return False
            state_access[alias] = (
                tuple(tuple(part for part in path.split(".") if part) for path in reads),
                tuple(tuple(part for part in path.split(".") if part) for path in writes),
            )

        ancestors, indexes = self._readiness_ancestors(invocations)
        aliases = list(invocations)
        for index, left_alias in enumerate(aliases):
            left_reads, left_writes = state_access[left_alias]
            for right_alias in aliases[index + 1 :]:
                # An explicit transitive dependency gives the scheduler an
                # ordering edge.  All unordered state access must be proven
                # disjoint before early release is allowed.
                if ancestors[left_alias] & (1 << indexes[right_alias]) or ancestors[right_alias] & (
                    1 << indexes[left_alias]
                ):
                    continue
                right_reads, right_writes = state_access[right_alias]
                if any(
                    _state_paths_may_overlap(admitted_state, left, right)
                    for left in left_writes
                    for right in right_writes
                ):
                    return False
                if any(
                    _state_paths_may_overlap(admitted_state, left, right)
                    for left in left_writes
                    for right in right_reads
                ) or any(
                    _state_paths_may_overlap(admitted_state, left, right)
                    for left in right_writes
                    for right in left_reads
                ):
                    return False
        return True

    @staticmethod
    def _readiness_ancestors(
        invocations: dict[str, NodeInvocation],
    ) -> tuple[dict[str, int], dict[str, int]]:
        """Return transitive dependencies as compact bits and their indexes."""
        indexes = {alias: index for index, alias in enumerate(invocations)}
        ancestors: dict[str, int] = {}
        # The topological traversal shares each ancestor calculation instead
        # of walking the same prefix once per descendant. Bitsets avoid a
        # separate Python set entry for every edge in the transitive closure.
        for tier in topo_sort_tiers(invocations):
            for alias in tier:
                mask = 0
                for dependency in invocations[alias].depends_on:
                    mask |= ancestors[dependency] | (1 << indexes[dependency])
                ancestors[alias] = mask
        return ancestors, indexes

    @staticmethod
    def _readiness_launch_pair(
        state: ExperimentState,
    ) -> tuple[ExperimentState, ExperimentState]:
        """Return an immutable launch baseline and a fresh execution input."""
        launch_baseline = snapshot_state(state)
        # A blank branch journal prevents inherited completion journals from
        # becoming part of a later sibling's returned snapshot.  The real node
        # path adds its own declared-write journal before executing.
        # Start that branch from a second full snapshot: branch_state() only
        # copies mutable top-level mappings eagerly, so using ``state`` here
        # would leave nested containers shared with both the committed state
        # and launch_baseline.
        execution_input = branch_state(
            snapshot_state(state),
            write_paths=(),
        ).state
        return launch_baseline, execution_input

    @classmethod
    def _prepare_readiness_outcome(
        cls,
        outcome: NodeOutcome,
        launch_baseline: ExperimentState | None,
        write_specs: list[str],
    ) -> tuple[NodeOutcome, StateMutationJournal | None]:
        """Bind one completion to its exact declared state delta.

        Journaled production branches replay only operations under declared
        paths.  Unjournaled adapters are rebased against the immutable launch
        baseline and receive a synthetic exact-path journal.  Any remaining
        state difference is an undeclared write and fails closed.
        """
        if launch_baseline is None:
            raise StateReplayIncompatible(
                "readiness",
                "launch baseline was not retained for completion",
            )

        journal = mutation_journal_for_state(outcome.state)
        merge_journal = (
            cls._readiness_merge_journal(launch_baseline, outcome.state, write_specs)
            if journal is not None and journal.operations
            else cls._readiness_synthetic_journal(
                launch_baseline,
                outcome.state,
                write_specs,
            )
        )
        rebased = merge_parallel_outcomes(
            launch_baseline,
            {"readiness": outcome},
            {"readiness": write_specs},
            mutation_journals={"readiness": merge_journal},
        )
        if rebased.conflicts:
            raise StateReplayIncompatible(
                "state",
                "completion produced a conflicting declared write",
            )
        # Pydantic model equality includes private attributes.  A replayed
        # branch may therefore compare unequal solely because it carries a
        # different mutation journal, even when every public state field is
        # identical.  Ownership checks must compare the semantic state only.
        if cls._readiness_public_state(rebased.state) != cls._readiness_public_state(outcome.state):
            difference = cls._readiness_first_difference(rebased.state, outcome.state)
            raise StateReplayIncompatible(
                difference or "state",
                "completion changed an undeclared state path",
            )
        return outcome.model_copy(update={"state": rebased.state}), merge_journal

    @staticmethod
    def _readiness_merge_journal(
        launch_baseline: ExperimentState,
        outcome_state: ExperimentState,
        write_specs: list[str],
    ) -> StateMutationJournal | None:
        """Return a branch journal only when every operation is declared."""
        journal = mutation_journal_for_state(outcome_state)
        if journal is None or not journal.operations:
            return None

        write_parts = [
            tuple(part for part in path.split(".") if part)
            for path in write_specs
            if isinstance(path, str) and path
        ]
        if not write_parts:
            raise StateReplayIncompatible(
                journal.operations[0].path,
                "journal operation is outside declared write paths",
            )

        owned_operations = []
        for operation in journal.operations:
            if any(_mutation_is_declared(launch_baseline, path, operation) for path in write_parts):
                owned_operations.append(operation)
        if len(owned_operations) != len(journal.operations):
            undeclared = next(
                operation for operation in journal.operations if operation not in owned_operations
            )
            raise StateReplayIncompatible(
                undeclared.path,
                "journal operation is outside declared write paths",
            )
        return mutation_journal_from_operations(owned_operations)

    @classmethod
    def _readiness_synthetic_journal(
        cls,
        baseline_state: ExperimentState,
        outcome_state: ExperimentState,
        write_specs: list[str],
    ) -> StateMutationJournal | None:
        """Build exact nested-path operations for an unjournaled result."""
        operations: list[StateMutation] = []
        for path in cls._readiness_normalize_paths(write_specs):
            # Top-level mapping writes retain the established value-delta
            # handling in state_merge; nested paths get an exact journal so a
            # stale sibling mapping is never promoted to the write root.
            if len(path) < 2:
                continue
            baseline_value = cls._readiness_get_path(baseline_state, path)
            outcome_value = cls._readiness_get_path(outcome_state, path)
            if baseline_value == outcome_value:
                continue
            if outcome_value is _READINESS_MISSING:
                if baseline_value is _READINESS_MISSING:
                    continue
                operations.append(
                    StateMutation(
                        path=".".join(path),
                        operation="delete",
                        target_presence="present",
                        target_kind=cls._readiness_target_kind(baseline_value),
                    )
                )
                continue
            operations.append(
                StateMutation(
                    path=".".join(path),
                    operation="set",
                    value=deepcopy(outcome_value),
                    target_presence=(
                        "missing" if baseline_value is _READINESS_MISSING else "present"
                    ),
                    target_kind=cls._readiness_target_kind(baseline_value),
                )
            )
        if not operations:
            return None
        return mutation_journal_from_operations(operations)

    @staticmethod
    def _readiness_normalize_paths(write_specs: list[str]) -> list[tuple[str, ...]]:
        paths = sorted(
            {
                tuple(part for part in path.split(".") if part)
                for path in write_specs
                if isinstance(path, str) and path
            }
        )
        normalized: list[tuple[str, ...]] = []
        for path in paths:
            if any(
                len(existing) <= len(path) and existing == path[: len(existing)]
                for existing in normalized
            ):
                continue
            normalized.append(path)
        return normalized

    @staticmethod
    def _readiness_get_path(root: Any, path: tuple[str, ...]) -> Any:
        return _get_path(root, path)

    @staticmethod
    def _readiness_target_kind(value: Any) -> str:
        if value is _READINESS_MISSING:
            return "missing"
        if isinstance(value, dict):
            return "dict"
        if isinstance(value, list):
            return "list"
        if isinstance(value, set):
            return "set"
        if isinstance(value, BaseModel):
            return "model"
        return "scalar"

    @staticmethod
    def _readiness_first_difference(left: ExperimentState, right: ExperimentState) -> str | None:
        left_public = AsyncWorkflowExecutor._readiness_public_state(left)
        right_public = AsyncWorkflowExecutor._readiness_public_state(right)
        if left_public == right_public:
            return None
        return (
            AsyncWorkflowExecutor._readiness_difference_path(
                left_public,
                right_public,
            )
            or "state"
        )

    @staticmethod
    def _readiness_public_state(state: ExperimentState) -> dict[str, Any]:
        """Return only public semantic fields, excluding branch journals."""
        return state.model_dump(mode="python")

    @staticmethod
    def _readiness_difference_path(left: Any, right: Any, path: str = "") -> str | None:
        """Return the first public state path whose values differ."""
        if isinstance(left, dict) and isinstance(right, dict):
            for key in sorted(set(left) | set(right), key=str):
                child_path = f"{path}.{key}" if path else str(key)
                if key not in left or key not in right:
                    return child_path
                difference = AsyncWorkflowExecutor._readiness_difference_path(
                    left[key],
                    right[key],
                    child_path,
                )
                if difference is not None:
                    return difference
            return None
        if isinstance(left, list) and isinstance(right, list):
            for index, (left_item, right_item) in enumerate(zip(left, right)):
                difference = AsyncWorkflowExecutor._readiness_difference_path(
                    left_item,
                    right_item,
                    f"{path}.{index}" if path else str(index),
                )
                if difference is not None:
                    return difference
            if len(left) != len(right):
                return (
                    f"{path}.{min(len(left), len(right))}"
                    if path
                    else str(min(len(left), len(right)))
                )
            return None
        if left != right:
            return path or "state"
        return None

    def _emit_rollback_compensation(
        self,
        *,
        workflow_id: str,
        run_id: str,
        tier_index: int,
        failed_aliases: tuple[str, ...],
        completed_before_tier: tuple[str, ...],
        restored_state: ExperimentState,
        reason: str,
    ) -> None:
        if self._compensation_hook is None:
            return
        from polisyos.scientist.orchestration.engine.compensation import RollbackCompensationEvent

        try:
            self._compensation_hook.on_tier_rollback(
                event=RollbackCompensationEvent(
                    run_id=run_id,
                    workflow_id=workflow_id,
                    tier_index=tier_index,
                    failed_aliases=failed_aliases,
                    completed_before_tier=completed_before_tier,
                    reason=reason,
                ),
                restored_state=restored_state,
            )
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            _executor_degraded(
                operation="rollback_compensation",
                reason="rollback_compensation_hook_failed",
                exc=exc,
                details={
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "tier_index": tier_index,
                    "reason": reason,
                },
            )

    async def _run_single_node(
        self,
        alias: str,
        inv: NodeInvocation,
        state: ExperimentState,
        workflow: WorkflowSpec,
        workflow_fingerprint: str,
        completed_nodes: list[str],
        tier_index: int = 0,
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> tuple[NodeRunRecord, ExperimentState, bool]:
        """Execute a single node (same semantics as sync executor)."""
        outcome, duration_ms, _cache_hit, cache_entry_ref = await self._execute_node(
            alias,
            inv,
            state,
            workflow,
            tier_index=tier_index,
        )
        if outcome.status == "ok":
            state = outcome.state
        elif outcome.status == "fail" and self._strict_budget_attempts:
            state = self._preserve_verified_run_spend(state, outcome.state)
        node_failed = outcome.status == "fail"

        if outcome.status == "ok" and self._checkpoint_hook is not None:
            state = await self._handle_checkpoint(
                state,
                alias,
                str(inv.node_id),
                [*completed_nodes, alias],
                workflow,
                workflow_fingerprint,
                cache_entry_ref=cache_entry_ref,
                publication_budget=publication_budget,
            )

        record = NodeRunRecord(
            alias=alias,
            node_id=str(inv.node_id),
            status=outcome.status,
            duration_ms=duration_ms,
            artifacts=list(outcome.artifacts),
            error=outcome.error,
            skip_reason=_outcome_skip_reason(outcome) if outcome.status == "skip" else None,
            skip_blocker=_skip_blocker_for_outcome(
                alias=alias,
                node_id=str(inv.node_id),
                outcome=outcome,
            ),
        )
        return record, state, node_failed

    async def _run_parallel_tier(
        self,
        aliases: list[str],
        invocations: dict[str, NodeInvocation],
        state: ExperimentState,
        workflow: WorkflowSpec,
        workflow_fingerprint: str,
        completed_nodes: list[str],
        tier_index: int = 0,
    ) -> tuple[list[NodeRunRecord], ExperimentState, set[str], dict[str, ArtifactRef]]:
        """Execute a parallel tier with a bounded number of worker tasks."""
        semaphore = asyncio.Semaphore(self._max_parallelism)
        results: dict[str, tuple[NodeOutcome, int, bool, ArtifactRef | None]] = {}
        cancel_event = asyncio.Event()
        queued_at = time.perf_counter()

        async def _run_with_sem(alias: str) -> None:
            # All nodes entered the tier together. Include the time before a
            # worker takes this alias in its execution-slot timeout.
            sem_wait_start = queued_at
            remaining_wait = (
                None
                if self._semaphore_timeout_s is None
                else self._semaphore_timeout_s - (time.perf_counter() - queued_at)
            )
            if remaining_wait is not None and remaining_wait <= 0:
                results[alias] = (
                    NodeOutcome(
                        status="fail",
                        state=state,
                        error=NodeError.for_timeout(
                            code="node.semaphore_timeout",
                            message=f"Node {alias} timed out waiting for execution slot",
                            timeout_s=self._semaphore_timeout_s,
                        ),
                    ),
                    0,
                    False,
                    None,
                )
                return

            # A producer that has not been admitted must not start after a
            # fail-fast peer has failed.
            if cancel_event.is_set():
                results[alias] = (
                    NodeOutcome(
                        status="skip",
                        state=state,
                        events=[
                            NodeEvent(
                                level="info",
                                message="Cancelled by fail_fast",
                                code="node.cancelled",
                                attrs={},
                            )
                        ],
                    ),
                    0,
                    False,
                    None,
                )
                return

            # Semaphore with optional timeout
            if remaining_wait is not None:
                try:
                    await asyncio.wait_for(
                        semaphore.acquire(),
                        timeout=remaining_wait,
                    )
                except TimeoutError:
                    results[alias] = (
                        NodeOutcome(
                            status="fail",
                            state=state,
                            error=NodeError.for_timeout(
                                code="node.semaphore_timeout",
                                message=f"Node {alias} timed out waiting for execution slot",
                                timeout_s=self._semaphore_timeout_s,
                            ),
                        ),
                        0,
                        False,
                        None,
                    )
                    return
            else:
                await semaphore.acquire()
            sem_wait_s = time.perf_counter() - sem_wait_start

            try:
                # A fail-fast signal can arrive while this task waits for the
                # semaphore.  Recheck after admission, inside the release
                # guard, so queued producers never start after the failure.
                if cancel_event.is_set():
                    results[alias] = (
                        NodeOutcome(
                            status="skip",
                            state=state,
                            events=[
                                NodeEvent(
                                    level="info",
                                    message="Cancelled by fail_fast",
                                    code="node.cancelled",
                                    attrs={},
                                )
                            ],
                        ),
                        0,
                        False,
                        None,
                    )
                    return

                if self._ctx.metrics is not None and sem_wait_s > 0.001:
                    try:
                        self._ctx.metrics.record_semaphore_wait(
                            tier_index=tier_index,
                            wait_seconds=sem_wait_s,
                            workflow_id=workflow.workflow_id,
                        )
                    except _EXECUTOR_DEGRADED_ERRORS as exc:
                        _executor_degraded(
                            operation="record_semaphore_wait",
                            reason="metrics_degraded",
                            exc=exc,
                            details={
                                "alias": alias,
                                "tier_index": tier_index,
                                "workflow_id": workflow.workflow_id,
                            },
                        )

                fair_fail_fast = (
                    self._resource_profile is not None and workflow.error_policy == "fail_fast"
                )
                outcome, duration_ms, cache_hit, cache_entry_ref = await self._execute_node(
                    alias,
                    invocations[alias],
                    state,
                    workflow,
                    tier_index=tier_index,
                    **(
                        {"cancel_if": cancel_event.is_set, "notify_failure": cancel_event.set}
                        if fair_fail_fast
                        else {}
                    ),
                )
                results[alias] = (outcome, duration_ms, cache_hit, cache_entry_ref)
                # Signal cancellation on fail_fast
                if outcome.status == "fail" and workflow.error_policy == "fail_fast":
                    cancel_event.set()
            finally:
                semaphore.release()

        pending_aliases = iter(aliases)

        async def _worker() -> None:
            for alias in pending_aliases:
                await _run_with_sem(alias)
                # Skips, cache hits and validation failures may complete
                # without suspension. Let unrelated runs and cancellation
                # make progress even when this tier is very large.
                await asyncio.sleep(0)

        async with asyncio.TaskGroup() as tg:
            for _ in range(min(self._max_parallelism, len(aliases))):
                tg.create_task(_worker())

        # Merge results
        ok_outcomes: dict[str, NodeOutcome] = {}
        cache_entry_refs: dict[str, ArtifactRef] = {}
        write_specs: dict[str, list[str]] = {}
        records: list[NodeRunRecord] = []
        tier_failed: set[str] = set()
        known_run_spend = state.budgets.get("run_spent_usd", Decimal(0))

        for alias in aliases:
            outcome, duration_ms, _cache_hit, cache_entry_ref = results[alias]
            if self._strict_budget_attempts:
                known_run_spend = max(
                    known_run_spend, outcome.state.budgets.get("run_spent_usd", Decimal(0))
                )
            records.append(
                NodeRunRecord(
                    alias=alias,
                    node_id=str(invocations[alias].node_id),
                    status=outcome.status,
                    duration_ms=duration_ms,
                    artifacts=list(outcome.artifacts),
                    error=outcome.error,
                    skip_reason=_outcome_skip_reason(outcome) if outcome.status == "skip" else None,
                    skip_blocker=_skip_blocker_for_outcome(
                        alias=alias,
                        node_id=str(invocations[alias].node_id),
                        outcome=outcome,
                    ),
                )
            )
            if outcome.status == "ok":
                ok_outcomes[alias] = outcome
                if cache_entry_ref is not None:
                    cache_entry_refs[alias] = cache_entry_ref
                node = self._registry.get(invocations[alias].node_id)
                write_specs[alias] = list(node.spec.state_writes)
            elif outcome.status == "fail":
                tier_failed.add(alias)

        if ok_outcomes:
            merge_result = merge_parallel_outcomes(
                state,
                ok_outcomes,
                write_specs,
                conflict_policy=self._merge_conflict_policy,
            )
            if merge_result.conflicts:
                conflict_ref = await self._persist_parallel_merge_conflict(
                    workflow_id=workflow.workflow_id,
                    tier_index=tier_index,
                    conflicts=merge_result.conflict_details,
                    aliases=aliases,
                )
                conflict_details: dict[str, Any] = {
                    "tier_index": tier_index,
                    "conflict_paths": [conflict.path for conflict in merge_result.conflict_details],
                    "conflict_policy": self._merge_conflict_policy.value,
                }
                if conflict_ref is not None:
                    conflict_details["merge_conflict_ref"] = str(conflict_ref.artifact_id)
                for record in records:
                    if record.status != "ok":
                        continue
                    record.status = "fail"
                    record.error = NodeError(
                        code="node.parallel_merge_conflict",
                        message="Parallel tier produced conflicting state writes",
                        details=conflict_details,
                    )
                    if conflict_ref is not None:
                        record.artifacts.append(conflict_ref)
                    tier_failed.add(record.alias)
                if self._strict_budget_attempts:
                    state = snapshot_state(state)
                    state.budgets["run_spent_usd"] = known_run_spend
                return records, state, tier_failed, {}

            state = merge_result.state
            if merge_result.resolved_conflicts:
                self._ctx.logger.warning(
                    "Parallel merge resolved by policy=%s: %s",
                    self._merge_conflict_policy.value,
                    [str(conflict) for conflict in merge_result.resolved_conflicts],
                )
        if tier_failed and self._strict_budget_attempts:
            state = snapshot_state(state)
            state.budgets["run_spent_usd"] = max(
                state.budgets.get("run_spent_usd", Decimal(0)), known_run_spend
            )
        return records, state, tier_failed, cache_entry_refs

    async def _recover_cache(
        self,
        *,
        run_id: str,
        deadline_monotonic: float | None,
    ) -> tuple[NodeResultCache, int, int]:
        """Build a private recovery index off-loop before caller admission.

        The synchronous store must support use from the shared executor, as
        required for the existing async artifact-store adapter. A backend read
        already entered cannot be preempted; deadline checks stop subsequent
        reads and index admission, while cancellation discards worker ownership.
        """
        tenant_context = self._run_tenant_context()
        trace_path = self._ctx.run.trace_path
        refs = tuple(self._checkpoint_cache_seed_refs)
        try:
            self._check_budget("cache_recovery", budget_key="read")
        except BudgetExhaustedError:
            # Preserve the native per-node budget failure path. A denied read
            # must not first consume persisted recovery bytes to build its cache.
            return (
                NodeResultCache(self._ctx.store, run_id=run_id, tenant_context=tenant_context),
                0,
                0,
            )

        def recover() -> tuple[NodeResultCache, int, int]:
            NodeResultCache._check_deadline(deadline_monotonic)
            cache = NodeResultCache(self._ctx.store, run_id=run_id, tenant_context=tenant_context)
            restored = cache.seed_from_trace(trace_path, deadline_monotonic=deadline_monotonic)
            restored_cp = cache.seed_from_entry_refs(refs, deadline_monotonic=deadline_monotonic)
            NodeResultCache._check_deadline(deadline_monotonic)
            return cache, restored, restored_cp

        return await self._await_profiled_completion(
            run_blocking_async(
                recover,
                timeout_seconds=self._remaining_deadline_seconds(deadline_monotonic),
                unbounded=deadline_monotonic is None,
            )
        )

    def _run_tenant_context(self) -> ArtifactTenantContextInfo | None:
        """Capture tenant/cell ownership from the existing run context."""
        run = self._ctx.run
        tenant_id = getattr(run, "tenant_id", None)
        cell_id = getattr(run, "cell_id", None)
        if not isinstance(tenant_id, str) or not tenant_id:
            run_manifest = getattr(run, "run_manifest", None)
            manifest_tenant_id = getattr(run_manifest, "tenant_id", None)
            manifest_cell_id = getattr(run_manifest, "cell_id", None)
            tenant_id = manifest_tenant_id if isinstance(manifest_tenant_id, str) else None
            cell_id = manifest_cell_id if isinstance(manifest_cell_id, str) else None
        elif cell_id is not None and not isinstance(cell_id, str):
            cell_id = None
        if tenant_id is None:
            return None
        return ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)

    def _cache_deadline(
        self,
        inv: NodeInvocation,
        *,
        started_at: float | None = None,
    ) -> float | None:
        """Return one absolute deadline shared by cache and node admission."""
        started = time.perf_counter() if started_at is None else started_at
        deadlines: list[float] = []
        if inv.timeout_s is not None:
            deadlines.append(started + inv.timeout_s)
        if self._workflow_deadline is not None:
            deadlines.append(self._workflow_deadline)
        elif self._workflow_timeout_s is not None:
            deadlines.append(started + self._workflow_timeout_s)
        return min(deadlines) if deadlines else None

    @staticmethod
    def _remaining_deadline_seconds(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise TimeoutError("owner deadline expired before cache admission")
        return remaining

    def _cache_timeout_seconds(
        self,
        inv: NodeInvocation,
        *,
        started_at: float | None = None,
    ) -> float | None:
        """Return the remaining time budget for one cache I/O operation.

        Cache work is part of the node/workflow deadline.  Passing the raw
        configured timeout here would give a cache miss or publication a fresh
        full timeout after the producer had already consumed most of it.
        An expired deadline refuses admission instead of creating a fresh
        minimal relative timeout for a subsequent worker or producer.
        """
        return self._remaining_deadline_seconds(self._cache_deadline(inv, started_at=started_at))

    def _check_budget(self, alias: str, *, budget_key: str) -> None:
        """Check one action-specific budget and emit its threshold alerts."""
        if self._budget_middleware is None:
            return
        self._budget_middleware.pre_check(alias, budget_key=budget_key)
        for level in self._budget_middleware.check_thresholds(budget_key):
            self._ctx.run.emit(
                "scientist.budget",
                "BUDGET_ALERT",
                metrics={"threshold_pct": level},
                warnings=[
                    WarningRecord(
                        code="budget_threshold",
                        msg="Budget threshold reached",
                        data={"budget_key": budget_key},
                    )
                ],
            )

    @staticmethod
    def _preserve_verified_run_spend(
        state: ExperimentState, retry_state: ExperimentState
    ) -> ExperimentState:
        """Keep only retry-owner-confirmed run spend while rolling back node writes."""
        projected = snapshot_state(state)
        projected.budgets["run_spent_usd"] = max(
            state.budgets.get("run_spent_usd", Decimal(0)),
            retry_state.budgets.get("run_spent_usd", Decimal(0)),
        )
        return projected

    async def _put_cache_entry(
        self,
        cache_key: str,
        *,
        node_id: str,
        outcome: NodeOutcome,
        timeout_seconds: float | None,
        deadline_monotonic: float | None,
        physical_pin: Callable[[], Callable[[], None]] | None = None,
    ) -> ArtifactRef:
        """Publish a cache entry off-loop and quarantine it if cancelled."""
        cache = self._cache
        if cache is None:
            raise RuntimeError("cache is not initialized")

        cancelled = threading.Event()

        def put_and_reconcile() -> ArtifactRef:
            try:
                return cache.put(
                    cache_key,
                    node_id=node_id,
                    outcome=outcome,
                    deadline_monotonic=deadline_monotonic,
                )
            finally:
                # A timeout/cancellation only cancels the awaitable; the
                # executor worker may still finish its synchronous CAS write.
                # Reconcile the in-memory publication after that worker exits
                # so a late completion cannot resurrect a cancelled cache key.
                if cancelled.is_set():
                    cache.discard(cache_key)

        if physical_pin is None:
            put_task = asyncio.create_task(
                run_blocking_async(
                    put_and_reconcile,
                    timeout_seconds=timeout_seconds,
                    unbounded=deadline_monotonic is None,
                )
            )
        else:
            if timeout_seconds is not None or deadline_monotonic is not None:
                raise ResourceReservationError("node_cache_write_lifetime_not_established")
            release_task = physical_pin()
            try:
                put_task = asyncio.create_task(
                    _run_pinned_callable(put_and_reconcile, physical_pin)
                )
            except BaseException:
                release_task()
                raise

            def release_when_done(done: asyncio.Task[ArtifactRef]) -> None:
                try:
                    if not done.cancelled():
                        done.exception()
                finally:
                    release_task()

            put_task.add_done_callback(release_when_done)
        try:
            return await asyncio.shield(put_task)
        except asyncio.CancelledError:
            cancelled.set()
            # Shield lets the synchronous writer finish before the key is
            # discarded; cancellation of the await is not cancellation of the
            # underlying worker thread.
            try:
                await asyncio.shield(put_task)
            except _EXECUTOR_DEGRADED_ERRORS:
                pass
            cache.discard(cache_key)
            raise
        except _EXECUTOR_DEGRADED_ERRORS:
            cancelled.set()
            # On a bounded wait, the underlying shared-executor call may
            # continue after run_blocking_async has returned.  Discard now and
            # again from the worker's finally block to close that race.
            cache.discard(cache_key)
            raise

    async def _execute_node(
        self,
        alias: str,
        inv: NodeInvocation,
        state: ExperimentState,
        workflow: WorkflowSpec,
        tier_index: int = 0,
        *,
        cancel_if: Callable[[], bool] | None = None,
        notify_failure: Callable[[], None] | None = None,
    ) -> tuple[NodeOutcome, int, bool, ArtifactRef | None]:
        async def run_node(
            pins: _PhysicalWorkPins | None,
        ) -> tuple[NodeOutcome, int, bool, ArtifactRef | None]:
            owner = _PreparedReaderOwner(pins)
            try:
                result = await self._execute_node_with_reader(
                    alias, inv, state, workflow, tier_index, owner
                )
            except BaseException as exc:
                try:
                    owner.close()
                except BaseException as cleanup_exc:
                    exc.add_note(f"prepared reader cleanup failed: {cleanup_exc!r}")
                raise
            else:
                owner.close()
                return result

        if self._resource_profile is None:
            return await run_node(None)
        if self._resource_deadline_ns is None:
            raise ResourceReservationError("workflow_resource_identity_not_established")
        request_id = hashlib.sha256(
            to_canonical_bytes(
                {
                    "kind": "scientist.workflow.node",
                    "run_id": state.run_id,
                    "workflow_id": workflow.workflow_id,
                    "alias": alias,
                    "node_id": str(inv.node_id),
                    "params": inv.params,
                },
                CanonSpec(forbid_floats=False),
            )
        ).hexdigest()
        async with async_reserve_work(
            profile=self._resource_profile,
            requested_units=1,
            reservation_dir=self._reservation_dir,
            request_id=request_id,
            deadline_ns=self._resource_deadline_ns,
        ):
            if cancel_if is not None and cancel_if():
                return (
                    NodeOutcome(
                        status="skip",
                        state=state,
                        events=[
                            NodeEvent(
                                level="info",
                                message="Cancelled by fail_fast",
                                code="node.cancelled",
                                attrs={},
                            )
                        ],
                    ),
                    0,
                    False,
                    None,
                )
            pins = _PhysicalWorkPins()
            try:
                result = await run_node(pins)
                if result[0].status == "fail" and notify_failure is not None:
                    # Publish fail-fast before releasing the shared slot, so
                    # its next waiter cannot start a producer in between.
                    notify_failure()
                return result
            finally:
                await pins.drain()

    async def _execute_node_with_reader(
        self,
        alias: str,
        inv: NodeInvocation,
        state: ExperimentState,
        workflow: WorkflowSpec,
        tier_index: int,
        reader_owner: _PreparedReaderOwner,
    ) -> tuple[NodeOutcome, int, bool, ArtifactRef | None]:
        """Execute a single node with cache, retry, timeout, metrics."""

        async def run_owned_blocking[T](
            fn: Callable[..., T],
            /,
            *args: Any,
            timeout_seconds: float | None = None,
            unbounded: bool = False,
            **kwargs: Any,
        ) -> T:
            pins = reader_owner._resource_pins
            if pins is None:
                return await run_blocking_async(
                    fn, *args, timeout_seconds=timeout_seconds, unbounded=unbounded, **kwargs
                )
            if not unbounded or timeout_seconds is not None:
                raise ResourceReservationError("node_blocking_lifetime_not_established")
            return await _run_pinned_callable(partial(fn, *args, **kwargs), pins.pin)

        self._guard_workflow_admission(operation=f"node.{alias}", execution_state="not_admitted")
        try:
            node = bind_node_params(self._registry.get(inv.node_id), inv.params)
        except NodeBindError as exc:
            self._ctx.logger.exception("Node %s bind failed", alias)
            return (
                NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code="node.bind_failed",
                        message=str(exc),
                        details={
                            "node": exc.node_label,
                            "param_keys": list(exc.param_keys),
                            "type": exc.error_type,
                        },
                    ),
                ),
                0,
                False,
                None,
            )
        try:
            branch = branch_state(
                state,
                write_paths=getattr(node.spec, "state_writes", ()),
                enforce_write_scope=True,
            )
        except (TypeError, ValueError) as exc:
            return (
                NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(
                        code="node.state_admission_failed",
                        message=str(exc),
                        details={
                            "type": type(exc).__name__,
                            "execution_state": "not_admitted",
                            "phase": "producer_state_admission",
                        },
                    ),
                ),
                0,
                False,
                None,
            )
        node_state = branch.state
        node_id = str(inv.node_id)

        # Build structured span attributes for OTel
        span_attrs = build_node_span_attributes(
            alias=alias,
            node_id=node_id,
            workflow_id=workflow.workflow_id,
            tier_index=tier_index,
            run_id=state.run_id,
        )

        # Capture pre-node state keys for provenance mutation tracking
        if self._provenance_dag is not None:
            self._pre_node_state_keys[alias] = set(state.artifacts_index.keys())

        self._ctx.run.emit(f"scientist.node.{alias}", "NODE_STARTED")
        if self._ctx.audit is not None:
            self._ctx.audit.append(
                run_id=state.run_id,
                actor="engine",
                action="NODE_STARTED",
                metadata={"alias": alias, "node_id": node_id},
            )
        if self._ctx.metrics is not None:
            self._ctx.metrics.record_node_started(
                alias=alias,
                node_id=node_id,
                workflow_id=workflow.workflow_id,
            )

        started = time.perf_counter()
        cache_deadline = self._cache_deadline(inv, started_at=started)
        cache_hit = False
        cache_entry_ref: ArtifactRef | None = None
        prepared_read: Any = None
        node_context = self._ctx
        replay_source_ref = state.inputs.get(SNAPSHOT_INPUT_KEY)
        cache_bind_params = dict(inv.params or {})
        cache_bypass_reason: int | None = None

        if _should_cache(node_id) and isinstance(node, CacheInputPreparer):
            if cache_deadline is not None:
                cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ_TIMEOUT
            elif any("execute_async" in cls.__dict__ for cls in type(node).__mro__):
                # A detached coroutine has no physical reader-lifetime owner yet.
                cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
            else:

                def prepare_owned_read() -> Any:
                    if replay_source_ref is None:
                        reader = node.prepare_cache_input(
                            _node_facing_context(self._ctx), snapshot_state(state)
                        )
                    else:
                        if not isinstance(self._ctx.store, FileSystemCAS):
                            raise RetainedSKGSnapshotError("retained_skg_local_cas_required")
                        index_dir = (
                            Path(str(state.params["skg_index_dir"]))
                            if state.params.get("skg_index_dir") is not None
                            else Path(str(state.params["skg_db_path"])).parent
                        )
                        reader = prepare_retained_skg_read(
                            self._ctx.store,
                            replay_source_ref,
                            directory=_retained_snapshot_directory(self._ctx),
                            index_dir=index_dir,
                        )
                    return reader_owner.attach(reader)

                async def prepare_owned_read_joined() -> Any:
                    return await run_owned_blocking(prepare_owned_read, unbounded=True)

                try:
                    prepared_read = await prepare_owned_read_joined()
                    if prepared_read is None or not isinstance(self._ctx.store, FileSystemCAS):
                        cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                        reader_owner.close()
                        prepared_read = None
                    else:
                        node_context = replace(self._ctx, prepared_skg_read=prepared_read)
                        cache_bind_params["prepared_skg_read"] = prepared_read.cache_binding(
                            selector_version=_prepared_read_selector_version(node_id)
                        )
                except ResourceReservationError:
                    raise
                except _EXECUTOR_DEGRADED_ERRORS as exc:
                    if replay_source_ref is not None:
                        raise RetainedSKGSnapshotError("retained_skg_preparation_failed") from exc
                    cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
                except Exception as exc:
                    if replay_source_ref is not None:
                        raise RetainedSKGSnapshotError("retained_skg_preparation_failed") from exc
                    if not _is_duckdb_error(exc):
                        raise
                    cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ

            if cache_bypass_reason is not None:
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    "NODE_CACHE_BYPASS",
                    metrics={"cache_bypass": 1, "reason_code": cache_bypass_reason},
                )

        # Cache check
        cache_key: str | None = None
        if _should_cache(node_id) and cache_bypass_reason is None:
            try:
                cache_key = compute_idempotency_key(
                    spec=node.spec,
                    state=state,
                    bind_params=cache_bind_params if prepared_read is not None else inv.params,
                )
            except (AttributeError, TypeError, ValueError) as exc:
                _executor_degraded(
                    operation="compute_cache_key",
                    reason="cache_bypass",
                    exc=exc,
                    details={"alias": alias, "node_id": node_id},
                )

        cached_outcome: NodeOutcome | None = None
        retry_stats: dict[str, int] = {}
        if prepared_read is not None and not await _run_pinned_callable(
            prepared_read.source_generation_matches, reader_owner.pin
        ):
            if replay_source_ref is not None:
                raise RetainedSKGSnapshotError("retained_skg_selected_source_changed")
            reader_owner.drop()
            try:
                prepared_read = await prepare_owned_read_joined()
            except ResourceReservationError:
                raise
            except Exception as exc:
                raise RetainedSKGSnapshotError("retained_skg_live_source_rebind_failed") from exc
            if prepared_read is None or not await _run_pinned_callable(
                prepared_read.source_generation_matches, reader_owner.pin
            ):
                raise RetainedSKGSnapshotError("retained_skg_live_source_rebind_unstable")
            node_context = replace(self._ctx, prepared_skg_read=prepared_read)
            cache_key = None
            cache_bypass_reason = _CACHE_BYPASS_PREPARED_READ
            self._ctx.run.emit(
                f"scientist.node.{alias}",
                "NODE_CACHE_BYPASS",
                metrics={"cache_bypass": 1, "reason_code": _CACHE_BYPASS_PREPARED_READ},
            )
        if cache_key and self._cache:
            try:
                self._check_budget(alias, budget_key="read")
            except BudgetExhaustedError as budget_exc:
                duration_ms = int((time.perf_counter() - started) * 1000)
                return (
                    NodeOutcome(
                        status="fail",
                        state=state,
                        error=NodeError(
                            code="node.budget_exhausted",
                            message=str(budget_exc),
                            details={"budget_key": "read"},
                        ),
                    ),
                    duration_ms,
                    False,
                    None,
                )

            try:
                cached_outcome = await run_owned_blocking(
                    self._cache.get,
                    cache_key,
                    deadline_monotonic=cache_deadline,
                    timeout_seconds=self._remaining_deadline_seconds(cache_deadline),
                    unbounded=cache_deadline is None,
                )
            except ResourceReservationError:
                raise
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                _executor_degraded(
                    operation="load_cache_entry",
                    reason="cache_bypass",
                    exc=exc,
                    details={"alias": alias, "node_id": node_id},
                )

        if cached_outcome is not None:
            if prepared_read is not None and not await _run_pinned_callable(
                prepared_read.source_generation_matches, reader_owner.pin
            ):
                raise RetainedSKGSnapshotError(
                    "retained_skg_selected_source_changed"
                    if replay_source_ref is not None
                    else "retained_skg_live_source_rebind_required"
                )
            if isinstance(node, CacheHitValidator):
                try:
                    validator = partial(
                        _validate_cached_node_hit,
                        node,
                        node_context,
                        snapshot_state(state),
                        cached_outcome.model_copy(deep=True),
                    )
                    if prepared_read is not None:
                        cache_hit_valid = await _run_pinned_callable(validator, reader_owner.pin)
                    else:
                        cache_hit_valid = await run_owned_blocking(
                            validator,
                            timeout_seconds=self._remaining_deadline_seconds(cache_deadline),
                            unbounded=cache_deadline is None,
                        )
                    NodeResultCache._check_deadline(cache_deadline)
                except ResourceReservationError:
                    raise
                except _EXECUTOR_DEGRADED_ERRORS:
                    cache_hit_valid = False
                if not cache_hit_valid:
                    if self._cache is not None and cache_key is not None:
                        self._cache.discard(cache_key)
                    cached_outcome = None
                    self._ctx.run.emit(
                        f"scientist.node.{alias}",
                        "NODE_CACHE_BYPASS",
                        metrics={
                            "duration_ms": int((time.perf_counter() - started) * 1000),
                            "cache_bypass": 1,
                            "reason_code": _CACHE_BYPASS_CACHE_HIT_VALIDATION,
                        },
                    )

        if cached_outcome is not None and prepared_read is not None and cache_key is not None:
            retained_hit_ref = await _run_pinned_callable(
                partial(
                    _reconcile_prepared_read_cache_hit,
                    ctx=self._ctx,
                    prepared_read=prepared_read,
                    cached_outcome=cached_outcome,
                    selected_ref=replay_source_ref,
                    node_id=node_id,
                    alias=alias,
                ),
                reader_owner.pin,
            )
            receipt_ref = None
            if retained_hit_ref is not None:
                try:
                    receipt_ref = await _run_pinned_callable(
                        partial(
                            _persist_prepared_read_receipt,
                            ctx=self._ctx,
                            run_id=state.run_id,
                            node_id=node_id,
                            cache_key=cache_key,
                            prepared_read=prepared_read,
                            cached_outcome=cached_outcome,
                        ),
                        reader_owner.pin,
                    )
                except ResourceReservationError:
                    raise
                except _EXECUTOR_DEGRADED_ERRORS as exc:
                    self._ctx.logger.warning(
                        "Prepared SKG cache receipt could not be stored for node %s: %s",
                        alias,
                        exc,
                    )
            self._guard_workflow_admission(operation=f"node.{alias}", execution_state="unknown")
            if retained_hit_ref is None or receipt_ref is None:
                self._cache.discard(cache_key)
                cached_outcome = None
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    "NODE_CACHE_BYPASS",
                    metrics={"cache_bypass": 1, "reason_code": _CACHE_BYPASS_PREPARED_READ},
                )
            else:
                self._ctx.run.add_input(retained_hit_ref)
                receipt_event = NodeEvent(
                    level="info",
                    code="skg.cache_read_receipt",
                    message="Candidate SKG cache reuse receipt persisted.",
                    attrs={
                        "artifact_id": str(receipt_ref.artifact_id),
                        "source_binding_schema_version": prepared_read.source_binding_schema_version,
                        "source_snapshot_sha256": prepared_read.source_snapshot_sha256,
                        "source_snapshot_authenticity": "not_established",
                    },
                )
                cached_outcome = cached_outcome.model_copy(
                    update={
                        "events": [*cached_outcome.events, receipt_event],
                        "artifacts": [*cached_outcome.artifacts, receipt_ref],
                    }
                )

        if cached_outcome is not None:
            self._guard_workflow_admission(operation=f"node.{alias}", execution_state="unknown")
            try:
                merged_cached_state = _merge_cached_outcome_state(
                    alias=alias,
                    node=node,
                    base_state=state,
                    outcome=cached_outcome,
                )
            except StateReplayIncompatible as exc:
                if self._cache is not None and cache_key is not None:
                    self._cache.discard(cache_key)
                cached_outcome = None
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    "NODE_CACHE_BYPASS",
                    metrics={
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "cache_bypass": 1,
                        "reason_code": _CACHE_BYPASS_REPLAY_INCOMPATIBLE,
                    },
                )
                self._ctx.logger.warning(
                    "Node %s cache replay bypassed: %s",
                    alias,
                    exc,
                )
                span_attrs["polisyos.node.cache.bypass_reason"] = _CACHE_BYPASS_REPLAY_INCOMPATIBLE
            else:
                if self._strict_budget_attempts:
                    try:
                        _, _, _, budget_snapshot = await run_owned_blocking(
                            self._budget_middleware._continuation_state,
                            timeout_seconds=self._remaining_deadline_seconds(cache_deadline),
                            unbounded=cache_deadline is None,
                        )
                        current_spend = budget_snapshot.state.spent.get("run", Decimal(0))
                        original_budget = dict(state.budgets)
                        replay_budget = dict(merged_cached_state.budgets)
                        original_spend = original_budget.pop("run_spent_usd", Decimal(0))
                        replay_budget.pop("run_spent_usd", None)
                        if original_spend != current_spend or replay_budget != original_budget:
                            raise ValueError("budget_cache_projection_not_established")
                        # A cached node must not roll back a later confirmed
                        # charge. Its non-budget outputs remain replayable.
                        merged_cached_state = merged_cached_state.model_copy(
                            update={"budgets": dict(state.budgets)}
                        )
                    except TimeoutError:
                        raise
                    except (OSError, RuntimeError, TypeError, ValueError) as exc:
                        return (
                            NodeOutcome(
                                status="fail",
                                state=state,
                                error=NodeError(
                                    code="node.budget_cache_state_not_established",
                                    message="Cached outcome cannot be bound to the current budget",
                                    details={"type": type(exc).__name__},
                                ),
                            ),
                            int((time.perf_counter() - started) * 1000),
                            False,
                            None,
                        )
                cache_hit = True
                self._ctx.run.emit(
                    f"scientist.node.{alias}",
                    "NODE_CACHE_HIT",
                    metrics={
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "cache_hit": 1,
                    },
                )
                outcome = cached_outcome.model_copy(update={"state": merged_cached_state})

        if cached_outcome is None:
            query_execution_marker: int | None = None
            if prepared_read is not None:
                if not await _run_pinned_callable(
                    prepared_read.source_generation_matches, reader_owner.pin
                ):
                    raise RetainedSKGSnapshotError(
                        "retained_skg_selected_source_changed"
                        if replay_source_ref is not None
                        else "retained_skg_live_source_rebind_required"
                    )
                query_execution_marker = await _run_pinned_callable(
                    prepared_read.query_execution_marker, reader_owner.pin
                )
            try:
                self._check_budget(alias, budget_key="run")
            except BudgetExhaustedError as budget_exc:
                duration_ms = int((time.perf_counter() - started) * 1000)
                return (
                    NodeOutcome(
                        status="fail",
                        state=state,
                        error=NodeError(
                            code="node.budget_exhausted",
                            message=str(budget_exc),
                            details={"budget_key": "run"},
                        ),
                    ),
                    duration_ms,
                    False,
                    None,
                )

            retry_policy = inv.retry or RetryPolicy()
            node_timeout_s = (
                max(0.0, cache_deadline - time.perf_counter())
                if cache_deadline is not None
                else None
            )
            attempt_basis_refs: dict[str, tuple[ArtifactRef, int]] = {}
            attempt_budget_starts: dict[str, tuple[Any, Any, Any, Any]] = {}
            attempt_settlement_views: dict[str, Any] = {}

            class _ConfirmedNoCharge(Exception):
                pass

            workflow_payload = workflow.model_dump_json()
            workflow_spec_ref = self._workflow_spec_ref
            if workflow_spec_ref is None or self._workflow_spec_payload != workflow_payload:
                workflow_spec_ref = await self._persist_workflow_spec(
                    workflow,
                    return_selected_profile=True,
                )
                self._workflow_spec_ref = workflow_spec_ref
                self._workflow_spec_payload = workflow_payload
                self._ctx.run.add_input(workflow_spec_ref)

            selected_params_snapshot = dict(inv.params or {})
            selected_execution_deadline_at = self._admitted_workflow_deadline_at

            async def record_attempt_started(
                attempt_number: int,
                attempt_state: ExperimentState,
                *,
                selected_node: object = node,
                selected_params: dict[str, Any] = selected_params_snapshot,
                selected_deadline_at: datetime | None = selected_execution_deadline_at,
                selected_budget_middleware_active: bool = self._budget_middleware is not None,
            ) -> str:
                attempt_id = str(uuid4())
                if self._workflow_execution_admission_origin is not None:
                    from polisyos.scientist.orchestration.engine.execution_admission import (
                        verify_workflow_execution_admission,
                    )

                    original_ref, original_workflow = self._workflow_execution_admission_origin
                    await run_owned_blocking(
                        verify_workflow_execution_admission,
                        self._ctx.store,
                        self._workflow_execution_admission_ref,
                        original_workflow_ref=original_ref,
                        original_workflow=original_workflow,
                        residual_workflow=workflow.model_copy(update={"nodes": [inv]}),
                        registry=self._registry,
                        run_id=self._ctx.run.run_manifest.run_id,
                        timeout_seconds=self._remaining_deadline_seconds(self._workflow_deadline),
                        unbounded=self._workflow_deadline is None,
                    )
                    if self._registry.get(inv.node_id) is not selected_node:
                        raise ValueError("workflow_execution_admission_dispatch_node_changed")
                budget_owner = budget_resource = budget_anchor = starting_snapshot = None
                if self._strict_budget_attempts:
                    try:
                        (
                            budget_owner,
                            budget_resource,
                            budget_anchor,
                            starting_snapshot,
                        ) = await run_owned_blocking(
                            self._budget_middleware._continuation_state,
                            timeout_seconds=self._remaining_deadline_seconds(
                                self._workflow_deadline
                            ),
                            unbounded=self._workflow_deadline is None,
                        )
                    except TimeoutError:
                        raise
                input_state_ref = await self._persist_state(
                    attempt_state,
                    return_selected_profile=True,
                )
                implementation_identity = capture_engine_component_identity(
                    selected_node,
                    node_id,
                    selected_params,
                )
                basis_ref = self._ctx.run._record_runtime_invocation_started(
                    attempt_id=attempt_id,
                    attempt_number=attempt_number,
                    workflow_spec_ref=workflow_spec_ref,
                    node_alias=alias,
                    component_id=node_id,
                    input_state_ref=input_state_ref,
                    implementation_identity=implementation_identity,
                    execution_budget_contract="admitted_workflow_budget_v1",
                    execution_deadline_at=selected_deadline_at,
                    budget_middleware_active=selected_budget_middleware_active,
                    budget_owner_identity=budget_owner,
                    budget_start_revision=budget_anchor[0] if budget_anchor is not None else None,
                    budget_resource_identity=budget_resource,
                    budget_start_snapshot_sha256=budget_anchor[1]
                    if budget_anchor is not None
                    else None,
                    invocation_settlement_profile=(
                        self._budget_middleware.invocation_settlement_profile
                        if budget_anchor is not None
                        else None
                    ),
                    workflow_execution_admission_ref=self._workflow_execution_admission_ref,
                )
                attempt_basis_refs[attempt_id] = (basis_ref, attempt_number)
                if budget_anchor is not None:
                    from polisyos.scientist.orchestration.engine._invocation_settlement import (
                        _issue_invocation_settlement_view,
                    )

                    view = await run_owned_blocking(
                        _issue_invocation_settlement_view,
                        self._budget_middleware,
                        self._ctx,
                        alias=alias,
                        attempt_id=attempt_id,
                        basis_ref=basis_ref,
                        timeout_seconds=self._remaining_deadline_seconds(self._workflow_deadline),
                        unbounded=self._workflow_deadline is None,
                    )
                    attempt_budget_starts[attempt_id] = (
                        budget_owner,
                        budget_resource,
                        budget_anchor,
                        starting_snapshot,
                    )
                    attempt_settlement_views[attempt_id] = view
                return attempt_id

            async def record_attempt_completed(
                attempt_id: str,
                attempt_outcome: NodeOutcome | None,
            ) -> None:
                basis = attempt_basis_refs.pop(attempt_id, None)
                if basis is None:
                    raise ValueError("run_invocation_attempt_basis_missing")
                basis_ref, attempt_number = basis
                outcome_state_ref = (
                    await self._persist_state(
                        attempt_outcome.state,
                        return_selected_profile=True,
                    )
                    if attempt_outcome is not None
                    else None
                )
                budget_fields: dict[str, Any] = {}
                budget_start = attempt_budget_starts.pop(attempt_id, None)
                attempt_view = attempt_settlement_views.pop(attempt_id, None)
                if budget_start is not None and attempt_outcome is not None:
                    budget_owner, budget_resource, budget_anchor, starting_snapshot = budget_start
                    try:
                        from polisyos.scientist.orchestration.engine._invocation_settlement import (
                            _verify_invocation_settlement_receipt,
                        )

                        post_owner, post_resource, post_anchor, snapshot = await run_owned_blocking(
                            self._budget_middleware._continuation_state,
                            timeout_seconds=self._remaining_deadline_seconds(
                                self._workflow_deadline
                            ),
                            unbounded=self._workflow_deadline is None,
                        )
                        if post_owner != budget_owner or post_resource != budget_resource:
                            raise ValueError("budget_snapshot_owner_mismatch")
                        receipt_refs = [
                            ref
                            for ref in attempt_outcome.artifacts
                            if ref.kind == "scientist.budget_spend_receipt"
                            and ref.media_type == "application/json"
                            and ref.manifest_profile_sha256 is not None
                        ]
                        if (
                            not receipt_refs
                            and attempt_view is not None
                            and not attempt_view.settlement_attempted
                            and snapshot == starting_snapshot
                        ):
                            raise _ConfirmedNoCharge
                        if len(receipt_refs) != 1:
                            raise ValueError("budget_attempt_receipt_not_returned")
                        receipt_ref = receipt_refs[0]
                        receipt = await run_owned_blocking(
                            _verify_invocation_settlement_receipt,
                            self._ctx.store,
                            receipt_ref,
                            attempt_outcome.artifacts,
                            run_id=self._ctx.run.run_manifest.run_id,
                            alias=alias,
                            attempt_id=attempt_id,
                            basis_ref=basis_ref,
                            snapshot=snapshot,
                            timeout_seconds=self._remaining_deadline_seconds(
                                self._workflow_deadline
                            ),
                            unbounded=self._workflow_deadline is None,
                        )
                        expected_state = starting_snapshot.state.model_copy(deep=True)
                        expected_state.record_spend(
                            receipt.key, receipt.amount, provider=receipt.provider
                        )
                        if (
                            receipt.key != "run"
                            or receipt.revision <= budget_anchor[0]
                            or snapshot.spend_receipts.get(receipt.event_id) != receipt
                            or receipt.event_id in starting_snapshot.spend_receipts
                            or snapshot.revision != budget_anchor[0] + 1
                            or to_canonical_bytes(snapshot.state, CanonSpec(forbid_floats=False))
                            != to_canonical_bytes(expected_state, CanonSpec(forbid_floats=False))
                            or set(snapshot.spend_receipts)
                            != set(starting_snapshot.spend_receipts) | {receipt.event_id}
                            or any(
                                snapshot.spend_receipts.get(event_id) != prior_receipt
                                for event_id, prior_receipt in starting_snapshot.spend_receipts.items()
                            )
                            or snapshot.producer_settlements
                            != starting_snapshot.producer_settlements
                            or snapshot.compute_reservations
                            != starting_snapshot.compute_reservations
                        ):
                            raise ValueError("budget_attempt_receipt_not_reconciled")
                        budget_fields = {
                            "budget_owner_identity": budget_owner,
                            "budget_snapshot_revision": snapshot.revision,
                            "budget_snapshot_sha256": post_anchor[1],
                            "budget_snapshot_canon": "polisyos.canon.json/0.2.0;forbid_floats=false",
                            "budget_receipt_ref": receipt_ref,
                        }
                    except _ConfirmedNoCharge:
                        pass
                    except TimeoutError:
                        raise
                    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                        # Once a durable view was issued, an unconfirmed
                        # outcome must not become a successful completion.
                        raise
                self._ctx.run._record_runtime_invocation_completed(
                    attempt_id=attempt_id,
                    attempt_number=attempt_number,
                    basis_ref=basis_ref,
                    status=(attempt_outcome.status if attempt_outcome is not None else "unknown"),
                    outcome_state_ref=outcome_state_ref,
                    output_refs=(
                        list(attempt_outcome.artifacts) if attempt_outcome is not None else []
                    ),
                    **budget_fields,
                )
                if budget_start is not None and attempt_outcome is None:
                    raise RuntimeError("budget_attempt_outcome_not_established")

            def bind_attempt_context(
                attempt_id: str,
                *,
                attempt_bases: dict[str, tuple[ArtifactRef, int]] = attempt_basis_refs,
                selected_run_id: str = self._ctx.run.run_manifest.run_id,
            ) -> ExecutionContext:
                attempt_basis = attempt_bases.get(attempt_id)
                if attempt_basis is None:
                    raise ValueError("run_invocation_attempt_context_basis_missing")
                return replace(
                    node_context,
                    _engine_invocation=_EngineInvocationBinding(
                        run_id=selected_run_id,
                        attempt_id=attempt_id,
                        basis_ref=attempt_basis[0],
                        settlement_view=attempt_settlement_views.get(attempt_id),
                    ),
                )

            async def admit_budget_attempt() -> None:
                await run_owned_blocking(
                    self._check_budget,
                    alias,
                    budget_key="run",
                    timeout_seconds=self._remaining_deadline_seconds(self._workflow_deadline),
                    unbounded=self._workflow_deadline is None,
                )

            from polisyos.scientist.orchestration.engine.sub_workflow import SubWorkflowNode

            dispatch_node = node
            if type(node) is SubWorkflowNode:
                from polisyos.scientist.orchestration.engine.child_workflow import (
                    _ManagedSubWorkflowDispatch,
                )

                dispatch_node = _ManagedSubWorkflowDispatch(
                    node, self._ctx, alias=alias, timeout_s=inv.timeout_s
                )

            try:
                physical_pin = (
                    reader_owner.pin
                    if prepared_read is not None
                    else (
                        reader_owner._resource_pins.pin
                        if reader_owner._resource_pins is not None
                        else None
                    )
                )
                raw_outcome = await execute_with_retry_async(
                    dispatch_node,
                    node_context,
                    node_state,
                    retry_policy=retry_policy,
                    timeout_s=node_timeout_s,
                    deadline_monotonic=cache_deadline,
                    alias=alias,
                    retry_stats=retry_stats,
                    dispatch_params=inv.params or {},
                    attempt_started=record_attempt_started,
                    attempt_completed=record_attempt_completed,
                    attempt_context=bind_attempt_context,
                    **({"physical_resource_pin": physical_pin} if physical_pin is not None else {}),
                    **(
                        {"attempt_admission": admit_budget_attempt}
                        if self._strict_budget_attempts
                        else {}
                    ),
                )
                outcome = decode_node_outcome(_require_node_outcome(raw_outcome))
                self._guard_workflow_admission(operation=f"node.{alias}", execution_state="unknown")
            except BudgetLedgerSettlementOutcomeUnknownError as exc:
                outcome = NodeOutcome(
                    status="fail",
                    state=node_state,
                    error=NodeError(
                        code=exc.code,
                        category=exc.default_category,
                        message=str(exc),
                        details={"event_id": exc.event_id, "payload_digest": exc.payload_digest},
                    ),
                )
            except BudgetExhaustedError as exc:
                outcome = NodeOutcome(
                    status="fail",
                    state=node_state,
                    error=NodeError(
                        code="node.budget_exhausted",
                        message=str(exc),
                        details={"budget_key": "run"},
                    ),
                )
            except NodeTimeoutError as exc:
                if exc.code == "node.timeout_worker_unsupported":
                    self._ctx.logger.error("Node %s refused before timeout worker start", alias)
                    error = NodeError(
                        code=exc.code,
                        message=str(exc),
                        details=dict(exc.details),
                    )
                else:
                    self._ctx.logger.error("Node %s timed out", alias)
                    error = NodeError.for_timeout(message=str(exc), timeout_s=node_timeout_s)
                    error.details.update(exc.details)
                outcome = NodeOutcome(
                    status="fail",
                    state=node_state,
                    error=error,
                )
            except RetryExhaustedError as exc:
                self._ctx.logger.error("Node %s exhausted retries", alias)
                outcome = NodeOutcome(
                    status="fail",
                    state=node_state,
                    error=NodeError(
                        code="node.retry_exhausted",
                        message=str(exc),
                        details={"max_retries": retry_policy.max_retries},
                    ),
                )
            except ValidationError as exc:
                outcome = NodeOutcome(
                    status="fail",
                    state=node_state,
                    error=NodeError(
                        code="node.invalid_outcome",
                        message="Node returned invalid outcome",
                        details={"error": str(exc)},
                    ),
                )
            except _EXECUTOR_DEGRADED_ERRORS as exc:
                self._ctx.logger.exception("Node %s failed", alias)
                outcome = NodeOutcome(
                    status="fail",
                    state=node_state,
                    error=NodeError(
                        code="node.exception",
                        message=str(exc),
                        details={"type": exc.__class__.__name__},
                    ),
                )

            if prepared_read is not None and query_execution_marker is not None:
                fingerprints = await _run_pinned_callable(
                    partial(prepared_read.query_fingerprints_since, query_execution_marker),
                    reader_owner.pin,
                )
                if outcome.status == "ok" and fingerprints:
                    try:
                        (
                            retained_ref,
                            original_reference,
                            retained_version_id,
                        ) = await _run_pinned_callable(
                            partial(
                                _prepare_prepared_read_success,
                                ctx=self._ctx,
                                prepared_read=prepared_read,
                                outcome=outcome,
                                selected_ref=replay_source_ref,
                            ),
                            reader_owner.pin,
                        )
                    except ResourceReservationError:
                        raise
                    except _EXECUTOR_DEGRADED_ERRORS as exc:
                        if replay_source_ref is not None:
                            raise RetainedSKGSnapshotError(
                                "retained_skg_selected_source_unavailable"
                            ) from exc
                        cache_key = None
                        self._ctx.logger.warning(
                            "Retained SKG capture unavailable for node %s: %s", alias, exc
                        )
                    else:
                        self._guard_workflow_admission(
                            operation=f"node.{alias}.prepared_source", execution_state="unknown"
                        )
                        _attach_prepared_read_success(
                            ctx=self._ctx,
                            prepared_read=prepared_read,
                            outcome=outcome,
                            retained_ref=retained_ref,
                            original_reference=original_reference,
                            retained_version_id=retained_version_id,
                            query_fingerprints=fingerprints,
                            node_id=node_id,
                        )
                else:
                    cache_key = None
                if cache_key is None and cache_bypass_reason is None:
                    self._ctx.run.emit(
                        f"scientist.node.{alias}",
                        "NODE_CACHE_BYPASS",
                        metrics={"cache_bypass": 1, "reason_code": _CACHE_BYPASS_PREPARED_READ},
                    )

            # Cache store
            if outcome.status == "ok" and cache_key and self._cache:
                try:
                    cache_entry_ref = await self._put_cache_entry(
                        cache_key,
                        node_id=node_id,
                        outcome=outcome,
                        timeout_seconds=self._remaining_deadline_seconds(cache_deadline),
                        deadline_monotonic=cache_deadline,
                        **(
                            {"physical_pin": reader_owner._resource_pins.pin}
                            if reader_owner._resource_pins is not None
                            else {}
                        ),
                    )
                    self._guard_workflow_admission(
                        operation=f"node.{alias}.cache", execution_state="unknown"
                    )
                    self._ctx.run.emit(
                        f"scientist.node.{alias}",
                        "NODE_CACHE_STORE",
                        outputs=[cache_entry_ref],
                        metrics={"cache_hit": 0},
                    )
                except ResourceReservationError:
                    raise
                except _EXECUTOR_DEGRADED_ERRORS as exc:
                    self._cache.discard(cache_key)
                    envelope = _executor_degraded(
                        operation="store_cache_entry",
                        reason="cache_bypass",
                        exc=exc,
                        details={"alias": alias, "node_id": node_id},
                    )
                    outcome.events.append(
                        NodeEvent(
                            level="warn",
                            message="Node result cache write bypassed",
                            code="node.cache_bypass",
                            attrs={
                                "reason": str(envelope.get("reason", "cache_bypass")),
                                "error_type": str(envelope.get("error_type", "runtime_error")),
                            },
                        )
                    )

        duration_ms = int((time.perf_counter() - started) * 1000)

        # Enrich span with post-execution attributes
        enrich_node_span_result(
            span_attrs,
            status=outcome.status,
            duration_ms=duration_ms,
            cache_hit=cache_hit,
        )
        for key, value in span_attrs.items():
            set_span_attribute(None, key, value)  # best-effort; span from tracer

        # Record provenance
        if self._provenance_dag is not None:
            try:
                ended_at = datetime.now(UTC)
                started_at = datetime.fromtimestamp(
                    ended_at.timestamp() - duration_ms / 1000,
                    tz=UTC,
                )
                if outcome.status == "ok":
                    # Collect input refs from upstream dependencies
                    input_refs: list[Any] = []
                    for dep in inv.depends_on or []:
                        input_refs.extend(self._node_outputs.get(dep, []))
                    self._provenance_dag.record_node_execution(
                        alias=alias,
                        node_id=node_id,
                        started_at=started_at,
                        ended_at=ended_at,
                        input_refs=input_refs,
                        output_refs=list(outcome.artifacts),
                        params=dict(inv.params) if inv.params else {},
                    )
                    # Track outputs for downstream input_refs
                    self._node_outputs[alias] = list(outcome.artifacts)
                    # Record state mutations
                    pre_keys = self._pre_node_state_keys.get(alias, set())
                    post_keys = set(outcome.state.artifacts_index.keys())
                    keys_added = sorted(post_keys - pre_keys)
                    keys_modified = sorted(
                        k
                        for k in pre_keys & post_keys
                        if outcome.state.artifacts_index.get(k) != state.artifacts_index.get(k)
                    )
                    if keys_added or keys_modified:
                        self._provenance_dag.record_state_mutation(
                            alias=alias,
                            keys_added=keys_added or None,
                            keys_modified=keys_modified or None,
                        )
                elif outcome.status == "fail":
                    self._provenance_dag.record_node_failure(
                        alias=alias,
                        node_id=node_id,
                        error=str(outcome.error.message) if outcome.error else "Unknown",
                        traceback=(
                            outcome.error.details.get("type", "")
                            if outcome.error and outcome.error.details
                            else None
                        ),
                        started_at=started_at,
                        ended_at=ended_at,
                    )
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
                envelope = _executor_degraded(
                    operation="record_provenance",
                    reason="provenance_record_failed",
                    exc=exc,
                    details={"alias": alias, "node_id": node_id},
                )
                outcome.events.append(
                    NodeEvent(
                        level="warn",
                        message="Node provenance recording degraded",
                        code="node.provenance_degraded",
                        attrs={
                            "reason": str(envelope.get("reason", "provenance_record_failed")),
                            "error_type": str(envelope.get("error_type", "runtime_error")),
                        },
                    )
                )

        _log_node_events(self._ctx.logger, alias, outcome.events)
        self._guard_workflow_admission(operation=f"node.{alias}", execution_state="unknown")
        status_event = {"ok": "NODE_OK", "skip": "NODE_SKIP", "fail": "NODE_FAIL"}[outcome.status]
        self._ctx.run.emit(
            f"scientist.node.{alias}",
            status_event,
            outputs=outcome.artifacts,
            metrics={"duration_ms": duration_ms, "status_ok": 1 if outcome.status == "ok" else 0},
        )

        if self._ctx.audit is not None:
            audit_action = "NODE_COMPLETED" if outcome.status == "ok" else "NODE_FAILED"
            self._ctx.audit.append(
                run_id=state.run_id,
                actor="engine",
                action=audit_action,
                artifact_refs=list(outcome.artifacts) if outcome.artifacts else None,
                metadata={
                    "alias": alias,
                    "node_id": node_id,
                    "status": outcome.status,
                    "duration_ms": duration_ms,
                    "cache_hit": cache_hit,
                },
            )

        if self._ctx.metrics is not None:
            actual_retry_count = max(0, retry_stats.get("attempts", 1) - 1)
            self._ctx.metrics.record_node_completed(
                alias=alias,
                node_id=node_id,
                workflow_id=workflow.workflow_id,
                status=outcome.status,
                duration_ms=duration_ms,
                cache_hit=cache_hit,
                retry_count=actual_retry_count,
            )

        outcome = outcome.model_copy(
            update={
                "state": _completed_producer_state(outcome.state),
                "artifacts": _completed_producer_value(outcome.artifacts),
            }
        )
        return outcome, duration_ms, cache_hit, cache_entry_ref

    async def _handle_tier_checkpoint(
        self,
        state: ExperimentState,
        *,
        aliases: list[str],
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow: WorkflowSpec,
        workflow_fingerprint: str,
        cache_entry_refs_by_alias: dict[str, ArtifactRef],
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> ExperimentState:
        """Publish a merged tier frontier through the available hook contract."""
        if self._checkpoint_hook is None:
            return state

        async_checkpoint = getattr(self._checkpoint_hook, "on_tier_complete_async", None)
        sync_checkpoint = getattr(self._checkpoint_hook, "on_tier_complete", None)
        if callable(async_checkpoint) or callable(sync_checkpoint):
            self._guard_workflow_admission(operation="checkpoint", execution_state="not_admitted")
            self._workflow_publication_operation = "checkpoint"
            cache_entry_refs = [
                cache_entry_refs_by_alias[successful_alias]
                for successful_alias in aliases
                if successful_alias in cache_entry_refs_by_alias
            ]
            with _checkpoint_publication_scope(publication_budget):
                budgeted_checkpoint = getattr(
                    self._checkpoint_hook, "on_tier_complete_with_budget_async", None
                )
                if publication_budget is not None and callable(budgeted_checkpoint):
                    result = await self._await_profiled_completion(
                        budgeted_checkpoint(
                            publication_budget=publication_budget,
                            state=state,
                            alias=alias,
                            node_id=node_id,
                            completed_nodes=list(completed_nodes),
                            workflow_id=workflow.workflow_id,
                            workflow_fingerprint=workflow_fingerprint,
                            cache_entry_refs=list(cache_entry_refs),
                        )
                    )
                elif callable(async_checkpoint):
                    result = await self._await_profiled_completion(
                        async_checkpoint(
                            state=state,
                            alias=alias,
                            node_id=node_id,
                            completed_nodes=list(completed_nodes),
                            workflow_id=workflow.workflow_id,
                            workflow_fingerprint=workflow_fingerprint,
                            cache_entry_refs=list(cache_entry_refs),
                        )
                    )
                elif callable(sync_checkpoint):
                    result = await self._await_profiled_completion(
                        run_blocking_async(
                            sync_checkpoint,
                            unbounded=True,
                            state=state,
                            alias=alias,
                            node_id=node_id,
                            completed_nodes=list(completed_nodes),
                            workflow_id=workflow.workflow_id,
                            workflow_fingerprint=workflow_fingerprint,
                            cache_entry_refs=list(cache_entry_refs),
                        )
                    )
                else:
                    raise CheckpointError("parallel_tier_requires_atomic_checkpoint_hook")
            self._guard_workflow_admission(operation="checkpoint", execution_state="unknown")
            self._workflow_publication_operation = None
            if result is not None:
                state = state.model_copy(
                    update={"last_checkpoint_ref": result.checkpoint_ref},
                )
                if self._ctx.audit is not None:
                    self._ctx.audit.append(
                        run_id=state.run_id,
                        actor="engine",
                        action="CHECKPOINT_CREATED",
                        artifact_refs=[result.checkpoint_ref],
                        metadata={
                            "sequence_number": result.sequence_number,
                            "alias": alias,
                            "aliases": list(aliases),
                            "tier_atomic": True,
                        },
                    )
                if self._provenance_dag is not None:
                    try:
                        self._provenance_dag.record_checkpoint(
                            alias=alias,
                            checkpoint_ref=result.checkpoint_ref,
                            sequence_number=result.sequence_number,
                        )
                    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
                        _executor_degraded(
                            operation="record_tier_checkpoint_provenance",
                            reason="provenance_record_failed",
                            exc=exc,
                            details={
                                "alias": alias,
                                "node_id": node_id,
                                "aliases": list(aliases),
                            },
                        )
            return state

        raise CheckpointError("parallel_tier_requires_atomic_checkpoint_hook")

    def _require_atomic_tier_checkpoint(self, tiers: list[list[str]]) -> None:
        """Reject a node-only hook before executing a workflow with parallel tiers."""
        if self._checkpoint_hook is None or not any(len(tier) > 1 for tier in tiers):
            return
        if callable(getattr(self._checkpoint_hook, "on_tier_complete_async", None)):
            return
        if callable(getattr(self._checkpoint_hook, "on_tier_complete", None)):
            return
        raise CheckpointError("parallel_tier_requires_atomic_checkpoint_hook")

    async def _handle_checkpoint(
        self,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow: WorkflowSpec,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> ExperimentState:
        if self._checkpoint_hook is None:
            return state
        self._guard_workflow_admission(operation="checkpoint", execution_state="not_admitted")
        self._workflow_publication_operation = "checkpoint"
        async_checkpoint = getattr(self._checkpoint_hook, "on_node_complete_async", None)
        sync_checkpoint = getattr(self._checkpoint_hook, "on_node_complete", None)
        with _checkpoint_publication_scope(publication_budget):
            budgeted_checkpoint = getattr(
                self._checkpoint_hook, "on_node_complete_with_budget_async", None
            )
            if publication_budget is not None and callable(budgeted_checkpoint):
                result = await self._await_profiled_completion(
                    budgeted_checkpoint(
                        publication_budget=publication_budget,
                        state=state,
                        alias=alias,
                        node_id=node_id,
                        completed_nodes=completed_nodes,
                        workflow_id=workflow.workflow_id,
                        workflow_fingerprint=workflow_fingerprint,
                        cache_entry_ref=cache_entry_ref,
                    )
                )
            elif callable(async_checkpoint):
                result = await self._await_profiled_completion(
                    async_checkpoint(
                        state=state,
                        alias=alias,
                        node_id=node_id,
                        completed_nodes=completed_nodes,
                        workflow_id=workflow.workflow_id,
                        workflow_fingerprint=workflow_fingerprint,
                        cache_entry_ref=cache_entry_ref,
                    )
                )
            elif callable(sync_checkpoint):
                result = await self._await_profiled_completion(
                    run_blocking_async(
                        sync_checkpoint,
                        unbounded=True,
                        state=state,
                        alias=alias,
                        node_id=node_id,
                        completed_nodes=completed_nodes,
                        workflow_id=workflow.workflow_id,
                        workflow_fingerprint=workflow_fingerprint,
                        cache_entry_ref=cache_entry_ref,
                    )
                )
            else:
                raise CheckpointError("checkpoint_hook_missing_node_complete")
        self._guard_workflow_admission(operation="checkpoint", execution_state="unknown")
        self._workflow_publication_operation = None
        if result is not None:
            state = state.model_copy(
                update={"last_checkpoint_ref": result.checkpoint_ref},
            )
            if self._ctx.audit is not None:
                self._ctx.audit.append(
                    run_id=state.run_id,
                    actor="engine",
                    action="CHECKPOINT_CREATED",
                    artifact_refs=[result.checkpoint_ref],
                    metadata={
                        "sequence_number": result.sequence_number,
                        "alias": alias,
                    },
                )
            if self._provenance_dag is not None:
                try:
                    self._provenance_dag.record_checkpoint(
                        alias=alias,
                        checkpoint_ref=result.checkpoint_ref,
                        sequence_number=result.sequence_number,
                    )
                except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
                    _executor_degraded(
                        operation="record_checkpoint_provenance",
                        reason="provenance_record_failed",
                        exc=exc,
                        details={"alias": alias, "node_id": node_id},
                    )
        return state

    async def _persist_parallel_merge_conflict(
        self,
        *,
        workflow_id: str,
        tier_index: int,
        conflicts: list[MergeConflict],
        aliases: list[str],
    ) -> ArtifactRef | None:
        if not conflicts:
            return None
        payload = {
            "workflow_id": workflow_id,
            "tier_index": tier_index,
            "merge_conflict_policy": self._merge_conflict_policy.value,
            "aliases": sorted(aliases),
            "conflicts": [conflict.to_dict() for conflict in conflicts],
        }
        try:
            return await self._put_workflow_artifact(
                payload,
                ArtifactWriteOptions(
                    kind="scientist.parallel_merge_conflict",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.scientist.orchestration.engine.ParallelMergeConflict",
                        version="1.0",
                    ),
                ),
            )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            _executor_degraded(
                operation="persist_parallel_merge_conflict",
                reason="artifact_persist_failed",
                exc=exc,
                details={
                    "workflow_id": workflow_id,
                    "tier_index": tier_index,
                    "conflict_count": len(conflicts),
                },
            )
            return None

    def _guard_workflow_admission(self, *, operation: str, execution_state: str) -> None:
        """Refuse admission after the original owner deadline or cancellation.

        Native hooks/providers may suppress their awaited CancelledError. The
        invocation's original task baseline remains the owner predicate; a
        fresh per-operation baseline would silently reauthorize publication.
        """
        if (
            self._workflow_task is not None
            and self._workflow_task.cancelling() > self._workflow_cancelling
        ):
            raise asyncio.CancelledError(
                f"Workflow owner cancelled during {operation}; execution_state={execution_state}"
            )
        if self._workflow_deadline is not None and time.perf_counter() >= self._workflow_deadline:
            raise WorkflowTimeoutError(
                f"Workflow deadline expired during {operation}",
                code="workflow.timeout",
                details={"execution_state": execution_state, "publication_operation": operation},
            )

    async def _put_workflow_artifact(
        self,
        obj: object,
        opts: ArtifactWriteOptions,
        *,
        canon_spec: CanonSpec | None = None,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        """Bound immutable writes and fence executor-local ref admission.

        A synchronous backend already writing may finish after cancellation.
        Its immutable artifact survives independently; only an uncancelled,
        current workflow owner may consume its returned ref as a run input or
        output. Native async backends retain their own policy and are checked
        again even when they suppress cancellation.
        """
        owner = self._cache_seed_owner
        task = asyncio.current_task()
        cancelling = task.cancelling() if task is not None else 0
        self._guard_workflow_admission(operation=opts.kind, execution_state="not_admitted")
        try:
            remaining = self._remaining_deadline_seconds(self._workflow_deadline)
            pending = self._async_store.put_json(
                obj,
                opts,
                canon_spec=canon_spec,
                return_selected_profile=return_selected_profile,
            )
            if self._workflow_deadline is None:
                ref = await self._await_profiled_completion(pending)
            else:
                ref = await asyncio.wait_for(pending, timeout=remaining)
        except TimeoutError:
            # A backend's own on-time TimeoutError is not an owner expiry.
            self._guard_workflow_admission(operation=opts.kind, execution_state="unknown")
            raise
        if owner is not self._cache_seed_owner or (
            task is not None and task.cancelling() > cancelling
        ):
            raise asyncio.CancelledError("artifact publication owner cancelled or superseded")
        self._guard_workflow_admission(operation=opts.kind, execution_state="unknown")
        return ref

    async def _persist_workflow_spec(
        self,
        workflow: WorkflowSpec,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        tenant_context = await self._artifact_tenant_context(
            operation="workflow_spec_tenant_context"
        )
        return await self._put_workflow_artifact(
            workflow.model_dump(),
            ArtifactWriteOptions(
                kind=workflow.ARTIFACT_KIND,
                media_type=workflow.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=workflow.ARTIFACT_SCHEMA_NAME,
                    version=workflow.ARTIFACT_SCHEMA_VERSION,
                ),
                tenant_context=tenant_context,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=return_selected_profile,
        )

    async def _persist_state(
        self,
        state: ExperimentState,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        tenant_context = await self._artifact_tenant_context(
            operation="workflow_state_tenant_context"
        )
        return await self._put_workflow_artifact(
            state.model_dump(),
            ArtifactWriteOptions(
                kind="scientist.experiment_state",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.orchestration.engine.ExperimentState",
                    version=state.schema_version,
                ),
                tenant_context=tenant_context,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=return_selected_profile,
        )

    async def _persist_report(self, report: WorkflowReport) -> ArtifactRef:
        tenant_context = await self._artifact_tenant_context(
            operation="workflow_report_tenant_context"
        )
        return await self._put_workflow_artifact(
            report._validated_payload(),
            ArtifactWriteOptions(
                kind=report.ARTIFACT_KIND,
                media_type=report.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=report.ARTIFACT_SCHEMA_NAME,
                    version=report.ARTIFACT_SCHEMA_VERSION,
                ),
                tenant_context=tenant_context,
            ),
            return_selected_profile=True,
        )

    async def _artifact_tenant_context(
        self,
        *,
        operation: str,
    ) -> ArtifactTenantContextInfo | None:
        """Resolve this run's verified artifact owner without blocking the event loop."""
        return await self._await_profiled_completion(
            _run_checkpoint_blocking(
                self._ctx.run.artifact_tenant_context,
                publication_budget=self._checkpoint_publication_budget,
                operation=operation,
            )
        )
