"""CAS-backed cursor, stream-checkpoint, and partition-state persistence."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.async_tools import run_blocking_async
from polisyos.common.logger import get_logger
from polisyos.core.artifacts import (
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.contracts.cursor import (
    CursorState,
    PartitionAttemptFence,
    PartitionCommitReceipt,
    PartitionCursorState,
    PartitionSourceProgress,
    StreamCheckpoint,
    StreamLifecycleState,
)
from polisyos.fabric.io import atomic
from polisyos.fabric.io.atomic import (
    atomic_write_json,
    cleanup_orphan_tmp_files,
    file_lock,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.core.artifacts.manifest import InputRef
    from polisyos.core.artifacts.protocol import CoreJSONArtifactStore
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.ingestion.partition_capture import VerifiedPartitionCapture
    from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader

logger = get_logger(__name__)

_PARTITION_STATE_KIND = "fabric.partition_cursor_state"
_PARTITION_STATE_SCHEMA = SchemaInfo(name="partition_cursor_state", version="1.0")
_PARTITION_PROGRESS_KIND = "fabric.partition_source_progress"
_PARTITION_PROGRESS_SCHEMA = SchemaInfo(name=_PARTITION_PROGRESS_KIND, version="1.0")
_PARTITION_COMMIT_KIND = "fabric.partition_commit_receipt"
_PARTITION_COMMIT_SCHEMA = SchemaInfo(name=_PARTITION_COMMIT_KIND, version="1.0")


class CursorStoreError(ValueError):
    """Raised when the cursor index cannot be safely loaded or persisted."""


# AD-E02-FABRIC-N818-01 v1: preserve only the selected existing exception identities.
# this is an N818 compatibility rationale, not an exception-class or waiver framework.
# Decision path (split at the directory boundary):
# `policy-engine/docs/research/e02-cloud-test-plan/integration/`
# `architecture-decisions-2026-10-21/09-fabric-exception-identities.md`.
class CursorStoreConflict(CursorStoreError):  # noqa: N818 -- streaming compensation catches this exact conflict type
    """Raised when a conditional cursor/checkpoint update finds newer state."""


class _FencedPartitionHead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["fabric.fenced_partition_head.v1"]
    capture_scope_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    committed_ref: ArtifactRef | None = None
    active_attempt: PartitionAttemptFence | None = None

    @model_validator(mode="after")
    def _matching_prior(self) -> _FencedPartitionHead:
        if self.active_attempt is None and self.committed_ref is None:
            raise ValueError("partition head cannot be empty")
        if self.active_attempt is not None and (
            self.active_attempt.expected_prior_ref != self.committed_ref
            or self.active_attempt.capture_scope_sha256 != self.capture_scope_sha256
        ):
            raise ValueError("active attempt does not bind the indexed prior commit")
        return self


def _cursor_id(connector_id: str, dataset_id: str, *, partition_key: str = "default") -> str:
    """Build the stable cursor identity for a connector dataset partition."""
    base_id = f"{connector_id}:{dataset_id}"
    return base_id if partition_key == "default" else f"{base_id}:{partition_key}"


class CursorStore:
    """Read/write cursor/checkpoint artifacts to CAS with lightweight indices."""

    _INDEX_FILE = "cursor_index.json"
    _LOCK_FILE = "cursor_index.lock"
    _STREAM_INDEX_FILE = "stream_checkpoint_index.json"
    _STREAM_LOCK_FILE = "stream_checkpoint_index.lock"
    _PARTITION_INDEX_FILE = "partition_state_index.json"
    _PARTITION_FRONTIER_FILE = "partition_frontier_index.json"
    _PARTITION_LOCK_FILE = "partition_state_index.lock"

    def __init__(
        self,
        store: CoreJSONArtifactStore,
        *,
        index_root: str | Path | None = None,
    ) -> None:
        self._store = store
        self._index_root = self._resolve_index_root(store, index_root=index_root)
        self._index_path = self._index_root / self._INDEX_FILE
        self._lock_path = self._index_root / self._LOCK_FILE
        self._stream_index_path = self._index_root / self._STREAM_INDEX_FILE
        self._stream_lock_path = self._index_root / self._STREAM_LOCK_FILE
        self._partition_index_path = self._index_root / self._PARTITION_INDEX_FILE
        self._partition_frontier_path = self._index_root / self._PARTITION_FRONTIER_FILE
        self._partition_lock_path = self._index_root / self._PARTITION_LOCK_FILE
        self._lock = threading.RLock()
        with (
            self._lock,
            file_lock(self._lock_path),
            file_lock(self._stream_lock_path),
            file_lock(self._partition_lock_path),
        ):
            cleanup_orphan_tmp_files(self._index_path.parent)
            self._index: dict[str, str] = self._load_index_unlocked()
            self._stream_index: dict[str, str] = self._load_stream_index_unlocked()
            self._partition_index = self._load_partition_index_unlocked()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def save_cursor(self, cursor: CursorState) -> ArtifactRef:
        """Persist cursor state to CAS and update index."""
        ref = self._store.put_json(
            cursor.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="fabric.cursor_state",
                media_type="application/json",
                schema=SchemaInfo(name="cursor_state", version="1.0"),
            ),
        )
        with self._lock, file_lock(self._lock_path):
            latest = self._load_index_unlocked()
            latest[cursor.cursor_id] = str(ref.artifact_id)
            self._save_index_unlocked(latest)
            self._index = latest
        return ref

    def save_cursor_if_unchanged(
        self,
        cursor: CursorState,
        *,
        expected_cursor: CursorState | None,
    ) -> ArtifactRef:
        """Compare and advance the exact predecessor under the shared index lock.

        A slow source run cannot overwrite progress committed by a later run.
        The ordinary save API remains available for explicit administrative or
        stream state writes; protected batch promotion uses this conditional API.
        """
        if expected_cursor is not None and expected_cursor.cursor_id != cursor.cursor_id:
            raise ValueError("expected cursor identity differs")
        with self._lock, file_lock(self._lock_path):
            latest = self._load_index_unlocked()
            current_ref = latest.get(cursor.cursor_id)
            current = (
                self.load_cursor(ArtifactID.model_validate(current_ref)) if current_ref else None
            )
            expected = expected_cursor.model_dump(mode="json") if expected_cursor else None
            if (current.model_dump(mode="json") if current else None) != expected:
                raise CursorStoreConflict("cursor predecessor changed before promotion")
            ref = self._store.put_json(
                cursor.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind="fabric.cursor_state",
                    media_type="application/json",
                    schema=SchemaInfo(name="cursor_state", version="1.0"),
                ),
            )
            latest[cursor.cursor_id] = str(ref.artifact_id)
            self._save_index_unlocked(latest)
            self._index = latest
            return ref

    def remove_cursor(
        self,
        cursor_id: str,
        *,
        expected_cursor: CursorState,
    ) -> None:
        """Compare-and-remove one cursor index entry without deleting its CAS artifact."""
        if not isinstance(cursor_id, str) or not cursor_id:
            raise ValueError("cursor_id must be a non-empty string")
        if expected_cursor.cursor_id != cursor_id:
            raise ValueError("expected_cursor does not match cursor_id")
        with self._lock, file_lock(self._lock_path):
            latest = self._load_index_unlocked()
            artifact_id_str = latest.get(cursor_id)
            if artifact_id_str is None:
                # A pair failure may happen before the cursor index write;
                # there is then no orphan to remove and the empty frontier
                # can be restored by the caller.
                self._index = latest
                return
            try:
                current_cursor = self.load_cursor(ArtifactID.model_validate(artifact_id_str))
            except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
                raise CursorStoreError("cursor index expected artifact cannot be loaded") from exc
            if current_cursor.model_dump(mode="json") != expected_cursor.model_dump(mode="json"):
                raise CursorStoreConflict("cursor index changed before rollback")
            latest.pop(cursor_id)
            self._save_index_unlocked(latest)
            self._index = latest

    def restore_stream_frontier(
        self,
        *,
        expected_cursor: CursorState,
        expected_checkpoint: StreamCheckpoint,
        restore_cursor: CursorState | None,
        restore_checkpoint: StreamCheckpoint,
    ) -> None:
        """Conditionally restore one cursor/checkpoint pair under both locks."""
        if restore_checkpoint.stream_id != expected_checkpoint.stream_id:
            raise ValueError("restore checkpoint does not match expected stream")
        if restore_cursor is not None and restore_cursor.cursor_id != expected_cursor.cursor_id:
            raise ValueError("restore cursor does not match expected cursor")

        restore_cursor_ref: ArtifactRef | None = None
        if restore_cursor is not None:
            restore_cursor_ref = self._store.put_json(
                restore_cursor.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind="fabric.cursor_state",
                    media_type="application/json",
                    schema=SchemaInfo(name="cursor_state", version="1.0"),
                ),
            )
        restore_checkpoint_ref = self._store.put_json(
            restore_checkpoint.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="fabric.stream_checkpoint",
                media_type="application/json",
                schema=SchemaInfo(name="stream_checkpoint", version="1.0"),
            ),
        )

        with self._lock, file_lock(self._lock_path), file_lock(self._stream_lock_path):
            previous_cursor_index = self._load_index_unlocked()
            previous_stream_index = self._load_stream_index_unlocked()
            current_cursor_artifact = previous_cursor_index.get(expected_cursor.cursor_id)
            if current_cursor_artifact is not None:
                try:
                    current_cursor = self.load_cursor(
                        ArtifactID.model_validate(current_cursor_artifact)
                    )
                except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
                    raise CursorStoreConflict(
                        "expected cursor artifact cannot be loaded during compensation"
                    ) from exc
                if current_cursor.model_dump(mode="json") != expected_cursor.model_dump(
                    mode="json"
                ):
                    raise CursorStoreConflict("cursor/checkpoint pair changed before compensation")

            current_checkpoint_artifact = previous_stream_index.get(expected_checkpoint.stream_id)
            if current_checkpoint_artifact is None:
                raise CursorStoreConflict(
                    "expected stream checkpoint is missing during compensation"
                )
            try:
                current_checkpoint = self.load_stream_checkpoint(
                    ArtifactID.model_validate(current_checkpoint_artifact)
                )
            except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
                raise CursorStoreConflict(
                    "expected stream checkpoint artifact cannot be loaded during compensation"
                ) from exc
            if current_checkpoint.model_dump(mode="json") != expected_checkpoint.model_dump(
                mode="json"
            ):
                raise CursorStoreConflict("cursor/checkpoint pair changed before compensation")

            latest_cursor_index = dict(previous_cursor_index)
            cursor_index_changed = current_cursor_artifact is not None
            if restore_cursor is None:
                latest_cursor_index.pop(expected_cursor.cursor_id, None)
            else:
                if restore_cursor_ref is None:  # pragma: no cover - guarded above
                    raise CursorStoreError("restore cursor artifact was not written")
                latest_cursor_index[restore_cursor.cursor_id] = str(restore_cursor_ref.artifact_id)
                cursor_index_changed = True
            latest_stream_index = dict(previous_stream_index)
            latest_stream_index[restore_checkpoint.stream_id] = str(
                restore_checkpoint_ref.artifact_id
            )

            stream_index_written = False
            cursor_index_written = False
            try:
                # Keep the same cursor -> stream lock order and write the
                # checkpoint side first, so a failed cursor write rolls back
                # both indices without exposing a cursor-only frontier.
                stream_index_written = True
                self._save_stream_index_unlocked(latest_stream_index)
                if cursor_index_changed:
                    cursor_index_written = True
                    self._save_index_unlocked(latest_cursor_index)
            except Exception:
                rollback_error: Exception | None = None
                try:
                    if stream_index_written:
                        self._save_stream_index_unlocked(previous_stream_index)
                    if cursor_index_written:
                        self._save_index_unlocked(previous_cursor_index)
                except Exception as rollback_exc:  # pragma: no cover - catastrophic I/O
                    rollback_error = rollback_exc
                self._index = previous_cursor_index
                self._stream_index = previous_stream_index
                if rollback_error is not None:
                    raise CursorStoreError(
                        "stream frontier compensation index rollback failed"
                    ) from rollback_error
                raise

            self._index = latest_cursor_index
            self._stream_index = latest_stream_index

    def save_stream_checkpoint(self, checkpoint: StreamCheckpoint) -> ArtifactRef:
        """Persist one stream checkpoint and update the latest index."""
        ref = self._store.put_json(
            checkpoint.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="fabric.stream_checkpoint",
                media_type="application/json",
                schema=SchemaInfo(name="stream_checkpoint", version="1.0"),
            ),
        )
        with self._lock, file_lock(self._stream_lock_path):
            latest = self._load_stream_index_unlocked()
            latest[checkpoint.stream_id] = str(ref.artifact_id)
            self._save_stream_index_unlocked(latest)
            self._stream_index = latest
        return ref

    def save_partition_state(self, state: PartitionCursorState) -> ArtifactRef:
        """Persist one partition resume record and update the latest index."""
        ref = self._store.put_json(
            state.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind=_PARTITION_STATE_KIND,
                media_type="application/json",
                schema=_PARTITION_STATE_SCHEMA,
            ),
        )
        with self._lock, file_lock(self._partition_lock_path):
            latest = self._load_partition_index_unlocked()
            key = self._partition_index_key(state.plan_id, state.partition_id)
            latest[key] = str(ref.artifact_id)
            self._save_partition_index_unlocked(latest)
            self._partition_index = latest
        return ref

    def begin_partition_attempt(
        self,
        state: PartitionCursorState,
        *,
        expected_prior_ref: ArtifactRef | None,
        source_reader: FiniteSourceProgressReader,
        connection: ConnectionConfig,
    ) -> PartitionAttemptFence:
        """Reserve the next attempt for a whole bounded partition and exact prior receipt."""
        from polisyos.fabric.ingestion.partition_capture import (
            resolve_partition_capture_access_scope,
            resolve_partition_capture_actor,
            resolve_partition_capture_scope,
        )

        self._require_bounded_partition(state)
        tenant_id, cell_id = resolve_partition_capture_access_scope()
        extension = source_reader.extension
        if (state.connector_id, state.dataset_id, state.partition_key) != (
            extension.connector_id,
            extension.dataset_id,
            extension.partition_key,
        ):
            raise CursorStoreConflict("partition attempt differs from the configured source owner")
        capture_scope = resolve_partition_capture_scope(reader=source_reader, connection=connection)
        attempt = PartitionAttemptFence(
            attempt_id=uuid4().hex,
            plan_id=state.plan_id,
            partition_id=state.partition_id,
            connector_id=state.connector_id,
            dataset_id=state.dataset_id,
            partition_key=state.partition_key,
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_sha256=resolve_partition_capture_actor(),
            capture_scope_sha256=capture_scope,
            expected_prior_ref=expected_prior_ref,
        )
        key = self._partition_index_key(state.plan_id, state.partition_id)
        with self._lock, file_lock(self._partition_lock_path):
            latest = self._load_partition_frontier_unlocked()
            head = latest.get(key)
            if (head.committed_ref if head is not None else None) != expected_prior_ref:
                raise CursorStoreConflict("expected prior partition commit differs from the head")
            if any(
                indexed_key != key and indexed_head.capture_scope_sha256 == capture_scope
                for indexed_key, indexed_head in latest.items()
            ):
                raise CursorStoreConflict("source incarnation already has a partition owner")
            if head is not None and head.active_attempt is not None:
                self._require_same_partition_attempt_scope(head.active_attempt, attempt)
            if expected_prior_ref is not None:
                prior, _ = self._read_partition_commit(expected_prior_ref)
                self._require_same_partition_attempt_scope(prior.attempt, attempt)
            latest[key] = _FencedPartitionHead(
                schema_version="fabric.fenced_partition_head.v1",
                capture_scope_sha256=capture_scope,
                committed_ref=expected_prior_ref,
                active_attempt=attempt,
            )
            self._save_partition_frontier_unlocked(latest)
        return attempt

    def compare_and_commit_partition_state(
        self,
        state: PartitionSourceProgress,
        *,
        expected_prior_ref: ArtifactRef | None,
        attempt_fence: PartitionAttemptFence,
        verified_receipt: ArtifactRef,
        source_reader: FiniteSourceProgressReader,
        connection: ConnectionConfig,
    ) -> ArtifactRef:
        """Read CAP evidence and conditionally advance one durable partition cut."""
        from polisyos.fabric.ingestion.partition_capture import (
            read_verified_partition_capture,
            require_current_partition_capture,
            resolve_partition_capture_actor,
            verify_partition_capture_successor,
        )

        if attempt_fence.expected_prior_ref != expected_prior_ref:
            raise CursorStoreConflict("expected prior commit differs from the attempt fence")
        self._require_partition_attempt_scope(attempt_fence, state)
        key = self._partition_index_key(state.plan_id, state.partition_id)
        with self._lock, file_lock(self._partition_lock_path):
            latest = self._load_partition_frontier_unlocked()
            head = latest.get(key)
            if head is None:
                raise CursorStoreConflict("partition has no active verified attempt")
            if head.committed_ref is not None:
                prior, prior_state = self._read_partition_commit(head.committed_ref)
                if prior.attempt == attempt_fence:
                    if prior.capture_ref == verified_receipt and prior_state == state:
                        return head.committed_ref
                    raise CursorStoreConflict("partition attempt committed with different inputs")
            if head.active_attempt != attempt_fence or head.committed_ref != expected_prior_ref:
                raise CursorStoreConflict("partition attempt or prior commit was superseded")
            if attempt_fence.actor_sha256 != resolve_partition_capture_actor():
                raise CursorStoreConflict("partition attempt belongs to a different capture actor")
            try:
                capture = read_verified_partition_capture(self._store, verified_receipt)
                if head.committed_ref is not None and not verify_partition_capture_successor(
                    self._store, prior_ref=prior.capture_ref, current_ref=verified_receipt
                ):
                    raise CursorStoreConflict("verified capture does not advance the partition")
            except (LookupError, OSError, TypeError, ValueError) as exc:
                if isinstance(exc, CursorStoreConflict):
                    raise
                raise CursorStoreConflict("verified CAP partition receipt is unavailable") from exc
            self._require_partition_capture(state, attempt_fence, capture)

            def require_live_capture() -> None:
                try:
                    require_current_partition_capture(
                        capture, reader=source_reader, connection=connection
                    )
                except (LookupError, OSError, TypeError, ValueError) as exc:
                    raise CursorStoreConflict(
                        "verified CAP cut differs from the live source owner"
                    ) from exc

            require_live_capture()
            receipt = PartitionCommitReceipt(
                attempt=attempt_fence,
                progress_ref=self._store.put_json(
                    state.model_dump(mode="json"),
                    ArtifactWriteOptions(
                        kind=_PARTITION_PROGRESS_KIND,
                        media_type="application/json",
                        schema=_PARTITION_PROGRESS_SCHEMA,
                    ),
                    return_selected_profile=True,
                ),
                capture_ref=verified_receipt,
                committed_at=datetime.now(UTC),
            )
            ref = self._store.put_json(
                receipt.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind=_PARTITION_COMMIT_KIND,
                    media_type="application/json",
                    schema=_PARTITION_COMMIT_SCHEMA,
                    inputs=self._partition_commit_inputs(receipt),
                ),
                return_selected_profile=True,
            )
            persisted, persisted_state = self._read_partition_commit(ref)
            if persisted != receipt or persisted_state != state:
                raise CursorStoreError("partition commit did not persist its exact content")
            latest[key] = _FencedPartitionHead(
                schema_version="fabric.fenced_partition_head.v1",
                capture_scope_sha256=attempt_fence.capture_scope_sha256,
                committed_ref=ref,
            )
            require_live_capture()
            self._save_partition_frontier_unlocked(latest)
            return ref

    def commit_stream_progress(
        self,
        *,
        cursor: CursorState,
        checkpoint: StreamCheckpoint | None = None,
    ) -> tuple[ArtifactRef, ArtifactRef | None]:
        """Atomically update latest cursor and optional stream checkpoint indices."""
        cursor_ref = self._store.put_json(
            cursor.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="fabric.cursor_state",
                media_type="application/json",
                schema=SchemaInfo(name="cursor_state", version="1.0"),
            ),
        )
        checkpoint_ref: ArtifactRef | None = None
        if checkpoint is not None:
            checkpoint_ref = self._store.put_json(
                checkpoint.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind="fabric.stream_checkpoint",
                    media_type="application/json",
                    schema=SchemaInfo(name="stream_checkpoint", version="1.0"),
                ),
            )

        with self._lock, file_lock(self._lock_path), file_lock(self._stream_lock_path):
            previous_cursor_index = self._load_index_unlocked()
            previous_stream_index = self._load_stream_index_unlocked()
            latest_cursor_index = dict(previous_cursor_index)
            latest_cursor_index[cursor.cursor_id] = str(cursor_ref.artifact_id)
            latest_stream_index = dict(previous_stream_index)
            if checkpoint is not None and checkpoint_ref is not None:
                latest_stream_index[checkpoint.stream_id] = str(checkpoint_ref.artifact_id)

            stream_index_written = False
            cursor_index_written = False
            try:
                # Write the checkpoint side first.  If the cursor side fails,
                # restore both index files so a reader never observes the new
                # cursor without its paired checkpoint.
                if checkpoint is not None and checkpoint_ref is not None:
                    stream_index_written = True
                    self._save_stream_index_unlocked(latest_stream_index)
                cursor_index_written = True
                self._save_index_unlocked(latest_cursor_index)
            except Exception:
                rollback_error: Exception | None = None
                try:
                    if stream_index_written:
                        self._save_stream_index_unlocked(previous_stream_index)
                    if cursor_index_written:
                        self._save_index_unlocked(previous_cursor_index)
                except Exception as rollback_exc:  # pragma: no cover - catastrophic I/O
                    rollback_error = rollback_exc
                self._index = previous_cursor_index
                self._stream_index = previous_stream_index
                if rollback_error is not None:
                    raise CursorStoreError(
                        "stream progress index rollback failed"
                    ) from rollback_error
                raise

            self._index = latest_cursor_index
            self._stream_index = latest_stream_index

        return cursor_ref, checkpoint_ref

    def load_cursor(self, artifact_id: ArtifactID) -> CursorState:
        """Load cursor state from CAS by artifact ID."""
        from polisyos.core.artifacts import load_core_json_artifact

        data = load_core_json_artifact(self._store, artifact_id)
        return CursorState.model_validate(data)

    def load_stream_checkpoint(self, artifact_id: ArtifactID) -> StreamCheckpoint:
        """Load stream checkpoint from CAS by artifact ID."""
        from polisyos.core.artifacts import load_core_json_artifact

        data = load_core_json_artifact(self._store, artifact_id)
        return StreamCheckpoint.model_validate(data)

    def load_partition_state(self, artifact_id: ArtifactID) -> PartitionCursorState:
        """Load partition cursor state from CAS by artifact ID."""
        data = load_core_json_artifact(self._store, artifact_id)
        return PartitionCursorState.model_validate(data)

    def load_partition_commit(self, ref: ArtifactRef) -> PartitionCommitReceipt:
        """Verify a receipt in the published history, including its scoped CAS evidence."""
        receipt, _ = self._read_partition_commit(ref)
        key = self._partition_index_key(receipt.attempt.plan_id, receipt.attempt.partition_id)
        head = self._load_partition_frontier().get(key)
        published = head.committed_ref if head is not None else None
        while published is not None:
            if published == ref:
                return receipt
            newer, _ = self._read_partition_commit(published)
            self._require_same_partition_attempt_scope(newer.attempt, receipt.attempt)
            published = newer.attempt.expected_prior_ref
        raise CursorStoreConflict("partition receipt is outside the published history")

    @contextmanager
    def hold_committed_partition_frontier(
        self,
        *,
        plan_id: str,
        partition_id: str,
        expected_ref: ArtifactRef,
        expected_scope_sha256: str,
    ) -> Iterator[PartitionCommitReceipt]:
        """Hold one exact committed CAP frontier for its authenticated capture actor.

        Both CAP write paths share this lock. Use the yielded receipt during
        the bounded synchronous operation and invoke other CursorStore methods
        after exiting. The hold covers the committed observation in this index.
        Physical source freshness and rights require independent owner checks.

        Args:
            plan_id: Selected ingestion plan.
            partition_id: Selected partition of that plan.
            expected_ref: Full selected reference to the expected committed receipt.
            expected_scope_sha256: Selected source-incarnation scope digest.

        Yields:
            The verified native commit receipt with its original commit time.
        """
        from polisyos.fabric.ingestion.partition_capture import resolve_partition_capture_actor

        if atomic.fcntl is None:
            raise CursorStoreError("partition frontier hold requires interprocess locking")
        if expected_ref.manifest_profile_sha256 is None:
            raise CursorStoreConflict("partition frontier hold requires its exact selected commit")
        actor = resolve_partition_capture_actor()
        if actor is None:
            raise CursorStoreConflict(
                "partition frontier hold requires an authenticated capture actor"
            )
        key = self._partition_index_key(plan_id, partition_id)
        with self._lock, file_lock(self._partition_lock_path):
            head = self._load_partition_frontier_unlocked().get(key)
            if head is None or head.committed_ref != expected_ref:
                raise CursorStoreConflict("committed partition frontier changed before hold")
            if head.capture_scope_sha256 != expected_scope_sha256:
                raise CursorStoreConflict(
                    "partition frontier differs from the expected capture scope"
                )
            receipt, _ = self._read_partition_commit(expected_ref)
            if (
                (receipt.attempt.plan_id, receipt.attempt.partition_id) != (plan_id, partition_id)
                or receipt.attempt.capture_scope_sha256 != head.capture_scope_sha256
                or receipt.committed_at is None
            ):
                raise CursorStoreError(
                    "selected partition receipt does not bind its committed frontier"
                )
            if receipt.attempt.actor_sha256 != actor:
                raise CursorStoreConflict("partition frontier belongs to a different capture actor")
            yield receipt

    def _read_partition_commit(
        self, ref: ArtifactRef
    ) -> tuple[PartitionCommitReceipt, PartitionSourceProgress]:
        from polisyos.fabric.ingestion.partition_capture import read_verified_partition_capture

        if not self._matches_selected_partition_artifact(
            ref, kind=_PARTITION_COMMIT_KIND, schema=_PARTITION_COMMIT_SCHEMA
        ):
            raise CursorStoreError("partition commit requires its exact selected manifest")
        receipt = PartitionCommitReceipt.model_validate_json(
            read_core_json_artifact_bytes(self._store, ref)
        )
        manifest = self._store.get_manifest(ref)
        if manifest.inputs != self._partition_commit_inputs(receipt):
            raise CursorStoreError("partition commit manifest differs from its bound lineage")
        predecessor = receipt.attempt.expected_prior_ref
        if predecessor is not None:
            try:
                present = (
                    self._matches_selected_partition_artifact(
                        predecessor, kind=_PARTITION_COMMIT_KIND, schema=_PARTITION_COMMIT_SCHEMA
                    )
                    and self._store.verify(predecessor).ok
                )
            except (LookupError, OSError, TypeError, ValueError) as exc:
                raise CursorStoreError("selected partition predecessor is unavailable") from exc
            if not present:
                raise CursorStoreError("selected partition predecessor is unavailable")
        if not self._matches_selected_partition_artifact(
            receipt.progress_ref, kind=_PARTITION_PROGRESS_KIND, schema=_PARTITION_PROGRESS_SCHEMA
        ):
            raise CursorStoreError("partition progress requires its exact selected manifest")
        state = PartitionSourceProgress.model_validate_json(
            read_core_json_artifact_bytes(self._store, receipt.progress_ref)
        )
        self._require_partition_attempt_scope(receipt.attempt, state)
        capture = read_verified_partition_capture(self._store, receipt.capture_ref)
        self._require_partition_capture(state, receipt.attempt, capture)
        return receipt, state

    def _matches_selected_partition_artifact(
        self, ref: ArtifactRef, *, kind: str, schema: SchemaInfo
    ) -> bool:
        return (
            ref.kind == kind
            and ref.media_type == "application/json"
            and ref.manifest_profile_sha256 is not None
            and self._store.get_manifest(ref).artifact_schema == schema
        )

    @staticmethod
    def _partition_commit_inputs(receipt: PartitionCommitReceipt) -> list[InputRef]:
        inputs = [
            input_ref_from_artifact_ref(receipt.progress_ref, role="source_progress"),
            input_ref_from_artifact_ref(receipt.capture_ref, role="verified_capture"),
        ]
        if receipt.attempt.expected_prior_ref is not None:
            inputs.append(
                input_ref_from_artifact_ref(receipt.attempt.expected_prior_ref, role="prior_commit")
            )
        return inputs

    @staticmethod
    def _require_bounded_partition(state: PartitionCursorState) -> None:
        if state.partition_bounds or state.merge_policy != "append":
            raise CursorStoreConflict("verified cut requires the whole source-owned partition")

    @classmethod
    def _require_same_partition_attempt_scope(
        cls, previous: PartitionAttemptFence, proposed: PartitionAttemptFence
    ) -> None:
        if (
            cls._partition_identity(previous) != cls._partition_identity(proposed)
            or previous.tenant_id != proposed.tenant_id
            or previous.cell_id != proposed.cell_id
            or previous.capture_scope_sha256 != proposed.capture_scope_sha256
        ):
            raise CursorStoreConflict("partition identity, scope or source incarnation changed")

    @staticmethod
    def _partition_identity(
        state: PartitionSourceProgress | PartitionAttemptFence,
    ) -> tuple[str, str, str, str, str]:
        return (
            state.plan_id,
            state.partition_id,
            state.connector_id,
            state.dataset_id,
            state.partition_key,
        )

    @classmethod
    def _require_partition_attempt_scope(
        cls, attempt: PartitionAttemptFence, state: PartitionSourceProgress
    ) -> None:
        from polisyos.fabric.ingestion.partition_capture import (
            resolve_partition_capture_access_scope,
        )

        if (
            cls._partition_identity(attempt) != cls._partition_identity(state)
            or (attempt.tenant_id, attempt.cell_id) != resolve_partition_capture_access_scope()
        ):
            raise CursorStoreConflict("partition attempt differs from the state or access scope")

    @staticmethod
    def _require_partition_capture(
        state: PartitionSourceProgress,
        attempt: PartitionAttemptFence,
        capture: VerifiedPartitionCapture,
    ) -> None:
        if (
            capture.attempt_id != attempt.attempt_id
            or capture.actor_sha256 != attempt.actor_sha256
            or capture.scope_sha256 != attempt.capture_scope_sha256
            or (capture.tenant_id, capture.cell_id) != (attempt.tenant_id, attempt.cell_id)
            or (capture.connector_id, capture.dataset_id, capture.partition_key)
            != (state.connector_id, state.dataset_id, state.partition_key)
            or capture.source_cursor != state.source_cursor
            or capture.cardinality != state.cardinality
        ):
            raise CursorStoreConflict("partition state does not match the verified CAP cut")

    def find_latest_cursor(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
    ) -> CursorState | None:
        """Find the most recent cursor for one connector dataset partition."""
        cursor_id = _cursor_id(connector_id, dataset_id, partition_key=partition_key)
        with self._lock:
            self._index = self._load_index()
            artifact_id_str = self._index.get(cursor_id)
        if not artifact_id_str:
            return None
        try:
            aid = ArtifactID.model_validate(artifact_id_str)
            return self.load_cursor(aid)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            logger.debug(
                "Failed to load cursor for %s (artifact=%s)",
                cursor_id,
                artifact_id_str,
                exc_info=True,
            )
            return None

    def list_cursors(self) -> list[CursorState]:
        """List all known cursors from the index."""
        result: list[CursorState] = []
        with self._lock:
            self._index = self._load_index()
            items = list(self._index.items())
        for cursor_id, artifact_id_str in items:
            try:
                aid = ArtifactID.model_validate(artifact_id_str)
                result.append(self.load_cursor(aid))
            except (FileNotFoundError, OSError, TypeError, ValueError):
                logger.debug(
                    "Failed to load cursor %s (artifact=%s)",
                    cursor_id,
                    artifact_id_str,
                    exc_info=True,
                )
                continue
        return result

    def find_latest_stream_checkpoint(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
    ) -> StreamCheckpoint | None:
        """Find the most recent checkpoint for one stream partition."""
        stream_id = self._stream_id(connector_id, dataset_id, partition_key=partition_key)
        with self._lock:
            self._stream_index = self._load_stream_index()
            artifact_id_str = self._stream_index.get(stream_id)
        if not artifact_id_str:
            return None
        try:
            aid = ArtifactID.model_validate(artifact_id_str)
            return self.load_stream_checkpoint(aid)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            logger.debug(
                "Failed to load stream checkpoint for %s (artifact=%s)",
                stream_id,
                artifact_id_str,
                exc_info=True,
            )
            return None

    def list_stream_checkpoints(self) -> list[StreamCheckpoint]:
        """List all latest stream checkpoints."""
        result: list[StreamCheckpoint] = []
        with self._lock:
            self._stream_index = self._load_stream_index()
            items = list(self._stream_index.items())
        for stream_id, artifact_id_str in items:
            try:
                aid = ArtifactID.model_validate(artifact_id_str)
                result.append(self.load_stream_checkpoint(aid))
            except (FileNotFoundError, OSError, TypeError, ValueError):
                logger.debug(
                    "Failed to load stream checkpoint %s (artifact=%s)",
                    stream_id,
                    artifact_id_str,
                    exc_info=True,
                )
                continue
        return result

    def pause_stream(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> StreamCheckpoint:
        """Mark one stream checkpoint as paused."""
        return self._update_stream_lifecycle(
            connector_id=connector_id,
            dataset_id=dataset_id,
            partition_key=partition_key,
            lifecycle_state=StreamLifecycleState.PAUSED,
            metadata=metadata,
        )

    def resume_stream(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> StreamCheckpoint:
        """Mark one stream checkpoint as active again."""
        return self._update_stream_lifecycle(
            connector_id=connector_id,
            dataset_id=dataset_id,
            partition_key=partition_key,
            lifecycle_state=StreamLifecycleState.ACTIVE,
            metadata=metadata,
        )

    def close_stream(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> StreamCheckpoint:
        """Mark one stream checkpoint as closed."""
        return self._update_stream_lifecycle(
            connector_id=connector_id,
            dataset_id=dataset_id,
            partition_key=partition_key,
            lifecycle_state=StreamLifecycleState.CLOSED,
            metadata=metadata,
        )

    def rewind_stream(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
        offset: int | None = None,
        resume_token: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> StreamCheckpoint:
        """Rewind one stream to an earlier committed checkpoint."""
        checkpoint = self.find_latest_stream_checkpoint(
            connector_id,
            dataset_id,
            partition_key=partition_key,
        )
        if checkpoint is None:
            raise CursorStoreError(
                "cannot rewind missing stream checkpoint for "
                f"{connector_id}:{dataset_id}:{partition_key}"
            )
        updated = checkpoint.model_copy(
            update={
                "offset": max(0, offset if offset is not None else checkpoint.offset),
                "resume_token": (
                    resume_token if resume_token is not None else checkpoint.resume_token
                ),
                "lifecycle_state": StreamLifecycleState.ACTIVE,
                "committed_at": None,
                "metadata": {
                    **checkpoint.metadata,
                    **(metadata or {}),
                    "rewound": True,
                },
            }
        )
        self.save_stream_checkpoint(updated)
        return updated

    def find_partition_state(
        self,
        plan_id: str,
        partition_id: str,
    ) -> PartitionCursorState | None:
        """Find one persisted partition state."""
        key = self._partition_index_key(plan_id, partition_id)
        with self._lock:
            self._partition_index = self._load_partition_index()
            entry = self._partition_index.get(key)
        if entry is None:
            return None
        try:
            aid = ArtifactID.model_validate(entry)
            return self.load_partition_state(aid)
        except (FileNotFoundError, OSError, TypeError, ValueError):
            logger.debug(
                "Failed to load partition state %s (artifact=%s)",
                key,
                entry,
                exc_info=True,
            )
            return None

    def find_partition_frontier(self, plan_id: str, partition_id: str) -> ArtifactRef | None:
        """Resolve the latest conditionally committed receipt for an exact partition."""
        result = self._find_partition_frontier(plan_id, partition_id)
        return result[0] if result is not None else None

    def find_partition_frontier_state(
        self, plan_id: str, partition_id: str
    ) -> PartitionSourceProgress | None:
        """Read the last published source cut for a partition."""
        result = self._find_partition_frontier(plan_id, partition_id)
        return result[1] if result is not None else None

    def _find_partition_frontier(
        self, plan_id: str, partition_id: str
    ) -> tuple[ArtifactRef, PartitionSourceProgress] | None:
        key = self._partition_index_key(plan_id, partition_id)
        entry = self._load_partition_frontier().get(key)
        if entry is None or entry.committed_ref is None:
            return None
        _, state = self._read_partition_commit(entry.committed_ref)
        if (state.plan_id, state.partition_id) != (plan_id, partition_id):
            raise CursorStoreError("indexed partition commit differs from the requested partition")
        return entry.committed_ref, state

    def list_partition_states(self, *, plan_id: str | None = None) -> list[PartitionCursorState]:
        """List all latest partition states, optionally filtered by plan_id."""
        result: list[PartitionCursorState] = []
        with self._lock:
            self._partition_index = self._load_partition_index()
            items = list(self._partition_index.items())
        for key, entry in items:
            if plan_id is not None and not key.startswith(f"{plan_id}:"):
                continue
            try:
                aid = ArtifactID.model_validate(entry)
                result.append(self.load_partition_state(aid))
            except (FileNotFoundError, OSError, TypeError, ValueError):
                logger.debug(
                    "Failed to load partition state %s (artifact=%s)",
                    key,
                    entry,
                    exc_info=True,
                )
                continue
        return result

    # ------------------------------------------------------------------
    # Index management
    # ------------------------------------------------------------------

    def _load_index(self) -> dict[str, str]:
        with self._lock, file_lock(self._lock_path):
            return self._load_index_unlocked()

    def _load_stream_index(self) -> dict[str, str]:
        with self._lock, file_lock(self._stream_lock_path):
            return self._load_stream_index_unlocked()

    def _load_partition_index(self) -> dict[str, str]:
        with self._lock, file_lock(self._partition_lock_path):
            return self._load_partition_index_unlocked()

    def _load_partition_frontier(self) -> dict[str, _FencedPartitionHead]:
        with self._lock, file_lock(self._partition_lock_path):
            return self._load_partition_frontier_unlocked()

    def _load_index_unlocked(self) -> dict[str, str]:
        if self._index_path.exists():
            try:
                raw = json.loads(self._index_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise CursorStoreError(
                    f"failed to load cursor index {self._index_path}: {exc}"
                ) from exc
            return self._validate_index_payload(raw)
        return {}

    def _load_stream_index_unlocked(self) -> dict[str, str]:
        if self._stream_index_path.exists():
            try:
                raw = json.loads(self._stream_index_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise CursorStoreError(
                    f"failed to load stream checkpoint index {self._stream_index_path}: {exc}"
                ) from exc
            return self._validate_index_payload(raw)
        return {}

    def _load_partition_index_unlocked(self) -> dict[str, str]:
        if self._partition_index_path.exists():
            try:
                raw = json.loads(self._partition_index_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise CursorStoreError(
                    f"failed to load partition cursor index {self._partition_index_path}: {exc}"
                ) from exc
            return self._validate_index_payload(raw)
        return {}

    def _load_partition_frontier_unlocked(self) -> dict[str, _FencedPartitionHead]:
        if self._partition_frontier_path.exists():
            try:
                raw = json.loads(self._partition_frontier_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise CursorStoreError("failed to load partition source frontier") from exc
            return self._validate_partition_frontier_payload(raw)
        return {}

    def _save_index_unlocked(self, index: dict[str, str]) -> None:
        def _validate_tmp(tmp_path: Path) -> None:
            self._validate_index_payload(json.loads(tmp_path.read_text(encoding="utf-8")))

        atomic_write_json(
            self._index_path,
            index,
            validate_tmp=_validate_tmp,
        )

    def _save_stream_index_unlocked(self, index: dict[str, str]) -> None:
        def _validate_tmp(tmp_path: Path) -> None:
            self._validate_index_payload(json.loads(tmp_path.read_text(encoding="utf-8")))

        atomic_write_json(
            self._stream_index_path,
            index,
            validate_tmp=_validate_tmp,
        )

    def _save_partition_index_unlocked(self, index: dict[str, str]) -> None:
        def _validate_tmp(tmp_path: Path) -> None:
            self._validate_index_payload(json.loads(tmp_path.read_text(encoding="utf-8")))

        atomic_write_json(self._partition_index_path, index, validate_tmp=_validate_tmp)

    def _save_partition_frontier_unlocked(self, index: dict[str, _FencedPartitionHead]) -> None:
        def _validate_tmp(tmp_path: Path) -> None:
            self._validate_partition_frontier_payload(
                json.loads(tmp_path.read_text(encoding="utf-8"))
            )

        atomic_write_json(
            self._partition_frontier_path,
            {key: entry.model_dump(mode="json") for key, entry in index.items()},
            validate_tmp=_validate_tmp,
        )

    def _update_stream_lifecycle(
        self,
        *,
        connector_id: str,
        dataset_id: str,
        partition_key: str,
        lifecycle_state: StreamLifecycleState,
        metadata: dict[str, Any] | None = None,
    ) -> StreamCheckpoint:
        checkpoint = self.find_latest_stream_checkpoint(
            connector_id,
            dataset_id,
            partition_key=partition_key,
        )
        if checkpoint is None:
            raise CursorStoreError(
                f"missing stream checkpoint for {connector_id}:{dataset_id}:{partition_key}"
            )
        updated = checkpoint.model_copy(
            update={
                "lifecycle_state": lifecycle_state,
                "metadata": {
                    **checkpoint.metadata,
                    **(metadata or {}),
                },
            }
        )
        self.save_stream_checkpoint(updated)
        return updated

    @staticmethod
    def _stream_id(connector_id: str, dataset_id: str, *, partition_key: str = "default") -> str:
        return f"{connector_id}:{dataset_id}:{partition_key}"

    @staticmethod
    def _partition_index_key(plan_id: str, partition_id: str) -> str:
        return f"{plan_id}:{partition_id}"

    @staticmethod
    def _resolve_index_root(
        store: CoreJSONArtifactStore,
        *,
        index_root: str | Path | None,
    ) -> Path:
        if index_root is not None:
            return Path(index_root)
        root_value = getattr(store, "root", None)
        if root_value is None:
            raise CursorStoreError(
                "CursorStore requires index_root when the artifact store does not "
                "expose a local root"
            )
        return Path(root_value)

    @staticmethod
    def _validate_index_payload(payload: object) -> dict[str, str]:
        if not isinstance(payload, dict):
            raise CursorStoreError("cursor index must be a JSON object")
        validated: dict[str, str] = {}
        for key, value in payload.items():
            if not isinstance(key, str) or not key:
                raise CursorStoreError("cursor index contains an invalid cursor id")
            if not isinstance(value, str) or not value:
                raise CursorStoreError(f"cursor index contains an invalid artifact id for {key}")
            ArtifactID.model_validate(value)
            validated[key] = value
        return validated

    @classmethod
    def _validate_partition_frontier_payload(
        cls, payload: object
    ) -> dict[str, _FencedPartitionHead]:
        if not isinstance(payload, dict):
            raise CursorStoreError("partition source frontier must be a JSON object")
        validated: dict[str, _FencedPartitionHead] = {}
        for key, value in payload.items():
            if not isinstance(key, str) or not key:
                raise CursorStoreError("source frontier contains an invalid partition id")
            head = _FencedPartitionHead.model_validate(value)
            if head.active_attempt is not None and key != cls._partition_index_key(
                head.active_attempt.plan_id, head.active_attempt.partition_id
            ):
                raise CursorStoreError("source frontier contains a mismatched attempt")
            validated[key] = head
        return validated


@dataclass(frozen=True, slots=True)
class AsyncCursorStoreAdapter:
    """Shared-executor async wrapper for ``CursorStore``."""

    store: CursorStore
    timeout_seconds: float | None = None

    async def save_cursor(self, cursor: CursorState) -> ArtifactRef:
        return await run_blocking_async(
            self.store.save_cursor,
            cursor,
            timeout_seconds=self.timeout_seconds,
        )

    async def remove_cursor(
        self,
        cursor_id: str,
        *,
        expected_cursor: CursorState,
    ) -> None:
        await run_blocking_async(
            self.store.remove_cursor,
            cursor_id,
            expected_cursor=expected_cursor,
            timeout_seconds=self.timeout_seconds,
        )

    async def restore_stream_frontier(
        self,
        *,
        expected_cursor: CursorState,
        expected_checkpoint: StreamCheckpoint,
        restore_cursor: CursorState | None,
        restore_checkpoint: StreamCheckpoint,
    ) -> None:
        await run_blocking_async(
            self.store.restore_stream_frontier,
            expected_cursor=expected_cursor,
            expected_checkpoint=expected_checkpoint,
            restore_cursor=restore_cursor,
            restore_checkpoint=restore_checkpoint,
            timeout_seconds=self.timeout_seconds,
        )

    async def save_stream_checkpoint(self, checkpoint: StreamCheckpoint) -> ArtifactRef:
        return await run_blocking_async(
            self.store.save_stream_checkpoint,
            checkpoint,
            timeout_seconds=self.timeout_seconds,
        )

    async def save_partition_state(self, state: PartitionCursorState) -> ArtifactRef:
        return await run_blocking_async(
            self.store.save_partition_state,
            state,
            timeout_seconds=self.timeout_seconds,
        )

    async def commit_stream_progress(
        self,
        *,
        cursor: CursorState,
        checkpoint: StreamCheckpoint | None = None,
    ) -> tuple[ArtifactRef, ArtifactRef | None]:
        return cast(
            "tuple[ArtifactRef, ArtifactRef | None]",
            await run_blocking_async(
                self.store.commit_stream_progress,
                cursor=cursor,
                checkpoint=checkpoint,
                timeout_seconds=self.timeout_seconds,
            ),
        )

    async def find_latest_cursor(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
    ) -> CursorState | None:
        return await run_blocking_async(
            self.store.find_latest_cursor,
            connector_id,
            dataset_id,
            partition_key=partition_key,
            timeout_seconds=self.timeout_seconds,
        )

    async def find_latest_stream_checkpoint(
        self,
        connector_id: str,
        dataset_id: str,
        *,
        partition_key: str = "default",
    ) -> StreamCheckpoint | None:
        return await run_blocking_async(
            self.store.find_latest_stream_checkpoint,
            connector_id,
            dataset_id,
            partition_key=partition_key,
            timeout_seconds=self.timeout_seconds,
        )

    async def list_partition_states(
        self,
        *,
        plan_id: str | None = None,
    ) -> list[PartitionCursorState]:
        return cast(
            "list[PartitionCursorState]",
            await run_blocking_async(
                self.store.list_partition_states,
                plan_id=plan_id,
                timeout_seconds=self.timeout_seconds,
            ),
        )

    async def find_partition_state(
        self,
        plan_id: str,
        partition_id: str,
    ) -> PartitionCursorState | None:
        return await run_blocking_async(
            self.store.find_partition_state,
            plan_id,
            partition_id,
            timeout_seconds=self.timeout_seconds,
        )


__all__ = [
    "AsyncCursorStoreAdapter",
    "CursorStore",
    "CursorStoreConflict",
    "CursorStoreError",
]
