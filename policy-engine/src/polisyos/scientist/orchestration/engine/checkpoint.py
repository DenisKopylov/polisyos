"""Checkpoint, locking, and resume primitives for Scientist workflow execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, TypeGuard, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.common.async_tools import run_blocking_async, run_coro_sync
from polisyos.common.logger import get_logger
from polisyos.core.artifacts import (
    AsyncArtifactStoreAdapter,
    AsyncFileSystemArtifactStore,
    CoreArtifactOwnerProfile,
    CoreOwnedModelRead,
    artifact_ref_for_manifest,
    ensure_async_artifact_store,
    load_core_json_artifact,
    validate_owned_core_model_json_artifact,
)
from polisyos.core.artifacts.backends.config import (
    ArtifactStoreConfig,
    build_artifact_store,
    infer_artifact_store_config,
)
from polisyos.core.artifacts.manifest import (
    ArtifactManifest,
    ArtifactRef,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.components import ComponentId
from polisyos.core.errors import ErrorCategory, PolicyOSError
from polisyos.core.security import (
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path
from polisyos.scientist.orchestration.engine.errors import WorkflowTimeoutError
from polisyos.scientist.orchestration.engine.state import ExperimentState

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore, AsyncArtifactStore
    from polisyos.core.resources import WorkResourceProfile
    from polisyos.scientist.orchestration.engine.budget_ledger import BudgetLedger
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
        FabricPort,
        FoundryPort,
        LexPort,
        ScholarPort,
    )
    from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

logger = get_logger(__name__)


CHECKPOINT_KIND = "scientist.checkpoint"
CHECKPOINT_SCHEMA_VERSION = "1.7"
_CHECKPOINT_BASE_MANIFEST_VERSION = "1.6"
_CHECKPOINT_BASE_ROLE = "checkpoint_base"
_MAX_CHECKPOINT_CHAIN_DEPTH = 100
_CHECKPOINT_CANON = CanonSpec(forbid_floats=False)
_CHECKPOINT_MEDIA_TYPE = "application/json"
_CHECKPOINT_SCHEMA_NAME = "polisyos.scientist.checkpoint.CheckpointArtifact"
_CHECKPOINT_OWNER_PROFILE = CoreArtifactOwnerProfile(
    kind=CHECKPOINT_KIND,
    media_type=_CHECKPOINT_MEDIA_TYPE,
    schema_variants=(
        SchemaInfo(name=_CHECKPOINT_SCHEMA_NAME, version="1.3"),
        SchemaInfo(name=_CHECKPOINT_SCHEMA_NAME, version="1.4"),
        SchemaInfo(name=_CHECKPOINT_SCHEMA_NAME, version=CHECKPOINT_SCHEMA_VERSION),
        SchemaInfo(name=_CHECKPOINT_SCHEMA_NAME, version=_CHECKPOINT_BASE_MANIFEST_VERSION),
    ),
    payload_schema_version_by_manifest="not_applicable",
)
COMPLETED_NODE_STATUS_CONTRACT: Literal["native_node_outcome_v1"] = "native_node_outcome_v1"
CHECKPOINT_HEAD_FILENAME = "checkpoint_head.json"
CHECKPOINT_HISTORY_FILENAME = "checkpoint_history.json"
RUN_LOCK_FILENAME = "run.lock"
_CHECKPOINT_PUBLISH_LOCK_FILENAME = ".checkpoint-publish.lock"
_CHECKPOINT_OWNER_GENERATION_FILENAME = ".checkpoint-owner.json"
_CHECKPOINT_ARCHIVE_DIRNAME = "checkpoint-history-archive"
_CHECKPOINT_HISTORY_LINK_DIRNAME = "checkpoint-history-links"
_CHECKPOINT_OP_KEY = "__checkpoint_op__"
_CHECKPOINT_OP_CHILDREN = "children"
_CHECKPOINT_OP_VALUE = "value"
_CHECKPOINT_OP_DELETE = "delete"
_CHECKPOINT_OP_PATCH = "patch"
_CHECKPOINT_OP_REPLACE = "replace"
_NO_DIFF = object()
_CHECKPOINT_OPERATION_ERRORS = (
    AttributeError,
    OSError,
    RuntimeError,
    TypeError,
    ValidationError,
    ValueError,
)

CheckpointPolicy = Literal["off", "strict", "best_effort"]
CheckpointResumeStrategy = Literal["require_cache_seed", "allow_replay"]
CheckpointSnapshotMode = Literal["full", "incremental"]


@dataclass(frozen=True)
class CheckpointPublicationBudget:
    """Invocation-local publication budget; it grants no artifact authority.

    The callbacks capture the original caller and ownership token. They must not
    resolve a later invocation's cancellation baseline or deadline.
    """

    deadline_monotonic: float | None
    owner_is_current: Callable[[], bool]
    caller_cancelled: Callable[[], bool]
    execution_budget_contract: Literal["admitted_workflow_budget_v1"] | None = None
    execution_deadline_at: datetime | None = None

    def require_active(self, operation: str, *, execution_state: str = "not_admitted") -> None:
        if not self.owner_is_current() or self.caller_cancelled():
            raise asyncio.CancelledError(
                f"checkpoint owner cancelled; execution_state={execution_state}; "
                f"publication_operation={operation}"
            )
        if self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic:
            raise WorkflowTimeoutError(
                "Workflow timeout during checkpoint publication",
                details={
                    "execution_state": execution_state,
                    "publication_operation": operation,
                },
            )

    def remaining_seconds(self, operation: str) -> float | None:
        self.require_active(operation)
        if self.deadline_monotonic is None:
            return None
        remaining = self.deadline_monotonic - time.monotonic()
        if remaining <= 0:
            self.require_active(operation)
        return remaining


_checkpoint_publication_budget: ContextVar[CheckpointPublicationBudget | None] = ContextVar(
    "checkpoint_publication_budget", default=None
)


@contextmanager
def _checkpoint_publication_scope(
    budget: CheckpointPublicationBudget | None,
) -> Iterator[None]:
    """Propagate through legacy delegating hooks without changing their kwargs."""
    if budget is None:
        yield
        return
    token = _checkpoint_publication_budget.set(budget)
    try:
        yield
    finally:
        _checkpoint_publication_budget.reset(token)


def _budget_with_store_policy(
    budget: CheckpointPublicationBudget,
    store: AsyncArtifactStore,
) -> CheckpointPublicationBudget:
    if not isinstance(store, (AsyncArtifactStoreAdapter, AsyncFileSystemArtifactStore)):
        return budget
    if store.unbounded and store.timeout_seconds is not None:
        raise ValueError("unbounded cannot be combined with a finite store timeout")
    if store.timeout_seconds is None:
        return budget
    store_deadline = time.monotonic() + store.timeout_seconds
    return CheckpointPublicationBudget(
        deadline_monotonic=(
            store_deadline
            if budget.deadline_monotonic is None
            else min(budget.deadline_monotonic, store_deadline)
        ),
        owner_is_current=budget.owner_is_current,
        caller_cancelled=budget.caller_cancelled,
        execution_budget_contract=budget.execution_budget_contract,
        execution_deadline_at=budget.execution_deadline_at,
    )


async def _run_checkpoint_blocking[T](
    func: Callable[..., T],
    /,
    *args: Any,
    publication_budget: CheckpointPublicationBudget | None,
    operation: str,
    **kwargs: Any,
) -> T:
    if publication_budget is None:
        return cast("T", await run_blocking_async(func, *args, **kwargs))
    remaining = publication_budget.remaining_seconds(operation)
    admission_lock = Lock()
    worker_entered = False
    wait_cancelled = False

    def admitted_call() -> T:
        nonlocal worker_entered
        # A queued worker cannot enter after its original caller has expired.
        with admission_lock:
            if wait_cancelled:
                raise asyncio.CancelledError(
                    f"checkpoint wait cancelled; execution_state=not_admitted; "
                    f"publication_operation={operation}"
                )
            publication_budget.require_active(operation)
            worker_entered = True
        return func(*args, **kwargs)

    try:
        result = await run_blocking_async(
            admitted_call,
            timeout_seconds=remaining,
            unbounded=remaining is None,
        )
    except asyncio.CancelledError as exc:
        # Close admission before reporting a queued cancellation. An admitted
        # synchronous operation can still complete physically after this wait.
        with admission_lock:
            wait_cancelled = True
            execution_state = "unknown" if worker_entered else "not_admitted"
        raise asyncio.CancelledError(
            f"checkpoint wait cancelled; execution_state={execution_state}; "
            f"publication_operation={operation}"
        ) from exc
    except TimeoutError:
        # Keep an on-time backend TimeoutError distinct from owner expiry.
        publication_budget.require_active(operation, execution_state="unknown")
        raise
    publication_budget.require_active(operation, execution_state="unknown")
    return result


class CheckpointRegistry(Protocol):
    """Minimal registry contract needed by checkpoint resume flows."""

    def get(self, node_id: ComponentId | str) -> Any: ...


@dataclass(frozen=True)
class CheckpointResumeRequest:
    """Typed resume parameters for checkpoint recovery."""

    run_id: str
    workflow: WorkflowSpec | None = None
    registry: CheckpointRegistry | None = None
    registry_bundle_ref: ArtifactRef | None = None
    checkpoint_policy: CheckpointPolicy = "strict"
    resume_strategy: CheckpointResumeStrategy = "require_cache_seed"
    force_lock: bool = False
    run_dir: Path | None = None
    workflow_ref: ArtifactRef | None = None
    require_reconciled_attempts: bool = False
    expected_control_job_id: str | None = None
    continuation_ledger: BudgetLedger | None = None
    resource_profile: WorkResourceProfile | None = None
    reservation_dir: Path | None = None
    resource_execution_timeout_s: float | None = None
    resource_deadline_ns: int | None = None
    foundry: FoundryPort | None = None
    fabric: FabricPort | None = None
    scholar: ScholarPort | None = None
    lex: LexPort | None = None


class CheckpointError(PolicyOSError):
    """Base class for checkpoint/resume errors."""

    default_stage = "scientist.checkpoint"
    default_category = ErrorCategory.FATAL


class CheckpointNotFoundError(CheckpointError):
    """No checkpoint exists for a run_id."""

    default_category = ErrorCategory.TRANSIENT


class CheckpointCorruptedError(CheckpointError):
    """Checkpoint payload failed integrity or validation checks."""

    default_category = ErrorCategory.FATAL


class WorkflowMismatchError(CheckpointError):
    """Current workflow is incompatible with checkpoint metadata."""

    default_category = ErrorCategory.VALIDATION


class RunLockError(CheckpointError):
    """Run lock acquisition/release failed."""

    default_category = ErrorCategory.TRANSIENT


class CheckpointSchemaError(CheckpointCorruptedError):
    """Checkpoint schema version is incompatible with current engine."""


class CheckpointMetadataConflictError(CheckpointCorruptedError):
    """Local checkpoint metadata files disagree on the latest committed state."""


class CheckpointScopeMismatchError(CheckpointError):
    """Checkpoint scope does not match the active protected execution scope."""

    default_category = ErrorCategory.VALIDATION


class CheckpointResourceExecutionBinding(BaseModel):
    """Durable identity of the resource scope authorized for a workflow run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    registry_identity: str = Field(min_length=1)
    absolute_deadline_ns: int = Field(gt=0, strict=True)


def _checkpoint_resource_execution_binding(
    resource_profile: WorkResourceProfile,
    reservation_dir: Path | None,
    resource_deadline_ns: int | None,
) -> CheckpointResourceExecutionBinding:
    """Bind a resource profile to the selected durable registry and deadline."""
    from polisyos.core.resources import WorkResourceProfile

    if not isinstance(resource_profile, WorkResourceProfile):
        raise CheckpointError("checkpoint_resource_profile_not_established")
    if type(resource_deadline_ns) is not int or resource_deadline_ns <= 0:
        raise CheckpointError("checkpoint_resource_deadline_not_established")
    profile_payload = resource_profile.model_dump(mode="json", by_alias=True, exclude_none=False)
    profile_sha256 = hashlib.sha256(
        to_canonical_bytes(profile_payload, _CHECKPOINT_CANON)
    ).hexdigest()
    selected_registry: Path
    if reservation_dir is not None:
        selected_registry = Path(reservation_dir)
    else:
        default_registry = os.environ.get("POLISYOS_RESOURCE_RESERVATION_DIR")
        selected_registry = (
            Path(default_registry)
            if default_registry
            else Path(tempfile.gettempdir()) / f"polisyos-resource-reservations-{os.getuid()}"
        )
    try:
        registry_identity = str(selected_registry.expanduser().resolve(strict=False))
    except (OSError, RuntimeError) as exc:
        raise CheckpointError("checkpoint_resource_registry_identity_not_established") from exc
    return CheckpointResourceExecutionBinding(
        profile_sha256=profile_sha256,
        registry_identity=registry_identity,
        absolute_deadline_ns=resource_deadline_ns,
    )


class CheckpointStatusNotEstablishedError(CheckpointError):
    """A historical completed-node list has no evidence that each node was ok."""

    default_category = ErrorCategory.VALIDATION


def _active_checkpoint_scope() -> tuple[str | None, str | None]:
    """Resolve tenant/cell scope from the active authenticated execution context."""

    access_scope = get_current_access_scope_or_none()
    tenant_id = get_current_tenant_id_or_none()
    cell_id = get_current_cell_id()
    if access_scope is not None:
        if tenant_id is not None and tenant_id != access_scope.tenant_id:
            raise CheckpointScopeMismatchError("active checkpoint tenant scope mismatch")
        if (
            cell_id is not None
            and access_scope.cell_id is not None
            and cell_id != access_scope.cell_id
        ):
            raise CheckpointScopeMismatchError("active checkpoint cell scope mismatch")
        tenant_id = tenant_id or access_scope.tenant_id
        cell_id = cell_id if cell_id is not None else access_scope.cell_id
    return tenant_id, cell_id


def _reconcile_checkpoint_scope(
    tenant_id: str | None,
    cell_id: str | None,
    *,
    capture_active_when_unset: bool,
    operation: str,
) -> tuple[str | None, str | None]:
    """Bind a claimed checkpoint scope to the ambient execution scope."""

    if cell_id is not None and tenant_id is None:
        raise CheckpointScopeMismatchError(f"{operation} scope mismatch")
    active_scope = _active_checkpoint_scope()
    claimed_scope = (tenant_id, cell_id)
    if capture_active_when_unset and claimed_scope == (None, None):
        return active_scope
    if claimed_scope != active_scope:
        raise CheckpointScopeMismatchError(f"{operation} scope mismatch")
    return active_scope


class CheckpointMetadata(BaseModel):
    """Replay metadata recorded after a node commits a recoverable workflow transition."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(CHECKPOINT_SCHEMA_VERSION, pattern=r"^\d+\.\d+$")
    run_id: str
    tenant_id: str | None = Field(default=None, min_length=1)
    cell_id: str | None = Field(default=None, min_length=1)
    sequence_number: int = Field(ge=0)
    completed_node_alias: str
    completed_node_id: str
    completed_nodes: list[str] = Field(default_factory=list)
    completed_node_status_contract: Literal["native_node_outcome_v1"] | None = None
    execution_budget_contract: Literal["admitted_workflow_budget_v1"] | None = None
    execution_deadline_at: datetime | None = None
    resource_execution_binding: CheckpointResourceExecutionBinding | None = None
    workflow_id: str
    workflow_fingerprint: str = Field(min_length=64, max_length=64)
    # The current fingerprint may describe a pruned residual workflow after a
    # resume. Keep the original functional workflow identity separately so a
    # second resume validates the caller against the same source workflow.
    origin_workflow_fingerprint: str | None = Field(
        default=None,
        min_length=64,
        max_length=64,
    )
    fsm_phase: str
    cache_entry_refs: list[ArtifactRef] = Field(default_factory=list)
    selected_input_refs: dict[str, ArtifactRef] | None = None
    state_input_refs: dict[str, ArtifactRef] | None = None
    snapshot_mode: CheckpointSnapshotMode = "full"
    changed_paths: list[str] = Field(default_factory=list)
    chain_depth: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    writer_pid: int = Field(default_factory=os.getpid, ge=1)
    writer_hostname: str = Field(default_factory=socket.gethostname)
    trace_id: str | None = None
    span_id: str | None = None
    research_dag_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _validate_tenant_cell_scope(self) -> Self:
        if self.cell_id is not None and self.tenant_id is None:
            raise ValueError("checkpoint cell_id requires tenant_id")
        if self.execution_deadline_at is not None:
            if self.execution_budget_contract is None:
                raise ValueError("checkpoint execution deadline requires budget contract")
            if (
                self.execution_deadline_at.tzinfo is None
                or self.execution_deadline_at.utcoffset() is None
            ):
                raise ValueError("checkpoint execution deadline must be timezone-aware")
            if self.execution_deadline_at.utcoffset() != timedelta(0):
                raise ValueError("checkpoint execution deadline must be UTC")
        version = tuple(int(part) for part in self.schema_version.split("."))
        if version < (1, 4) and self.execution_budget_contract is not None:
            raise ValueError("legacy checkpoint cannot establish execution budget")
        if version < (1, 7) and self.resource_execution_binding is not None:
            raise ValueError("checkpoint resource binding requires schema 1.7 or newer")
        if version >= (1, 5) and (
            self.selected_input_refs is None or self.state_input_refs is None
        ):
            raise ValueError("current checkpoint requires selected and state input refs")
        return self


def _validate_checkpoint_scope(
    metadata: CheckpointMetadata,
    *,
    expected_scope: tuple[str | None, str | None],
    chain_member: bool = False,
) -> None:
    actual_scope = (metadata.tenant_id, metadata.cell_id)
    if actual_scope == expected_scope:
        return
    if chain_member:
        raise CheckpointCorruptedError("checkpoint chain scope mismatch")
    raise CheckpointScopeMismatchError("checkpoint scope mismatch")


class CheckpointArtifact(BaseModel):
    """Checkpoint artifact public type."""

    model_config = ConfigDict(extra="forbid")

    metadata: CheckpointMetadata
    state: dict[str, Any] | None = None
    base_checkpoint_ref: ArtifactRef | None = None
    state_delta: dict[str, Any] | None = None


def checkpoint_research_dag_status(research_dag_ref: ArtifactRef | str | None) -> str:
    """Return checkpoint rendering status for runs created before Phase 1.2."""

    return "available" if research_dag_ref is not None else "legacy_missing"


class CheckpointHead(BaseModel):
    """Checkpoint head public type."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    checkpoint_ref: ArtifactRef
    sequence_number: int = Field(ge=0)
    node_alias: str
    snapshot_mode: CheckpointSnapshotMode = "full"
    base_checkpoint_ref: ArtifactRef | None = None
    chain_depth: int = Field(default=0, ge=0)
    writer_pid: int = Field(ge=1)
    writer_hostname: str
    updated_at: datetime
    history_tip_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    history_count: int | None = Field(default=None, ge=1)
    history_start_sequence: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_history_binding(self) -> Self:
        fields = (self.history_tip_sha256, self.history_count, self.history_start_sequence)
        if any(value is not None for value in fields) and any(value is None for value in fields):
            raise ValueError("checkpoint history binding is incomplete")
        if (
            self.history_start_sequence is not None
            and self.history_start_sequence > self.sequence_number
        ):
            raise ValueError("checkpoint history begins after the head")
        return self


class CheckpointHistoryEntry(BaseModel):
    """One retained checkpoint pointer kept for local GC and diagnostics."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    checkpoint_ref: ArtifactRef
    sequence_number: int = Field(ge=0)
    node_alias: str
    snapshot_mode: CheckpointSnapshotMode = "full"
    base_checkpoint_ref: ArtifactRef | None = None
    chain_depth: int = Field(default=0, ge=0)
    writer_pid: int = Field(ge=1)
    writer_hostname: str
    updated_at: datetime


class CheckpointHistory(BaseModel):
    """Serializable history of local checkpoint heads."""

    model_config = ConfigDict(extra="forbid")

    entries: list[CheckpointHistoryEntry] = Field(default_factory=list)


class _CheckpointHistoryLink(BaseModel):
    """One immutable history link selected by the published checkpoint head."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.checkpoint.history-link.v1"]
    run_id: str
    sequence_number: int = Field(ge=0)
    history_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    previous_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    count: int = Field(ge=1)
    start_sequence: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_shape(self) -> Self:
        if (self.count == 1) != (self.previous_digest is None):
            raise ValueError("checkpoint history link predecessor is inconsistent")
        if self.start_sequence > self.sequence_number:
            raise ValueError("checkpoint history link starts after its sequence")
        return self


@dataclass(frozen=True)
class CheckpointWriteResult:
    """Summary of a checkpoint write, including the persisted artifact ref and latency."""

    checkpoint_ref: ArtifactRef
    sequence_number: int
    duration_ms: int
    snapshot_mode: CheckpointSnapshotMode
    base_checkpoint_ref: ArtifactRef | None = None
    chain_depth: int = 0
    changed_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class CreatedCheckpoint:
    """Detailed checkpoint write result used internally by checkpoint hooks."""

    checkpoint_ref: ArtifactRef
    duration_ms: int
    snapshot_mode: CheckpointSnapshotMode
    base_checkpoint_ref: ArtifactRef | None
    chain_depth: int
    changed_paths: tuple[str, ...]


