"""Transform persisted trace JSONL into stable timeline API responses."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, BinaryIO

from polisyos.common.logger import get_logger
from polisyos.core.contracts.runtime import (
    RunTimelineEvent,
    RunTimelineSummary,
    RunTimelineView,
)
from polisyos.core.trace import TraceRecord

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from .run_index import IndexedRunRecord

logger = get_logger(__name__)


@dataclass(frozen=True)
class TimelineBuildResult:
    """Wrap the run timeline projection returned by `TimelineService`."""

    timeline: RunTimelineView


@dataclass(frozen=True)
class _TimelineCacheKey:
    """File identity used to avoid rescanning unchanged JSONL traces."""

    path: Path
    mtime_ns: int
    size: int
    device: int
    inode: int
    ctime_ns: int
    sha256: str
    run_id: str
    source_kind: str
    tenant_id: str | None
    cell_id: str | None
    execution_profile: str | None
    control_job_id: str | None
    fallback_duration_ms: int | None


@dataclass(frozen=True)
class _TimelineCacheEntry:
    """Cached timeline projection for one stable trace file version."""

    result: TimelineBuildResult
    built_at: float


class TimelineService:
    """Read trace JSONL files and summarize node/event timing for one run."""

    def __init__(
        self,
        *,
        cache_max_entries: int = 128,
        metrics: Any | None = None,
    ) -> None:
        self._cache_max_entries = max(int(cache_max_entries), 1)
        self._metrics = metrics
        self._cache: OrderedDict[_TimelineCacheKey, _TimelineCacheEntry] = OrderedDict()
        self._lock = threading.RLock()

    def build_for_run(self, run: IndexedRunRecord) -> TimelineBuildResult:
        """Build a chronological timeline view from one stable trace version.

        Cache lookups hash the opened trace bytes. Cache misses parse those same
        bytes from the same descriptor and verify the version before storing.
        """
        if run.trace_path is None:
            return _unavailable_timeline(run, "trace_not_available_for_run_source")

        for _attempt in range(2):
            try:
                resolved = run.trace_path.resolve(strict=True)
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
                flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                descriptor = os.open(resolved, flags)
            except FileNotFoundError:
                return _unavailable_timeline(run, "trace_not_available_for_run_source")

            with os.fdopen(descriptor, "rb") as stream:
                initial = os.fstat(stream.fileno())
                if not stat.S_ISREG(initial.st_mode):
                    return _unavailable_timeline(run, "trace_source_not_regular_file")
                content_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                hashed = os.fstat(stream.fileno())
                if not _trace_path_is_stable(run.trace_path, resolved, initial, hashed):
                    continue

                cache_key = _timeline_cache_key(
                    resolved,
                    hashed,
                    content_digest,
                    run_id=run.run_id,
                    source_kind=str(run.source_kind),
                    tenant_id=run.details.tenant_id,
                    cell_id=run.details.cell_id,
                    execution_profile=run.details.execution_profile,
                    control_job_id=run.details.control_job_id,
                    fallback_duration_ms=run.details.duration_ms,
                )
                cached = self._get_cached_timeline(cache_key)
                if cached is not None:
                    self._record_cache_event(operation="build", outcome="cache_hit")
                    return cached

                self._record_cache_event(operation="build", outcome="cache_miss")
                stream.seek(0)
                parsed_digest = hashlib.sha256()
                events = _load_trace_events(run.trace_path, stream, content_hasher=parsed_digest)
                parsed = os.fstat(stream.fileno())
                if parsed_digest.hexdigest() != content_digest or not _trace_path_is_stable(
                    run.trace_path, resolved, initial, parsed
                ):
                    continue

            summary = _summarize_timeline(
                run.run_id,
                events,
                fallback_duration_ms=run.details.duration_ms,
            )
            timeline = RunTimelineView(
                run_id=run.run_id,
                source_kind=run.source_kind,
                summary=summary,
                events=events,
                notes=[],
            )
            result = TimelineBuildResult(timeline=timeline)
            self._put_cached_timeline(cache_key, result)
            return result

        return _unavailable_timeline(run, "trace_changed_during_read")

    def _get_cached_timeline(self, key: _TimelineCacheKey) -> TimelineBuildResult | None:
        with self._lock:
            cached = self._cache.get(key)
            if cached is None:
                return None
            self._cache.move_to_end(key)
            self._record_cache_staleness(time.monotonic() - cached.built_at)
            return cached.result

    def _put_cached_timeline(self, key: _TimelineCacheKey, result: TimelineBuildResult) -> None:
        with self._lock:
            self._cache[key] = _TimelineCacheEntry(result=result, built_at=time.monotonic())
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_max_entries:
                self._cache.popitem(last=False)
                self._record_cache_event(operation="evict", outcome="capacity")
            self._record_cache_rebuild(item_count=len(self._cache))

    def _record_cache_event(self, *, operation: str, outcome: str) -> None:
        recorder = getattr(self._metrics, "record_runtime_cache_event", None)
        if callable(recorder):
            recorder(cache_name="timeline_index", operation=operation, outcome=outcome)

    def _record_cache_rebuild(self, *, item_count: int) -> None:
        recorder = getattr(self._metrics, "record_runtime_cache_rebuild", None)
        if callable(recorder):
            recorder(cache_name="timeline_index", duration_seconds=0.0, item_count=item_count)

    def _record_cache_staleness(self, staleness_seconds: float) -> None:
        recorder = getattr(self._metrics, "set_runtime_cache_staleness", None)
        if callable(recorder):
            recorder(cache_name="timeline_index", staleness_seconds=staleness_seconds)


def _unavailable_timeline(run: IndexedRunRecord, note: str) -> TimelineBuildResult:
    """Return an empty timeline while preserving why its trace was unavailable."""
    timeline = RunTimelineView(
        run_id=run.run_id,
        source_kind=run.source_kind,
        summary=RunTimelineSummary(run_id=run.run_id),
        events=[],
        notes=[note],
    )
    return TimelineBuildResult(timeline=timeline)


def _stat_version(stat_result: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        int(stat_result.st_dev),
        int(stat_result.st_ino),
        int(stat_result.st_size),
        int(stat_result.st_mtime_ns),
        int(stat_result.st_ctime_ns),
    )


def _trace_path_is_stable(
    requested_path: Path,
    resolved_path: Path,
    initial: os.stat_result,
    current: os.stat_result,
) -> bool:
    """Require the pathname and opened descriptor to retain one file version."""
    if _stat_version(initial) != _stat_version(current):
        return False
    try:
        if requested_path.resolve(strict=True) != resolved_path:
            return False
        path_stat = resolved_path.stat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(path_stat.st_mode) and _stat_version(current) == _stat_version(path_stat)


def _timeline_cache_key(
    path: Path,
    file_stat: os.stat_result,
    sha256: str,
    *,
    run_id: str,
    source_kind: str,
    tenant_id: str | None,
    cell_id: str | None,
    execution_profile: str | None,
    control_job_id: str | None,
    fallback_duration_ms: int | None,
) -> _TimelineCacheKey:
    """Bind bytes, filesystem version and every run-specific projection field."""
    return _TimelineCacheKey(
        path=path,
        mtime_ns=int(file_stat.st_mtime_ns),
        size=int(file_stat.st_size),
        device=int(file_stat.st_dev),
        inode=int(file_stat.st_ino),
        ctime_ns=int(file_stat.st_ctime_ns),
        sha256=sha256,
        run_id=run_id,
        source_kind=source_kind,
        tenant_id=tenant_id,
        cell_id=cell_id,
        execution_profile=execution_profile,
        control_job_id=control_job_id,
        fallback_duration_ms=fallback_duration_ms,
    )


def _load_trace_events(
    path: Path,
    stream: BinaryIO,
    *,
    content_hasher: Any | None = None,
) -> list[RunTimelineEvent]:
    """Parse JSONL from a binary stream, optionally hashing the exact bytes."""
    staged: list[tuple[datetime, int, RunTimelineEvent]] = []
    for file_idx, raw_line in enumerate(stream):
        if content_hasher is not None:
            content_hasher.update(raw_line)
        stripped = raw_line.decode("utf-8").strip()
        if not stripped:
            continue
        try:
            raw_payload = json.loads(stripped)
            record = TraceRecord.model_validate_json(stripped)
        except (TypeError, ValueError) as exc:
            logger.debug("Skipping invalid trace event in %s: %s", path, exc)
            continue

        raw_metrics = raw_payload.get("metrics") if isinstance(raw_payload, dict) else None
        raw_duration = raw_metrics.get("duration_ms") if isinstance(raw_metrics, dict) else None
        raw_duration_is_bool = isinstance(raw_duration, bool)
        metrics: dict[str, int | float] = {}
        for key, value in record.metrics.items():
            if key == "duration_ms" and raw_duration_is_bool:
                continue
            if isinstance(value, bool):
                metrics[key] = int(value)
            elif isinstance(value, (int, float)):
                metrics[key] = value

        staged.append(
            (
                record.ts,
                file_idx,
                RunTimelineEvent(
                    index=file_idx,
                    timestamp=record.ts,
                    phase=record.phase,
                    event=record.event,
                    span_id=record.span_id,
                    parent_span_id=record.parent_span_id,
                    input_artifact_ids=[str(ref.artifact_id) for ref in record.refs.inputs],
                    output_artifact_ids=[str(ref.artifact_id) for ref in record.refs.outputs],
                    input_artifact_refs=list(record.refs.inputs),
                    output_artifact_refs=list(record.refs.outputs),
                    metrics=metrics,
                    warning_count=len(record.warnings),
                    error_count=len(record.errors),
                ),
            )
        )
    staged.sort(key=lambda item: (item[0], item[1]))

    events: list[RunTimelineEvent] = []
    for idx, (_, _, event) in enumerate(staged):
        events.append(event.model_copy(update={"index": idx}))
    return events


def _summarize_timeline(
    run_id: str,
    events: list[RunTimelineEvent],
    *,
    fallback_duration_ms: int | None,
) -> RunTimelineSummary:
    if not events:
        return RunTimelineSummary(run_id=run_id, duration_ms=fallback_duration_ms)

    phase_counts: dict[str, int] = {}
    node_status_counts: dict[str, int] = {"ok": 0, "skip": 0, "fail": 0}
    cache_hits = 0
    cache_stores = 0
    cache_bypasses = 0

    first_ts: datetime = events[0].timestamp
    last_ts: datetime = events[0].timestamp
    for event in events:
        phase_counts[event.phase] = phase_counts.get(event.phase, 0) + 1
        first_ts = event.timestamp if event.timestamp < first_ts else first_ts
        last_ts = event.timestamp if event.timestamp > last_ts else last_ts

        if event.event == "NODE_OK":
            node_status_counts["ok"] = node_status_counts.get("ok", 0) + 1
        elif event.event == "NODE_SKIP":
            node_status_counts["skip"] = node_status_counts.get("skip", 0) + 1
        elif event.event == "NODE_FAIL":
            node_status_counts["fail"] = node_status_counts.get("fail", 0) + 1

        cache_hits += int(event.metrics.get("cache_hit", 0))
        cache_stores += int(event.metrics.get("cache_store", 0))
        cache_bypasses += int(event.metrics.get("cache_bypass", 0))

    duration_ms = int(max((last_ts - first_ts).total_seconds() * 1000, 0))
    if duration_ms == 0 and fallback_duration_ms is not None:
        duration_ms = fallback_duration_ms

    return RunTimelineSummary(
        run_id=run_id,
        total_events=len(events),
        duration_ms=duration_ms,
        node_status_counts=node_status_counts,
        phase_counts=phase_counts,
        cache_hits=cache_hits,
        cache_stores=cache_stores,
        cache_bypasses=cache_bypasses,
    )
