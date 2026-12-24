"""Cache run manifests and expose filtered/paginated runtime index views.

`RunIndexService` adapts persisted Core run directories into immutable
`IndexedRunRecord` snapshots and keeps a short-lived in-memory index for
`/runs` and dependent debug/lineage endpoints.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    artifact_ref_identity_key,
    with_ambient_ownership_enforcement_if_supported,
)
from polisyos.core.contracts.runtime import CursorPage, RunDetails, RunSummary, SourceKind
from polisyos.scientist.validation.decision_validity import (
    DecisionMonitoringCostAssessmentReader,
    DecisionValidityService,
    MonitoringConsentRecordReader,
)

from .adapters.core_run import CoreRunAdapterResult, load_core_run

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from polisyos.core.artifacts.protocol import ArtifactStore


@dataclass(frozen=True)
class IndexedRunRecord:
    """Join a run manifest, API summary/details DTOs, and local file pointers."""

    run_id: str
    source_kind: SourceKind
    details: RunDetails
    summary: RunSummary
    run_dir: Path
    trace_path: Path | None
    workflow_report_ref: ArtifactRef | None
    experiment_state_ref: ArtifactRef | None
    decision_packet_ref: ArtifactRef | None
    manifest_errors: tuple[dict[str, Any], ...]
    sort_mtime_ns: int = 0


@dataclass(frozen=True)
class _RunDirFingerprint:
    """Cheap change detector for one run directory."""

    trace_mtime_ns: int
    trace_size: int
    finalize_journal_mtime_ns: int
    finalize_journal_size: int


@dataclass(frozen=True)
class _OutputJobProducer:
    """Identify one persisted job output producer in its owner scope."""

    tenant_id: str
    cell_id: str
    control_job_id: str


@dataclass(frozen=True)
class _RunIndexEntry:
    """Small complete-catalogue row retained independently from decoded details."""

    run_id: str
    run_dir: Path
    fingerprint: _RunDirFingerprint
    summary: RunSummary
    artifact_tenants: tuple[tuple[str, str], ...]
    output_job_producers: tuple[tuple[tuple[str, str, str, str | None], _OutputJobProducer], ...]
    sort_mtime_ns: int


@dataclass(frozen=True)
class _CachedIndexedRun:
    """One bounded full record associated with its source generation."""

    run_dir: Path
    fingerprint: _RunDirFingerprint
    record: IndexedRunRecord


@dataclass(frozen=True)
class _RunIndexSnapshot:
    """One complete catalogue generation and its separately bounded detail cache."""

    entries_by_path: Mapping[Path, _RunIndexEntry]
    entries_by_id: Mapping[str, _RunIndexEntry]
    artifact_tenants: Mapping[str, frozenset[str]]
    output_job_producers: Mapping[tuple[str, str, str, str | None], frozenset[_OutputJobProducer]]
    decoded_cache: OrderedDict[str, _CachedIndexedRun]
    decoded_cache_lock: Any
    built_at: float
    decision_validity_generation_ref: str | None


class RunIndexService:
    """Provide TTL-refreshed run listings and artifact-to-tenant lookups.

    The index is rebuilt from `core_runs_root` on demand and cached for
    `refresh_ttl_seconds`. The complete run summaries and artifact-owner map
    remain indexed independently from the bounded cache of full decoded run
    records. Invalid pagination cursors raise `ValueError`, and unknown run ids
    raise `KeyError`.
    """

    def __init__(
        self,
        *,
        store: ArtifactStore,
        core_runs_root: Path,
        refresh_ttl_seconds: float = 2.0,
        max_cached_runs: int = 10_000,
        metrics: Any | None = None,
    ) -> None:
        self._store = store
        self._core_runs_root = core_runs_root
        self._refresh_ttl_seconds = max(refresh_ttl_seconds, 0.1)
        self._max_cached_decoded_records = max(int(max_cached_runs), 1)
        self._metrics = metrics
        self._decision_validity_service = DecisionValidityService(
            with_ambient_ownership_enforcement_if_supported(store)
        )
        self._refresh_lock = threading.Lock()
        self._snapshot = _RunIndexSnapshot(
            entries_by_path=MappingProxyType({}),
            entries_by_id=MappingProxyType({}),
            artifact_tenants=MappingProxyType({}),
            output_job_producers=MappingProxyType({}),
            decoded_cache=OrderedDict(),
            decoded_cache_lock=threading.RLock(),
            built_at=0.0,
            decision_validity_generation_ref=(
                self._decision_validity_service.current_projection_generation_ref()
            ),
        )

    def bind_monitoring_consent_authorities(
        self,
        *,
        record_reader: MonitoringConsentRecordReader,
        cost_assessment_reader: DecisionMonitoringCostAssessmentReader | None = None,
    ) -> None:
        """Bind exact consent and cost readers before the runtime begins serving."""
        self._decision_validity_service.bind_monitoring_consent_authorities(
            record_reader=record_reader,
            cost_assessment_reader=cost_assessment_reader,
        )

    @property
    def store(self) -> ArtifactStore:
        """Return the CAS store used by downstream services."""
        return self._store

    def refresh(self, *, force: bool = False) -> None:
        """Rebuild the cached index when TTL expired or `force=True`."""
        with self._refresh_lock:
            self._refresh_locked(force=force)

    def _refresh_locked(self, *, force: bool) -> None:
        """Refresh while serializing publishers for this service instance."""
        now = time.monotonic()
        validity_generation = self._decision_validity_service.current_projection_generation_ref()
        snapshot = self._snapshot
        if snapshot.built_at > 0.0:
            self._record_cache_staleness(now - snapshot.built_at)
        if (
            not force
            and validity_generation == snapshot.decision_validity_generation_ref
            and (now - snapshot.built_at) < self._refresh_ttl_seconds
        ):
            self._record_cache_event(operation="refresh", outcome="cache_hit")
            return
        started = time.perf_counter()
        next_snapshot = self._refresh_index_incremental()
        self._snapshot = next_snapshot
        self._record_cache_event(operation="refresh", outcome="incremental_rebuild")
        self._record_cache_rebuild(
            duration_seconds=time.perf_counter() - started,
            item_count=len(next_snapshot.entries_by_id),
        )

    def list_runs(
        self,
        *,
        limit: int = 50,
        cursor: str | None = None,
        q: str | None = None,
        status: str | None = None,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        tenant_id: str | None = None,
        cell_id: str | None = None,
    ) -> tuple[list[RunSummary], CursorPage]:
        """Return one cursor page of run summaries after applying filters.

        Args:
            limit: Requested page size; clamped to the `[1, 200]` API range.
            cursor: Integer offset encoded as a string, or `None` for the first
                page.
            q: Optional case-insensitive substring search applied to run id,
                status, and source kind before pagination.
            status: Optional case-insensitive run status filter.
            from_ts: Optional inclusive lower bound on `started_at`.
            to_ts: Optional inclusive upper bound on `started_at`.
            tenant_id: Optional tenant filter; runs without a tenant are omitted
                when this filter is set.
            cell_id: Optional exact cell filter applied before pagination.

        Returns:
            A `(summaries, page)` tuple where `page.next_cursor` carries the next
            integer offset when more runs are available.

        Raises:
            ValueError: If `cursor` is not a non-negative integer string.
        """
        self.refresh()
        normalized_from = _as_utc(from_ts)
        normalized_to = _as_utc(to_ts)
        normalized_query = q.strip().lower() if isinstance(q, str) and q.strip() else None
        status_normalized = status.lower() if isinstance(status, str) else None

        for _ in range(3):
            snapshot = self._snapshot
            entries = [
                entry
                for entry in snapshot.entries_by_id.values()
                if _matches_run_filters(
                    entry.summary,
                    status=status_normalized,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    from_ts=normalized_from,
                    to_ts=normalized_to,
                    query=normalized_query,
                )
            ]
            entries.sort(key=_entry_sort_key)

            offset = _parse_cursor(cursor)
            page_limit = min(max(int(limit), 1), 200)
            page_entries = entries[offset : offset + page_limit]
            try:
                page_items = [
                    self.with_current_validity(self._record_for_entry(entry, snapshot))
                    for entry in page_entries
                ]
            except KeyError:
                if snapshot is self._snapshot:
                    raise
                continue
            if snapshot is not self._snapshot:
                continue

            next_cursor = None
            if offset + page_limit < len(entries):
                next_cursor = str(offset + page_limit)
            page = CursorPage(
                limit=page_limit,
                cursor=cursor,
                next_cursor=next_cursor,
                count=len(page_items),
                total=len(entries),
            )
            return [item.summary for item in page_items], page
        raise RuntimeError("run_index_generation_changed_during_list")

    def get_run(self, run_id: str) -> IndexedRunRecord:
        """Return an indexed run with current decision validity when visible."""
        return self.with_current_validity(self.get_run_metadata(run_id))

    def get_run_metadata(self, run_id: str) -> IndexedRunRecord:
        """Return persisted run metadata for ownership resolution before authorization.

        Raises:
            KeyError: If the run is unknown after refreshing the cache.
        """
        self.refresh()
        snapshot = self._snapshot
        entry = snapshot.entries_by_id.get(run_id)
        if entry is None:
            self._record_cache_event(operation="lookup_run", outcome="miss")
            raise KeyError(run_id)
        self._record_cache_event(operation="lookup_run", outcome="hit")
        return self._record_for_entry(entry, snapshot)

    def with_current_validity(self, record: IndexedRunRecord) -> IndexedRunRecord:
        """Overlay the current validity visible to the active owner."""

        if record.decision_packet_ref is None:
            return record
        evaluation = self._decision_validity_service.read_run_index_projection(
            record.decision_packet_ref
        )
        if evaluation is None:
            return record
        superseded_by_ref = None
        if evaluation.superseded_by_ref:
            superseded_by_ref = self._decision_validity_service.read_registered_packet_ref(
                evaluation.superseded_by_ref
            ) or ArtifactRef(
                artifact_id=ArtifactID.model_validate(evaluation.superseded_by_ref),
                kind=record.decision_packet_ref.kind,
                media_type=record.decision_packet_ref.media_type,
            )
        validity = {
            "decision_validity_status": evaluation.status,
            "decision_validity_checked_at": evaluation.evaluated_at,
            "decision_review_required": bool(evaluation.review_required),
            "decision_superseded_by_ref": superseded_by_ref,
        }
        return IndexedRunRecord(
            run_id=record.run_id,
            source_kind=record.source_kind,
            details=record.details.model_copy(update=validity),
            summary=record.summary.model_copy(update=validity),
            run_dir=record.run_dir,
            trace_path=record.trace_path,
            workflow_report_ref=record.workflow_report_ref,
            experiment_state_ref=record.experiment_state_ref,
            decision_packet_ref=record.decision_packet_ref,
            manifest_errors=record.manifest_errors,
            sort_mtime_ns=record.sort_mtime_ns,
        )

    def get_artifact_tenants(self, artifact_id: str) -> frozenset[str]:
        """Return every tenant whose indexed run references an artifact id."""
        self.refresh()
        snapshot = self._snapshot
        tenant_ids = snapshot.artifact_tenants.get(artifact_id, frozenset())
        self._record_cache_event(
            operation="lookup_artifact_tenant",
            outcome="hit" if tenant_ids else "miss",
        )
        return tenant_ids

    def get_artifact_tenant(self, artifact_id: str) -> str | None:
        """Return the sole indexed tenant, or `None` when ownership is absent/ambiguous."""
        tenant_ids = self.get_artifact_tenants(artifact_id)
        if len(tenant_ids) != 1:
            return None
        return next(iter(tenant_ids))

    def output_job_ids(
        self,
        ref: ArtifactRef,
        *,
        tenant_id: str,
        cell_id: str,
        dependencies: tuple[ArtifactRef, ...] = (),
    ) -> tuple[str, ...]:
        """Return every job whose persisted output exactly matches `ref` in scope.

        Only committed Core run outputs with a persisted control-job id and an
        established tenant/cell pair are eligible. Inputs and legacy runs remain
        visible through their existing index surfaces, but do not establish a
        job-output association.

        Args:
            ref: Exact selected artifact reference, including its manifest profile.
            tenant_id: Required owner tenant for the lookup.
            cell_id: Required owner cell for the lookup.
            dependencies: Resolved producer views of an authorized derivative.

        Returns:
            Sorted unique control-job ids for matching persisted output producers.

        Raises:
            TypeError: If `ref` is not an `ArtifactRef`.
        """
        if type(ref) is not ArtifactRef:
            raise TypeError("run_index_output_job_ref_invalid")
        if not tenant_id or not cell_id:
            return ()
        self.refresh()
        producers = self._snapshot.output_job_producers
        job_ids = tuple(
            sorted(
                {
                    producer.control_job_id
                    for view in (ref, *dependencies)
                    for producer in producers.get(artifact_ref_identity_key(view), ())
                    if producer.tenant_id == tenant_id and producer.cell_id == cell_id
                }
            )
        )
        self._record_cache_event(
            operation="lookup_output_job",
            outcome="hit" if job_ids else "miss",
        )
        return job_ids

    def resolve_root_artifact_refs(
        self,
        run: IndexedRunRecord,
        *,
        requested_root_ids: list[str] | None = None,
    ) -> list[ArtifactID | ArtifactRef]:
        """Resolve lineage roots while preserving persisted typed artifact refs.

        Explicit ID overrides remain unqualified. Without an override, the
        method prefers persisted root refs and falls back to the decision packet
        ref, preserving the selected manifest profile where present.

        Raises:
            ValueError: If any supplied artifact id is malformed.
        """
        if requested_root_ids:
            return [ArtifactID.model_validate(value) for value in requested_root_ids]

        refs: list[ArtifactRef] = list(run.details.root_artifacts)
        if not refs and run.decision_packet_ref is not None:
            refs = [run.decision_packet_ref]
        return refs

    def resolve_root_artifact_ids(
        self,
        run: IndexedRunRecord,
        *,
        requested_root_ids: list[str] | None = None,
    ) -> list[ArtifactID]:
        """Resolve root IDs for legacy ID-only consumers.

        New profile-preserving readers should use resolve_root_artifact_refs;
        this compatibility method intentionally drops the typed ref fields.
        """
        refs = self.resolve_root_artifact_refs(
            run,
            requested_root_ids=requested_root_ids,
        )
        return [ref.artifact_id if isinstance(ref, ArtifactRef) else ref for ref in refs]

    def _refresh_index_incremental(
        self,
    ) -> _RunIndexSnapshot:
        previous = self._snapshot
        with previous.decoded_cache_lock:
            previous_decoded_cache = OrderedDict(previous.decoded_cache)
        entries_by_path: dict[Path, _RunIndexEntry] = {}
        entries_by_id: dict[str, _RunIndexEntry] = {}
        artifact_tenants: dict[str, set[str]] = {}
        output_job_producers: dict[tuple[str, str, str, str | None], set[_OutputJobProducer]] = {}
        decoded_cache = previous_decoded_cache

        if self._core_runs_root.exists():
            run_dirs = sorted(_iter_run_dirs(self._core_runs_root))
            current_run_dirs = set(run_dirs)
            for run_id, cached in tuple(decoded_cache.items()):
                if cached.run_dir not in current_run_dirs:
                    del decoded_cache[run_id]
            for run_dir in run_dirs:
                fingerprint = _fingerprint_run_dir(run_dir)
                if fingerprint is None:
                    for run_id, cached in tuple(decoded_cache.items()):
                        if cached.run_dir == run_dir:
                            del decoded_cache[run_id]
                    continue
                previous_entry = previous.entries_by_path.get(run_dir)
                if previous_entry is not None and previous_entry.fingerprint == fingerprint:
                    entry = previous_entry
                    self._record_cache_event(operation="adapt_run", outcome="unchanged")
                else:
                    for run_id, cached in tuple(decoded_cache.items()):
                        if cached.run_dir == run_dir:
                            del decoded_cache[run_id]
                    record, fingerprint = self._adapt_stable_run(run_dir, fingerprint)
                    self._record_cache_event(
                        operation="adapt_run",
                        outcome="updated" if record is not None else "skipped",
                    )
                    if record is None or fingerprint is None:
                        continue
                    entry = _entry_from_record(record, run_dir, fingerprint)
                    decoded_cache[entry.run_id] = _CachedIndexedRun(
                        run_dir=run_dir,
                        fingerprint=fingerprint,
                        record=record,
                    )
                    decoded_cache.move_to_end(entry.run_id)
                    while len(decoded_cache) > self._max_cached_decoded_records:
                        decoded_cache.popitem(last=False)
                entries_by_path[run_dir] = entry
                entries_by_id[entry.run_id] = entry
                for artifact_id, tenant_id in entry.artifact_tenants:
                    artifact_tenants.setdefault(artifact_id, set()).add(tenant_id)
                for ref_identity, producer in entry.output_job_producers:
                    output_job_producers.setdefault(ref_identity, set()).add(producer)

        for run_id, cached in tuple(decoded_cache.items()):
            selected = entries_by_id.get(run_id)
            if (
                selected is None
                or selected.run_dir != cached.run_dir
                or selected.fingerprint != cached.fingerprint
            ):
                del decoded_cache[run_id]
        while len(decoded_cache) > self._max_cached_decoded_records:
            decoded_cache.popitem(last=False)

        return _RunIndexSnapshot(
            entries_by_path=MappingProxyType(entries_by_path),
            entries_by_id=MappingProxyType(entries_by_id),
            artifact_tenants=MappingProxyType(
                {
                    artifact_id: frozenset(tenant_ids)
                    for artifact_id, tenant_ids in artifact_tenants.items()
                }
            ),
            output_job_producers=MappingProxyType(
                {
                    ref_identity: frozenset(producers)
                    for ref_identity, producers in output_job_producers.items()
                }
            ),
            decoded_cache=decoded_cache,
            decoded_cache_lock=threading.RLock(),
            built_at=time.monotonic(),
            decision_validity_generation_ref=(
                self._decision_validity_service.current_projection_generation_ref()
            ),
        )

    def _adapt_stable_run(
        self,
        run_dir: Path,
        fingerprint: _RunDirFingerprint,
    ) -> tuple[IndexedRunRecord | None, _RunDirFingerprint | None]:
        """Adapt only a source generation whose fingerprint stayed stable while read."""
        for _ in range(3):
            record = self._adapt_core_run(run_dir)
            current_fingerprint = _fingerprint_run_dir(run_dir)
            if current_fingerprint == fingerprint:
                return record, fingerprint
            if current_fingerprint is None:
                return None, None
            fingerprint = current_fingerprint
        raise RuntimeError("run_index_source_changed_during_refresh")

    def _record_for_entry(
        self,
        entry: _RunIndexEntry,
        snapshot: _RunIndexSnapshot,
    ) -> IndexedRunRecord:
        """Load one full record from a complete generation and bounded detail cache."""
        for _ in range(3):
            source_changed = False
            with snapshot.decoded_cache_lock:
                cached = snapshot.decoded_cache.get(entry.run_id)
                if (
                    cached is not None
                    and cached.run_dir == entry.run_dir
                    and cached.fingerprint == entry.fingerprint
                ):
                    snapshot.decoded_cache.move_to_end(entry.run_id)
                    return cached.record

                if _fingerprint_run_dir(entry.run_dir) != entry.fingerprint:
                    source_changed = True
                else:
                    record = self._adapt_core_run(entry.run_dir)
                    fingerprint = _fingerprint_run_dir(entry.run_dir)
                    if (
                        record is not None
                        and record.run_id == entry.run_id
                        and fingerprint == entry.fingerprint
                    ):
                        cached_record = _CachedIndexedRun(
                            run_dir=entry.run_dir,
                            fingerprint=entry.fingerprint,
                            record=record,
                        )
                        snapshot.decoded_cache[entry.run_id] = cached_record
                        snapshot.decoded_cache.move_to_end(entry.run_id)
                        while len(snapshot.decoded_cache) > self._max_cached_decoded_records:
                            snapshot.decoded_cache.popitem(last=False)
                        return record
                    source_changed = True

            if source_changed:
                self.refresh(force=True)
                snapshot = self._snapshot
                refreshed_entry = snapshot.entries_by_id.get(entry.run_id)
                if refreshed_entry is None:
                    raise KeyError(entry.run_id)
                entry = refreshed_entry
                continue
        raise RuntimeError("run_index_source_changed_during_read")

    def _adapt_core_run(self, run_dir: Path) -> IndexedRunRecord | None:
        result = load_core_run(store=self._store, run_dir=run_dir, recover_pending=False)
        if result is None:
            return None
        return _core_result_to_indexed(result, run_dir=run_dir)

    def _record_cache_event(self, *, operation: str, outcome: str) -> None:
        recorder = getattr(self._metrics, "record_runtime_cache_event", None)
        if callable(recorder):
            recorder(
                cache_name="run_index",
                operation=operation,
                outcome=outcome,
            )

    def _record_cache_rebuild(self, *, duration_seconds: float, item_count: int) -> None:
        recorder = getattr(self._metrics, "record_runtime_cache_rebuild", None)
        if callable(recorder):
            recorder(
                cache_name="run_index",
                duration_seconds=duration_seconds,
                item_count=item_count,
            )

    def _record_cache_staleness(self, staleness_seconds: float) -> None:
        recorder = getattr(self._metrics, "set_runtime_cache_staleness", None)
        if callable(recorder):
            recorder(
                cache_name="run_index",
                staleness_seconds=staleness_seconds,
            )


def _core_result_to_indexed(
    result: CoreRunAdapterResult,
    *,
    run_dir: Path,
) -> IndexedRunRecord:
    """Build shared lookup metadata before any caller-specific validity read."""
    details = RunDetails(
        run_id=result.run_id,
        source_kind="core_run",
        status=result.status,
        started_at=_as_utc(result.started_at),
        finished_at=_as_utc(result.finished_at),
        duration_ms=result.duration_ms,
        tenant_id=result.tenant_id,
        cell_id=result.cell_id,
        execution_profile=result.execution_profile,
        control_job_id=result.control_job_id,
        has_trace=True,
        manifest_ref=result.manifest_ref,
        trace_ref=result.trace_ref,
        capability_manifest_ref=result.capability_manifest_ref,
        root_artifacts=list(result.root_artifacts),
        root_input_artifacts=list(result.root_input_artifacts),
        has_workflow_report=result.workflow_report_ref is not None,
        workflow_report_ref=result.workflow_report_ref,
        warnings=list(result.warnings),
    )
    summary = RunSummary(
        run_id=result.run_id,
        source_kind="core_run",
        status=result.status,
        run_terminality=result.run_terminality,
        started_at=details.started_at,
        finished_at=details.finished_at,
        duration_ms=details.duration_ms,
        tenant_id=details.tenant_id,
        cell_id=details.cell_id,
        execution_profile=details.execution_profile,
        control_job_id=details.control_job_id,
        has_trace=True,
        root_artifact_count=len(result.root_artifacts),
        has_workflow_report=result.workflow_report_ref is not None,
        warnings=list(result.warnings),
    )
    return IndexedRunRecord(
        run_id=result.run_id,
        source_kind="core_run",
        details=details,
        summary=summary,
        run_dir=run_dir,
        trace_path=result.trace_path,
        workflow_report_ref=result.workflow_report_ref,
        experiment_state_ref=result.experiment_state_ref,
        decision_packet_ref=result.decision_packet_ref,
        manifest_errors=result.errors,
        sort_mtime_ns=_trace_mtime_ns(result.trace_path),
    )


def _parse_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        value = int(cursor)
    except (TypeError, ValueError) as exc:
        raise ValueError("cursor must be an integer offset") from exc
    if value < 0:
        raise ValueError("cursor must be non-negative")
    return value


def _iter_run_dirs(root: Path) -> Iterator[Path]:
    for item in root.iterdir():
        if item.is_dir():
            yield item


def _fingerprint_run_dir(run_dir: Path) -> _RunDirFingerprint | None:
    trace_path = run_dir / "trace.jsonl"
    try:
        stat = trace_path.stat()
    except FileNotFoundError:
        return None
    journal_path = run_dir / ".finalize-journal.json"
    try:
        journal_stat = journal_path.stat()
        journal_mtime_ns = int(journal_stat.st_mtime_ns)
        journal_size = int(journal_stat.st_size)
    except FileNotFoundError:
        journal_mtime_ns = -1
        journal_size = -1
    return _RunDirFingerprint(
        trace_mtime_ns=int(stat.st_mtime_ns),
        trace_size=int(stat.st_size),
        finalize_journal_mtime_ns=journal_mtime_ns,
        finalize_journal_size=journal_size,
    )


def _trace_mtime_ns(path: Path) -> int:
    try:
        return int(path.stat().st_mtime_ns)
    except OSError:
        return 0


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _run_sort_key(record: IndexedRunRecord) -> tuple[float, str]:
    return _sort_key(record.summary, record.sort_mtime_ns)


def _entry_sort_key(entry: _RunIndexEntry) -> tuple[float, str]:
    return _sort_key(entry.summary, entry.sort_mtime_ns)


def _sort_key(summary: RunSummary, sort_mtime_ns: int) -> tuple[float, str]:
    started = _as_utc(summary.started_at)
    started_ns = int(started.timestamp() * 1_000_000_000) if started is not None else 0
    freshness_ns = max(int(sort_mtime_ns), started_ns)
    if freshness_ns <= 0:
        return (float("inf"), summary.run_id)
    return (-float(freshness_ns), summary.run_id)


def _matches_run_filters(
    summary: RunSummary,
    *,
    status: str | None,
    tenant_id: str | None,
    cell_id: str | None,
    from_ts: datetime | None,
    to_ts: datetime | None,
    query: str | None,
) -> bool:
    started = _as_utc(summary.started_at)
    if status and summary.status.lower() != status:
        return False
    if tenant_id and summary.tenant_id != tenant_id:
        return False
    if cell_id is not None and summary.cell_id != cell_id:
        return False
    if from_ts and started and started < from_ts:
        return False
    if to_ts and started and started > to_ts:
        return False
    if query:
        search_haystack = " ".join(
            [summary.run_id, summary.status, str(summary.source_kind)]
        ).lower()
        if query not in search_haystack:
            return False
    return True


def _entry_from_record(
    record: IndexedRunRecord,
    run_dir: Path,
    fingerprint: _RunDirFingerprint,
) -> _RunIndexEntry:
    artifact_tenants: dict[str, str] = {}
    _register_artifact_tenants(artifact_tenants, record)
    output_job_producers: tuple[
        tuple[tuple[str, str, str, str | None], _OutputJobProducer], ...
    ] = ()
    tenant_id = record.details.tenant_id
    cell_id = record.details.cell_id
    control_job_id = record.details.control_job_id
    if tenant_id and cell_id and control_job_id:
        producer = _OutputJobProducer(
            tenant_id=tenant_id,
            cell_id=cell_id,
            control_job_id=control_job_id,
        )
        output_job_producers = tuple(
            (artifact_ref_identity_key(ref), producer) for ref in record.details.root_artifacts
        )
    return _RunIndexEntry(
        run_id=record.run_id,
        run_dir=run_dir,
        fingerprint=fingerprint,
        summary=record.summary.model_copy(deep=True),
        artifact_tenants=tuple(artifact_tenants.items()),
        output_job_producers=output_job_producers,
        sort_mtime_ns=record.sort_mtime_ns,
    )


def _register_artifact_tenants(
    mapping: dict[str, str],
    record: IndexedRunRecord,
) -> None:
    tenant_id = record.details.tenant_id
    if not tenant_id:
        return

    refs: list[ArtifactRef] = list(record.details.root_artifacts)
    if record.details.manifest_ref is not None:
        refs.append(record.details.manifest_ref)
    if record.details.trace_ref is not None:
        refs.append(record.details.trace_ref)
    if record.details.capability_manifest_ref is not None:
        refs.append(record.details.capability_manifest_ref)
    if record.workflow_report_ref is not None:
        refs.append(record.workflow_report_ref)
    if record.experiment_state_ref is not None:
        refs.append(record.experiment_state_ref)
    if record.decision_packet_ref is not None:
        refs.append(record.decision_packet_ref)

    for ref in refs:
        mapping.setdefault(str(ref.artifact_id), tenant_id)
