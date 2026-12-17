"""Data Plane Orchestrator — single-call ingestion + snapshot production.

Solves the double-fetch problem: instead of ingesting data into CAS and then
re-fetching to build a DataSnapshot, the orchestrator reads ingestion artifacts
from CAS and assembles the snapshot directly.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from polisyos.common.async_tools import run_blocking_async, run_coro_sync
from polisyos.common.logger import get_logger
from polisyos.core.artifacts.async_store import ensure_async_artifact_store
from polisyos.core.artifacts.backends.config import (
    ArtifactStoreConfig,
    build_artifact_store,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.cursor import PartitionCursorState, PartitionSourceProgress
from polisyos.core.contracts.fabric import (
    DataSnapshot,
    DataSnapshotRef,
    EvidenceBundle,
    EvidenceBundleRef,
    RetrievalSummary,
)
from polisyos.fabric.data_plane.cursor_store import (
    AsyncCursorStoreAdapter,
    CursorStore,
    CursorStoreConflict,
)
from polisyos.fabric.quality.processing_guarantees import (
    ProcessingGuarantee,
    ProcessingGuaranteeContract,
)
from polisyos.fabric.storage.tenant_cas import (
    TenantSidecarScope,
    tenant_scoped_cas_root,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime
    from types import ModuleType

    from polisyos.core.artifacts.protocol import (
        AsyncArtifactStore,
        CoreJSONArtifactStore,
        VerifiableArtifactReader,
    )
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
    from polisyos.fabric.connectors import RawHTTPResponseObserver
    from polisyos.fabric.connectors._registry_models import _ConnectorRegistrationBinding
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.ingestion import (
        ConnectorManifestSpec,
        PreTransformFetchResultSink,
    )
    from polisyos.fabric.ingestion.ingestion import FetchRequestTransform, PersistedFetchResultSink
    from polisyos.fabric.ingestion.ingestion_providers import (
        _BatchIngestionDependencies,
    )
    from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader

    ConnectorManifestInput = dict[str, Any] | Path | str | ConnectorManifestSpec

logger = get_logger(__name__)


class SourceCollectionRequiredError(ValueError):
    """A multi-source snapshot has no reconciled consumer-readable materializer."""


@dataclass
class IngestionResult:
    """Unified result from orchestrated ingestion."""

    evidence_bundle_ref: EvidenceBundleRef | None = None
    data_snapshot_ref: DataSnapshotRef | None = None
    datasets_fetched: int = 0
    warnings: list[str] = field(default_factory=list)
    cursor_ref: str | None = None
    mode_effective: str | None = None
    record_session_selected_ref: ArtifactRef | None = None
    status: Literal["completed", "partial", "failed"] = "completed"


def ingestion_is_complete(result: IngestionResult) -> bool:
    """Admit successful consumer effects only for the exact completed outcome.

    Partial/failed/unknown outcomes may retain useful evidence, but cannot mark
    a partition done, feed binding publication, or satisfy replay equivalence.
    """
    return result.status == "completed"


@dataclass(frozen=True)
class IngestionPartition:
    """One independently resumable ingestion partition."""

    partition_id: str
    partition_key: str
    bounds: dict[str, Any]
    source_cursor: str | None = None
    expected_cardinality: int | None = None
    merge_policy: str = "append"
    tenant_id: str | None = None
    time_partition: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PartitionedIngestionPlan:
    """Execution plan for partitioned ingestion."""

    plan_id: str
    connector_id: str
    dataset_id: str
    partition_key: str
    partitions: tuple[IngestionPartition, ...]
    backend_hint: str = "local_async"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PartitionExecutionResult:
    """Execution outcome for one partition."""

    partition_id: str
    status: str
    evidence_bundle_ref: EvidenceBundleRef | None = None
    data_snapshot_ref: DataSnapshotRef | None = None
    cursor_ref: str | None = None
    warnings: tuple[str, ...] = ()
    error: str | None = None


class ExecutionBackend(Protocol):
    """Backend interface for partition execution."""

    backend_id: str
    requires_trust_contract: bool

    async def execute(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]: ...


class LocalAsyncExecutionBackend:
    """Local async backend using bounded gather semantics."""

    backend_id = "local_async"
    requires_trust_contract = False

    def __init__(self, *, max_concurrency: int = 4) -> None:
        self.max_concurrency = max(1, int(max_concurrency))

    async def execute(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]:
        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def _run(
            job: Callable[[], Awaitable[PartitionExecutionResult]],
        ) -> PartitionExecutionResult:
            async with semaphore:
                return await job()

        return list(await asyncio.gather(*[_run(job) for job in jobs]))


class DelegatingExecutionBackend:
    """Base class for optional distributed execution adapters."""

    requires_trust_contract = True

    def __init__(self, backend_id: str, *, cost_notes: str) -> None:
        self.backend_id = backend_id
        self.cost_notes = cost_notes

    async def execute(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]:
        return cast(
            "list[PartitionExecutionResult]",
            await run_blocking_async(self._execute_sync, jobs),
        )

    def _execute_sync(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]:
        raise NotImplementedError


class DaskExecutionBackend(DelegatingExecutionBackend):
    """Partition execution via Dask distributed futures."""

    def __init__(self, *, client_factory: Callable[[], object] | None = None) -> None:
        super().__init__(
            "dask",
            cost_notes=(
                "Uses dask.distributed Client futures for partition fan-out. "
                "Requires the optional 'distributed' dependency."
            ),
        )
        self._client_factory = client_factory or _build_default_dask_client

    def _execute_sync(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]:
        client = self._client_factory()
        close_client = getattr(client, "close", None)
        try:
            payloads = [_serialize_partition_job(job) for job in jobs]
            submit_method = "submit"
            futures = [
                getattr(client, submit_method)(
                    _execute_serialized_partition_job, payload, pure=False
                )
                for payload in payloads
            ]
            gather_method = "gather"
            if hasattr(client, gather_method):
                raw_results = getattr(client, gather_method)(futures)
            else:
                result_method = "result"
                raw_results = [getattr(future, result_method)() for future in futures]
            return [_coerce_partition_result(item) for item in raw_results]
        finally:
            if callable(close_client):
                close_client()


class RayExecutionBackend(DelegatingExecutionBackend):
    """Partition execution via Ray remote tasks."""

    def __init__(self) -> None:
        super().__init__(
            "ray",
            cost_notes=(
                "Uses Ray remote functions for partition fan-out. "
                "Requires the optional 'ray' dependency."
            ),
        )

    def _execute_sync(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]:
        ray = _import_optional_module(
            "ray",
            install_hint="Install 'ray' to use the Ray execution backend.",
        )
        payloads = [_serialize_partition_job(job) for job in jobs]
        started_here = False
        is_initialized_method = "is_initialized"
        if not bool(getattr(ray, is_initialized_method, lambda: False)()):
            init_method = "init"
            getattr(ray, init_method)(ignore_reinit_error=True, include_dashboard=False)
            started_here = True
        try:
            remote_method = "remote"
            remote_fn = getattr(ray, remote_method)(_execute_serialized_partition_job)
            remote_call_method = "remote"
            refs = [getattr(remote_fn, remote_call_method)(payload) for payload in payloads]
            get_method = "get"
            raw_results = getattr(ray, get_method)(refs)
            return [_coerce_partition_result(item) for item in raw_results]
        finally:
            shutdown_method = "shutdown"
            if started_here and hasattr(ray, shutdown_method):
                getattr(ray, shutdown_method)()


class CeleryExecutionBackend(DelegatingExecutionBackend):
    """Partition execution via Celery tasks."""

    def __init__(self, *, app_factory: Callable[[], object] | None = None) -> None:
        super().__init__(
            "celery",
            cost_notes=(
                "Uses Celery task submission for partition fan-out. "
                "Defaults to an eager in-memory app unless the caller supplies a broker-backed app."
            ),
        )
        self._app_factory = app_factory or _build_default_celery_app

    def _execute_sync(
        self,
        jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]],
    ) -> list[PartitionExecutionResult]:
        app = self._app_factory()
        task_factory_method = "task"
        task = getattr(app, task_factory_method)(name="polisyos.fabric.execute_partition_job")(
            _execute_serialized_partition_job
        )
        payloads = [_serialize_partition_job(job) for job in jobs]
        delay_method = "delay"
        result_method = "get"
        raw_results = [
            getattr(getattr(task, delay_method)(payload), result_method)() for payload in payloads
        ]
        return [_coerce_partition_result(item) for item in raw_results]


@dataclass(frozen=True)
class DistributedExecutionTrustContract:
    """Required trust metadata before partition work leaves the local process."""

    lineage_ref: str
    quality_contract_ref: str
    access_classification: str
    replay_ref: str | None = None
    non_replayable_reason: str | None = None
    processing: ProcessingGuaranteeContract | None = None

    @classmethod
    def from_metadata(cls, metadata: dict[str, Any]) -> DistributedExecutionTrustContract:
        missing = [
            key
            for key in ("lineage_ref", "quality_contract_ref", "access_classification")
            if not metadata.get(key)
        ]
        if not (metadata.get("replay_ref") or metadata.get("non_replayable_reason")):
            missing.append("replay_ref_or_non_replayable_reason")
        if missing:
            raise ValueError(
                "distributed execution requires trust metadata: " + ", ".join(sorted(missing))
            )
        processing_payload = metadata.get("processing")
        processing: ProcessingGuaranteeContract | None = None
        if isinstance(processing_payload, ProcessingGuaranteeContract):
            processing = processing_payload
        elif isinstance(processing_payload, dict):
            processing = ProcessingGuaranteeContract.model_validate(processing_payload)
        elif (
            isinstance(processing_payload, str)
            and processing_payload == ProcessingGuarantee.EXACTLY_ONCE_NARROW.value
        ):
            raise ValueError("distributed execution cannot claim exactly_once_narrow without proof")
        return cls(
            lineage_ref=str(metadata["lineage_ref"]),
            quality_contract_ref=str(metadata["quality_contract_ref"]),
            access_classification=str(metadata["access_classification"]),
            replay_ref=(str(metadata["replay_ref"]) if metadata.get("replay_ref") else None),
            non_replayable_reason=(
                str(metadata["non_replayable_reason"])
                if metadata.get("non_replayable_reason")
                else None
            ),
            processing=processing,
        )


def _build_filesystem_artifact_store(cas_root: Path) -> CoreJSONArtifactStore:
    return cast(
        "CoreJSONArtifactStore",
        build_artifact_store(
            ArtifactStoreConfig(backend="filesystem", root=str(cas_root)),
        ),
    )


def build_partitioned_ingestion_plan(
    *,
    connector_id: str,
    dataset_id: str,
    partition_key: str,
    partitions: list[dict[str, Any]],
    merge_policy: str = "append",
    backend_hint: str = "local_async",
    tenant_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    plan_id: str | None = None,
) -> PartitionedIngestionPlan:
    """Build a normalized plan, optionally reusing a registered plan identity."""
    normalized: list[IngestionPartition] = []
    for index, raw in enumerate(partitions):
        raw_bounds = dict(raw.get("bounds", {}))
        normalized.append(
            IngestionPartition(
                partition_id=str(raw.get("partition_id", f"partition-{index}")),
                partition_key=partition_key,
                bounds=raw_bounds,
                source_cursor=raw.get("source_cursor"),
                expected_cardinality=raw.get("expected_cardinality"),
                merge_policy=str(raw.get("merge_policy", merge_policy)),
                tenant_id=raw.get("tenant_id", tenant_id),
                time_partition=raw.get("time_partition"),
                metadata=dict(raw.get("metadata", {})),
            )
        )
    if plan_id is None:
        plan_id = f"{connector_id}:{dataset_id}:{uuid.uuid4().hex[:8]}"
    return PartitionedIngestionPlan(
        plan_id=plan_id,
        connector_id=connector_id,
        dataset_id=dataset_id,
        partition_key=partition_key,
        partitions=tuple(normalized),
        backend_hint=backend_hint,
        metadata=dict(metadata or {}),
    )


def advance_bounded_source_partition(
    *,
    plan: PartitionedIngestionPlan,
    source_reader: FiniteSourceProgressReader,
    connection_config: ConnectionConfig,
    cas_root: Path,
    expected_prior_ref: ArtifactRef | None,
) -> ArtifactRef:
    """Capture a registered whole finite partition and publish its verified cut.

    The caller retains the same plan identity for successors in this source
    incarnation. The returned receipt proves bounded source progress; general
    ingestion, snapshots, provider currentness and publication rights are separate.

    Raises:
        CursorStoreConflict: The source identity or conditional commit does not match.
    """
    from polisyos.fabric.ingestion.partition_capture import (
        capture_verified_partition_source,
        read_verified_partition_capture,
        resolve_partition_capture_access_scope,
    )

    extension = source_reader.extension
    if len(plan.partitions) != 1 or (plan.connector_id, plan.dataset_id, plan.partition_key) != (
        extension.connector_id,
        extension.dataset_id,
        extension.partition_key,
    ):
        raise CursorStoreConflict("plan does not name the one registered bounded source partition")
    partition = plan.partitions[0]
    tenant_id, cell_id = resolve_partition_capture_access_scope()
    if (cell_id is None) != (tenant_id is None):
        raise CursorStoreConflict("partition capture requires a complete tenant and cell")
    if (
        not plan.plan_id
        or not partition.partition_id
        or partition.partition_key != plan.partition_key
        or partition.tenant_id != tenant_id
        or partition.time_partition is not None
    ):
        raise CursorStoreConflict("partition differs from the registered source selector or tenant")
    root = tenant_scoped_cas_root(cas_root, tenant_id) if tenant_id else cas_root
    sidecar_scope = TenantSidecarScope.for_base_root(cas_root, tenant_id, cell_id=cell_id)
    store = _build_filesystem_artifact_store(root)
    cursor_store = CursorStore(store, index_root=sidecar_scope.cursor_index_root)
    if partition.source_cursor is not None:
        prior = cursor_store.find_partition_frontier_state(plan.plan_id, partition.partition_id)
        if prior is None or prior.source_cursor != partition.source_cursor:
            raise CursorStoreConflict("starting cursor differs from the published partition")

    state = PartitionCursorState(
        plan_id=plan.plan_id,
        partition_id=partition.partition_id,
        connector_id=plan.connector_id,
        dataset_id=plan.dataset_id,
        partition_key=partition.partition_key,
        partition_bounds=partition.bounds,
        merge_policy=partition.merge_policy,
        updated_at=_utc_now(),
    )
    attempt = cursor_store.begin_partition_attempt(
        state,
        expected_prior_ref=expected_prior_ref,
        source_reader=source_reader,
        connection=connection_config,
    )
    capture_ref = capture_verified_partition_source(
        store, reader=source_reader, connection=connection_config, attempt_id=attempt.attempt_id
    )
    capture = read_verified_partition_capture(store, capture_ref)
    if (
        partition.expected_cardinality is not None
        and capture.cardinality != partition.expected_cardinality
    ):
        raise CursorStoreConflict("planned row count differs from the verified source cut")
    progress = PartitionSourceProgress(
        plan_id=attempt.plan_id,
        partition_id=attempt.partition_id,
        connector_id=attempt.connector_id,
        dataset_id=attempt.dataset_id,
        partition_key=attempt.partition_key,
        source_cursor=capture.source_cursor,
        cardinality=capture.cardinality,
        recorded_at=_utc_now(),
    )
    return cursor_store.compare_and_commit_partition_state(
        progress,
        expected_prior_ref=expected_prior_ref,
        attempt_fence=attempt,
        verified_receipt=capture_ref,
        source_reader=source_reader,
        connection=connection_config,
    )


def run_partitioned_ingestion(
    *,
    plan: PartitionedIngestionPlan,
    connector_manifest: ConnectorManifestInput,
    source: str,
    license_name: str,
    cas_root: Path,
    connection_config: ConnectionConfig | dict[str, object] | None = None,
    produce_snapshot: bool = True,
    backend: ExecutionBackend | str = "local_async",
    partition_handler: Callable[[IngestionPartition], IngestionResult] | None = None,
) -> list[PartitionExecutionResult]:
    """Execute a partition plan and resume only failed or pending partitions."""
    from polisyos.fabric.ingestion.ingestion_providers import (
        IngestionStoreBindingError,
        resolve_ingestion_sidecar_scope,
    )

    partition_tenants = {partition.tenant_id for partition in plan.partitions}
    declared_tenants = partition_tenants - {None}
    if len(declared_tenants) > 1 or (declared_tenants and None in partition_tenants):
        raise CursorStoreConflict("partition plan mixes tenant scopes")
    plan_tenant = next(iter(declared_tenants), None)
    try:
        sidecar_scope = resolve_ingestion_sidecar_scope(
            Path(cas_root),
            tenant_id=plan_tenant,
        )
    except IngestionStoreBindingError as exc:
        raise CursorStoreConflict("partition plan differs from active tenant/cell scope") from exc
    resolved_root = (
        tenant_scoped_cas_root(Path(cas_root), sidecar_scope.tenant_id)
        if sidecar_scope.tenant_id is not None
        else Path(cas_root)
    )
    if sidecar_scope.tenant_id is None:
        selected_sidecar_scope = TenantSidecarScope.for_base_root(resolved_root, None)
    else:
        selected_sidecar_scope = TenantSidecarScope.for_pre_scoped_store_root(
            resolved_root,
            sidecar_scope.tenant_id,
            cell_id=sidecar_scope.cell_id,
        )
    cursor_index_root = selected_sidecar_scope.cursor_index_root

    store = _build_filesystem_artifact_store(resolved_root)
    cursor_store = AsyncCursorStoreAdapter(
        CursorStore(store, index_root=cursor_index_root),
        timeout_seconds=5.0,
    )
    backend_impl = _resolve_execution_backend(backend)
    _validate_distributed_execution_trust(plan, backend_impl)

    async def _run_partition(partition: IngestionPartition) -> PartitionExecutionResult:
        persisted = await cursor_store.find_partition_state(
            plan.plan_id,
            partition.partition_id,
        )
        if persisted is not None and persisted.status == "succeeded":
            return PartitionExecutionResult(
                partition_id=partition.partition_id,
                status="skipped",
                cursor_ref=persisted.source_cursor,
            )

        await cursor_store.save_partition_state(
            PartitionCursorState(
                plan_id=plan.plan_id,
                partition_id=partition.partition_id,
                connector_id=plan.connector_id,
                dataset_id=plan.dataset_id,
                partition_key=plan.partition_key,
                partition_bounds=partition.bounds,
                source_cursor=partition.source_cursor,
                expected_cardinality=partition.expected_cardinality,
                merge_policy=partition.merge_policy,
                status="running",
                checkpoint_id=(persisted.checkpoint_id if persisted is not None else None),
                updated_at=_utc_now(),
                metadata={
                    **plan.metadata,
                    **partition.metadata,
                },
            )
        )

        try:
            if partition_handler is not None:
                ingestion_result = await run_blocking_async(partition_handler, partition)
            else:
                partition_manifest = _manifest_for_partition(
                    connector_manifest,
                    plan=plan,
                    partition=partition,
                )
                ingestion_result = await run_blocking_async(
                    run_orchestrated_ingestion,
                    connector_manifest=partition_manifest,
                    source=source,
                    license_name=license_name,
                    cas_root=resolved_root,
                    connection_config=connection_config,
                    produce_snapshot=produce_snapshot,
                    sidecar_scope=selected_sidecar_scope,
                )

            completed = ingestion_is_complete(ingestion_result)
            terminal_status = (
                "succeeded"
                if completed
                else ("partial" if ingestion_result.status == "partial" else "failed")
            )
            await cursor_store.save_partition_state(
                PartitionCursorState(
                    plan_id=plan.plan_id,
                    partition_id=partition.partition_id,
                    connector_id=plan.connector_id,
                    dataset_id=plan.dataset_id,
                    partition_key=plan.partition_key,
                    partition_bounds=partition.bounds,
                    source_cursor=(ingestion_result.cursor_ref or partition.source_cursor)
                    if completed
                    else partition.source_cursor,
                    expected_cardinality=partition.expected_cardinality,
                    merge_policy=partition.merge_policy,
                    status=terminal_status,
                    last_error=None
                    if completed
                    else "ingestion_incomplete:" + ingestion_result.status,
                    checkpoint_id=ingestion_result.cursor_ref
                    if completed
                    else (persisted.checkpoint_id if persisted else None),
                    updated_at=_utc_now(),
                    metadata={
                        **plan.metadata,
                        **partition.metadata,
                    },
                )
            )
            return PartitionExecutionResult(
                partition_id=partition.partition_id,
                status=terminal_status,
                evidence_bundle_ref=ingestion_result.evidence_bundle_ref,
                data_snapshot_ref=ingestion_result.data_snapshot_ref if completed else None,
                cursor_ref=ingestion_result.cursor_ref if completed else None,
                warnings=tuple(ingestion_result.warnings),
            )
        except Exception as exc:
            await cursor_store.save_partition_state(
                PartitionCursorState(
                    plan_id=plan.plan_id,
                    partition_id=partition.partition_id,
                    connector_id=plan.connector_id,
                    dataset_id=plan.dataset_id,
                    partition_key=plan.partition_key,
                    partition_bounds=partition.bounds,
                    source_cursor=partition.source_cursor,
                    expected_cardinality=partition.expected_cardinality,
                    merge_policy=partition.merge_policy,
                    status="failed",
                    last_error=str(exc),
                    checkpoint_id=(persisted.checkpoint_id if persisted is not None else None),
                    updated_at=_utc_now(),
                    metadata={
                        **plan.metadata,
                        **partition.metadata,
                    },
                )
            )
            return PartitionExecutionResult(
                partition_id=partition.partition_id,
                status="failed",
                error=str(exc),
            )

    def _make_partition_job(
        partition: IngestionPartition,
    ) -> Callable[[], Awaitable[PartitionExecutionResult]]:
        async def _job() -> PartitionExecutionResult:
            return await _run_partition(partition)

        return _job

    jobs: list[Callable[[], Awaitable[PartitionExecutionResult]]] = [
        _make_partition_job(partition) for partition in plan.partitions
    ]
    result: list[PartitionExecutionResult] = run_coro_sync(backend_impl.execute(jobs))
    return result


def run_orchestrated_ingestion(
    *,
    connector_manifest: ConnectorManifestInput,
    source: str,
    license_name: str,
    cas_root: Path,
    connection_config: ConnectionConfig | dict[str, object] | None = None,
    produce_snapshot: bool = True,
    tenant_id: str | None = None,
    ingestion_dependencies: _BatchIngestionDependencies | None = None,
    sidecar_scope: TenantSidecarScope | None = None,
    raw_result_sink: PreTransformFetchResultSink | None = None,
    request_transform: FetchRequestTransform | None = None,
    persisted_result_sink: PersistedFetchResultSink | None = None,
    continue_on_fetch_error: bool = False,
    raw_http_response_observer: RawHTTPResponseObserver | None = None,
    _live_acquire_permit: object | None = None,
    _registration_binding: _ConnectorRegistrationBinding | None = None,
    cache_namespace: str | None = None,
) -> IngestionResult:
    """Run ingestion and optionally produce a DataSnapshot.

    This avoids the double-fetch problem: data is fetched once during
    ingestion, cached in CAS, and the snapshot is built from cached
    artifacts. ``cache_namespace`` scopes the index without changing the CAS writer.
    """
    from polisyos.fabric.data_plane.streaming import normalize_connection_config
    from polisyos.fabric.ingestion import (
        resolve_ingestion_dependencies,
        run_connectors_ingestion,
    )
    from polisyos.fabric.ingestion.ingestion_providers import (
        resolve_ingestion_sidecar_scope,
        resolve_ingestion_store,
    )

    normalized_connection_config = normalize_connection_config(connection_config)
    dependencies = ingestion_dependencies or resolve_ingestion_dependencies()
    scope = resolve_ingestion_sidecar_scope(
        Path(cas_root),
        sidecar_scope=sidecar_scope,
        tenant_id=tenant_id,
    )
    resolved_cas_root = scope.base_root

    source_failures: list[tuple[str, str, str]] = []

    def _record_fetch_failure(connector_id: str, dataset_id: str, failure_type: str) -> None:
        source_failures.append((connector_id, dataset_id, failure_type))

    evidence_ref = run_connectors_ingestion(
        connector_manifest=connector_manifest,
        source=source,
        license_name=license_name,
        cas_root=resolved_cas_root,
        connection_config=normalized_connection_config,
        dependencies=dependencies,
        sidecar_scope=scope,
        raw_result_sink=raw_result_sink,
        request_transform=request_transform,
        persisted_result_sink=persisted_result_sink,
        continue_on_fetch_error=continue_on_fetch_error,
        fetch_failure_sink=_record_fetch_failure,
        raw_http_response_observer=raw_http_response_observer,
        _live_acquire_permit=_live_acquire_permit,
        _registration_binding=_registration_binding,
        cache_namespace=cache_namespace,
    )

    dataset_count = 0
    if hasattr(connector_manifest, "datasets"):
        dataset_count = len(connector_manifest.datasets)
    elif isinstance(connector_manifest, dict):
        dataset_count = len(connector_manifest.get("datasets", []))
    datasets_fetched = max(0, dataset_count - len(source_failures))
    warnings = [
        f"source_fetch_failed:{connector_id}:{dataset_id}:{failure_type}"
        for connector_id, dataset_id, failure_type in source_failures
    ]

    # Partial source sets remain inspectable as evidence, but cannot produce
    # an ordinary completed snapshot or downstream input bindings.
    status = (
        "partial"
        if source_failures and datasets_fetched
        else ("failed" if source_failures else "completed")
    )
    if not produce_snapshot or evidence_ref is None or source_failures:
        return IngestionResult(
            evidence_bundle_ref=evidence_ref,
            data_snapshot_ref=None,
            datasets_fetched=datasets_fetched,
            warnings=warnings,
            status=status,
        )

    cas_store = resolve_ingestion_store(
        resolved_cas_root,
        dependencies,
        sidecar_scope=scope,
    )
    try:
        snapshot_ref = run_coro_sync(
            _build_snapshot_from_evidence_async(
                store=ensure_async_artifact_store(cas_store),
                evidence_ref=evidence_ref,
                datasets_fetched=datasets_fetched,
                source=source,
            )
        )
    except SourceCollectionRequiredError:
        return IngestionResult(
            evidence_bundle_ref=evidence_ref,
            datasets_fetched=datasets_fetched,
            warnings=[*warnings, "multi_source_snapshot_materializer_not_established"],
            status="partial",
        )

    return IngestionResult(
        evidence_bundle_ref=evidence_ref,
        data_snapshot_ref=snapshot_ref,
        datasets_fetched=datasets_fetched,
        warnings=warnings,
    )


def _ingestion_snapshot_write_options(snapshot: DataSnapshot) -> ArtifactWriteOptions:
    """Return the manifest options owned by the ingestion snapshot writer."""
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions

    if snapshot.evidence_ref is None or snapshot.quality_report_ref is None:
        raise ValueError("ingestion_snapshot_required_refs_missing")
    return ArtifactWriteOptions(
        kind="fabric.data_snapshot",
        media_type="application/json",
        schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
        inputs=[
            input_ref_from_artifact_ref(snapshot.evidence_ref, role="evidence_ref"),
            input_ref_from_artifact_ref(snapshot.data_ref, role="data_ref"),
            input_ref_from_artifact_ref(snapshot.quality_report_ref, role="quality_report_ref"),
        ],
    )


def _retrieval_summary_write_options() -> ArtifactWriteOptions:
    """Return the manifest options owned by the retrieval summary writer."""
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions

    return ArtifactWriteOptions(
        kind=RetrievalSummary.ARTIFACT_KIND,
        media_type=RetrievalSummary.ARTIFACT_MEDIA_TYPE,
        schema=SchemaInfo(
            name=RetrievalSummary.ARTIFACT_SCHEMA_NAME,
            version=RetrievalSummary.ARTIFACT_SCHEMA_VERSION,
        ),
    )


def verify_live_ingestion_snapshot_profile(
    store: VerifiableArtifactReader,
    ref: ArtifactRef,
    snapshot: DataSnapshot,
) -> None:
    """Verify the exact selected manifest produced by the live snapshot writer.

    Args:
        store: Read-only CAS with selected-view integrity verification.
        ref: Selected snapshot reference to reopen.
        snapshot: Decoded snapshot expected to match the stored canonical bytes.

    Raises:
        ValueError: If a required selected view is absent or its bytes and full
            manifest do not match the ingestion writer's contract.

    This checks the snapshot and retrieval-summary writer profiles and the
    selected direct inputs' integrity. It does not establish the bundle/data
    owner profiles, source authority, quality assessment, or currentness.
    """
    from dataclasses import replace

    from polisyos.core.artifacts import (
        artifact_manifest_profile_projection,
        artifact_manifest_profile_sha256,
        expected_artifact_manifest_for_write,
    )
    from polisyos.core.artifacts.manifest import CanonInfo
    from polisyos.core.canon import from_canonical_bytes, to_canonical_bytes

    if not isinstance(ref, ArtifactRef) or ref.manifest_profile_sha256 is None:
        raise ValueError("live_snapshot_profile_required")
    try:
        selected = ArtifactRef.model_validate(ref.model_dump(mode="python"))
        validated = DataSnapshot.model_validate(snapshot.model_dump(mode="python"))
        required_refs = (
            validated.data_ref,
            validated.evidence_ref,
            validated.quality_report_ref,
        )
        if any(item is None or item.manifest_profile_sha256 is None for item in required_refs):
            raise ValueError("live_snapshot_profile_required")
        # Reconstruct the fields populated by the owner; any additional
        # non-default field is not an ingestion snapshot from this writer.
        writer_snapshot = DataSnapshot(
            data_ref=validated.data_ref,
            evidence_ref=validated.evidence_ref,
            quality_report_ref=validated.quality_report_ref,
            stats=validated.stats,
            notes=validated.notes,
        )
        if writer_snapshot != validated:
            raise ValueError("live_snapshot_profile_drift")
        if not store.has(selected) or not store.verify(selected).ok:
            raise ValueError("live_snapshot_profile_drift")
        for item in required_refs:
            if item is None or not store.has(item) or not store.verify(item).ok:
                raise ValueError("live_snapshot_profile_drift")
        manifest = store.get_manifest(selected)
        payload = store.get_bytes(selected)
        canon_spec = CanonSpec(forbid_floats=False)
        if payload != to_canonical_bytes(validated, canon_spec):
            raise ValueError("live_snapshot_profile_drift")
        expected = expected_artifact_manifest_for_write(
            artifact_id=selected.artifact_id,
            data=payload,
            opts=replace(
                _ingestion_snapshot_write_options(validated),
                canon=CanonInfo.from_spec(canon_spec),
            ),
            created_at=manifest.created_at,
        )
        if (
            selected.kind != "fabric.data_snapshot"
            or selected.media_type != "application/json"
            or artifact_manifest_profile_sha256(manifest) != selected.manifest_profile_sha256
            or artifact_manifest_profile_projection(manifest)
            != artifact_manifest_profile_projection(expected)
            or manifest != expected
        ):
            raise ValueError("live_snapshot_profile_drift")
        evidence_ref = validated.evidence_ref
        quality_ref = validated.quality_report_ref
        if evidence_ref is None or quality_ref is None:
            raise ValueError("live_snapshot_profile_required")
        bundle = EvidenceBundle.model_validate(from_canonical_bytes(store.get_bytes(evidence_ref)))
        quality_manifest = store.get_manifest(quality_ref)
        quality_bytes = store.get_bytes(quality_ref)
        summary = RetrievalSummary.model_validate(from_canonical_bytes(quality_bytes))
        expected_quality = expected_artifact_manifest_for_write(
            artifact_id=quality_ref.artifact_id,
            data=quality_bytes,
            opts=replace(
                _retrieval_summary_write_options(),
                canon=CanonInfo.from_spec(canon_spec),
            ),
            created_at=quality_manifest.created_at,
        )
        datasets_fetched = validated.stats.get("datasets_fetched")
        if (
            quality_ref.kind != RetrievalSummary.ARTIFACT_KIND
            or quality_ref.media_type != RetrievalSummary.ARTIFACT_MEDIA_TYPE
            or artifact_manifest_profile_sha256(quality_manifest)
            != quality_ref.manifest_profile_sha256
            or artifact_manifest_profile_projection(quality_manifest)
            != artifact_manifest_profile_projection(expected_quality)
            or quality_manifest != expected_quality
            or quality_bytes != to_canonical_bytes(summary, canon_spec)
            or summary.assessment_status != "not_assessed"
            or type(datasets_fetched) is not int
            or summary.observed_counts != {"datasets_fetched": datasets_fetched}
            or summary.source != validated.stats.get("source")
            or summary.source_refs != [validated.data_ref]
            or summary.source_refs != bundle.sources
            or summary.notes != bundle.notes
        ):
            raise ValueError("live_snapshot_profile_drift")
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "live_snapshot_profile_required":
            raise
        raise ValueError("live_snapshot_profile_drift") from exc


async def _build_snapshot_from_evidence_async(
    *,
    store: AsyncArtifactStore,
    evidence_ref: EvidenceBundleRef,
    datasets_fetched: int,
    source: str,
    data_ref_override: ArtifactRef | None = None,
) -> DataSnapshotRef | None:
    """Build a DataSnapshot from evidence bundle artifacts in CAS."""
    from polisyos.core.artifacts import aload_core_json_artifact

    evidence_payload = await aload_core_json_artifact(store, evidence_ref)
    evidence_bundle = EvidenceBundle.model_validate(evidence_payload)

    if not evidence_bundle.sources:
        logger.warning("orchestrator: evidence bundle has no sources, skipping snapshot")
        return None

    if data_ref_override is not None:
        # Namespaced materialization has already reconciled the entire original
        # evidence denominator. Its derived bundle must point to exactly this
        # consumer-readable artifact, never a caller-selected subset.
        if len(evidence_bundle.sources) != 1 or artifact_ref_identity_key(
            evidence_bundle.sources[0]
        ) != artifact_ref_identity_key(data_ref_override):
            raise ValueError("materialized snapshot evidence does not cover its actual data_ref")
        data_ref = data_ref_override
    else:
        # Existing live acquisition uses one cached-result source and retains
        # its owner-specific decoding contract. Multi-source callers must use
        # an explicit, reconciled materializer rather than silently choosing A.
        if len(evidence_bundle.sources) != 1:
            raise SourceCollectionRequiredError(
                "multi-source snapshot requires a reconciled materializer"
            )
        data_ref = evidence_bundle.sources[0]

    # Persist retrieval observations without presenting them as an assessment.
    quality_payload = RetrievalSummary(
        assessment_status="not_assessed",
        source=f"orchestrated_ingestion:{source}",
        source_refs=evidence_bundle.sources,
        observed_counts={"datasets_fetched": datasets_fetched},
        notes=evidence_bundle.notes,
    )
    quality_ref = await store.put_json(
        quality_payload,
        _retrieval_summary_write_options(),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    snapshot = DataSnapshot(
        data_ref=data_ref,
        evidence_ref=evidence_ref,
        quality_report_ref=quality_ref,
        stats={
            "datasets_fetched": datasets_fetched,
            "source": f"orchestrated_ingestion:{source}",
        },
        notes=[
            "fabric.data_plane.orchestrator",
            f"datasets={datasets_fetched}",
        ],
    )

    snapshot_art_ref = await store.put_json(
        snapshot,
        _ingestion_snapshot_write_options(snapshot),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return DataSnapshotRef.model_validate(snapshot_art_ref.model_dump(mode="python"))


def _resolve_execution_backend(backend: ExecutionBackend | str) -> ExecutionBackend:
    if not isinstance(backend, str):
        return backend
    if backend == "local_async":
        return LocalAsyncExecutionBackend()
    if backend == "dask":
        return DaskExecutionBackend()
    if backend == "ray":
        return RayExecutionBackend()
    if backend == "celery":
        return CeleryExecutionBackend()
    raise ValueError(f"Unknown execution backend: {backend!r}")


def _validate_distributed_execution_trust(
    plan: PartitionedIngestionPlan,
    backend: ExecutionBackend,
) -> None:
    """Fail closed before distributed adapters can bypass trust metadata."""

    if not getattr(backend, "requires_trust_contract", False):
        return
    trust_contract = DistributedExecutionTrustContract.from_metadata(plan.metadata)
    processing = trust_contract.processing
    if (
        processing is not None
        and ProcessingGuarantee(processing.guarantee) == ProcessingGuarantee.EXACTLY_ONCE_NARROW
        and processing.atomicity_proof is None
    ):
        raise ValueError("distributed exactly_once_narrow requires atomicity proof")


def _manifest_for_partition(
    connector_manifest: ConnectorManifestInput,
    *,
    plan: PartitionedIngestionPlan,
    partition: IngestionPartition,
) -> ConnectorManifestInput:
    manifest = copy.deepcopy(connector_manifest)
    if not isinstance(manifest, dict):
        return manifest
    datasets = list(manifest.get("datasets", []))
    updated_datasets: list[dict[str, Any]] = []
    for dataset in datasets:
        if (
            str(dataset.get("connector_id", "")) == plan.connector_id
            and str(dataset.get("dataset_id", "")) == plan.dataset_id
        ):
            updated = dict(dataset)
            merged_filters = dict(updated.get("filters", {}))
            for key, value in partition.bounds.items():
                if isinstance(value, list):
                    merged_filters[str(key)] = list(value)
                else:
                    merged_filters[str(key)] = [str(value)]
            updated["filters"] = merged_filters
            updated_datasets.append(updated)
        else:
            updated_datasets.append(dict(dataset))
    manifest["datasets"] = updated_datasets
    manifest["partition"] = {
        "plan_id": plan.plan_id,
        "partition_id": partition.partition_id,
        "partition_key": partition.partition_key,
        "merge_policy": partition.merge_policy,
        "bounds": partition.bounds,
        "tenant_id": partition.tenant_id,
        "time_partition": partition.time_partition,
    }
    return manifest


def _utc_now() -> datetime:
    from polisyos.fabric.data_plane.temporal import utc_now

    return utc_now()


def _serialize_partition_job(
    job: Callable[[], Awaitable[PartitionExecutionResult]],
) -> bytes:
    serializer = _resolve_job_serializer()
    dumps_method = "dumps"
    try:
        return cast("bytes", getattr(serializer, dumps_method)(job))
    except Exception as exc:
        raise RuntimeError(
            "Failed to serialize partition job for distributed execution. "
            "Install 'cloudpickle' or use a top-level partition handler."
        ) from exc


def _execute_serialized_partition_job(payload: bytes) -> dict[str, Any]:
    serializer = _resolve_job_serializer()
    loads_method = "loads"
    job = getattr(serializer, loads_method)(payload)
    result = asyncio.run(job())
    return asdict(result)


def _coerce_partition_result(
    payload: PartitionExecutionResult | dict[str, Any],
) -> PartitionExecutionResult:
    if isinstance(payload, PartitionExecutionResult):
        return payload
    if isinstance(payload, dict):
        return PartitionExecutionResult(**payload)
    raise TypeError(f"Unsupported partition execution payload: {type(payload)!r}")


def _resolve_job_serializer() -> object:
    try:
        return importlib.import_module("cloudpickle")
    except ModuleNotFoundError:
        import pickle

        return pickle


def _import_optional_module(name: str, *, install_hint: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        raise RuntimeError(install_hint) from exc


def _build_default_dask_client() -> object:
    distributed = _import_optional_module(
        "distributed",
        install_hint="Install 'distributed' to use the Dask execution backend.",
    )
    client_cls = getattr(distributed, "Client", None)
    if client_cls is None:
        raise RuntimeError("Dask execution backend requires distributed.Client")
    return client_cls(processes=False, threads_per_worker=1)


def _build_default_celery_app() -> object:
    celery_module = _import_optional_module(
        "celery",
        install_hint="Install 'celery' to use the Celery execution backend.",
    )
    celery_cls = getattr(celery_module, "Celery", None)
    if celery_cls is None:
        raise RuntimeError("Celery execution backend requires celery.Celery")
    app = celery_cls(
        "polisyos.fabric.orchestrator",
        broker="memory://",
        backend="cache+memory://",
    )
    app.conf.task_always_eager = True
    app.conf.task_store_eager_result = True
    return app


__all__ = [
    "CeleryExecutionBackend",
    "DaskExecutionBackend",
    "DelegatingExecutionBackend",
    "DistributedExecutionTrustContract",
    "ExecutionBackend",
    "IngestionPartition",
    "IngestionResult",
    "LocalAsyncExecutionBackend",
    "PartitionExecutionResult",
    "PartitionedIngestionPlan",
    "RayExecutionBackend",
    "build_partitioned_ingestion_plan",
    "run_orchestrated_ingestion",
    "run_partitioned_ingestion",
]