class CheckpointHook(Protocol):
    """Checkpoint hook public type."""

    def mark_completed_node_status_established(
        self,
        *,
        prior_completed_nodes: list[str],
    ) -> None: ...

    def mark_completed_node_status_unestablished(self) -> None: ...

    def on_node_complete(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
    ) -> CheckpointWriteResult | None: ...

    def on_tier_complete(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> CheckpointWriteResult | None: ...


class AsyncCheckpointHook(Protocol):
    """Async checkpoint hook contract for non-blocking executor integrations."""

    async def on_node_complete_async(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
    ) -> CheckpointWriteResult | None: ...

    async def on_tier_complete_async(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> CheckpointWriteResult | None: ...


class BudgetedAsyncCheckpointHook(Protocol):
    """Additive opt-in; existing fixed-signature hook protocols remain valid."""

    async def on_node_complete_with_budget_async(
        self,
        *,
        publication_budget: CheckpointPublicationBudget,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
    ) -> CheckpointWriteResult | None: ...

    async def on_tier_complete_with_budget_async(
        self,
        *,
        publication_budget: CheckpointPublicationBudget,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> CheckpointWriteResult | None: ...


@contextmanager
def _checkpoint_publication_lock(
    run_dir: Path, *, budget: CheckpointPublicationBudget | None = None
) -> Iterator[None]:
    """Serialize generation changes with head and history publication."""
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover
        raise RunLockError("fcntl is unavailable on this platform") from exc

    run_dir.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(run_dir / _CHECKPOINT_PUBLISH_LOCK_FILENAME), flags, 0o600)
    try:
        while True:
            if budget is not None:
                budget.require_active("checkpoint_publication_lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def _checkpoint_owner_admission(
    run_dir: Path,
    *,
    run_id: str | None,
    generation: str | None,
    budget: CheckpointPublicationBudget | None,
) -> Iterator[None]:
    """Require the selected generation and its still-held OS run lock."""
    if generation is not None and not run_id:
        raise RunLockError("checkpoint owner run_id is missing")
    with _checkpoint_publication_lock(run_dir, budget=budget):
        owner_path = run_dir / _CHECKPOINT_OWNER_GENERATION_FILENAME
        if generation is None:
            lock_path = run_dir / RUN_LOCK_FILENAME
            if (
                owner_path.exists()
                or owner_path.is_symlink()
                or lock_path.exists()
                or lock_path.is_symlink()
            ):
                raise RunLockError("checkpoint owner generation is required")
            if budget is not None:
                budget.require_active("checkpoint_owner_admission")
            yield
            return
        if generation is not None:
            if owner_path.is_symlink():
                raise RunLockError("checkpoint owner generation is a symlink")
            try:
                owner = json.loads(owner_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RunLockError("checkpoint owner generation is unavailable") from exc
            if owner != {"generation": generation, "run_id": run_id}:
                raise RunLockError("checkpoint owner generation is stale")

        import fcntl

        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(run_dir / RUN_LOCK_FILENAME), flags)
        except FileNotFoundError:
            raise RunLockError("checkpoint owner run lock is unavailable") from None
        except OSError as exc:
            raise RunLockError("checkpoint owner run lock is unavailable") from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
                raise RunLockError("checkpoint owner run lock is not held")
        finally:
            os.close(fd)
        if budget is not None:
            budget.require_active("checkpoint_owner_admission")
        yield


@dataclass
class RunLockHandle:
    """Run lock handle public type."""

    run_id: str
    path: Path
    fd: int
    metadata: dict[str, Any]
    generation: str

    def release(self) -> None:
        try:
            import fcntl
        except ImportError as exc:  # pragma: no cover
            raise RunLockError("fcntl is unavailable on this platform") from exc

        with _checkpoint_publication_lock(self.path.parent):
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)


class CheckpointGCPolicy(BaseModel):
    """Garbage-collection policy for old checkpoints."""

    model_config = ConfigDict(extra="forbid")

    max_checkpoints: int = Field(default=10, ge=1)
    max_age_hours: float = Field(default=72.0, ge=1.0, allow_inf_nan=False)
    max_incremental_chain: int = Field(default=6, ge=1, le=_MAX_CHECKPOINT_CHAIN_DEPTH)


class CheckpointStore(Protocol):
    """Abstraction for checkpoint head persistence (local or distributed)."""

    def write_head(self, run_id: str, head: CheckpointHead) -> None: ...
    def read_head(self, run_id: str) -> CheckpointHead | None: ...


class FileSystemCheckpointStore:
    """Default :class:`CheckpointStore` backed by local filesystem."""

    def __init__(self, run_dir: Path, *, owner_generation: str | None = None) -> None:
        self._run_dir = run_dir
        self._owner_generation = owner_generation

    def write_head(self, run_id: str, head: CheckpointHead) -> None:
        if run_id != head.run_id:
            raise CheckpointMetadataConflictError("checkpoint store run_id does not match head")
        if head.history_tip_sha256 is not None:
            # This store can replay an existing bound head. Importing an
            # unrelated history requires an independently selected transfer,
            # not silently replacing the binding with a fresh one.
            current = load_checkpoint_head(self._run_dir)
            if current != head:
                raise CheckpointMetadataConflictError("checkpoint history binding is not selected")
        update_checkpoint_head(
            self._run_dir,
            run_id=head.run_id,
            checkpoint_ref=head.checkpoint_ref,
            sequence_number=head.sequence_number,
            node_alias=head.node_alias,
            snapshot_mode=head.snapshot_mode,
            base_checkpoint_ref=head.base_checkpoint_ref,
            chain_depth=head.chain_depth,
            writer_pid=head.writer_pid,
            writer_hostname=head.writer_hostname,
            owner_generation=self._owner_generation,
        )

    def read_head(self, run_id: str) -> CheckpointHead | None:
        return load_checkpoint_head(self._run_dir)


def _validate_checkpoint_schema(
    checkpoint_version: str,
    current_version: str,
) -> None:
    """Validate that *checkpoint_version* is compatible with *current_version*."""
    try:
        cp_major, cp_minor = (int(p) for p in checkpoint_version.split("."))
        cur_major, cur_minor = (int(p) for p in current_version.split("."))
    except (ValueError, TypeError) as exc:
        raise CheckpointSchemaError(
            f"Invalid schema version format: checkpoint={checkpoint_version}, "
            f"current={current_version}",
        ) from exc

    if cp_major != cur_major:
        raise CheckpointSchemaError(
            f"Checkpoint schema {checkpoint_version} incompatible with current "
            f"{current_version} (major version mismatch)",
        )
    if cp_minor > cur_minor:
        logger.warning(
            "Checkpoint schema %s is newer than current %s; proceeding with best-effort",
            checkpoint_version,
            current_version,
        )


def _replace_op(value: Any) -> dict[str, Any]:
    return {
        _CHECKPOINT_OP_KEY: _CHECKPOINT_OP_REPLACE,
        _CHECKPOINT_OP_VALUE: deepcopy(value),
    }


def _delete_op() -> dict[str, str]:
    return {_CHECKPOINT_OP_KEY: _CHECKPOINT_OP_DELETE}


def _patch_op(children: dict[str, Any]) -> dict[str, Any]:
    return {
        _CHECKPOINT_OP_KEY: _CHECKPOINT_OP_PATCH,
        _CHECKPOINT_OP_CHILDREN: children,
    }


def _is_checkpoint_op(value: Any, kind: str) -> bool:
    return isinstance(value, dict) and value.get(_CHECKPOINT_OP_KEY) == kind


def _build_state_delta(
    previous: Any, current: Any
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    delta, changed_paths = _diff_checkpoint_value(previous, current, path="")
    if delta is _NO_DIFF:
        return None, ()
    if not isinstance(delta, dict):
        raise CheckpointCorruptedError("checkpoint diff root must be a structured op")
    return delta, tuple(changed_paths)


def _diff_checkpoint_value(previous: Any, current: Any, *, path: str) -> tuple[Any, list[str]]:
    if isinstance(previous, dict) and isinstance(current, dict):
        children: dict[str, Any] = {}
        changed_paths: list[str] = []
        for key in sorted(set(previous) | set(current)):
            child_path = f"{path}.{key}" if path else str(key)
            if key not in current:
                children[key] = _delete_op()
                changed_paths.append(child_path)
                continue
            if key not in previous:
                children[key] = _replace_op(current[key])
                changed_paths.append(child_path)
                continue
            child_delta, child_changed = _diff_checkpoint_value(
                previous[key], current[key], path=child_path
            )
            if child_delta is _NO_DIFF:
                continue
            children[key] = child_delta
            changed_paths.extend(child_changed)
        if not children:
            return _NO_DIFF, []
        return _patch_op(children), changed_paths

    if previous == current:
        return _NO_DIFF, []
    return _replace_op(current), [path or "$"]


def _apply_state_delta(base: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    result = _apply_checkpoint_op(base, delta, root=True)
    if not _is_string_keyed_dict(result):
        raise CheckpointCorruptedError("checkpoint delta root state must be a string-keyed dict")
    return result


def _is_string_keyed_dict(value: object) -> TypeGuard[dict[str, Any]]:
    """Validate the JSON object shape required for persisted checkpoint state."""
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def _apply_checkpoint_op(value: Any, op: dict[str, Any], *, root: bool = False) -> Any:
    if _is_checkpoint_op(op, _CHECKPOINT_OP_REPLACE):
        return deepcopy(op.get(_CHECKPOINT_OP_VALUE))
    if _is_checkpoint_op(op, _CHECKPOINT_OP_DELETE):
        if root:
            raise CheckpointCorruptedError("checkpoint delta cannot delete the root state")
        return _NO_DIFF
    if not _is_checkpoint_op(op, _CHECKPOINT_OP_PATCH):
        raise CheckpointCorruptedError("checkpoint delta contains an unknown op")
    if not isinstance(value, dict):
        raise CheckpointCorruptedError("checkpoint patch expected dict base state")
    children = op.get(_CHECKPOINT_OP_CHILDREN)
    if not isinstance(children, dict):
        raise CheckpointCorruptedError("checkpoint patch op is missing children")
    patched = deepcopy(value)
    for key, child_op in children.items():
        if not isinstance(child_op, dict):
            raise CheckpointCorruptedError("checkpoint child op must be a dict")
        if _is_checkpoint_op(child_op, _CHECKPOINT_OP_DELETE):
            patched.pop(key, None)
            continue
        current_child = patched.get(key)
        if _is_checkpoint_op(child_op, _CHECKPOINT_OP_PATCH) and (
            key not in patched or not isinstance(current_child, dict)
        ):
            raise CheckpointCorruptedError(f"checkpoint patch expected existing dict at {key!r}")
        new_value = _apply_checkpoint_op(current_child, child_op)
        if new_value is _NO_DIFF:
            patched.pop(key, None)
        else:
            patched[key] = new_value
    return patched


def gc_checkpoints(
    run_dir: Path,
    *,
    policy: CheckpointGCPolicy,
    current_head_ref: ArtifactRef | None = None,
    budget: CheckpointPublicationBudget | None = None,
    run_id: str | None = None,
    owner_generation: str | None = None,
) -> int:
    """Archive and trim the active history, returning the number trimmed.

    A run that has used a run lock requires the current owner generation.
    """
    with _checkpoint_owner_admission(
        run_dir, run_id=run_id, generation=owner_generation, budget=budget
    ):
        return _gc_checkpoints_admitted(
            run_dir, policy=policy, current_head_ref=current_head_ref, budget=budget
        )


def _gc_checkpoints_admitted(
    run_dir: Path,
    *,
    policy: CheckpointGCPolicy,
    current_head_ref: ArtifactRef | None,
    budget: CheckpointPublicationBudget | None,
) -> int:
    if budget is not None:
        budget.require_active("checkpoint_gc")
    history = load_checkpoint_history(run_dir)
    if history is None or not history.entries:
        return 0

    try:
        cutoff = datetime.now(UTC) - timedelta(hours=float(policy.max_age_hours))
    except OverflowError:
        # A finite retention horizon older than representable datetimes keeps
        # every representable entry; it is not an error or a shorter horizon.
        cutoff = datetime.min.replace(tzinfo=UTC)
    keep_ref_id = str(current_head_ref.artifact_id) if current_head_ref is not None else None

    entry_by_ref = {str(entry.checkpoint_ref.artifact_id): entry for entry in history.entries}

    retained: list[CheckpointHistoryEntry] = []
    retained_non_head = 0
    for entry in sorted(
        history.entries,
        key=lambda item: (item.updated_at, item.sequence_number),
        reverse=True,
    ):
        entry_ref_id = str(entry.checkpoint_ref.artifact_id)
        must_keep = keep_ref_id is not None and entry_ref_id == keep_ref_id
        within_age = entry.updated_at >= cutoff
        within_count = retained_non_head < policy.max_checkpoints
        if must_keep or (within_age and within_count):
            retained.append(entry)
            if not must_keep:
                retained_non_head += 1

    retained_ids = {str(entry.checkpoint_ref.artifact_id) for entry in retained}
    pending_ids = list(retained_ids)
    while pending_ids:
        current_id = pending_ids.pop()
        current_entry = entry_by_ref.get(current_id)
        if current_entry is None or current_entry.base_checkpoint_ref is None:
            continue
        base_id = str(current_entry.base_checkpoint_ref.artifact_id)
        if base_id in retained_ids:
            continue
        base_entry = entry_by_ref.get(base_id)
        if base_entry is None:
            continue
        retained.append(base_entry)
        retained_ids.add(base_id)
        pending_ids.append(base_id)

    retained.sort(key=lambda item: (item.updated_at, item.sequence_number))
    removed = len(history.entries) - len(retained)
    if removed <= 0:
        return 0
    # Archive the complete pre-compaction view. Repeated references can carry
    # distinct history metadata, and selecting only by artifact ID would
    # otherwise discard an older entry sharing a retained reference.
    _archive_checkpoint_history(run_dir, history.entries, budget=budget)
    _write_checkpoint_history_admitted(
        run_dir,
        CheckpointHistory(entries=retained),
        budget=budget,
    )
    return removed


class CASCheckpointHook:
    """Persist checkpoints after successful node completion.

    ``unbounded_io`` is for an owner that supplies an independent operation
    deadline and joins entered I/O before releasing its run lock. The default
    preserves the existing adapter timeout for other callers.
    """

    def __init__(
        self,
        *,
        store: ArtifactStore,
        run_dir: Path,
        store_config: ArtifactStoreConfig | None = None,
        sequence_start: int = 0,
        checkpoint_policy: CheckpointPolicy = "strict",
        tenant_id: str | None = None,
        cell_id: str | None = None,
        initial_cache_entry_refs: list[ArtifactRef] | None = None,
        initial_selected_input_refs: dict[str, ArtifactRef] | None = None,
        initial_completed_nodes: list[str] | None = None,
        initial_completed_node_status_contract: Literal["native_node_outcome_v1"] | None = None,
        initial_status_contract_established: bool = True,
        gc_policy: CheckpointGCPolicy | None = None,
        checkpoint_store: CheckpointStore | None = None,
        initial_checkpoint_ref: ArtifactRef | None = None,
        initial_state: dict[str, Any] | None = None,
        initial_chain_depth: int = 0,
        initial_origin_workflow_fingerprint: str | None = None,
        initial_execution_budget_contract: Literal["admitted_workflow_budget_v1"] | None = None,
        initial_execution_deadline_at: datetime | None = None,
        initial_resource_execution_binding: CheckpointResourceExecutionBinding | None = None,
        run_lock_generation: str | None = None,
        unbounded_io: bool = False,
    ) -> None:
        if type(unbounded_io) is not bool:
            raise TypeError("unbounded_io must be a boolean")
        if run_lock_generation is not None and (
            not isinstance(run_lock_generation, str)
            or len(run_lock_generation) != 32
            or any(char not in "0123456789abcdef" for char in run_lock_generation)
        ):
            raise CheckpointCorruptedError("checkpoint owner generation is invalid")
        self._store = store
        self._store_config = store_config or infer_artifact_store_config(store)
        self._async_store = ensure_async_artifact_store(store, unbounded=unbounded_io)
        self._run_dir = run_dir
        self._sequence = sequence_start
        self._policy = normalize_checkpoint_policy(checkpoint_policy)
        self._tenant_id, self._cell_id = _reconcile_checkpoint_scope(
            tenant_id,
            cell_id,
            capture_active_when_unset=True,
            operation="checkpoint hook",
        )
        self._cache_entry_refs: list[ArtifactRef] = list(initial_cache_entry_refs or [])
        self._selected_input_refs = (
            None if initial_selected_input_refs is None else deepcopy(initial_selected_input_refs)
        )
        self._completed_nodes: list[str] = _dedupe_aliases(initial_completed_nodes or [])
        self._completed_node_status_contract: Literal["native_node_outcome_v1"] | None = None
        if initial_status_contract_established:
            self._completed_node_status_contract = (
                initial_completed_node_status_contract
                if initial_completed_node_status_contract == COMPLETED_NODE_STATUS_CONTRACT
                else (COMPLETED_NODE_STATUS_CONTRACT if not self._completed_nodes else None)
            )
        self._gc_policy = gc_policy or CheckpointGCPolicy()
        self._checkpoint_store = checkpoint_store
        self._previous_checkpoint_ref = initial_checkpoint_ref
        self._previous_state = deepcopy(initial_state) if initial_state is not None else None
        self._previous_chain_depth = max(0, int(initial_chain_depth))
        self._origin_workflow_fingerprint = initial_origin_workflow_fingerprint
        self._execution_budget_contract = initial_execution_budget_contract
        self._execution_deadline_at = initial_execution_deadline_at
        self._resource_execution_binding = initial_resource_execution_binding
        self._run_lock_generation = run_lock_generation

    def bind_resource_execution(
        self,
        resource_profile: WorkResourceProfile,
        reservation_dir: Path | None,
        resource_deadline_ns: int | None,
    ) -> None:
        """Bind this checkpoint writer to the selected durable resource scope."""
        selected = _checkpoint_resource_execution_binding(
            resource_profile, reservation_dir, resource_deadline_ns
        )
        if (
            self._resource_execution_binding is not None
            and self._resource_execution_binding != selected
        ):
            raise CheckpointError("checkpoint_resource_binding_mismatch")
        self._resource_execution_binding = selected

    def _admit_execution_budget(self, budget: CheckpointPublicationBudget | None) -> None:
        """Capture only the originating workflow budget, never a store timeout."""
        if self._previous_checkpoint_ref is None and budget is not None:
            self._execution_budget_contract = budget.execution_budget_contract
            self._execution_deadline_at = budget.execution_deadline_at

    def _pin_selected_input_refs(self, state: ExperimentState) -> None:
        """Capture the workflow input basis once, before its first checkpoint."""
        if self._selected_input_refs is None:
            current_state = state.model_dump(mode="python", by_alias=True, exclude_none=False)
            self._selected_input_refs = deepcopy(_selected_input_refs_from_state(current_state))

    def _append_cache_entry_refs(self, refs: list[ArtifactRef | None]) -> None:
        """Retain every cache entry reference represented by one commit."""
        self._cache_entry_refs.extend(
            ref for ref in refs if ref is not None and ref.kind == "scientist.node_cache_entry"
        )

    def _write_checkpoint(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef | None],
        sequence_advance: int,
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> CheckpointWriteResult:
        """Create one durable checkpoint for a node or an atomically merged tier."""
        self._pin_selected_input_refs(state)
        self._append_cache_entry_refs(cache_entry_refs)
        sequence_number = self._sequence + max(0, sequence_advance - 1)
        current_state = state.model_dump(mode="python", by_alias=True, exclude_none=False)
        merged_completed_nodes = _dedupe_aliases([*self._completed_nodes, *completed_nodes])
        origin_workflow_fingerprint = self._origin_workflow_fingerprint or workflow_fingerprint
        self._origin_workflow_fingerprint = origin_workflow_fingerprint
        self._admit_execution_budget(publication_budget)
        if publication_budget is not None:
            publication_budget.require_active("checkpoint_artifact")
        created = create_checkpoint(
            self._store,
            run_id=state.run_id,
            state=current_state,
            sequence_number=sequence_number,
            completed_node_alias=alias,
            completed_node_id=node_id,
            completed_nodes=merged_completed_nodes,
            completed_node_status_contract=self._completed_node_status_contract,
            workflow_id=workflow_id,
            workflow_fingerprint=workflow_fingerprint,
            origin_workflow_fingerprint=origin_workflow_fingerprint,
            fsm_phase=str(state.params.get("phase", "UNKNOWN")),
            cache_entry_refs=list(self._cache_entry_refs),
            selected_input_refs=self._selected_input_refs,
            tenant_id=self._tenant_id,
            cell_id=self._cell_id,
            previous_state=self._previous_state,
            previous_checkpoint_ref=self._previous_checkpoint_ref,
            previous_chain_depth=self._previous_chain_depth,
            max_incremental_chain=self._gc_policy.max_incremental_chain,
            execution_budget_contract=self._execution_budget_contract,
            execution_deadline_at=self._execution_deadline_at,
            resource_execution_binding=self._resource_execution_binding,
        )
        update_checkpoint_head(
            self._run_dir,
            run_id=state.run_id,
            checkpoint_ref=created.checkpoint_ref,
            sequence_number=sequence_number,
            node_alias=alias,
            snapshot_mode=created.snapshot_mode,
            base_checkpoint_ref=created.base_checkpoint_ref,
            chain_depth=created.chain_depth,
            writer_pid=os.getpid(),
            writer_hostname=socket.gethostname(),
            budget=publication_budget,
            owner_generation=self._run_lock_generation,
        )
        if publication_budget is not None:
            publication_budget.require_active("checkpoint_head", execution_state="unknown")
        self._previous_checkpoint_ref = created.checkpoint_ref
        self._previous_state = deepcopy(current_state)
        self._previous_chain_depth = created.chain_depth
        self._completed_nodes = list(merged_completed_nodes)
        self._sequence = sequence_number + 1
        return CheckpointWriteResult(
            checkpoint_ref=created.checkpoint_ref,
            sequence_number=sequence_number,
            duration_ms=created.duration_ms,
            snapshot_mode=created.snapshot_mode,
            base_checkpoint_ref=created.base_checkpoint_ref,
            chain_depth=created.chain_depth,
            changed_paths=created.changed_paths,
        )

    async def _write_checkpoint_async(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef | None],
        sequence_advance: int,
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> CheckpointWriteResult:
        """Async counterpart of :meth:`_write_checkpoint`."""
        self._pin_selected_input_refs(state)
        self._append_cache_entry_refs(cache_entry_refs)
        sequence_number = self._sequence + max(0, sequence_advance - 1)
        current_state = state.model_dump(mode="python", by_alias=True, exclude_none=False)
        merged_completed_nodes = _dedupe_aliases([*self._completed_nodes, *completed_nodes])
        origin_workflow_fingerprint = self._origin_workflow_fingerprint or workflow_fingerprint
        self._origin_workflow_fingerprint = origin_workflow_fingerprint
        self._admit_execution_budget(publication_budget)
        created = await create_checkpoint_async(
            self._async_store,
            run_id=state.run_id,
            state=current_state,
            sequence_number=sequence_number,
            completed_node_alias=alias,
            completed_node_id=node_id,
            completed_nodes=merged_completed_nodes,
            completed_node_status_contract=self._completed_node_status_contract,
            workflow_id=workflow_id,
            workflow_fingerprint=workflow_fingerprint,
            origin_workflow_fingerprint=origin_workflow_fingerprint,
            fsm_phase=str(state.params.get("phase", "UNKNOWN")),
            cache_entry_refs=list(self._cache_entry_refs),
            selected_input_refs=self._selected_input_refs,
            tenant_id=self._tenant_id,
            cell_id=self._cell_id,
            previous_state=self._previous_state,
            previous_checkpoint_ref=self._previous_checkpoint_ref,
            previous_chain_depth=self._previous_chain_depth,
            max_incremental_chain=self._gc_policy.max_incremental_chain,
            publication_budget=publication_budget,
            execution_budget_contract=self._execution_budget_contract,
            execution_deadline_at=self._execution_deadline_at,
            resource_execution_binding=self._resource_execution_binding,
        )
        await _run_checkpoint_blocking(
            update_checkpoint_head,
            self._run_dir,
            publication_budget=publication_budget,
            operation="checkpoint_head",
            run_id=state.run_id,
            checkpoint_ref=created.checkpoint_ref,
            sequence_number=sequence_number,
            node_alias=alias,
            snapshot_mode=created.snapshot_mode,
            base_checkpoint_ref=created.base_checkpoint_ref,
            chain_depth=created.chain_depth,
            writer_pid=os.getpid(),
            writer_hostname=socket.gethostname(),
            budget=publication_budget,
            owner_generation=self._run_lock_generation,
        )
        self._previous_checkpoint_ref = created.checkpoint_ref
        self._previous_state = deepcopy(current_state)
        self._previous_chain_depth = created.chain_depth
        self._completed_nodes = list(merged_completed_nodes)
        self._sequence = sequence_number + 1
        return CheckpointWriteResult(
            checkpoint_ref=created.checkpoint_ref,
            sequence_number=sequence_number,
            duration_ms=created.duration_ms,
            snapshot_mode=created.snapshot_mode,
            base_checkpoint_ref=created.base_checkpoint_ref,
            chain_depth=created.chain_depth,
            changed_paths=created.changed_paths,
        )

    def _tier_sequence_advance(self, completed_nodes: list[str]) -> int:
        """Preserve node-sequence compatibility while writing one tier checkpoint."""
        merged = _dedupe_aliases([*self._completed_nodes, *completed_nodes])
        return max(1, len(merged) - len(self._completed_nodes))

    def _gc_after_checkpoint(
        self,
        result: CheckpointWriteResult,
        *,
        run_id: str,
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> None:
        if self._gc_policy is None:
            return
        try:
            gc_checkpoints(
                self._run_dir,
                policy=self._gc_policy,
                current_head_ref=result.checkpoint_ref,
                budget=publication_budget,
                run_id=run_id,
                owner_generation=self._run_lock_generation,
            )
        except (*_CHECKPOINT_OPERATION_ERRORS, CheckpointError) as exc:
            emit_degraded_path(
                component="scientist.checkpoint",
                operation="gc_checkpoints",
                reason="checkpoint_gc_failed",
                exc=exc,
                retryable=True,
                details={
                    "run_id": run_id,
                    "sequence_number": result.sequence_number,
                    "checkpoint_ref": str(result.checkpoint_ref.artifact_id),
                },
                log=logger,
            )

    async def _gc_after_checkpoint_async(
        self,
        result: CheckpointWriteResult,
        *,
        run_id: str,
        publication_budget: CheckpointPublicationBudget | None = None,
    ) -> None:
        if self._gc_policy is None:
            return
        try:
            await _run_checkpoint_blocking(
                gc_checkpoints,
                self._run_dir,
                publication_budget=publication_budget,
                operation="checkpoint_gc",
                policy=self._gc_policy,
                current_head_ref=result.checkpoint_ref,
                budget=publication_budget,
                run_id=run_id,
                owner_generation=self._run_lock_generation,
            )
        except (*_CHECKPOINT_OPERATION_ERRORS, CheckpointError, TimeoutError) as exc:
            emit_degraded_path(
                component="scientist.checkpoint",
                operation="gc_checkpoints_async",
                reason="checkpoint_gc_failed",
                exc=exc,
                retryable=True,
                details={
                    "run_id": run_id,
                    "sequence_number": result.sequence_number,
                    "checkpoint_ref": str(result.checkpoint_ref.artifact_id),
                },
                log=logger,
            )

    def on_node_complete(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
    ) -> CheckpointWriteResult | None:
        """Persist one successful node frontier."""
        return self.on_tier_complete(
            state=state,
            alias=alias,
            node_id=node_id,
            completed_nodes=completed_nodes,
            workflow_id=workflow_id,
            workflow_fingerprint=workflow_fingerprint,
            cache_entry_refs=[cache_entry_ref] if cache_entry_ref is not None else [],
        )

    def mark_completed_node_status_unestablished(self) -> None:
        """Clear status assurance when a restored frontier came from state-only data."""
        self._completed_node_status_contract = None

    def mark_completed_node_status_established(
        self,
        *,
        prior_completed_nodes: list[str],
    ) -> None:
        """Admit native status only when no earlier completion lacks that evidence."""
        if (
            self._completed_node_status_contract is None
            and not self._completed_nodes
            and not prior_completed_nodes
        ):
            self._completed_node_status_contract = COMPLETED_NODE_STATUS_CONTRACT

    def on_tier_complete(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> CheckpointWriteResult | None:
        """Persist one atomically merged tier as one checkpoint frontier."""
        if self._policy == "off":
            return None

        publication_budget = _checkpoint_publication_budget.get()
        if publication_budget is not None:
            publication_budget = _budget_with_store_policy(publication_budget, self._async_store)
            publication_budget.require_active("checkpoint_artifact")

        sequence_number = self._sequence + max(0, self._tier_sequence_advance(completed_nodes) - 1)
        try:
            result = self._write_checkpoint(
                state=state,
                alias=alias,
                node_id=node_id,
                completed_nodes=completed_nodes,
                workflow_id=workflow_id,
                workflow_fingerprint=workflow_fingerprint,
                cache_entry_refs=list(cache_entry_refs),
                sequence_advance=self._tier_sequence_advance(completed_nodes),
                publication_budget=publication_budget,
            )
        except (*_CHECKPOINT_OPERATION_ERRORS, CheckpointError) as exc:
            if self._policy == "best_effort":
                emit_degraded_path(
                    component="scientist.checkpoint",
                    operation="write_tier_checkpoint",
                    reason="best_effort_checkpoint_write_failed",
                    exc=exc,
                    retryable=True,
                    details={
                        "run_id": state.run_id,
                        "alias": alias,
                        "node_id": node_id,
                        "sequence_number": sequence_number,
                        "completed_nodes": list(completed_nodes),
                    },
                    log=logger,
                )
                return None
            raise
        self._gc_after_checkpoint(
            result, run_id=state.run_id, publication_budget=publication_budget
        )
        if publication_budget is not None:
            publication_budget.require_active("checkpoint_gc", execution_state="unknown")
        return result

    async def on_node_complete_async(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
    ) -> CheckpointWriteResult | None:
        """Persist one successful node frontier without blocking the event loop."""
        return await self.on_tier_complete_async(
            state=state,
            alias=alias,
            node_id=node_id,
            completed_nodes=completed_nodes,
            workflow_id=workflow_id,
            workflow_fingerprint=workflow_fingerprint,
            cache_entry_refs=[cache_entry_ref] if cache_entry_ref is not None else [],
        )

    async def on_node_complete_with_budget_async(
        self,
        *,
        publication_budget: CheckpointPublicationBudget,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_ref: ArtifactRef | None,
    ) -> CheckpointWriteResult | None:
        """Preserve legacy dynamic dispatch within one owned budget context."""
        token = _checkpoint_publication_budget.set(
            _budget_with_store_policy(publication_budget, self._async_store)
        )
        try:
            return await self.on_node_complete_async(
                state=state,
                alias=alias,
                node_id=node_id,
                completed_nodes=completed_nodes,
                workflow_id=workflow_id,
                workflow_fingerprint=workflow_fingerprint,
                cache_entry_ref=cache_entry_ref,
            )
        finally:
            _checkpoint_publication_budget.reset(token)

    async def on_tier_complete_with_budget_async(
        self,
        *,
        publication_budget: CheckpointPublicationBudget,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> CheckpointWriteResult | None:
        """Invoke fixed-signature tier overrides without adding legacy kwargs."""
        token = _checkpoint_publication_budget.set(
            _budget_with_store_policy(publication_budget, self._async_store)
        )
        try:
            return await self.on_tier_complete_async(
                state=state,
                alias=alias,
                node_id=node_id,
                completed_nodes=completed_nodes,
                workflow_id=workflow_id,
                workflow_fingerprint=workflow_fingerprint,
                cache_entry_refs=cache_entry_refs,
            )
        finally:
            _checkpoint_publication_budget.reset(token)

    async def on_tier_complete_async(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> CheckpointWriteResult | None:
        """Persist one atomically merged tier asynchronously."""
        if self._policy == "off":
            return None

        publication_budget = _checkpoint_publication_budget.get()
        if publication_budget is not None:
            publication_budget = _budget_with_store_policy(publication_budget, self._async_store)
            publication_budget.require_active("checkpoint_artifact")

        sequence_advance = self._tier_sequence_advance(completed_nodes)
        sequence_number = self._sequence + max(0, sequence_advance - 1)
        try:
            result = await self._write_checkpoint_async(
                state=state,
                alias=alias,
                node_id=node_id,
                completed_nodes=completed_nodes,
                workflow_id=workflow_id,
                workflow_fingerprint=workflow_fingerprint,
                cache_entry_refs=list(cache_entry_refs),
                sequence_advance=sequence_advance,
                publication_budget=publication_budget,
            )
        except (*_CHECKPOINT_OPERATION_ERRORS, CheckpointError, TimeoutError) as exc:
            if self._policy == "best_effort":
                emit_degraded_path(
                    component="scientist.checkpoint",
                    operation="write_tier_checkpoint_async",
                    reason="best_effort_checkpoint_write_failed",
                    exc=exc,
                    retryable=True,
                    details={
                        "run_id": state.run_id,
                        "alias": alias,
                        "node_id": node_id,
                        "sequence_number": sequence_number,
                        "completed_nodes": list(completed_nodes),
                    },
                    log=logger,
                )
                return None
            raise
        await self._gc_after_checkpoint_async(
            result, run_id=state.run_id, publication_budget=publication_budget
        )
        return result

    def export_runtime_metadata(self) -> dict[str, Any] | None:
        """Return serializable metadata needed to reconstruct this hook remotely."""
        if self._store_config is None:
            return None
        metadata: dict[str, Any] = {
            "store_config": self._store_config.model_dump(mode="json"),
        }
        if self._store_config.backend == "filesystem" and self._store_config.root:
            metadata.update(
                {
                    "store_backend": "filesystem",
                    "store_root": self._store_config.root,
                }
            )
        return {
            **metadata,
            "run_dir": str(self._run_dir),
            "owner_generation": self._run_lock_generation,
            "tenant_id": self._tenant_id,
            "cell_id": self._cell_id,
            "sequence_start": self._sequence,
            "checkpoint_policy": self._policy,
            "origin_workflow_fingerprint": self._origin_workflow_fingerprint,
            "execution_budget_contract": self._execution_budget_contract,
            "execution_deadline_at": (
                self._execution_deadline_at.isoformat() if self._execution_deadline_at else None
            ),
            "resource_execution_binding": (
                self._resource_execution_binding.model_dump(mode="json")
                if self._resource_execution_binding is not None
                else None
            ),
            "cache_entry_refs": [ref.model_dump(mode="json") for ref in self._cache_entry_refs],
            "selected_input_refs": (
                {
                    key: ref.model_dump(mode="json")
                    for key, ref in sorted(self._selected_input_refs.items())
                }
                if self._selected_input_refs is not None
                else None
            ),
            "completed_nodes": list(self._completed_nodes),
            "completed_node_status_contract": self._completed_node_status_contract,
            "gc_policy": self._gc_policy.model_dump(mode="json"),
            "previous_checkpoint_ref": (
                self._previous_checkpoint_ref.model_dump(mode="json")
                if self._previous_checkpoint_ref is not None
                else None
            ),
            "previous_state": deepcopy(self._previous_state),
            "previous_chain_depth": self._previous_chain_depth,
        }


def serialize_checkpoint_hook_runtime_metadata(
    checkpoint_hook: CheckpointHook | Any | None,
) -> dict[str, Any] | None:
    """Serialize a checkpoint hook for distributed execution when supported."""
    if checkpoint_hook is None:
        return None
    exporter = getattr(checkpoint_hook, "export_runtime_metadata", None)
    if not callable(exporter):
        return None
    metadata = exporter()
    return metadata if isinstance(metadata, dict) else None


def restore_checkpoint_hook_from_runtime_metadata(
    metadata: dict[str, Any] | None,
    *,
    scoped_store_factory: Callable[[ArtifactStoreConfig], ArtifactStore] | None = None,
) -> CASCheckpointHook | None:
    """Reconstruct a CAS checkpoint hook from serialized runtime metadata.

    An admitted worker may supply a scoped store factory to reconcile the
    checkpoint's configuration with the worker's independently selected store.
    Metadata-only restores keep the historical factory behavior.
    """
    if not isinstance(metadata, dict):
        return None

    owner_generation = metadata.get("owner_generation")
    if owner_generation is not None and (
        not isinstance(owner_generation, str)
        or len(owner_generation) != 32
        or any(char not in "0123456789abcdef" for char in owner_generation)
    ):
        raise CheckpointCorruptedError("checkpoint owner generation is invalid")

    tenant_id = metadata.get("tenant_id")
    cell_id = metadata.get("cell_id")
    if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip()):
        raise CheckpointScopeMismatchError("checkpoint runtime scope mismatch")
    if cell_id is not None and (not isinstance(cell_id, str) or not cell_id.strip()):
        raise CheckpointScopeMismatchError("checkpoint runtime scope mismatch")
    _reconcile_checkpoint_scope(
        tenant_id,
        cell_id,
        capture_active_when_unset=False,
        operation="checkpoint runtime restore",
    )

    run_dir = metadata.get("run_dir")
    if not isinstance(run_dir, str) or not run_dir.strip():
        return None

    store_config_raw = metadata.get("store_config")
    store_config: ArtifactStoreConfig | None = None
    if isinstance(store_config_raw, dict):
        try:
            store_config = ArtifactStoreConfig.model_validate(store_config_raw)
        except (ValidationError, TypeError, ValueError):
            return None
    else:
        store_root = metadata.get("store_root")
        if metadata.get("store_backend") != "filesystem":
            return None
        if not isinstance(store_root, str) or not store_root.strip():
            return None
        store_config = ArtifactStoreConfig(backend="filesystem", root=store_root)

    gc_policy_raw = metadata.get("gc_policy")
    gc_policy = (
        CheckpointGCPolicy.model_validate(gc_policy_raw)
        if isinstance(gc_policy_raw, dict)
        else CheckpointGCPolicy()
    )

    cache_entry_refs: list[ArtifactRef] = []
    for raw_ref in metadata.get("cache_entry_refs", []):
        if not isinstance(raw_ref, dict):
            continue
        cache_entry_refs.append(ArtifactRef.model_validate(raw_ref))

    previous_checkpoint_ref_raw = metadata.get("previous_checkpoint_ref")
    previous_checkpoint_ref = (
        ArtifactRef.model_validate(previous_checkpoint_ref_raw)
        if isinstance(previous_checkpoint_ref_raw, dict)
        else None
    )

    selected_input_refs_raw = metadata.get("selected_input_refs")
    if selected_input_refs_raw is not None and not isinstance(selected_input_refs_raw, dict):
        raise CheckpointCorruptedError("checkpoint runtime selected input refs are invalid")
    try:
        selected_input_refs = (
            {
                key: ArtifactRef.model_validate(ref)
                for key, ref in selected_input_refs_raw.items()
                if isinstance(key, str) and isinstance(ref, dict)
            }
            if selected_input_refs_raw is not None
            else None
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise CheckpointCorruptedError(
            "checkpoint runtime selected input refs are invalid"
        ) from exc
    if selected_input_refs_raw is not None and len(selected_input_refs) != len(
        selected_input_refs_raw
    ):
        raise CheckpointCorruptedError("checkpoint runtime selected input refs are invalid")

    origin_workflow_fingerprint = metadata.get("origin_workflow_fingerprint")
    if origin_workflow_fingerprint is not None and (
        not isinstance(origin_workflow_fingerprint, str) or len(origin_workflow_fingerprint) != 64
    ):
        raise CheckpointCorruptedError("checkpoint runtime origin fingerprint is invalid")

    budget_contract = metadata.get("execution_budget_contract")
    deadline_raw = metadata.get("execution_deadline_at")
    if budget_contract not in (None, "admitted_workflow_budget_v1"):
        raise CheckpointCorruptedError("checkpoint runtime execution budget contract is invalid")
    try:
        deadline_at = datetime.fromisoformat(deadline_raw) if deadline_raw is not None else None
    except (TypeError, ValueError) as exc:
        raise CheckpointCorruptedError("checkpoint runtime execution deadline is invalid") from exc
    if deadline_at is not None and (
        budget_contract is None
        or deadline_at.tzinfo is None
        or deadline_at.utcoffset() != timedelta(0)
    ):
        raise CheckpointCorruptedError("checkpoint runtime execution deadline is invalid")
    resource_binding_raw = metadata.get("resource_execution_binding")
    try:
        resource_binding = (
            CheckpointResourceExecutionBinding.model_validate(resource_binding_raw)
            if resource_binding_raw is not None
            else None
        )
    except (ValidationError, TypeError, ValueError) as exc:
        raise CheckpointCorruptedError("checkpoint runtime resource binding is invalid") from exc

    store = (
        scoped_store_factory(store_config)
        if tenant_id is not None and scoped_store_factory is not None
        else build_artifact_store(store_config)
    )
    return CASCheckpointHook(
        store=store,
        run_dir=Path(run_dir),
        store_config=store_config,
        sequence_start=max(0, int(metadata.get("sequence_start", 0) or 0)),
        checkpoint_policy=normalize_checkpoint_policy(metadata.get("checkpoint_policy", "strict")),
        tenant_id=tenant_id,
        cell_id=cell_id,
        initial_cache_entry_refs=cache_entry_refs,
        initial_selected_input_refs=selected_input_refs,
        initial_completed_nodes=list(metadata.get("completed_nodes", [])),
        initial_completed_node_status_contract=metadata.get("completed_node_status_contract"),
        initial_status_contract_established=(
            metadata.get("completed_node_status_contract") == COMPLETED_NODE_STATUS_CONTRACT
        ),
        gc_policy=gc_policy,
        initial_checkpoint_ref=previous_checkpoint_ref,
        initial_state=metadata.get("previous_state"),
        initial_chain_depth=max(0, int(metadata.get("previous_chain_depth", 0) or 0)),
        initial_origin_workflow_fingerprint=origin_workflow_fingerprint,
        initial_execution_budget_contract=budget_contract,
        initial_execution_deadline_at=deadline_at,
        initial_resource_execution_binding=resource_binding,
        run_lock_generation=owner_generation,
    )


def normalize_checkpoint_policy(value: str | None) -> CheckpointPolicy:
    """Normalize user-facing checkpoint policy strings into engine-supported literals."""
    raw = (value or "strict").strip().lower()
    if raw not in {"off", "strict", "best_effort"}:
        raise ValueError("checkpoint_policy must be one of: off, strict, best_effort")
    return cast("CheckpointPolicy", raw)


def normalize_checkpoint_resume_strategy(value: str | None) -> CheckpointResumeStrategy:
    """Normalize checkpoint resume strategy strings."""
    raw = (value or "require_cache_seed").strip().lower()
    if raw not in {"require_cache_seed", "allow_replay"}:
        raise ValueError(
            "checkpoint resume_strategy must be one of: require_cache_seed, allow_replay"
        )
    return cast("CheckpointResumeStrategy", raw)


def _resolve_run_dir(
    *,
    store: ArtifactStore,
    run_id: str,
    run_dir: Path | None,
) -> Path:
    if run_dir is not None:
        return run_dir
    root = getattr(store, "root", None)
    if isinstance(root, Path):
        return root / "runs" / run_id
    if isinstance(root, str):
        return Path(root) / "runs" / run_id
    return Path(".") / "runs" / run_id


def _dedupe_aliases(aliases: list[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for alias in aliases:
        if alias in seen:
            continue
        seen.add(alias)
        ordered.append(alias)
    return ordered


def _build_resume_workflow_spec(
    workflow: WorkflowSpec,
    *,
    completed_nodes: list[str],
) -> WorkflowSpec:
    if not completed_nodes:
        return workflow
    invocation_aliases = {inv.alias for inv in workflow.nodes}
    unknown = [alias for alias in completed_nodes if alias not in invocation_aliases]
    if unknown:
        raise CheckpointCorruptedError(
            "checkpoint completed_nodes contain aliases missing from current workflow: "
            + ", ".join(sorted(unknown))
        )
    completed_set = set(completed_nodes)
    if len(completed_set) == len(invocation_aliases):
        return workflow.model_copy(update={"nodes": []})
    resumed_nodes = [
        inv.model_copy(
            update={"depends_on": [dep for dep in inv.depends_on if dep not in completed_set]}
        )
        for inv in workflow.nodes
        if inv.alias not in completed_set
    ]
    return workflow.model_copy(update={"nodes": resumed_nodes})


def _state_value_artifacts_available(value: Any, store: ArtifactStore) -> bool:
    """Check actual typed references without interpreting arbitrary JSON shapes."""
    pending = [value]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if isinstance(current, ArtifactRef):
            try:
                if not store.verify(current).ok:
                    return False
                # Verification and reading may have different capabilities.
                store.get_bytes(current)
            except (OSError, PolicyOSError, ValueError):
                return False
            continue
        if isinstance(current, (BaseModel, dict, list, tuple)):
            identity = id(current)
            if identity in seen:
                continue
            seen.add(identity)
        if isinstance(current, BaseModel):
            fields = type(current).model_fields
            if any(name not in current.__dict__ for name in fields):
                return False
            pending.extend(current.__dict__[name] for name in fields)
        elif isinstance(current, dict):
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)
    return True


def _state_path_available(state: ExperimentState, path: str, store: ArtifactStore) -> bool:
    """Check existing required state and the typed artifact refs it resolves."""
    from polisyos.scientist.orchestration.engine.state_merge import _MISSING, _get_path

    current = _get_path(state, tuple(path.split(".")))
    return (
        current is not _MISSING
        and current is not None
        and _state_value_artifacts_available(current, store)
    )


def _state_paths_overlap(read_path: str, write_path: str) -> bool:
    """Match exact state paths and declared parent/child state writes."""
    return (
        read_path == write_path
        or read_path.startswith(f"{write_path}.")
        or write_path.startswith(f"{read_path}.")
    )


def _missing_completed_state_paths(
    workflow: WorkflowSpec,
    resumed_workflow: WorkflowSpec,
    *,
    completed_nodes: list[str],
    state: ExperimentState,
    registry: CheckpointRegistry,
    store: ArtifactStore,
    strict: bool = False,
) -> tuple[str, ...]:
    """Find required remaining reads missing state or available producer artifacts."""
    from polisyos.scientist.orchestration.engine.protocol import InputAwareNodeSpec
    from polisyos.scientist.orchestration.engine.state_merge import _MISSING, _get_path

    completed_set = set(completed_nodes)
    completed_writes: list[str] = []
    for invocation in workflow.nodes:
        if invocation.alias not in completed_set:
            continue
        node = registry.get(invocation.node_id)
        completed_writes.extend(getattr(node.spec, "state_writes", ()))

    remaining_by_alias = {invocation.alias: invocation for invocation in resumed_workflow.nodes}

    def has_unconditional_remaining_ancestor_writer(consumer_alias: str, read_path: str) -> bool:
        """Check whether a missing read has a scheduled, ordered residual producer."""
        consumer = remaining_by_alias[consumer_alias]
        pending = list(consumer.depends_on)
        visited: set[str] = set()
        while pending:
            producer_alias = pending.pop()
            if producer_alias in visited:
                continue
            visited.add(producer_alias)
            producer = remaining_by_alias.get(producer_alias)
            if producer is None:
                continue
            producer_spec = registry.get(producer.node_id).spec
            if producer.condition is None and any(
                _state_paths_overlap(read_path, write_path)
                for write_path in getattr(producer_spec, "state_writes", ())
            ):
                return True
            pending.extend(producer.depends_on)
        return False

    def condition_matches(condition: Any) -> bool:
        value = _get_path(state, tuple(condition.path.split(".")))
        if condition.operator == "present":
            return value is not _MISSING and value is not None
        return type(value) is type(condition.value) and value == condition.value

    missing: set[str] = set()
    for invocation in resumed_workflow.nodes:
        node = registry.get(invocation.node_id)
        spec = node.spec
        if isinstance(spec, InputAwareNodeSpec):
            for rule in spec.input_rules:
                value = _get_path(state, tuple(rule.path.split(".")))
                conditionally_required = bool(rule.required_when) and all(
                    condition_matches(condition) for condition in rule.required_when
                )
                required = rule.availability == "required" or conditionally_required
                if value is _MISSING:
                    if required and not (
                        has_unconditional_remaining_ancestor_writer(invocation.alias, rule.path)
                    ):
                        missing.add(rule.path)
                elif value is None:
                    if (conditionally_required or not rule.allow_null) and not (
                        has_unconditional_remaining_ancestor_writer(invocation.alias, rule.path)
                    ):
                        missing.add(rule.path)
                elif not _state_value_artifacts_available(value, store):
                    missing.add(rule.path)
            continue
        if strict:
            raise CheckpointError("checkpoint_input_requirements_not_established")
        for read_path in getattr(spec, "state_reads", ()):
            if not any(_state_paths_overlap(read_path, write) for write in completed_writes):
                continue
            if not _state_path_available(state, read_path, store):
                missing.add(read_path)
    return tuple(sorted(missing))


def _reconcile_checkpoint_attempts(
    store: ArtifactStore,
    *,
    run_dir: Path,
    run_id: str,
    workflow: WorkflowSpec,
    checkpoint: CheckpointArtifact,
) -> tuple[tuple[str, str, str], tuple[int, int, str, int, int], str, int, str] | None:
    """Admit a narrow completed-attempt frontier under the caller's run lock.

    Known failed budgeted attempts may precede one successful attempt for an
    alias. Unknown outcomes and cache-only completions remain unestablished.
    This does not replace an external-effect fence.
    """
    from polisyos.core import run as core_run
    from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

    attempts = core_run.read_runtime_invocation_attempts(
        store, run_dir / "trace.jsonl", run_id=run_id
    )
    completed = set(checkpoint.metadata.completed_nodes)
    if not attempts or not completed:
        raise CheckpointError("checkpoint_attempts_not_established")
    by_alias = {inv.alias: inv for inv in workflow.nodes}
    observed: set[str] = set()
    retry_baselines: dict[str, dict[str, Any]] = {}
    pending_retry_alias: str | None = None
    budget_anchors: list[
        tuple[tuple[str, str, str], tuple[int, int, str, int, int], str, int, str]
    ] = []
    budget_modes: set[bool] = set()
    if checkpoint.state is None:
        raise CheckpointError("checkpoint_attempt_state_not_materialized")
    state = ExperimentState.model_validate(checkpoint.state).model_dump(mode="python")

    def read_selected(ref: ArtifactRef, kind: str, schema_name: str) -> dict[str, Any]:
        if (
            ref.manifest_profile_sha256 is None
            or ref.kind != kind
            or ref.media_type != "application/json"
            or not store.verify(ref).ok
        ):
            raise CheckpointError("checkpoint_attempt_reference_invalid")
        manifest = store.get_manifest(ref)
        if manifest.artifact_schema is None or manifest.artifact_schema.name != schema_name:
            raise CheckpointError("checkpoint_attempt_reference_schema_invalid")
        value = load_core_json_artifact(store, ref)
        if not isinstance(value, dict):
            raise CheckpointError("checkpoint_attempt_reference_payload_invalid")
        if kind == "scientist.workflow_spec" and manifest.artifact_schema.version != "1.0":
            raise CheckpointError("checkpoint_attempt_reference_schema_invalid")
        if kind == "scientist.experiment_state" and (
            value.get("schema_version") != manifest.artifact_schema.version
        ):
            raise CheckpointError("checkpoint_attempt_reference_schema_invalid")
        return value

    missing = object()

    def same(left: Any, right: Any) -> bool:
        if left is missing or right is missing:
            return left is right
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            return left.keys() == right.keys() and all(same(left[key], right[key]) for key in left)
        if isinstance(left, (list, tuple)):
            return len(left) == len(right) and all(
                same(a, b) for a, b in zip(left, right, strict=True)
            )
        if isinstance(left, Decimal):
            return left.as_tuple() == right.as_tuple()
        if isinstance(left, float):
            return left.hex() == right.hex()
        return bool(left == right)

    def apply_changes(before: Any, after: Any, retained: Any) -> Any:
        if isinstance(before, dict) and isinstance(after, dict):
            if not isinstance(retained, dict):
                raise CheckpointError("checkpoint_attempt_state_conflict")
            result = dict(retained)
            for key in before.keys() | after.keys():
                old = before.get(key, missing)
                new = after.get(key, missing)
                if same(old, new):
                    continue
                current = result.get(key, missing)
                if old is not missing and new is not missing:
                    result[key] = apply_changes(old, new, current)
                elif not same(current, old) and not same(current, new):
                    raise CheckpointError("checkpoint_attempt_state_conflict")
                elif new is missing:
                    result.pop(key, None)
                else:
                    result[key] = deepcopy(new)
            return result
        if not same(before, after):
            if not same(retained, before) and not same(retained, after):
                raise CheckpointError("checkpoint_attempt_state_conflict")
            return deepcopy(after)
        return retained

    reconstructed: dict[str, Any] | None = None
    latest_prior_pointer: Any = None

    for attempt in attempts:
        basis, outcome = attempt.basis, attempt.outcome
        alias = basis.node_alias
        if (
            alias not in completed
            or alias in observed
            or (pending_retry_alias is not None and alias != pending_retry_alias)
            or alias not in by_alias
            or str(by_alias[alias].node_id) != basis.component_id
            or outcome is None
            or outcome.status not in {"ok", "fail"}
            or outcome.outcome_state_ref is None
            or basis.schema_version not in {"1.2", "1.3"}
            or basis.execution_budget_contract != checkpoint.metadata.execution_budget_contract
            or basis.execution_deadline_at != checkpoint.metadata.execution_deadline_at
            or basis.budget_middleware_active is None
        ):
            raise CheckpointError("checkpoint_attempt_not_reconciled")
        budget_modes.add(basis.budget_middleware_active)
        if outcome.status == "fail" and not basis.budget_middleware_active:
            raise CheckpointError("checkpoint_failed_attempt_not_reconciled")
        if basis.budget_middleware_active:
            if (
                basis.budget_owner_identity is None
                or basis.budget_resource_identity is None
                or basis.invocation_settlement_profile != "single_owner_local_v1"
                or basis.budget_start_revision is None
                or basis.budget_start_snapshot_sha256 is None
                or outcome.budget_owner_identity != basis.budget_owner_identity
                or outcome.budget_snapshot_revision is None
                or outcome.budget_snapshot_sha256 is None
                or outcome.budget_receipt_ref is None
                or outcome.budget_snapshot_canon != "polisyos.canon.json/0.2.0;forbid_floats=false"
            ):
                raise CheckpointError("checkpoint_budget_anchor_not_established")
            budget_anchors.append(
                (
                    basis.budget_owner_identity,
                    basis.budget_resource_identity,
                    basis.invocation_settlement_profile,
                    outcome.budget_snapshot_revision,
                    outcome.budget_snapshot_sha256,
                )
            )
            if len(budget_anchors) > 1:
                previous = budget_anchors[-2]
                if (
                    budget_anchors[-1][:3] != previous[:3]
                    or basis.budget_start_revision != previous[3]
                    or basis.budget_start_snapshot_sha256 != previous[4]
                ):
                    raise CheckpointError("checkpoint_budget_attempt_chain_mismatch")
        source = WorkflowSpec.model_validate(
            read_selected(
                basis.workflow_spec_ref,
                "scientist.workflow_spec",
                "polisyos.scientist.orchestration.engine.WorkflowSpec",
            )
        )
        source_aliases = {inv.alias for inv in source.nodes}
        if not source_aliases <= set(by_alias) or alias not in source_aliases:
            raise CheckpointError("checkpoint_attempt_workflow_mismatch")
        expected = _build_resume_workflow_spec(
            workflow, completed_nodes=sorted(set(by_alias) - source_aliases)
        )
        if compute_workflow_fingerprint(source) != compute_workflow_fingerprint(expected):
            raise CheckpointError("checkpoint_attempt_workflow_mismatch")
        schema_name = "polisyos.scientist.orchestration.engine.ExperimentState"
        before = ExperimentState.model_validate(
            read_selected(basis.input_state_ref, "scientist.experiment_state", schema_name)
        ).model_dump(mode="python")
        after = ExperimentState.model_validate(
            read_selected(outcome.outcome_state_ref, "scientist.experiment_state", schema_name)
        ).model_dump(mode="python")
        if before.get("run_id") != run_id or after.get("run_id") != run_id:
            raise CheckpointError("checkpoint_attempt_run_mismatch")
        # This pointer is engine-owned, not a node write. It may change between
        # tiers, but an attempt may not mutate it, and its final value must
        # identify an actual earlier checkpoint in this run's history.
        latest_prior_pointer = before.pop("last_checkpoint_ref", None)
        if not same(after.pop("last_checkpoint_ref", None), latest_prior_pointer):
            raise CheckpointError("checkpoint_attempt_pointer_mutation")
        if reconstructed is None:
            reconstructed = deepcopy(before)
        is_retry = False
        if basis.budget_middleware_active:
            prior_baseline = retry_baselines.get(alias)
            if prior_baseline is None:
                if not same(before, reconstructed):
                    raise CheckpointError("checkpoint_attempt_input_mismatch")
                retry_baselines[alias] = deepcopy(before)
            elif not same(before, prior_baseline):
                raise CheckpointError("checkpoint_retry_input_mismatch")
            else:
                is_retry = True
        if outcome.status == "fail":
            # Failed node writes are rolled back; only the budget projection
            # is allowed to survive a known, receipted physical attempt.
            failed_budget = deepcopy(reconstructed["budgets"])
            for key, value in after["budgets"].items():
                if isinstance(key, str) and key.endswith("_spent_usd"):
                    delta = value - before["budgets"].get(key, Decimal(0))
                    if delta > 0:
                        failed_budget[key] = failed_budget.get(key, Decimal(0)) + delta
            after = {**before, "budgets": failed_budget}
        if is_retry:
            # Only retry spend is rebased; all other budget keys retain the
            # original attempt input and are checked through the normal patch.
            adjusted_budget = dict(before["budgets"])
            for key, value in reconstructed["budgets"].items():
                if isinstance(key, str) and key.endswith("_spent_usd"):
                    adjusted_budget[key] = value
            before = {**before, "budgets": adjusted_budget}
        reconstructed = apply_changes(before, after, reconstructed)
        for ref in outcome.output_refs:
            if ref.manifest_profile_sha256 is None or not store.verify(ref).ok:
                raise CheckpointError("checkpoint_attempt_output_invalid")
            store.get_bytes(ref)
        if outcome.status == "ok":
            observed.add(alias)
            pending_retry_alias = None
        else:
            pending_retry_alias = alias
    if observed != completed:
        raise CheckpointError("checkpoint_completed_attempts_not_established")
    if not same(state.pop("last_checkpoint_ref", None), latest_prior_pointer):
        raise CheckpointError("checkpoint_attempt_pointer_mismatch")
    history = load_checkpoint_history(run_dir)
    prior_entries = [
        entry
        for entry in (history.entries if history is not None else [])
        if entry.run_id == run_id and entry.sequence_number < checkpoint.metadata.sequence_number
    ]
    latest_prior = max(prior_entries, key=lambda entry: entry.sequence_number, default=None)
    if checkpoint.metadata.sequence_number > 0 and latest_prior is None:
        raise CheckpointError("checkpoint_attempt_pointer_not_established")
    if latest_prior_pointer is None and latest_prior is not None:
        raise CheckpointError("checkpoint_attempt_pointer_not_established")
    if latest_prior_pointer is not None:
        prior_ref = ArtifactRef.model_validate(latest_prior_pointer)
        if (
            prior_ref.manifest_profile_sha256 is None
            or latest_prior is None
            or latest_prior.checkpoint_ref.artifact_id != prior_ref.artifact_id
            or latest_prior.checkpoint_ref.manifest_profile_sha256
            != prior_ref.manifest_profile_sha256
            or not store.verify(prior_ref).ok
        ):
            raise CheckpointError("checkpoint_attempt_pointer_not_established")
        load_checkpoint(store, prior_ref)
    if not same(reconstructed, state):
        raise CheckpointError("checkpoint_attempt_state_not_reconciled")
    if len(budget_modes) != 1:
        raise CheckpointError("checkpoint_budget_mode_mismatch")
    if not budget_anchors:
        return None
    return budget_anchors[-1]


def compute_workflow_fingerprint(workflow: WorkflowSpec) -> str:
    """Hash the functional workflow shape used to validate checkpoint compatibility."""
    payload = workflow.model_dump(mode="python", by_alias=True, exclude_none=False)
    # Operational retry and timeout settings do not describe functional workflow shape.
    for node in payload.get("nodes", []):
        node.pop("retry", None)
        node.pop("timeout_s", None)
    # Workflow params follow the finite JSON value grammar. Use the existing typed-float
    # profile locally so numeric params fingerprint deterministically without widening
    # Core's strict default for other callers.
    canonical = to_canonical_bytes(payload, CanonSpec(forbid_floats=False))
    return content_hash(canonical)


def _canonical_selected_input_refs(raw_inputs: object) -> dict[str, ArtifactRef]:
    """Normalize selected input references to the checkpoint's canonical base type."""
    if raw_inputs is None:
        raw_inputs = {}
    if not isinstance(raw_inputs, dict):
        raise CheckpointCorruptedError("checkpoint selected input refs are invalid")
    selected: dict[str, ArtifactRef] = {}
    for key, value in raw_inputs.items():
        if not isinstance(key, str):
            raise CheckpointCorruptedError("checkpoint selected input refs are invalid")
        try:
            payload = value.model_dump(mode="python") if isinstance(value, ArtifactRef) else value
            selected[key] = ArtifactRef.model_validate(payload)
        except (ValidationError, TypeError, ValueError) as exc:
            raise CheckpointCorruptedError("checkpoint selected input refs are invalid") from exc
    return dict(sorted(selected.items()))


def _selected_input_refs_from_state(state: dict[str, Any]) -> dict[str, ArtifactRef]:
    """Return the typed external input refs carried by one checkpoint state."""
    return _canonical_selected_input_refs(state.get("inputs", {}))


def _validate_materialized_checkpoint_input_refs(
    checkpoint: CheckpointArtifact,
    state: dict[str, Any],
) -> None:
    """Reconcile one reconstructed checkpoint state with its declared input maps."""
    selected_input_refs = checkpoint.metadata.selected_input_refs
    state_input_refs = checkpoint.metadata.state_input_refs
    if selected_input_refs is None and state_input_refs is None:
        return
    if selected_input_refs is None or state_input_refs is None:
        raise CheckpointCorruptedError("checkpoint selected input refs are incomplete")
    actual_state_input_refs = _selected_input_refs_from_state(state)
    if actual_state_input_refs != state_input_refs:
        raise CheckpointCorruptedError("checkpoint state input refs mismatch")
    if any(actual_state_input_refs.get(key) != ref for key, ref in selected_input_refs.items()):
        raise CheckpointCorruptedError("checkpoint selected input refs mismatch")


def _require_input_free_fallback(
    ref: ArtifactRef,
    manifest: ArtifactManifest,
    current_refs: dict[str, ArtifactRef],
    selected_refs: dict[str, ArtifactRef] | None,
) -> None:
    """Allow legacy full snapshots only when no prior input selection can be lost."""
    if (
        artifact_ref_for_manifest(manifest) != ref
        or manifest.inputs
        or current_refs
        or selected_refs
    ):
        raise CheckpointError("checkpoint input basis requires a selected-manifest reader")


def _checkpoint_selected_input_refs_for_write(
    state: dict[str, Any],
    *,
    selected_input_refs: dict[str, ArtifactRef] | None,
    previous_metadata: CheckpointMetadata | None,
) -> dict[str, ArtifactRef]:
    """Keep the first persisted input basis across checkpoint writes."""
    requested = (
        None if selected_input_refs is None else _canonical_selected_input_refs(selected_input_refs)
    )
    established = previous_metadata.selected_input_refs if previous_metadata is not None else None
    if established is not None:
        if requested is not None and requested != established:
            raise CheckpointError("checkpoint selected input refs conflict with established basis")
        selected = dict(sorted(established.items()))
    elif requested is not None:
        selected = requested
    else:
        # A legacy predecessor did not preserve the original input basis. The
        # current snapshot establishes the first basis that can be enforced.
        selected = _selected_input_refs_from_state(state)

    current = _selected_input_refs_from_state(state)
    if any(current.get(key) != ref for key, ref in selected.items()):
        raise CheckpointError("checkpoint selected input refs conflict with current state")
    return selected


def _selected_input_manifest_edges(
    selected_input_refs: dict[str, ArtifactRef],
) -> list[InputRef]:
    """Return deterministic manifest edges for the immutable workflow inputs."""
    return [
        input_ref_from_artifact_ref(ref, role=f"checkpoint_selected_input:{key}")
        for key, ref in sorted(selected_input_refs.items())
    ]


def _state_input_manifest_edges(
    state_input_refs: dict[str, ArtifactRef],
) -> list[InputRef]:
    """Return deterministic manifest edges for the current workflow state inputs."""
    return [
        input_ref_from_artifact_ref(ref, role=f"checkpoint_state_input:{key}")
        for key, ref in sorted(state_input_refs.items())
    ]


def _checkpoint_payload(
    run_id: str,
    state: dict[str, Any] | None,
    *,
    tenant_id: str | None,
    cell_id: str | None,
    sequence_number: int,
    completed_node_alias: str,
    completed_node_id: str,
    completed_nodes: list[str],
    completed_node_status_contract: Literal["native_node_outcome_v1"] | None,
    execution_budget_contract: Literal["admitted_workflow_budget_v1"] | None,
    execution_deadline_at: datetime | None,
    resource_execution_binding: CheckpointResourceExecutionBinding | None,
    workflow_id: str,
    workflow_fingerprint: str,
    origin_workflow_fingerprint: str | None,
    fsm_phase: str,
    cache_entry_refs: list[ArtifactRef],
    selected_input_refs: dict[str, ArtifactRef],
    state_input_refs: dict[str, ArtifactRef],
    snapshot_mode: CheckpointSnapshotMode,
    changed_paths: tuple[str, ...],
    chain_depth: int,
    base_checkpoint_ref: ArtifactRef | None = None,
    state_delta: dict[str, Any] | None = None,
) -> CheckpointArtifact:
    return CheckpointArtifact(
        metadata=CheckpointMetadata(
            schema_version=CHECKPOINT_SCHEMA_VERSION,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            sequence_number=sequence_number,
            completed_node_alias=completed_node_alias,
            completed_node_id=completed_node_id,
            completed_nodes=completed_nodes,
            completed_node_status_contract=completed_node_status_contract,
            execution_budget_contract=execution_budget_contract,
            execution_deadline_at=execution_deadline_at,
            resource_execution_binding=resource_execution_binding,
            workflow_id=workflow_id,
            workflow_fingerprint=workflow_fingerprint,
            origin_workflow_fingerprint=origin_workflow_fingerprint or workflow_fingerprint,
            fsm_phase=fsm_phase,
            cache_entry_refs=cache_entry_refs,
            selected_input_refs=selected_input_refs,
            state_input_refs=state_input_refs,
            snapshot_mode=snapshot_mode,
            changed_paths=list(changed_paths),
            chain_depth=chain_depth,
        ),
        state=deepcopy(state) if state is not None else None,
        base_checkpoint_ref=base_checkpoint_ref,
        state_delta=deepcopy(state_delta) if state_delta is not None else None,
    )


def _can_write_incremental_checkpoint(
    previous_state: dict[str, Any] | None,
    previous_ref: ArtifactRef | None,
    previous_depth: int,
    max_depth: int,
) -> bool:
    return (
        previous_state is not None
        and previous_ref is not None
        and previous_depth < min(_MAX_CHECKPOINT_CHAIN_DEPTH, max(1, int(max_depth)))
    )


def _build_checkpoint_increment(
    base: CoreOwnedModelRead[CheckpointArtifact],
    base_state: dict[str, Any],
    previous_state: dict[str, Any],
    current_state: dict[str, Any],
    *,
    run_id: str,
    workflow_id: str,
    origin: str,
    sequence_number: int,
    scope: tuple[str | None, str | None],
    previous_chain_depth: int,
    selected_input_refs: dict[str, ArtifactRef],
    resource_execution_binding: CheckpointResourceExecutionBinding | None,
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    _validate_checkpoint_base(
        base.value.metadata,
        run_id=run_id,
        workflow_id=workflow_id,
        origin=origin,
        sequence_number=sequence_number,
        scope=scope,
        expected_base_depth=previous_chain_depth,
        expected_selected_input_refs=selected_input_refs,
        expected_resource_execution_binding=resource_execution_binding,
    )
    if to_canonical_bytes(base_state, _CHECKPOINT_CANON) != to_canonical_bytes(
        previous_state, _CHECKPOINT_CANON
    ):
        raise CheckpointCorruptedError("checkpoint previous state differs from the selected base")
    delta, changed_paths = _build_state_delta(base_state, current_state)
    if delta is None:
        return None, ()
    restored_state = _apply_state_delta(base_state, delta)
    if to_canonical_bytes(restored_state, _CHECKPOINT_CANON) != to_canonical_bytes(
        current_state, _CHECKPOINT_CANON
    ):
        return None, ()
    return delta, changed_paths


def _checkpoint_write_options(checkpoint: CheckpointArtifact) -> ArtifactWriteOptions:
    base = checkpoint.base_checkpoint_ref
    selected_input_refs = checkpoint.metadata.selected_input_refs
    inputs = (
        [input_ref_from_artifact_ref(base, role=_CHECKPOINT_BASE_ROLE)] if base is not None else []
    )
    state_input_refs = checkpoint.metadata.state_input_refs
    if selected_input_refs is not None:
        inputs.extend(_selected_input_manifest_edges(selected_input_refs))
    if state_input_refs is not None:
        inputs.extend(_state_input_manifest_edges(state_input_refs))
    return ArtifactWriteOptions(
        kind=CHECKPOINT_KIND,
        media_type=_CHECKPOINT_MEDIA_TYPE,
        schema=SchemaInfo(
            name=_CHECKPOINT_SCHEMA_NAME,
            version=(
                _CHECKPOINT_BASE_MANIFEST_VERSION if base is not None else CHECKPOINT_SCHEMA_VERSION
            ),
        ),
        inputs=inputs,
    )


def create_checkpoint(
    store: ArtifactStore,
    *,
    run_id: str,
    state: dict[str, Any],
    sequence_number: int,
    completed_node_alias: str,
    completed_node_id: str,
    completed_nodes: list[str],
    completed_node_status_contract: Literal["native_node_outcome_v1"] | None = None,
    workflow_id: str,
    workflow_fingerprint: str,
    fsm_phase: str,
    cache_entry_refs: list[ArtifactRef],
    selected_input_refs: dict[str, ArtifactRef] | None = None,
    tenant_id: str | None = None,
    cell_id: str | None = None,
    previous_state: dict[str, Any] | None = None,
    previous_checkpoint_ref: ArtifactRef | None = None,
    previous_chain_depth: int = 0,
    max_incremental_chain: int = 6,
    origin_workflow_fingerprint: str | None = None,
    execution_budget_contract: Literal["admitted_workflow_budget_v1"] | None = None,
    execution_deadline_at: datetime | None = None,
    resource_execution_binding: CheckpointResourceExecutionBinding | None = None,
) -> CreatedCheckpoint:
    """Create a checkpoint using the store's available selected-manifest reader."""
    tenant_id, cell_id = _reconcile_checkpoint_scope(
        tenant_id,
        cell_id,
        capture_active_when_unset=True,
        operation="checkpoint write",
    )
    state_input_refs = _selected_input_refs_from_state(state)
    t0 = time.perf_counter()
    snapshot_mode: CheckpointSnapshotMode = "full"
    base_checkpoint_ref: ArtifactRef | None = None
    state_payload: dict[str, Any] | None = state
    state_delta: dict[str, Any] | None = None
    changed_paths: tuple[str, ...] = ()
    chain_depth = 0
    scope = (tenant_id, cell_id)
    base: CoreOwnedModelRead[CheckpointArtifact] | None = None
    base_state: dict[str, Any] | None = None
    has_raw_reader = callable(getattr(store, "get_raw_manifest_bytes", None))

    if previous_checkpoint_ref is not None and not has_raw_reader:
        _require_input_free_fallback(
            previous_checkpoint_ref,
            store.get_manifest(previous_checkpoint_ref),
            state_input_refs,
            selected_input_refs,
        )
    if previous_checkpoint_ref is not None and has_raw_reader:
        base, base_state = _resolve_checkpoint_chain(
            store, previous_checkpoint_ref, expected_scope=scope
        )
        selected_input_refs = _checkpoint_selected_input_refs_for_write(
            state,
            selected_input_refs=selected_input_refs,
            previous_metadata=base.value.metadata,
        )
        _validate_checkpoint_base(
            base.value.metadata,
            run_id=run_id,
            workflow_id=workflow_id,
            origin=origin_workflow_fingerprint or workflow_fingerprint,
            sequence_number=sequence_number,
            scope=scope,
            expected_base_depth=previous_chain_depth,
            expected_selected_input_refs=selected_input_refs,
            expected_resource_execution_binding=resource_execution_binding,
        )
        if previous_state is not None and to_canonical_bytes(
            base_state, _CHECKPOINT_CANON
        ) != to_canonical_bytes(previous_state, _CHECKPOINT_CANON):
            raise CheckpointCorruptedError(
                "checkpoint previous state differs from the selected base"
            )
    else:
        selected_input_refs = _checkpoint_selected_input_refs_for_write(
            state,
            selected_input_refs=selected_input_refs,
            previous_metadata=None,
        )

    if (
        _can_write_incremental_checkpoint(
            previous_state, previous_checkpoint_ref, previous_chain_depth, max_incremental_chain
        )
        and has_raw_reader
    ):
        assert base is not None
        assert base_state is not None
        assert previous_state is not None
        state_delta, changed_paths = _build_checkpoint_increment(
            base,
            base_state,
            previous_state,
            state,
            run_id=run_id,
            workflow_id=workflow_id,
            origin=origin_workflow_fingerprint or workflow_fingerprint,
            sequence_number=sequence_number,
            scope=scope,
            previous_chain_depth=previous_chain_depth,
            selected_input_refs=selected_input_refs,
            resource_execution_binding=resource_execution_binding,
        )
        if state_delta is not None:
            snapshot_mode = "incremental"
            base_checkpoint_ref = base.artifact_ref
            state_payload = None
            chain_depth = previous_chain_depth + 1
        else:
            changed_paths = ()

    checkpoint = _checkpoint_payload(
        run_id,
        state_payload,
        tenant_id=tenant_id,
        cell_id=cell_id,
        sequence_number=sequence_number,
        completed_node_alias=completed_node_alias,
        completed_node_id=completed_node_id,
        completed_nodes=completed_nodes,
        completed_node_status_contract=completed_node_status_contract,
        execution_budget_contract=execution_budget_contract,
        execution_deadline_at=execution_deadline_at,
        resource_execution_binding=resource_execution_binding,
        workflow_id=workflow_id,
        workflow_fingerprint=workflow_fingerprint,
        origin_workflow_fingerprint=origin_workflow_fingerprint,
        fsm_phase=fsm_phase,
        cache_entry_refs=cache_entry_refs,
        selected_input_refs=selected_input_refs,
        state_input_refs=state_input_refs,
        snapshot_mode=snapshot_mode,
        changed_paths=changed_paths,
        chain_depth=chain_depth,
        base_checkpoint_ref=base_checkpoint_ref,
        state_delta=state_delta,
    )
    ref = store.put_json(
        checkpoint.model_dump(mode="python", by_alias=True, exclude_none=False),
        _checkpoint_write_options(checkpoint),
        canon_spec=_CHECKPOINT_CANON,
        return_selected_profile=True,
    )
    duration_ms = int((time.perf_counter() - t0) * 1000)
    return CreatedCheckpoint(
        checkpoint_ref=ref,
        duration_ms=duration_ms,
        snapshot_mode=snapshot_mode,
        base_checkpoint_ref=base_checkpoint_ref,
        chain_depth=chain_depth,
        changed_paths=changed_paths,
    )


async def create_checkpoint_async(
    store: AsyncArtifactStore,
    *,
    run_id: str,
    state: dict[str, Any],
    sequence_number: int,
    completed_node_alias: str,
    completed_node_id: str,
    completed_nodes: list[str],
    completed_node_status_contract: Literal["native_node_outcome_v1"] | None = None,
    workflow_id: str,
    workflow_fingerprint: str,
    fsm_phase: str,
    cache_entry_refs: list[ArtifactRef],
    selected_input_refs: dict[str, ArtifactRef] | None = None,
    tenant_id: str | None = None,
    cell_id: str | None = None,
    previous_state: dict[str, Any] | None = None,
    previous_checkpoint_ref: ArtifactRef | None = None,
    previous_chain_depth: int = 0,
    max_incremental_chain: int = 6,
    origin_workflow_fingerprint: str | None = None,
    publication_budget: CheckpointPublicationBudget | None = None,
    execution_budget_contract: Literal["admitted_workflow_budget_v1"] | None = None,
    execution_deadline_at: datetime | None = None,
    resource_execution_binding: CheckpointResourceExecutionBinding | None = None,
) -> CreatedCheckpoint:
    """Create a checkpoint without blocking the active event loop.

    An async store without a raw selected-manifest reader persists a full snapshot.
    """
    if publication_budget is not None:
        publication_budget = _budget_with_store_policy(publication_budget, store)
    tenant_id, cell_id = _reconcile_checkpoint_scope(
        tenant_id,
        cell_id,
        capture_active_when_unset=True,
        operation="checkpoint write",
    )
    state_input_refs = _selected_input_refs_from_state(state)
    t0 = time.perf_counter()
    snapshot_mode: CheckpointSnapshotMode = "full"
    base_checkpoint_ref: ArtifactRef | None = None
    state_payload: dict[str, Any] | None = state
    state_delta: dict[str, Any] | None = None
    changed_paths: tuple[str, ...] = ()
    chain_depth = 0
    scope = (tenant_id, cell_id)
    base: CoreOwnedModelRead[CheckpointArtifact] | None = None
    base_state: dict[str, Any] | None = None
    raw_reader = getattr(store, "get_raw_manifest_bytes", None)
    if isinstance(store, (AsyncArtifactStoreAdapter, AsyncFileSystemArtifactStore)) and (
        not callable(getattr(store.store, "get_raw_manifest_bytes", None))
    ):
        raw_reader = None

    if previous_checkpoint_ref is not None and not callable(raw_reader):
        timeout = (
            publication_budget.remaining_seconds("checkpoint_base_read")
            if publication_budget is not None
            else None
        )
        async with asyncio.timeout(timeout):
            _require_input_free_fallback(
                previous_checkpoint_ref,
                await store.get_manifest(previous_checkpoint_ref),
                state_input_refs,
                selected_input_refs,
            )
    if previous_checkpoint_ref is not None and callable(raw_reader):
        timeout = (
            publication_budget.remaining_seconds("checkpoint_base_read")
            if publication_budget is not None
            else None
        )
        async with asyncio.timeout(timeout):
            base, base_state = await _resolve_checkpoint_chain_async(
                store, previous_checkpoint_ref, raw_reader=raw_reader, expected_scope=scope
            )
        selected_input_refs = _checkpoint_selected_input_refs_for_write(
            state,
            selected_input_refs=selected_input_refs,
            previous_metadata=base.value.metadata,
        )
        _validate_checkpoint_base(
            base.value.metadata,
            run_id=run_id,
            workflow_id=workflow_id,
            origin=origin_workflow_fingerprint or workflow_fingerprint,
            sequence_number=sequence_number,
            scope=scope,
            expected_base_depth=previous_chain_depth,
            expected_selected_input_refs=selected_input_refs,
            expected_resource_execution_binding=resource_execution_binding,
        )
        if previous_state is not None and to_canonical_bytes(
            base_state, _CHECKPOINT_CANON
        ) != to_canonical_bytes(previous_state, _CHECKPOINT_CANON):
            raise CheckpointCorruptedError(
                "checkpoint previous state differs from the selected base"
            )
    else:
        selected_input_refs = _checkpoint_selected_input_refs_for_write(
            state,
            selected_input_refs=selected_input_refs,
            previous_metadata=None,
        )

    if _can_write_incremental_checkpoint(
        previous_state, previous_checkpoint_ref, previous_chain_depth, max_incremental_chain
    ) and callable(raw_reader):
        assert previous_checkpoint_ref is not None
        assert previous_state is not None
        assert base is not None
        assert base_state is not None
        state_delta, changed_paths = _build_checkpoint_increment(
            base,
            base_state,
            previous_state,
            state,
            run_id=run_id,
            workflow_id=workflow_id,
            origin=origin_workflow_fingerprint or workflow_fingerprint,
            sequence_number=sequence_number,
            scope=scope,
            previous_chain_depth=previous_chain_depth,
            selected_input_refs=selected_input_refs,
            resource_execution_binding=resource_execution_binding,
        )
        if state_delta is not None:
            snapshot_mode = "incremental"
            base_checkpoint_ref = base.artifact_ref
            state_payload = None
            chain_depth = previous_chain_depth + 1
        else:
            changed_paths = ()

    checkpoint = _checkpoint_payload(
        run_id,
        state_payload,
        tenant_id=tenant_id,
        cell_id=cell_id,
        sequence_number=sequence_number,
        completed_node_alias=completed_node_alias,
        completed_node_id=completed_node_id,
        completed_nodes=completed_nodes,
        completed_node_status_contract=completed_node_status_contract,
        execution_budget_contract=execution_budget_contract,
        execution_deadline_at=execution_deadline_at,
        resource_execution_binding=resource_execution_binding,
        workflow_id=workflow_id,
        workflow_fingerprint=workflow_fingerprint,
        origin_workflow_fingerprint=origin_workflow_fingerprint,
        fsm_phase=fsm_phase,
        cache_entry_refs=cache_entry_refs,
        selected_input_refs=selected_input_refs,
        state_input_refs=state_input_refs,
        snapshot_mode=snapshot_mode,
        changed_paths=changed_paths,
        chain_depth=chain_depth,
        base_checkpoint_ref=base_checkpoint_ref,
        state_delta=state_delta,
    )
    payload = checkpoint.model_dump(mode="python", by_alias=True, exclude_none=False)
    opts = _checkpoint_write_options(checkpoint)
    if publication_budget is not None and isinstance(
        store, (AsyncArtifactStoreAdapter, AsyncFileSystemArtifactStore)
    ):
        # The adapter's implicit helper default does not own this invocation.
        # An explicitly configured store limit remains an independent limit.
        ref = await _run_checkpoint_blocking(
            store.store.put_json,
            payload,
            opts,
            canon_spec=_CHECKPOINT_CANON,
            return_selected_profile=True,
            publication_budget=publication_budget,
            operation="checkpoint_artifact",
        )
    elif publication_budget is not None:
        remaining = publication_budget.remaining_seconds("checkpoint_artifact")
        try:
            async with asyncio.timeout(remaining):
                ref = await store.put_json(
                    payload,
                    opts,
                    canon_spec=_CHECKPOINT_CANON,
                    return_selected_profile=True,
                )
        except TimeoutError:
            publication_budget.require_active("checkpoint_artifact", execution_state="unknown")
            raise
        publication_budget.require_active("checkpoint_artifact", execution_state="unknown")
    else:
        ref = await store.put_json(
            payload,
            opts,
            canon_spec=_CHECKPOINT_CANON,
            return_selected_profile=True,
        )
    duration_ms = int((time.perf_counter() - t0) * 1000)
    return CreatedCheckpoint(
        checkpoint_ref=ref,
        duration_ms=duration_ms,
        snapshot_mode=snapshot_mode,
        base_checkpoint_ref=base_checkpoint_ref,
        chain_depth=chain_depth,
        changed_paths=changed_paths,
    )


def _fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, payload: bytes) -> None:
    """Write every byte or fail before the temporary file can be published."""
    remaining = memoryview(payload)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0 or written > len(remaining):
            raise OSError("checkpoint file write made no valid progress")
        remaining = remaining[written:]


def update_checkpoint_head(
    run_dir: Path,
    *,
    run_id: str,
    checkpoint_ref: ArtifactRef,
    sequence_number: int,
    node_alias: str,
    snapshot_mode: CheckpointSnapshotMode = "full",
    base_checkpoint_ref: ArtifactRef | None = None,
    chain_depth: int = 0,
    writer_pid: int,
    writer_hostname: str,
    budget: CheckpointPublicationBudget | None = None,
    owner_generation: str | None = None,
) -> None:
    """Publish the latest checkpoint under the current run-lock generation.

    Standalone runs that have never used a run lock retain their legacy path.
    """
    with _checkpoint_owner_admission(
        run_dir, run_id=run_id, generation=owner_generation, budget=budget
    ):
        previous: CheckpointHead | None = None
        if owner_generation is not None:
            previous = load_checkpoint_head(run_dir)
            if previous is not None:
                if previous.run_id != run_id or sequence_number < previous.sequence_number:
                    raise CheckpointMetadataConflictError("checkpoint head would regress")
                if sequence_number == previous.sequence_number and (
                    previous.checkpoint_ref != checkpoint_ref
                    or previous.node_alias != node_alias
                    or previous.snapshot_mode != snapshot_mode
                    or previous.base_checkpoint_ref != base_checkpoint_ref
                    or previous.chain_depth != chain_depth
                ):
                    raise CheckpointMetadataConflictError("checkpoint head sequence conflicts")
                if sequence_number == previous.sequence_number and previous.history_tip_sha256:
                    _verify_checkpoint_history_tip(run_dir, previous)
                    _archive_checkpoint_history(
                        run_dir, [_history_entry_from_head(previous)], budget=budget
                    )
                    _append_checkpoint_history_admitted(run_dir, previous)
                    return
        _update_checkpoint_head_admitted(
            run_dir,
            run_id=run_id,
            checkpoint_ref=checkpoint_ref,
            sequence_number=sequence_number,
            node_alias=node_alias,
            snapshot_mode=snapshot_mode,
            base_checkpoint_ref=base_checkpoint_ref,
            chain_depth=chain_depth,
            writer_pid=writer_pid,
            writer_hostname=writer_hostname,
            budget=budget,
            bind_history=owner_generation is not None,
            previous=previous,
        )


def _update_checkpoint_head_admitted(
    run_dir: Path,
    *,
    run_id: str,
    checkpoint_ref: ArtifactRef,
    sequence_number: int,
    node_alias: str,
    snapshot_mode: CheckpointSnapshotMode,
    base_checkpoint_ref: ArtifactRef | None,
    chain_depth: int,
    writer_pid: int,
    writer_hostname: str,
    budget: CheckpointPublicationBudget | None,
    bind_history: bool,
    previous: CheckpointHead | None,
) -> None:
    if budget is not None:
        budget.require_active("checkpoint_head")
    run_dir.mkdir(parents=True, exist_ok=True)
    head = CheckpointHead(
        run_id=run_id,
        checkpoint_ref=checkpoint_ref,
        sequence_number=sequence_number,
        node_alias=node_alias,
        snapshot_mode=snapshot_mode,
        base_checkpoint_ref=base_checkpoint_ref,
        chain_depth=chain_depth,
        writer_pid=writer_pid,
        writer_hostname=writer_hostname,
        updated_at=datetime.now(UTC),
    )
    if bind_history:
        link = _append_checkpoint_history_link(run_dir, head, previous, budget=budget)
        head = head.model_copy(
            update={
                "history_tip_sha256": link[0],
                "history_count": link[1],
                "history_start_sequence": link[2],
            }
        )

    head_path = run_dir / CHECKPOINT_HEAD_FILENAME
    payload = head.model_dump_json(by_alias=True, exclude_none=True, indent=2).encode("utf-8")

    fd, tmp_path = tempfile.mkstemp(prefix=".checkpoint_head_", suffix=".tmp", dir=str(run_dir))
    try:
        try:
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        if budget is not None:
            budget.require_active("checkpoint_head")
        # Once atomic publication enters, finish the committed generation even
        # if the caller expires. The async owner then reports unknown, not ACK.
        os.replace(tmp_path, str(head_path))
        _fsync_dir(run_dir)
        if not bind_history:
            _archive_checkpoint_history(run_dir, [_history_entry_from_head(head)], budget=None)
        _append_checkpoint_history_admitted(run_dir, head)
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _history_path(run_dir: Path) -> Path:
    return run_dir / CHECKPOINT_HISTORY_FILENAME


def _load_local_checkpoint_json(path: Path, *, label: str) -> dict[str, Any]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CheckpointCorruptedError(f"{label} at {path} could not be read: {exc}") from exc
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CheckpointCorruptedError(f"{label} at {path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise CheckpointCorruptedError(f"{label} at {path} must decode to a JSON object")
    return raw


def load_checkpoint_history(run_dir: Path) -> CheckpointHistory | None:
    """Load the current, possibly compacted, local checkpoint history."""
    history_path = _history_path(run_dir)
    if not history_path.exists():
        return None
    raw = _load_local_checkpoint_json(history_path, label="checkpoint history")
    try:
        return CheckpointHistory.model_validate(raw)
    except ValidationError as exc:
        raise CheckpointCorruptedError(
            f"checkpoint history at {history_path} failed schema validation: {exc}"
        ) from exc


def _archive_checkpoint_history(
    run_dir: Path,
    entries: list[CheckpointHistoryEntry],
    *,
    budget: CheckpointPublicationBudget | None,
) -> None:
    """Durably retain removed pointers before compacting the active history."""
    if not entries:
        return
    if budget is not None:
        budget.require_active("checkpoint_history_archive")
    archive = run_dir / _CHECKPOINT_ARCHIVE_DIRNAME
    if archive.is_symlink():
        raise CheckpointCorruptedError("checkpoint history archive is a symlink")
    archive.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        payload = _checkpoint_history_entry_bytes(entry)
        digest = hashlib.sha256(payload).hexdigest()
        target = archive / f"{digest}.json"
        if target.exists() or target.is_symlink():
            if target.is_symlink() or target.read_bytes() != payload:
                raise CheckpointCorruptedError("checkpoint history archive collision")
            continue
        fd, tmp_name = tempfile.mkstemp(prefix=".archive_", suffix=".tmp", dir=str(archive))
        try:
            try:
                _write_all(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            if budget is not None:
                budget.require_active("checkpoint_history_archive")
            try:
                os.link(tmp_name, target, follow_symlinks=False)
            except FileExistsError:
                if target.is_symlink() or target.read_bytes() != payload:
                    raise CheckpointCorruptedError("checkpoint history archive collision") from None
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    _fsync_dir(archive)
    _fsync_dir(run_dir)


def _checkpoint_history_entry_bytes(entry: CheckpointHistoryEntry) -> bytes:
    return (
        CheckpointHistory(entries=[entry])
        .model_dump_json(by_alias=True, exclude_none=True)
        .encode("utf-8")
    )


def _read_checkpoint_history_link(run_dir: Path, digest: str) -> _CheckpointHistoryLink:
    directory = run_dir / _CHECKPOINT_HISTORY_LINK_DIRNAME
    path = directory / f"{digest}.json"
    if directory.is_symlink() or path.is_symlink():
        raise CheckpointCorruptedError("checkpoint history link is a symlink")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise CheckpointCorruptedError("checkpoint history link is missing") from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise CheckpointCorruptedError("checkpoint history link digest mismatch")
    try:
        return _CheckpointHistoryLink.model_validate_json(data)
    except ValidationError as exc:
        raise CheckpointCorruptedError("checkpoint history link is invalid") from exc


def _read_checkpoint_history_entry(run_dir: Path, digest: str) -> CheckpointHistoryEntry:
    directory = run_dir / _CHECKPOINT_ARCHIVE_DIRNAME
    path = directory / f"{digest}.json"
    if directory.is_symlink() or path.is_symlink():
        raise CheckpointCorruptedError("checkpoint history entry is a symlink")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise CheckpointCorruptedError("checkpoint history entry is missing") from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise CheckpointCorruptedError("checkpoint history entry digest mismatch")
    try:
        segment = CheckpointHistory.model_validate_json(data)
    except ValidationError as exc:
        raise CheckpointCorruptedError("checkpoint history entry is invalid") from exc
    if len(segment.entries) != 1:
        raise CheckpointCorruptedError("checkpoint history entry is not singular")
    return segment.entries[0]


def _verify_checkpoint_history_tip(run_dir: Path, head: CheckpointHead) -> _CheckpointHistoryLink:
    if head.history_tip_sha256 is None:
        raise CheckpointStatusNotEstablishedError("checkpoint history binding is not established")
    link = _read_checkpoint_history_link(run_dir, head.history_tip_sha256)
    entry = _read_checkpoint_history_entry(run_dir, link.history_digest)
    if (
        link.run_id != head.run_id
        or link.sequence_number != head.sequence_number
        or link.count != head.history_count
        or link.start_sequence != head.history_start_sequence
        or _history_entry_from_head(head) != entry
    ):
        raise CheckpointCorruptedError("checkpoint history tip does not match the head")
    return link


def _append_checkpoint_history_link(
    run_dir: Path,
    head: CheckpointHead,
    previous: CheckpointHead | None,
    *,
    budget: CheckpointPublicationBudget | None,
) -> tuple[str, int, int]:
    prior = None
    if previous is not None and previous.history_tip_sha256 is not None:
        prior = _verify_checkpoint_history_tip(run_dir, previous)
        if head.sequence_number <= prior.sequence_number:
            raise CheckpointMetadataConflictError("checkpoint history sequence would regress")
    entry = _history_entry_from_head(head)
    _archive_checkpoint_history(run_dir, [entry], budget=budget)
    link = _CheckpointHistoryLink(
        schema_version="polisyos.checkpoint.history-link.v1",
        run_id=head.run_id,
        sequence_number=head.sequence_number,
        history_digest=hashlib.sha256(_checkpoint_history_entry_bytes(entry)).hexdigest(),
        previous_digest=previous.history_tip_sha256 if prior is not None else None,
        count=1 if prior is None else prior.count + 1,
        start_sequence=head.sequence_number if prior is None else prior.start_sequence,
    )
    data = link.model_dump_json(exclude_none=True).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    directory = run_dir / _CHECKPOINT_HISTORY_LINK_DIRNAME
    if directory.is_symlink():
        raise CheckpointCorruptedError("checkpoint history link directory is a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}.json"
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.read_bytes() != data:
            raise CheckpointCorruptedError("checkpoint history link collision")
    else:
        fd, tmp_name = tempfile.mkstemp(prefix=".link_", suffix=".tmp", dir=str(directory))
        try:
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            if budget is not None:
                budget.require_active("checkpoint_history_link")
            try:
                os.link(tmp_name, target, follow_symlinks=False)
            except FileExistsError:
                if target.is_symlink() or target.read_bytes() != data:
                    raise CheckpointCorruptedError("checkpoint history link collision") from None
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    _fsync_dir(directory)
    _fsync_dir(run_dir)
    return digest, link.count, link.start_sequence


def iter_verified_checkpoint_history(
    run_dir: Path, *, head: CheckpointHead | None = None, verify_store: ArtifactStore | None = None
) -> Iterator[CheckpointHistoryEntry]:
    """Read the history linked by a head, failing on missing or altered entries.

    Entries are yielded newest first. Completion is established only after the
    iterator is exhausted. Older unlinked history remains outside this claim.
    With ``verify_store``, each referenced checkpoint is also checked in that
    store; without it only the integrity of history pointers is established.
    """
    selected = head if head is not None else load_checkpoint_head(run_dir)
    if selected is None or selected.history_tip_sha256 is None:
        raise CheckpointStatusNotEstablishedError("checkpoint history binding is not established")
    first = _verify_checkpoint_history_tip(run_dir, selected)
    digest: str | None = selected.history_tip_sha256
    expected_count = selected.history_count
    later_sequence: int | None = None
    while digest is not None:
        link = (
            first
            if digest == selected.history_tip_sha256
            else _read_checkpoint_history_link(run_dir, digest)
        )
        if (
            link.run_id != selected.run_id
            or link.count != expected_count
            or link.start_sequence != selected.history_start_sequence
            or (later_sequence is not None and link.sequence_number >= later_sequence)
        ):
            raise CheckpointCorruptedError("checkpoint history chain is inconsistent")
        entry = _read_checkpoint_history_entry(run_dir, link.history_digest)
        if entry.run_id != link.run_id or entry.sequence_number != link.sequence_number:
            raise CheckpointCorruptedError("checkpoint history entry does not match its link")
        if link.count == 1 and link.sequence_number != link.start_sequence:
            raise CheckpointCorruptedError("checkpoint history start does not match its link")
        if verify_store is not None:
            try:
                verification = verify_store.verify(entry.checkpoint_ref)
            except (OSError, PolicyOSError, TypeError, ValueError) as exc:
                raise CheckpointCorruptedError("archived checkpoint artifact unavailable") from exc
            if not verification.ok:
                raise CheckpointCorruptedError("archived checkpoint artifact unavailable")
        yield entry
        later_sequence = link.sequence_number
        digest = link.previous_digest
        assert expected_count is not None
        expected_count -= 1
    if expected_count != 0:
        raise CheckpointCorruptedError("checkpoint history chain ended early")


def iter_archived_checkpoint_history(run_dir: Path) -> Iterator[CheckpointHistoryEntry]:
    """Yield retained history records after validating their content addresses.

    Records are read one at a time and their enumeration order is unspecified.
    It can contain entries written before a head was committed and overlap the
    active history. Consumers must reconcile by run, sequence and full
    checkpoint identity rather than count both copies. These retained pointers
    do not establish a complete historical denominator. Use the verified
    head-linked iterator for committed history, and bind each checkpoint
    reference to its store.
    """
    archive = run_dir / _CHECKPOINT_ARCHIVE_DIRNAME
    if archive.is_symlink():
        raise CheckpointCorruptedError("checkpoint history archive is not a directory")
    if not archive.exists():
        return
    if not archive.is_dir():
        raise CheckpointCorruptedError("checkpoint history archive is not a directory")
    with os.scandir(archive) as files:
        for entry in files:
            if entry.name.startswith(".archive_") and entry.name.endswith(".tmp"):
                continue
            if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(".json"):
                raise CheckpointCorruptedError("checkpoint history archive contains invalid entry")
            try:
                data = Path(entry.path).read_bytes()
                if entry.name != f"{hashlib.sha256(data).hexdigest()}.json":
                    raise CheckpointCorruptedError("checkpoint history archive digest mismatch")
                segment = CheckpointHistory.model_validate_json(data)
            except (OSError, ValidationError, ValueError) as exc:
                raise CheckpointCorruptedError("checkpoint history archive is invalid") from exc
            yield from segment.entries


def write_checkpoint_history(
    run_dir: Path,
    history: CheckpointHistory,
    *,
    budget: CheckpointPublicationBudget | None = None,
    run_id: str | None = None,
    owner_generation: str | None = None,
) -> None:
    """Archive and atomically persist a local history under the current owner."""
    with _checkpoint_owner_admission(
        run_dir, run_id=run_id, generation=owner_generation, budget=budget
    ):
        _archive_checkpoint_history(run_dir, history.entries, budget=budget)
        _write_checkpoint_history_admitted(run_dir, history, budget=budget)


def _write_checkpoint_history_admitted(
    run_dir: Path,
    history: CheckpointHistory,
    *,
    budget: CheckpointPublicationBudget | None = None,
) -> None:
    if budget is not None:
        budget.require_active("checkpoint_gc")
    run_dir.mkdir(parents=True, exist_ok=True)
    history_path = _history_path(run_dir)
    payload = history.model_dump_json(by_alias=True, exclude_none=True, indent=2).encode("utf-8")

    fd, tmp_path = tempfile.mkstemp(
        prefix=".checkpoint_history_",
        suffix=".tmp",
        dir=str(run_dir),
    )
    try:
        try:
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        if budget is not None:
            budget.require_active("checkpoint_gc")
        os.replace(tmp_path, str(history_path))
        _fsync_dir(run_dir)
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def append_checkpoint_history(
    run_dir: Path, head: CheckpointHead, *, owner_generation: str | None = None
) -> None:
    """Append or refresh one checkpoint history entry for *head*."""
    with _checkpoint_owner_admission(
        run_dir, run_id=head.run_id, generation=owner_generation, budget=None
    ):
        _append_checkpoint_history_admitted(run_dir, head)


def _append_checkpoint_history_admitted(run_dir: Path, head: CheckpointHead) -> None:
    history = load_checkpoint_history(run_dir) or CheckpointHistory()
    ref_id = str(head.checkpoint_ref.artifact_id)
    filtered = [
        entry for entry in history.entries if str(entry.checkpoint_ref.artifact_id) != ref_id
    ]
    filtered.append(
        CheckpointHistoryEntry(
            run_id=head.run_id,
            checkpoint_ref=head.checkpoint_ref,
            sequence_number=head.sequence_number,
            node_alias=head.node_alias,
            snapshot_mode=head.snapshot_mode,
            base_checkpoint_ref=head.base_checkpoint_ref,
            chain_depth=head.chain_depth,
            writer_pid=head.writer_pid,
            writer_hostname=head.writer_hostname,
            updated_at=head.updated_at,
        )
    )
    _write_checkpoint_history_admitted(run_dir, CheckpointHistory(entries=filtered))


def _history_entry_from_head(head: CheckpointHead) -> CheckpointHistoryEntry:
    return CheckpointHistoryEntry(
        run_id=head.run_id,
        checkpoint_ref=head.checkpoint_ref,
        sequence_number=head.sequence_number,
        node_alias=head.node_alias,
        snapshot_mode=head.snapshot_mode,
        base_checkpoint_ref=head.base_checkpoint_ref,
        chain_depth=head.chain_depth,
        writer_pid=head.writer_pid,
        writer_hostname=head.writer_hostname,
        updated_at=head.updated_at,
    )


def _checkpoint_head_matches_history_entry(
    head: CheckpointHead,
    entry: CheckpointHistoryEntry,
) -> bool:
    return (
        head.run_id == entry.run_id
        and str(head.checkpoint_ref.artifact_id) == str(entry.checkpoint_ref.artifact_id)
        and head.sequence_number == entry.sequence_number
        and head.node_alias == entry.node_alias
        and head.snapshot_mode == entry.snapshot_mode
        and head.base_checkpoint_ref == entry.base_checkpoint_ref
        and head.chain_depth == entry.chain_depth
    )


def _checkpoint_history_entry_identity(
    entry: CheckpointHistoryEntry,
) -> tuple[str, str, str, str | None, int]:
    return (
        str(entry.checkpoint_ref.artifact_id),
        entry.node_alias,
        entry.snapshot_mode,
        None if entry.base_checkpoint_ref is None else str(entry.base_checkpoint_ref.artifact_id),
        entry.chain_depth,
    )


def _latest_history_entry(
    history: CheckpointHistory,
    *,
    run_id: str,
) -> CheckpointHistoryEntry | None:
    entries: list[CheckpointHistoryEntry] = []
    for entry in history.entries:
        if entry.run_id != run_id:
            raise CheckpointMetadataConflictError(
                "checkpoint history contains entries for a different run_id"
            )
        entries.append(entry)
    if not entries:
        return None
    max_sequence = max(entry.sequence_number for entry in entries)
    latest_entries = [entry for entry in entries if entry.sequence_number == max_sequence]
    latest_identities = {_checkpoint_history_entry_identity(entry) for entry in latest_entries}
    if len(latest_identities) > 1:
        raise CheckpointMetadataConflictError(
            "checkpoint history contains multiple conflicting latest entries"
        )
    return max(latest_entries, key=lambda item: item.updated_at)


def _checkpoint_head_artifact_mismatches(
    head: CheckpointHead,
    checkpoint: CheckpointArtifact,
) -> tuple[str, ...]:
    mismatches: list[str] = []
    if checkpoint.metadata.completed_node_alias != head.node_alias:
        mismatches.append("node_alias")
    if checkpoint.metadata.snapshot_mode != head.snapshot_mode:
        mismatches.append("snapshot_mode")
    if checkpoint.metadata.chain_depth != head.chain_depth:
        mismatches.append("chain_depth")
    head_base = (
        None if head.base_checkpoint_ref is None else str(head.base_checkpoint_ref.artifact_id)
    )
    checkpoint_base = (
        None
        if checkpoint.base_checkpoint_ref is None
        else str(checkpoint.base_checkpoint_ref.artifact_id)
    )
    if head_base != checkpoint_base:
        mismatches.append("base_checkpoint_ref")
    return tuple(mismatches)


def _reconcile_checkpoint_history(
    run_dir: Path,
    *,
    head: CheckpointHead,
    owner_generation: str | None = None,
) -> CheckpointHistory:
    expected_entry = _history_entry_from_head(head)
    history = load_checkpoint_history(run_dir)
    if history is None:
        repaired = CheckpointHistory(entries=[expected_entry])
        write_checkpoint_history(
            run_dir, repaired, run_id=head.run_id, owner_generation=owner_generation
        )
        return repaired

    latest = _latest_history_entry(history, run_id=head.run_id)
    if latest is None:
        repaired = CheckpointHistory(entries=[expected_entry])
        write_checkpoint_history(
            run_dir, repaired, run_id=head.run_id, owner_generation=owner_generation
        )
        return repaired

    if latest.sequence_number > head.sequence_number:
        raise CheckpointMetadataConflictError(
            "checkpoint history is newer than checkpoint_head.json; resume would use stale metadata"
        )

    if latest.sequence_number == head.sequence_number:
        if not _checkpoint_head_matches_history_entry(head, latest):
            raise CheckpointMetadataConflictError(
                "checkpoint head/history disagree on the latest committed checkpoint"
            )
        return history

    repaired_entries = [
        entry
        for entry in history.entries
        if str(entry.checkpoint_ref.artifact_id) != str(head.checkpoint_ref.artifact_id)
    ]
    repaired_entries.append(expected_entry)
    repaired = CheckpointHistory(entries=repaired_entries)
    write_checkpoint_history(
        run_dir, repaired, run_id=head.run_id, owner_generation=owner_generation
    )
    return repaired


def load_checkpoint_head(run_dir: Path) -> CheckpointHead | None:
    """Load checkpoint head."""
    head_path = run_dir / CHECKPOINT_HEAD_FILENAME
    if not head_path.exists():
        return None
    raw = _load_local_checkpoint_json(head_path, label="checkpoint head")
    try:
        return CheckpointHead.model_validate(raw)
    except ValidationError as exc:
        raise CheckpointCorruptedError(
            f"checkpoint head at {head_path} failed schema validation: {exc}"
        ) from exc


def load_checkpoint(store: ArtifactStore, checkpoint_ref: ArtifactRef) -> CheckpointArtifact:
    """Load checkpoint."""
    return _load_checkpoint_read(store, checkpoint_ref).value


def _load_checkpoint_read(
    store: ArtifactStore,
    checkpoint_ref: ArtifactRef,
) -> CoreOwnedModelRead[CheckpointArtifact]:
    """Read a checkpoint through its selected owner ABI and retain the actual view."""
    read = validate_owned_core_model_json_artifact(
        CheckpointArtifact,
        store,
        checkpoint_ref,
        expected_owner=_CHECKPOINT_OWNER_PROFILE,
    )
    _validate_checkpoint_base_manifest(read.value, store.get_manifest(read.artifact_ref))
    return read


def _validate_checkpoint_base_manifest(
    checkpoint: CheckpointArtifact, manifest: ArtifactManifest
) -> None:
    base = checkpoint.base_checkpoint_ref
    selected_input_refs = checkpoint.metadata.selected_input_refs
    metadata_version = tuple(int(part) for part in checkpoint.metadata.schema_version.split("."))
    current_metadata = metadata_version >= (1, 5)
    manifest_version = (
        manifest.artifact_schema.version if manifest.artifact_schema is not None else None
    )
    state_input_refs = checkpoint.metadata.state_input_refs
    if current_metadata and (selected_input_refs is None or state_input_refs is None):
        raise CheckpointCorruptedError("checkpoint selected input refs are not established")
    if (selected_input_refs is None) != (state_input_refs is None):
        raise CheckpointCorruptedError("checkpoint selected input refs are incomplete")

    expected_inputs = []
    if base is not None:
        if (
            checkpoint.metadata.snapshot_mode != "incremental"
            or base.manifest_profile_sha256 is None
        ):
            raise CheckpointCorruptedError("checkpoint base manifest edge mismatch")
        expected_inputs.append(input_ref_from_artifact_ref(base, role=_CHECKPOINT_BASE_ROLE))
    elif checkpoint.metadata.snapshot_mode == "incremental":
        raise CheckpointCorruptedError("checkpoint base manifest edge mismatch")

    if selected_input_refs is not None and state_input_refs is not None:
        expected_manifest_version = (
            _CHECKPOINT_BASE_MANIFEST_VERSION
            if base is not None
            else checkpoint.metadata.schema_version
        )
        if manifest_version != expected_manifest_version:
            raise CheckpointCorruptedError("checkpoint selected input manifest schema mismatch")
        expected_inputs.extend(_selected_input_manifest_edges(selected_input_refs))
        expected_inputs.extend(_state_input_manifest_edges(state_input_refs))
        if checkpoint.state is not None:
            _validate_materialized_checkpoint_input_refs(checkpoint, checkpoint.state)
    elif base is not None:
        if manifest_version != "1.5":
            raise CheckpointCorruptedError("checkpoint base manifest edge mismatch")
    if manifest.inputs != expected_inputs:
        raise CheckpointCorruptedError("checkpoint manifest input edges mismatch")


def _checkpoint_origin(metadata: CheckpointMetadata) -> str:
    return metadata.origin_workflow_fingerprint or metadata.workflow_fingerprint


def _validate_checkpoint_base(
    base: CheckpointMetadata,
    *,
    run_id: str,
    workflow_id: str,
    origin: str,
    sequence_number: int,
    scope: tuple[str | None, str | None],
    expected_base_depth: int,
    expected_selected_input_refs: dict[str, ArtifactRef] | None = None,
    expected_resource_execution_binding: CheckpointResourceExecutionBinding | None = None,
) -> None:
    _validate_checkpoint_scope(base, expected_scope=scope, chain_member=True)
    if (
        base.selected_input_refs is not None
        and base.selected_input_refs != expected_selected_input_refs
    ):
        raise CheckpointCorruptedError("checkpoint selected input refs differ across chain")
    if base.resource_execution_binding != expected_resource_execution_binding:
        raise CheckpointCorruptedError("checkpoint resource binding differs across chain")
    if (
        base.run_id != run_id
        or base.workflow_id != workflow_id
        or _checkpoint_origin(base) != origin
    ):
        raise CheckpointCorruptedError("checkpoint base ancestry mismatch")
    if base.sequence_number >= sequence_number:
        raise CheckpointCorruptedError("checkpoint base sequence mismatch")
    if base.chain_depth != expected_base_depth:
        raise CheckpointCorruptedError("checkpoint chain depth mismatch")


def _next_checkpoint_base(
    chain: list[CoreOwnedModelRead[CheckpointArtifact]],
    read: CoreOwnedModelRead[CheckpointArtifact],
    *,
    expected_scope: tuple[str | None, str | None] | None = None,
) -> ArtifactRef | None:
    checkpoint = read.value
    metadata = checkpoint.metadata
    if expected_scope is not None:
        _validate_checkpoint_scope(metadata, expected_scope=expected_scope, chain_member=True)
    if chain:
        child = chain[-1].value.metadata
        _validate_checkpoint_base(
            metadata,
            run_id=child.run_id,
            workflow_id=child.workflow_id,
            origin=_checkpoint_origin(child),
            sequence_number=child.sequence_number,
            scope=(child.tenant_id, child.cell_id),
            expected_base_depth=child.chain_depth - 1,
            expected_selected_input_refs=child.selected_input_refs,
            expected_resource_execution_binding=child.resource_execution_binding,
        )
    if metadata.chain_depth > _MAX_CHECKPOINT_CHAIN_DEPTH:
        raise CheckpointCorruptedError("checkpoint chain depth exceeds supported bound")
    chain.append(read)
    if metadata.snapshot_mode == "full":
        if checkpoint.state is None:
            raise CheckpointCorruptedError("full checkpoint is missing state payload")
        if metadata.chain_depth != 0:
            raise CheckpointCorruptedError("checkpoint chain depth mismatch")
        return None
    if metadata.chain_depth == 0:
        raise CheckpointCorruptedError("checkpoint chain depth mismatch")
    if checkpoint.base_checkpoint_ref is None:
        raise CheckpointCorruptedError("incremental checkpoint is missing base_checkpoint_ref")
    if checkpoint.state_delta is None:
        raise CheckpointCorruptedError("incremental checkpoint is missing state_delta")
    return checkpoint.base_checkpoint_ref


def _observe_checkpoint_ref(ref: ArtifactRef, seen_refs: set[str]) -> None:
    ref_id = str(ref.artifact_id)
    if ref_id in seen_refs:
        raise CheckpointCorruptedError("checkpoint chain contains a cycle")
    seen_refs.add(ref_id)


def _resolve_checkpoint_chain(
    store: ArtifactStore,
    checkpoint_ref: ArtifactRef,
    *,
    seen_refs: set[str] | None = None,
    expected_scope: tuple[str | None, str | None] | None = None,
) -> tuple[CoreOwnedModelRead[CheckpointArtifact], dict[str, Any]]:
    observed = set() if seen_refs is None else seen_refs
    chain: list[CoreOwnedModelRead[CheckpointArtifact]] = []
    ref: ArtifactRef | None = checkpoint_ref
    while ref is not None:
        _observe_checkpoint_ref(ref, observed)
        verification = store.verify(ref)
        if not verification.ok:
            raise CheckpointCorruptedError(
                f"checkpoint artifact failed integrity verification: {verification.error}"
            )
        try:
            read = _load_checkpoint_read(store, ref)
        except CheckpointCorruptedError:
            raise
        except (ValueError, TypeError, FileNotFoundError) as exc:
            raise CheckpointCorruptedError(
                f"checkpoint artifact payload is invalid: {exc}"
            ) from exc
        ref = _next_checkpoint_base(chain, read, expected_scope=expected_scope)
    return chain[0], _fold_checkpoint_chain(chain)


@dataclass(frozen=True, slots=True)
class _AsyncCheckpointRead:
    requested_ref: ArtifactRef
    selected_ref: ArtifactRef
    manifest: ArtifactManifest
    raw_manifest: bytes
    payload: bytes

    def get_raw_manifest_bytes(
        self, ref: ArtifactRef, *, manifest_profile_sha256: str | None = None
    ) -> bytes:
        if manifest_profile_sha256 not in (None, self.selected_ref.manifest_profile_sha256):
            raise CheckpointCorruptedError("checkpoint manifest profile mismatch")
        self.get_manifest(ref)
        return self.raw_manifest

    def get_manifest(self, ref: ArtifactRef) -> ArtifactManifest:
        if ref not in (self.requested_ref, self.selected_ref):
            raise CheckpointCorruptedError("checkpoint manifest reference mismatch")
        return self.manifest

    def get_bytes(self, ref: ArtifactRef) -> bytes:
        self.get_manifest(ref)
        return self.payload


async def _resolve_checkpoint_chain_async(
    store: AsyncArtifactStore,
    checkpoint_ref: ArtifactRef,
    *,
    raw_reader: Callable[[ArtifactRef], Awaitable[bytes]],
    expected_scope: tuple[str | None, str | None],
) -> tuple[CoreOwnedModelRead[CheckpointArtifact], dict[str, Any]]:
    observed: set[str] = set()
    chain: list[CoreOwnedModelRead[CheckpointArtifact]] = []
    ref: ArtifactRef | None = checkpoint_ref
    while ref is not None:
        _observe_checkpoint_ref(ref, observed)
        verification = await store.verify(ref)
        if not verification.ok:
            raise CheckpointCorruptedError(
                f"checkpoint artifact failed integrity verification: {verification.error}"
            )
        try:
            manifest = await store.get_manifest(ref)
            selected_ref = artifact_ref_for_manifest(manifest)
            selected = _AsyncCheckpointRead(
                ref,
                selected_ref,
                manifest,
                await raw_reader(ref),
                await store.get_bytes(ref),
            )
            read = validate_owned_core_model_json_artifact(
                CheckpointArtifact,
                selected,
                ref,
                expected_owner=_CHECKPOINT_OWNER_PROFILE,
            )
        except (ValueError, TypeError, FileNotFoundError) as exc:
            raise CheckpointCorruptedError(
                f"checkpoint artifact payload is invalid: {exc}"
            ) from exc
        _validate_checkpoint_base_manifest(read.value, manifest)
        ref = _next_checkpoint_base(chain, read, expected_scope=expected_scope)
    return chain[0], _fold_checkpoint_chain(chain)


def _fold_checkpoint_chain(
    chain: list[CoreOwnedModelRead[CheckpointArtifact]],
) -> dict[str, Any]:
    base_state = chain[-1].value.state
    assert base_state is not None
    state = deepcopy(base_state)
    _validate_materialized_checkpoint_input_refs(chain[-1].value, state)
    for read in reversed(chain[:-1]):
        delta = read.value.state_delta
        assert delta is not None
        state = _apply_state_delta(state, delta)
        _validate_materialized_checkpoint_input_refs(read.value, state)
    return state


def materialize_checkpoint_state(
    store: ArtifactStore,
    checkpoint_ref: ArtifactRef,
    *,
    _seen_refs: set[str] | None = None,
    _expected_scope: tuple[str | None, str | None] | None = None,
) -> dict[str, Any]:
    """Resolve full state for a checkpoint through its verified, bounded ancestry."""
    _, state = _resolve_checkpoint_chain(
        store, checkpoint_ref, seen_refs=_seen_refs, expected_scope=_expected_scope
    )
    return state


def resolve_latest_checkpoint(
    store: ArtifactStore,
    run_id: str,
    *,
    run_dir: Path | None = None,
    expected_scope: tuple[str | None, str | None] | None = None,
    owner_generation: str | None = None,
) -> tuple[CheckpointHead, CheckpointArtifact] | None:
    """Resolve latest checkpoint."""
    run_dir = _resolve_run_dir(store=store, run_id=run_id, run_dir=run_dir)
    head = load_checkpoint_head(run_dir)
    if head is None:
        return None

    try:
        checkpoint_read = _load_checkpoint_read(store, head.checkpoint_ref)
        checkpoint = checkpoint_read.value
    except (ValidationError, ValueError, TypeError) as exc:
        raise CheckpointCorruptedError(f"checkpoint artifact payload is invalid: {exc}") from exc
    if checkpoint.metadata.run_id != run_id:
        raise CheckpointCorruptedError(
            f"checkpoint run_id mismatch: expected={run_id} got={checkpoint.metadata.run_id}"
        )
    if checkpoint.metadata.sequence_number != head.sequence_number:
        raise CheckpointCorruptedError(
            "checkpoint sequence mismatch between checkpoint_head.json and artifact"
        )
    if expected_scope is not None:
        _validate_checkpoint_scope(
            checkpoint.metadata,
            expected_scope=expected_scope,
        )
    mismatches = _checkpoint_head_artifact_mismatches(head, checkpoint)
    if mismatches:
        raise CheckpointCorruptedError(
            "checkpoint metadata mismatch between checkpoint_head.json and artifact: "
            + ", ".join(mismatches)
        )
    # CoreOwnedModelRead already detached this selected ref; transfer its ownership
    # to the returned head instead of deep-copying the same ref again.
    head = head.model_copy(update={"checkpoint_ref": checkpoint_read.artifact_ref})
    materialized_state = materialize_checkpoint_state(
        store,
        head.checkpoint_ref,
        _expected_scope=(checkpoint.metadata.tenant_id, checkpoint.metadata.cell_id),
    )
    _validate_selected_input_refs(checkpoint, materialized_state, store)
    if head.history_tip_sha256 is not None:
        for _ in iter_verified_checkpoint_history(run_dir, head=head):
            pass
    _reconcile_checkpoint_history(run_dir, head=head, owner_generation=owner_generation)
    return head, checkpoint.model_copy(update={"state": materialized_state})


def _require_checkpoint_input_ref(
    key: str,
    ref: ArtifactRef,
    *,
    store: ArtifactStore,
    label: str,
) -> None:
    try:
        available = store.verify(ref).ok
        if available:
            store.get_bytes(ref)
    except (OSError, PolicyOSError, TypeError, ValueError):
        available = False
    if available:
        return
    if key == "registry_bundle_ref":
        raise ValueError("run_resume_registry_cas_invalid")
    raise CheckpointCorruptedError(f"checkpoint {label} ref unavailable: {key}")


def _validate_selected_input_refs(
    checkpoint: CheckpointArtifact,
    state: dict[str, Any],
    store: ArtifactStore,
) -> None:
    """Reconcile checkpoint inputs with the materialized state before resume effects."""
    selected_input_refs = checkpoint.metadata.selected_input_refs
    state_input_refs = checkpoint.metadata.state_input_refs
    if selected_input_refs is None and state_input_refs is None:
        return
    if selected_input_refs is None or state_input_refs is None:
        raise CheckpointCorruptedError("checkpoint selected input refs are incomplete")
    if _selected_input_refs_from_state(state) != state_input_refs:
        raise CheckpointCorruptedError("checkpoint state input refs mismatch")
    if any(state_input_refs.get(key) != ref for key, ref in selected_input_refs.items()):
        raise CheckpointCorruptedError("checkpoint selected input refs mismatch")
    for key, ref in selected_input_refs.items():
        _require_checkpoint_input_ref(key, ref, store=store, label="selected input")
    for key, ref in state_input_refs.items():
        if selected_input_refs.get(key) == ref:
            continue
        _require_checkpoint_input_ref(key, ref, store=store, label="state input")


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_run_lock(
    run_dir: Path,
    *,
    run_id: str,
    mode: str,
    force: bool = False,
    max_attempts: int = 1,
    retry_delay_s: float = 1.0,
) -> RunLockHandle:
    """Acquire the per-run filesystem lock that prevents concurrent execute or resume workers."""
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover
        raise RunLockError("fcntl is unavailable on this platform") from exc

    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / RUN_LOCK_FILENAME

    for attempt in range(max(1, max_attempts)):
        # Generation transitions use the same lock as checkpoint publication.
        # A stale remote worker cannot observe a new OS lock with an old token.
        with _checkpoint_publication_lock(run_dir):
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(str(lock_path), flags, 0o644)
            except OSError as exc:
                raise RunLockError("checkpoint run lock could not be opened") from exc
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                blocked_error = exc
                current = read_run_lock_metadata(lock_path)
                if force and current is not None:
                    same_host = current.get("hostname") == socket.gethostname()
                    stale = (
                        same_host
                        and isinstance(current.get("pid"), int)
                        and not _pid_exists(int(current["pid"]))
                    )
                    if stale:
                        logger.warning(
                            "Run lock metadata for %s appears stale but the OS lock is held",
                            run_id,
                        )
                os.close(fd)
            else:
                generation = uuid4().hex
                owner_path = run_dir / _CHECKPOINT_OWNER_GENERATION_FILENAME
                owner_payload = json.dumps(
                    {"generation": generation, "run_id": run_id}, sort_keys=True
                ).encode("utf-8")
                try:
                    owner_fd, owner_tmp = tempfile.mkstemp(
                        prefix=".checkpoint_owner_", suffix=".tmp", dir=str(run_dir)
                    )
                    try:
                        try:
                            _write_all(owner_fd, owner_payload)
                            os.fsync(owner_fd)
                        finally:
                            os.close(owner_fd)
                        os.replace(owner_tmp, owner_path)
                        _fsync_dir(run_dir)
                    finally:
                        Path(owner_tmp).unlink(missing_ok=True)
                except BaseException:
                    os.close(fd)
                    raise
                break
        if attempt < max_attempts - 1:
            delay = retry_delay_s * (2**attempt)
            logger.info(
                "Lock for run %s held; retrying in %.1fs (attempt %d/%d)",
                run_id,
                delay,
                attempt + 1,
                max_attempts,
            )
            time.sleep(delay)
            continue
        holder = ""
        if current:
            holder = (
                f" holder_pid={current.get('pid')}"
                f" holder_host={current.get('hostname')}"
                f" holder_mode={current.get('mode')}"
            )
        raise RunLockError(f"run {run_id} is already active.{holder}") from blocked_error
    else:
        raise RunLockError(  # pragma: no cover
            f"Failed to acquire lock after {max_attempts} attempts",
        )

    metadata = {
        "run_id": run_id,
        "pid": os.getpid(),
        "hostname": socket.gethostname(),
        "mode": mode,
        "started_at": datetime.now(UTC).isoformat(),
    }
    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        lock_payload = json.dumps(metadata, ensure_ascii=True, sort_keys=True).encode("utf-8")
        try:
            _write_all(fd, lock_payload)
        except OSError as exc:
            # flock is the lock authority; this file only supplies best-effort
            # diagnostics about the current holder.
            logger.warning("Run lock metadata for %s could not be written: %s", run_id, exc)
        else:
            os.fsync(fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    return RunLockHandle(
        run_id=run_id, path=lock_path, fd=fd, metadata=metadata, generation=generation
    )


def read_run_lock_metadata(lock_path: Path) -> dict[str, Any] | None:
    """Read best-effort metadata describing the process currently holding a run lock."""
    if not lock_path.exists():
        return None
    try:
        raw = lock_path.read_text("utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def resume_from_checkpoint(
    store: ArtifactStore,
    run_id: str | CheckpointResumeRequest,
    *,
    workflow: WorkflowSpec | None = None,
    workflow_ref: ArtifactRef | None = None,
    require_reconciled_attempts: bool = False,
    expected_control_job_id: str | None = None,
    continuation_ledger: BudgetLedger | None = None,
    registry: CheckpointRegistry | None = None,
    registry_bundle_ref: ArtifactRef | None = None,
    foundry: FoundryPort | None = None,
    fabric: FabricPort | None = None,
    scholar: ScholarPort | None = None,
    lex: LexPort | None = None,
    checkpoint_policy: CheckpointPolicy = "strict",
    resume_strategy: CheckpointResumeStrategy = "require_cache_seed",
    force_lock: bool = False,
    run_dir: Path | None = None,
    resource_profile: WorkResourceProfile | None = None,
    reservation_dir: Path | None = None,
    resource_execution_timeout_s: float | None = None,
    resource_deadline_ns: int | None = None,
) -> Any:
    """Resume a run after lock, schema, workflow, and required ledger checks.

    A selected resource profile requires the same registry and absolute Unix
    deadline as the original request. The relative execution timeout applies
    to this invocation; it does not extend the absolute deadline on resume.
    Caller-supplied Foundry, Fabric, Scholar, and Lex ports are rebound to the
    resumed execution context. An omitted port stays unavailable; resume does
    not synthesize a replacement adapter.
    """
    # Local imports avoid circular dependency at module import time.
    from polisyos.scientist.nodes.builtins.state_keys import INPUT_REGISTRY_BUNDLE_REF
    from polisyos.scientist.orchestration.engine.executor import (
        WorkflowExecutionResult,
        WorkflowExecutionStatus,
        WorkflowReport,
    )
    from polisyos.scientist.orchestration.engine.runner.config import (
        WorkflowRunnerConfig,
        build_workflow_runner,
    )
    from polisyos.scientist.orchestration.workflows.builder import (
        _require_resource_sync_context,
        _resource_execution_deadline,
        _resource_remaining,
        build_execution_context,
        build_registry_with_builtin_nodes,
    )
    from polisyos.scientist.orchestration.workflows.default import default_workflow_spec

    if isinstance(run_id, CheckpointResumeRequest):
        request = run_id
        run_id = request.run_id
        workflow = request.workflow
        workflow_ref = request.workflow_ref
        require_reconciled_attempts = request.require_reconciled_attempts
        expected_control_job_id = request.expected_control_job_id
        continuation_ledger = request.continuation_ledger
        registry = request.registry
        registry_bundle_ref = request.registry_bundle_ref
        foundry = request.foundry
        fabric = request.fabric
        scholar = request.scholar
        lex = request.lex
        checkpoint_policy = request.checkpoint_policy
        resume_strategy = request.resume_strategy
        force_lock = request.force_lock
        run_dir = request.run_dir
        resource_profile = request.resource_profile
        reservation_dir = request.reservation_dir
        resource_execution_timeout_s = request.resource_execution_timeout_s
        resource_deadline_ns = request.resource_deadline_ns

    resource_deadline = _resource_execution_deadline(
        resource_profile, resource_execution_timeout_s, resource_deadline_ns
    )
    _require_resource_sync_context(resource_profile)
    if reservation_dir is not None and resource_profile is None:
        raise ValueError("reservation_dir requires a resource_profile")

    policy = normalize_checkpoint_policy(checkpoint_policy)
    checkpoint_resume_strategy = normalize_checkpoint_resume_strategy(resume_strategy)
    active_scope = _active_checkpoint_scope()
    run_dir = _resolve_run_dir(store=store, run_id=run_id, run_dir=run_dir)
    lock = acquire_run_lock(run_dir, run_id=run_id, mode="resume", force=force_lock)
    ctx: ExecutionContext | None = None
    try:
        resolved = resolve_latest_checkpoint(
            store,
            run_id,
            run_dir=run_dir,
            expected_scope=active_scope,
            owner_generation=lock.generation,
        )
        if resolved is None:
            raise CheckpointNotFoundError(f"no checkpoint found for run_id={run_id}")
        head, checkpoint = resolved

        _validate_checkpoint_schema(
            checkpoint.metadata.schema_version,
            CHECKPOINT_SCHEMA_VERSION,
        )
        stored_resource_binding = checkpoint.metadata.resource_execution_binding
        requested_resource_binding = (
            _checkpoint_resource_execution_binding(
                resource_profile, reservation_dir, resource_deadline_ns
            )
            if resource_profile is not None
            else None
        )
        if stored_resource_binding is not None and requested_resource_binding is None:
            raise CheckpointError("checkpoint_resource_profile_required")
        if stored_resource_binding is None and requested_resource_binding is not None:
            raise CheckpointError("checkpoint_resource_binding_not_established")
        if (
            stored_resource_binding is not None
            and requested_resource_binding is not None
            and stored_resource_binding != requested_resource_binding
        ):
            raise CheckpointError("checkpoint_resource_binding_mismatch")
        if (
            checkpoint.metadata.execution_budget_contract is not None
            and not require_reconciled_attempts
        ):
            # The durable contract is load-bearing even when a producer did
            # not publish a complete middleware attempt basis. A consumer may
            # not infer that no protected spending occurred from that gap.
            raise CheckpointError("checkpoint_budget_reconciled_resume_required")
        if (
            checkpoint.metadata.completed_nodes
            and checkpoint.metadata.completed_node_status_contract != COMPLETED_NODE_STATUS_CONTRACT
        ):
            raise CheckpointStatusNotEstablishedError(
                "checkpoint_completed_node_status_not_established"
            )
        restored_state = ExperimentState.model_validate(checkpoint.state)
        selected_input_refs = checkpoint.metadata.selected_input_refs
        if selected_input_refs is not None and registry_bundle_ref is not None:
            if registry_bundle_ref.manifest_profile_sha256 is None:
                raise ValueError("run_resume_owner_inputs_mismatch")
            try:
                registry_available = store.verify(registry_bundle_ref).ok
            except (OSError, PolicyOSError, TypeError, ValueError):
                registry_available = False
            if not registry_available:
                raise ValueError("run_resume_registry_cas_invalid")
            if registry_bundle_ref != restored_state.inputs.get(INPUT_REGISTRY_BUNDLE_REF):
                raise CheckpointError("checkpoint resume registry bundle ref mismatch")

        if workflow is not None and workflow_ref is not None:
            raise CheckpointError("checkpoint_resume_conflicting_workflow_inputs")
        if workflow_ref is not None:
            from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

            if (
                workflow_ref.manifest_profile_sha256 is None
                or workflow_ref.kind != "scientist.workflow_spec"
                or workflow_ref.media_type != "application/json"
                or not store.verify(workflow_ref).ok
            ):
                raise CheckpointError("checkpoint_resume_workflow_ref_invalid")
            manifest = store.get_manifest(workflow_ref)
            if (
                manifest.artifact_schema is None
                or manifest.artifact_schema.name
                != "polisyos.scientist.orchestration.engine.WorkflowSpec"
                or manifest.artifact_schema.version != "1.0"
            ):
                raise CheckpointError("checkpoint_resume_workflow_ref_schema_invalid")
            workflow_spec = WorkflowSpec.model_validate(
                load_core_json_artifact(store, workflow_ref)
            )
        else:
            workflow_spec = workflow or default_workflow_spec()
        current_fingerprint = compute_workflow_fingerprint(workflow_spec)
        origin_workflow_fingerprint = (
            checkpoint.metadata.origin_workflow_fingerprint
            or checkpoint.metadata.workflow_fingerprint
        )
        if origin_workflow_fingerprint != current_fingerprint:
            raise WorkflowMismatchError(
                "checkpoint workflow fingerprint does not match current workflow spec"
            )
        resumed_workflow = _build_resume_workflow_spec(
            workflow_spec,
            completed_nodes=checkpoint.metadata.completed_nodes,
        )
        continuation_middleware = None
        execution_admission_ref: ArtifactRef | None = None
        execution_admission_origin: tuple[ArtifactRef, WorkflowSpec] | None = None
        if require_reconciled_attempts:
            from polisyos.core import run as core_run

            if checkpoint_resume_strategy != "require_cache_seed":
                raise CheckpointError("checkpoint_reconciled_resume_replay_forbidden")
            if checkpoint.metadata.execution_budget_contract != "admitted_workflow_budget_v1":
                raise CheckpointError("checkpoint_execution_budget_not_established")
            owner = core_run.read_run_owner_snapshot(
                store,
                run_dir / "trace.jsonl",
                run_id=run_id,
                access_scope=get_current_access_scope_or_none(),
            )
            selected_registry = registry_bundle_ref or restored_state.inputs.get(
                "registry_bundle_ref"
            )
            if (
                owner.run_manifest.control_job_id != expected_control_job_id
                or owner.run_manifest.registry_bundle != selected_registry
                or (owner.run_manifest.tenant_id, owner.run_manifest.cell_id) != active_scope
            ):
                raise CheckpointError("checkpoint_resume_owner_mismatch")
            if expected_control_job_id is not None and resumed_workflow.nodes:
                from polisyos.common.job_execution_interrupt import (
                    require_current_job_execution_owner,
                )

                require_current_job_execution_owner(expected_control_job_id)
            budget_anchor = _reconcile_checkpoint_attempts(
                store,
                run_dir=run_dir,
                run_id=run_id,
                workflow=workflow_spec,
                checkpoint=checkpoint,
            )
            if budget_anchor is not None:
                from polisyos.core import run as core_run
                from polisyos.scientist.orchestration.engine._invocation_settlement import (
                    _verify_invocation_settlement_receipt,
                )
                from polisyos.scientist.orchestration.engine.budget import BudgetState
                from polisyos.scientist.orchestration.engine.budget_ledger import (
                    FileBudgetLedger,
                )
                from polisyos.scientist.orchestration.engine.budget_middleware import (
                    BudgetMiddleware,
                )

                (
                    owner_identity,
                    resource_identity,
                    profile,
                    revision,
                    snapshot_sha256,
                ) = budget_anchor
                if type(continuation_ledger) is not FileBudgetLedger or (
                    resumed_workflow.nodes and expected_control_job_id is None
                ):
                    raise CheckpointError("checkpoint_continuation_ledger_not_established")
                try:
                    continuation_middleware = BudgetMiddleware(
                        BudgetState(),
                        ledger=continuation_ledger,
                        continuation_owner_identity=owner_identity,
                        continuation_resource_identity=resource_identity,
                        continuation_snapshot_anchor=(revision, snapshot_sha256),
                        invocation_settlement_profile=profile,
                    )
                    current_owner, current_resource, current_anchor, snapshot = (
                        continuation_middleware._continuation_state()
                    )
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    raise CheckpointError("checkpoint_continuation_ledger_not_reconciled") from exc
                if (
                    current_owner != owner_identity
                    or current_resource != resource_identity
                    or current_anchor != (revision, snapshot_sha256)
                    or restored_state.budgets.get("run_spent_usd")
                    != snapshot.state.spent.get("run", Decimal(0))
                    or (
                        "run_max_usd" in restored_state.budgets
                        and (
                            "run" not in snapshot.state.limits
                            or restored_state.budgets["run_max_usd"]
                            != snapshot.state.limits["run"].max_usd
                        )
                    )
                    or any(
                        record.status != "committed"
                        for record in snapshot.producer_settlements.values()
                    )
                    or any(
                        record.status != "settled"
                        for record in snapshot.compute_reservations.values()
                    )
                ):
                    raise CheckpointError("checkpoint_continuation_ledger_not_reconciled")
                seen_events: set[str] = set()
                for attempt in core_run.read_runtime_invocation_attempts(
                    store, run_dir / "trace.jsonl", run_id=run_id
                ):
                    outcome = attempt.outcome
                    if outcome is None or outcome.budget_receipt_ref is None:
                        raise CheckpointError("checkpoint_attempt_receipt_binding_not_established")
                    try:
                        receipt = _verify_invocation_settlement_receipt(
                            store,
                            outcome.budget_receipt_ref,
                            outcome.output_refs,
                            run_id=run_id,
                            alias=attempt.basis.node_alias,
                            attempt_id=attempt.basis.attempt_id,
                            basis_ref=attempt.basis_ref,
                            snapshot=snapshot,
                        )
                    except (OSError, RuntimeError, TypeError, ValueError) as exc:
                        raise CheckpointError(
                            "checkpoint_attempt_receipt_binding_not_established"
                        ) from exc
                    if (
                        receipt.event_id in seen_events
                        or receipt.key != "run"
                        or receipt.revision != attempt.basis.budget_start_revision + 1
                        or receipt.revision != outcome.budget_snapshot_revision
                    ):
                        raise CheckpointError("checkpoint_attempt_receipt_binding_not_established")
                    seen_events.add(receipt.event_id)
            elif budget_anchor is None and continuation_ledger is not None:
                raise CheckpointError("checkpoint_unbudgeted_resume_received_ledger")
        elif expected_control_job_id is not None or continuation_ledger is not None:
            raise CheckpointError("checkpoint_owner_restriction_requires_reconciled_resume")
        # A fully completed workflow has no residual node whose declared reads
        # need checking.  Return its durable state without requiring registry
        # implementations for nodes that are no longer executable.
        missing_state_paths: tuple[str, ...] = ()
        if resumed_workflow.nodes:
            resolved_registry: CheckpointRegistry = (
                registry if registry is not None else build_registry_with_builtin_nodes()
            )
            if require_reconciled_attempts and any(
                _state_paths_overlap(path, "last_checkpoint_ref")
                for invocation in resumed_workflow.nodes
                for path in getattr(
                    resolved_registry.get(invocation.node_id).spec, "state_reads", ()
                )
            ):
                raise CheckpointError("checkpoint_attempt_engine_pointer_consumer_unsupported")
            missing_state_paths = _missing_completed_state_paths(
                workflow_spec,
                resumed_workflow,
                completed_nodes=checkpoint.metadata.completed_nodes,
                state=restored_state,
                registry=resolved_registry,
                store=store,
                strict=require_reconciled_attempts,
            )
        execution_workflow = resumed_workflow
        replaying_completed = False
        if missing_state_paths:
            if checkpoint_resume_strategy == "allow_replay":
                # This is the one strategy that may re-run completed nodes. It
                # is explicit and observable; allow_replay is not a warning
                # label attached to the ordinary residual plan.
                emit_degraded_path(
                    component="scientist.checkpoint",
                    operation="resume",
                    reason="checkpoint_resume_replaying_completed_nodes",
                    message=(
                        "Required state written by completed nodes is missing; "
                        "replaying the original workflow was explicitly allowed"
                    ),
                    retryable=False,
                    details={
                        "run_id": run_id,
                        "missing_state_paths": list(missing_state_paths),
                    },
                    log=logger,
                )
                execution_workflow = workflow_spec
                replaying_completed = True
            else:
                raise CheckpointCorruptedError(
                    "checkpoint resume state is incomplete for remaining nodes: "
                    + ", ".join(missing_state_paths)
                )

        if len(resumed_workflow.nodes) == 0:
            return WorkflowExecutionResult(
                state=restored_state,
                report=WorkflowReport(
                    schema_version="1.0",
                    workflow_id=workflow_spec.workflow_id,
                    run_id=run_id,
                    error_policy=workflow_spec.error_policy,
                    status=WorkflowExecutionStatus.OK.value,
                    nodes=[],
                ),
            )

        deadline_at = checkpoint.metadata.execution_deadline_at
        if deadline_at is not None and datetime.now(UTC) >= deadline_at:
            raise WorkflowTimeoutError("Workflow execution deadline expired before resume dispatch")
        if require_reconciled_attempts:
            from polisyos.core import run as core_run
            from polisyos.scientist.orchestration.engine.execution_admission import (
                ExecutionAdmissionError,
                verify_workflow_execution_admission,
            )
            from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

            attempts = core_run.read_runtime_invocation_attempts(
                store, run_dir / "trace.jsonl", run_id=run_id
            )
            if not attempts:
                raise CheckpointError("checkpoint_residual_implementation_not_established")
            first = attempts[0].basis
            execution_admission_ref = first.workflow_execution_admission_ref
            if execution_admission_ref is None or any(
                attempt.basis.workflow_execution_admission_ref != execution_admission_ref
                for attempt in attempts
            ):
                raise CheckpointError("checkpoint_residual_implementation_not_established")
            original_ref = first.workflow_spec_ref
            original_workflow = WorkflowSpec.model_validate(
                load_core_json_artifact(store, original_ref)
            )
            try:
                verify_workflow_execution_admission(
                    store,
                    execution_admission_ref,
                    original_workflow_ref=original_ref,
                    original_workflow=original_workflow,
                    residual_workflow=execution_workflow,
                    registry=resolved_registry,
                    run_id=run_id,
                )
            except (ExecutionAdmissionError, OSError, ValueError) as exc:
                raise CheckpointError("checkpoint_residual_implementation_not_established") from exc
            execution_admission_origin = (original_ref, original_workflow)

        registry_bundle_ref = registry_bundle_ref or restored_state.inputs.get(
            INPUT_REGISTRY_BUNDLE_REF
        )
        if registry_bundle_ref is None:
            raise CheckpointCorruptedError("checkpoint resume registry bundle ref not established")

        # Publication may reach the durable head before the interrupted
        # executor can copy that exact ref into its in-memory state. A
        # reconciled resume has already verified the persisted predecessor
        # pointer against this run's history, so bind the continuation to the
        # exact selected head for the next attempt. Unreconciled resumes retain
        # their stored value and cannot replace a mismatched pointer here.
        if require_reconciled_attempts:
            restored_state.last_checkpoint_ref = head.checkpoint_ref

        ctx = build_execution_context(
            store,
            registry_bundle_ref,
            run_id=run_id,
            resume_run_dir=run_dir,
            foundry=foundry,
            fabric=fabric,
            scholar=scholar,
            lex=lex,
        )

        ctx.run.emit(
            "scientist.checkpoint",
            "CHECKPOINT_RESUMED",
            metrics={
                "resumed_from_sequence": head.sequence_number,
                "completed_nodes_count": len(checkpoint.metadata.completed_nodes),
            },
        )

        hook = CASCheckpointHook(
            store=store,
            run_dir=run_dir,
            sequence_start=head.sequence_number + 1,
            checkpoint_policy=policy,
            tenant_id=checkpoint.metadata.tenant_id,
            cell_id=checkpoint.metadata.cell_id,
            initial_cache_entry_refs=checkpoint.metadata.cache_entry_refs,
            initial_selected_input_refs=(
                checkpoint.metadata.selected_input_refs
                if checkpoint.metadata.selected_input_refs is not None
                else restored_state.inputs
            ),
            initial_completed_nodes=(
                [] if replaying_completed else checkpoint.metadata.completed_nodes
            ),
            initial_completed_node_status_contract=(
                None if replaying_completed else checkpoint.metadata.completed_node_status_contract
            ),
            initial_status_contract_established=(
                replaying_completed
                or checkpoint.metadata.completed_node_status_contract
                == COMPLETED_NODE_STATUS_CONTRACT
            ),
            initial_checkpoint_ref=head.checkpoint_ref,
            initial_state=checkpoint.state,
            initial_chain_depth=head.chain_depth,
            initial_origin_workflow_fingerprint=origin_workflow_fingerprint,
            initial_execution_budget_contract=checkpoint.metadata.execution_budget_contract,
            initial_execution_deadline_at=checkpoint.metadata.execution_deadline_at,
            initial_resource_execution_binding=checkpoint.metadata.resource_execution_binding,
            run_lock_generation=lock.generation,
            **({"unbounded_io": True} if resource_profile is not None else {}),
        )

        runner_config = WorkflowRunnerConfig.from_env()
        if resource_profile is not None and runner_config.backend != "local":
            raise CheckpointError("checkpoint_resource_resume_requires_local_runner")
        if resource_profile is not None and deadline_at is not None:
            raise CheckpointError("checkpoint_resource_deadline_lifetime_not_established")
        if (
            require_reconciled_attempts or deadline_at is not None
        ) and runner_config.backend != "local":
            raise CheckpointError("checkpoint_bounded_resume_requires_local_runner")
        try:
            if (
                deadline_at is not None
                or continuation_middleware is not None
                or require_reconciled_attempts
                or resource_profile is not None
            ):
                from polisyos.scientist.orchestration.engine.runner.local_runner import (
                    LocalWorkflowRunner,
                )
                from polisyos.scientist.orchestration.engine.state_merge import MergeConflictPolicy

                runner = LocalWorkflowRunner(
                    max_parallelism=(
                        1 if continuation_middleware is not None else runner_config.max_parallelism
                    ),
                    merge_conflict_policy=MergeConflictPolicy(runner_config.merge_conflict_policy),
                    workflow_deadline_at=deadline_at,
                    budget_middleware=continuation_middleware,
                    workflow_execution_admission_ref=execution_admission_ref,
                    workflow_execution_admission_origin=execution_admission_origin,
                    strict_budget_attempts=continuation_middleware is not None,
                    **(
                        {
                            "resource_profile": resource_profile,
                            "reservation_dir": reservation_dir,
                            "operation_timeout_s": _resource_remaining(resource_deadline),
                            "resource_deadline_ns": resource_deadline_ns,
                        }
                        if resource_profile is not None
                        else {}
                    ),
                )
            else:
                runner = build_workflow_runner(runner_config)
        except (ImportError, RuntimeError, ValueError) as exc:
            if runner_config.backend != "local":
                emit_degraded_path(
                    component="scientist.checkpoint",
                    operation="resume",
                    reason="distributed_resume_local_fallback",
                    exc=exc,
                    message=(
                        "Configured distributed runner is unavailable during resume; "
                        "falling back to the local runner"
                    ),
                    retryable=False,
                    details={
                        "run_id": run_id,
                        "configured_backend": runner_config.backend,
                    },
                    log=logger,
                )
                runner = build_workflow_runner(
                    runner_config.model_copy(update={"backend": "local"})
                )
            else:
                raise
        remaining = _resource_remaining(resource_deadline)
        execution_coro = runner.execute_workflow(
            execution_workflow,
            restored_state,
            ctx,
            resolved_registry,
            checkpoint_hook=hook,
            checkpoint_cache_seed_refs=checkpoint.metadata.cache_entry_refs,
            max_parallelism=(
                1 if continuation_middleware is not None else runner_config.max_parallelism
            ),
        )
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and running_loop.is_running():
            return run_coro_sync(
                execution_coro,
                **({"timeout_seconds": remaining} if remaining is not None else {}),
            )
        return asyncio.run(execution_coro)
    finally:
        try:
            if ctx is not None:
                ctx.run.suspend_for_resume()
        finally:
            lock.release()


__all__ = [
    "CHECKPOINT_HEAD_FILENAME",
    "CHECKPOINT_HISTORY_FILENAME",
    "CHECKPOINT_KIND",
    "CHECKPOINT_SCHEMA_VERSION",
    "COMPLETED_NODE_STATUS_CONTRACT",
    "RUN_LOCK_FILENAME",
    "CASCheckpointHook",
    "CheckpointArtifact",
    "CheckpointCorruptedError",
    "CheckpointError",
    "CheckpointGCPolicy",
    "CheckpointHead",
    "CheckpointHistory",
    "CheckpointHistoryEntry",
    "CheckpointHook",
    "CheckpointMetadata",
    "CheckpointMetadataConflictError",
    "CheckpointNotFoundError",
    "CheckpointPolicy",
    "CheckpointResumeStrategy",
    "CheckpointResourceExecutionBinding",
    "CheckpointSchemaError",
    "CheckpointScopeMismatchError",
    "CheckpointStatusNotEstablishedError",
    "CheckpointSnapshotMode",
    "CheckpointStore",
    "CheckpointWriteResult",
    "CreatedCheckpoint",
    "FileSystemCheckpointStore",
    "RunLockError",
    "RunLockHandle",
    "WorkflowMismatchError",
    "acquire_run_lock",
    "compute_workflow_fingerprint",
    "create_checkpoint",
    "gc_checkpoints",
    "iter_archived_checkpoint_history",
    "iter_verified_checkpoint_history",
    "load_checkpoint",
    "load_checkpoint_head",
    "load_checkpoint_history",
    "materialize_checkpoint_state",
    "normalize_checkpoint_policy",
    "normalize_checkpoint_resume_strategy",
    "read_run_lock_metadata",
    "resolve_latest_checkpoint",
    "restore_checkpoint_hook_from_runtime_metadata",
    "resume_from_checkpoint",
    "serialize_checkpoint_hook_runtime_metadata",
    "update_checkpoint_head",
]
