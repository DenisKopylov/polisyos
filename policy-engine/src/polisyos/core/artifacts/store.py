"""Implement the filesystem CAS boundary for blobs, manifests, lineage, and signatures."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator as RuntimeAsyncIterator
from collections.abc import Iterator as RuntimeIterator
from collections.abc import Mapping as RuntimeMapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import wraps
from inspect import isawaitable, signature
from pathlib import Path, PurePosixPath
from types import FunctionType, MethodType, UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    BinaryIO,
    Literal,
    ParamSpec,
    TypedDict,
    TypeGuard,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

from pydantic import ValidationError

from polisyos.common.canonical import _admit_canon_spec
from polisyos.common.canonical_profile import CanonicalProfileRead, CanonicalProfileRefusalError
from polisyos.core.security.exceptions import AuthorizationDeniedError
from polisyos.core.security.tenant_context import hold_action_commit

from ..canon import content_hash
from ..canon.canon_json import (
    CanonSpec,
    CanonViolation,
    _checked_core_json_output,
    _encode_core_canonical_bytes_raw,
)
from ..observability import get_metrics, get_tracer
from ..observability.config import is_hpc_observability_enabled
from . import _atomic_write as _atomic_write_module
from . import _inventory_scratch as _inventory_scratch_module
from ._atomic_write import (
    AtomicFileDurabilityError as _AtomicFileDurabilityError,
)
from ._atomic_write import (
    AtomicFileWriter as _AtomicFileWriter,
)
from ._atomic_write import (
    ensure_directory_durable as _ensure_directory_durable,
)
from ._export_admission import DEFAULT_MAX_RETAINED_BYTES, DEFAULT_MAX_RETAINED_GENERATIONS
from ._integrity_ops import (
    ArtifactBoundedManifestRead,
    ArtifactBoundedManifestReadError,
    ArtifactIntegrityError,
    ArtifactMemberReadBoundsError,
    ArtifactMemberReadIntegrityError,
    ArtifactReadBoundsError,
    ArtifactStoreReadUsage,
    _artifact_store_read_usage,
)
from ._integrity_ops import (
    VerificationReport as VerificationReport,
)
from ._integrity_ops import (
    VerifiedArtifactSnapshot as _VerifiedArtifactSnapshot,
)
from ._integrity_ops import (
    _validate_read_integrity_with_digest as _validate_read_integrity_with_digest,
)
from ._integrity_ops import (
    read_verified_blob as _read_verified_blob,
)
from ._integrity_ops import (
    validate_manifest_identity as _validate_manifest_identity,
)
from ._integrity_ops import (
    validate_read_integrity as _validate_read_integrity,
)
from ._integrity_ops import (
    verify_filesystem_artifact as _verify_filesystem_artifact,
)
from ._inventory_scratch import (
    _inventory_scratch_workspace,
    _InventoryResourceProfile,
    _reserved_inventory_index,
)
from ._layout import CASPathLayout as _CASPathLayout
from ._manifest_lifecycle import ManifestLifecycle as _ManifestLifecycle
from ._signature_ops import (
    sign_all_artifacts as _sign_all_artifacts,
)
from ._signature_ops import (
    sign_artifact as _sign_artifact,
)
from ._signature_ops import (
    verify_all_signatures as _verify_all_signatures,
)
from ._signature_ops import (
    verify_signature as _verify_signature,
)
from ._transfer_ops import (
    ExportReport,
    ImportReport,
    ImportSignatureVerificationError,
    TransferAdmission,
    TransferMemberSnapshot,
)
from ._transfer_ops import (
    ImportPublication as ImportPublication,
)
from ._transfer_ops import (
    artifact_id_from_member as _artifact_id_from_member,
)
from ._transfer_ops import (
    export_subgraph as _export_subgraph,
)
from ._transfer_ops import (
    import_subgraph as _import_subgraph,
)
from ._transfer_ops import (
    member_profile_sha256 as _member_profile_sha256,
)
from ._transfer_ops import (
    normalize_archive_path as _normalize_archive_path,
)
from ._transfer_ops import (
    safe_member_path as _safe_member_path,
)
from ._transfer_ops import (
    snapshot_transfer_member as _snapshot_transfer_member,
)
from ._transfer_ops import (
    validate_transfer_signatures as _validate_transfer_signatures,
)
from .batch_control import BatchAuthorizationLossSignal, _probe_batch_stop, _raise_if_batch_stopped
from .ids import ArtifactID
from .manifest import (
    ArtifactManifest,
    ArtifactRef,
    ArtifactTenantContextInfo,
    InputRef,
    SchemaInfo,
    _canon_info_for_spec,
    _coerce_input_ref,
    artifact_ref_identity_key,
)
from .manifest import (
    CanonInfo as CanonInfo,
)
from .manifest import (
    artifact_reference_parts as _artifact_reference,
)
from .ownership import (
    ArtifactOwnershipError,
    ArtifactOwnershipIndex,
    ArtifactPublicReadClosureUnavailableError,
    ArtifactReadOnlyUnavailableError,
    ArtifactTransactionPendingError,
    ArtifactUnavailableError,
    _ArtifactTransactionLease,
    _capture_stock_scoped_manifest_ownership,
    _has_stock_selected_blob_view_readers,
    _normal_cell_id,
    _normal_tenant_id,
    _RootTransactionCoordinator,
)
from .protocol import (
    ArtifactReader,
    _CASStorageAdmission,
    _CASStorageMember,
    _validate_return_selected_profile,
)
from .signing import (
    BulkSigningReport,
    BulkVerificationReport,
    DetachedSignature,
    Ed25519Signer,
    Ed25519Verifier,
    SignatureVerificationResult,
    SignatureVerificationStatus,
    SigningConfig,
    SigningError,
    load_signer_from_config,
)
from .write_contract import ArtifactWriteOptions

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from ..contracts.resource_policy import ResolvedLimit
    from ..observability import MetricsRegistry, PolicyOSTracer
    from ._inventory_resume import _InventoryCursorPosition, _InventorySnapshotAnchor
    from ._transfer_ops import CASMemberStream
    from .backends.config import ArtifactStoreConfig
    from .owned_json import _PreparedCoreJsonWrite


PutOptions = ArtifactWriteOptions
ArtifactMemberKind = Literal["blob", "manifest", "signature"]
_TransactionalParams = ParamSpec("_TransactionalParams")
_TransactionalResult = TypeVar("_TransactionalResult")
_ArtifactReadResult = TypeVar("_ArtifactReadResult")
_READ_ONLY_READER_TOKEN = object()
_DEFAULT_ARTIFACT_OWNERSHIP_EVIDENCE_METHOD = ArtifactOwnershipIndex.evidence
_DEFAULT_ARTIFACT_OWNERSHIP_TOKEN_METHOD = ArtifactOwnershipIndex._current_generation_token


class _ResolvedOwner(TypedDict):
    """One owner identity resolved from a concrete tenant scope."""

    tenant_id: str
    cell_id: str | None


def _artifact_member_kind(member: str) -> ArtifactMemberKind:
    """Map the transfer helper's string domain onto the guarded CAS members."""
    if member == "blob":
        return "blob"
    if member == "manifest":
        return "manifest"
    if member == "signature":
        return "signature"
    raise ValueError("cas_member_kind_invalid")


@dataclass
class _PublicReadSetCapture:
    """Actual successful public CAS operation/ref pairs during one owner replay."""

    store_token: object
    operation_refs: set[tuple[str, str, str, str, str | None]]

    def serialized_operation_refs(self) -> list[dict[str, Any]]:
        return [
            {
                "operation": operation,
                "artifact_id": artifact_id,
                "kind": kind,
                "media_type": media_type,
                "manifest_profile_sha256": profile,
            }
            for operation, artifact_id, kind, media_type, profile in sorted(
                self.operation_refs,
                key=lambda item: (
                    item[0],
                    item[1],
                    item[2],
                    item[3],
                    item[4] or "",
                ),
            )
        ]


@dataclass(frozen=True)
class _GovernedPublicReadCapability:
    """Opaque, one-store capability to replay one record's exact owner reads."""

    store_token: object
    record_id: str
    store_identity: str
    epoch: int
    operation_refs: frozenset[tuple[str, str, str, str, str | None]]


_PUBLIC_READ_CAPTURE: ContextVar[_PublicReadSetCapture | None] = ContextVar(
    "polisyos_public_read_set_capture", default=None
)
_GOVERNED_PUBLIC_READ: ContextVar[_GovernedPublicReadCapability | None] = ContextVar(
    "polisyos_governed_public_read", default=None
)
_PUBLIC_READ_OPERATION: ContextVar[str | None] = ContextVar(
    "polisyos_public_read_operation", default=None
)

_CAS_WRITE_PHASES = (
    "json_canonicalization",
    "content_hash_and_owner_check",
    "artifact_lease_wait",
    "manifest_and_intent_prepare",
    "transaction_stage_and_sync",
    "publication_and_directory_sync",
    "ownership_claim_and_commit",
    "write_finalize",
)
_CAS_WRITE_PHASE_SET = frozenset(_CAS_WRITE_PHASES)


class _CASWritePhaseObservation:
    """Bounded request-local timings for the stock filesystem JSON writer."""

    __slots__ = (
        "_active_phase",
        "_active_started_at",
        "_completed",
        "_failed_elapsed_seconds",
        "_failed_phase",
        "_lock",
        "_state",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_phase: str | None = None
        self._active_started_at: float | None = None
        self._completed: list[tuple[str, float]] = []
        self._failed_phase: str | None = None
        self._failed_elapsed_seconds: float | None = None
        self._state: Literal["not_started", "active", "finished", "failed"] = "not_started"

    @staticmethod
    def _elapsed(started_at: float | None, ended_at: float) -> float | None:
        if type(started_at) not in (int, float):
            return None
        return round(min(max(0.0, ended_at - started_at), 86_400.0), 3)

    def _complete_active(self, ended_at: float) -> None:
        phase = self._active_phase
        elapsed = self._elapsed(self._active_started_at, ended_at)
        if phase in _CAS_WRITE_PHASE_SET and elapsed is not None and len(self._completed) < 8:
            self._completed.append((phase, elapsed))
        self._active_phase = None
        self._active_started_at = None

    def mark(self, phase: str) -> None:
        if type(phase) is not str or phase not in _CAS_WRITE_PHASE_SET:
            return
        now = time.monotonic()
        with self._lock:
            self._complete_active(now)
            self._active_phase = phase
            self._active_started_at = now
            self._state = "active"

    def finish(self, *, failed: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if self._state not in {"not_started", "active"}:
                return
            if failed:
                self._failed_phase = self._active_phase
                self._failed_elapsed_seconds = self._elapsed(self._active_started_at, now)
                self._active_phase = None
                self._active_started_at = None
                self._state = "failed"
                return
            self._complete_active(now)
            self._state = "finished"

    def snapshot(self) -> dict[str, object]:
        now = time.monotonic()
        with self._lock:
            active_phase = self._active_phase
            state = self._state
            failed_phase = self._failed_phase
            failed_elapsed = self._failed_elapsed_seconds
            active_elapsed = (
                self._elapsed(self._active_started_at, now) if active_phase is not None else None
            )
            completed = tuple(self._completed[:8])
        return {
            "active_phase": active_phase if active_phase in _CAS_WRITE_PHASE_SET else None,
            "active_elapsed_seconds": active_elapsed,
            "failed_phase": failed_phase if failed_phase in _CAS_WRITE_PHASE_SET else None,
            "failed_elapsed_seconds": failed_elapsed,
            "completed_phases": completed,
            "state": state,
        }


_CAS_WRITE_PHASE_OBSERVER: ContextVar[_CASWritePhaseObservation | None] = ContextVar(
    "polisyos_cas_write_phase_observer", default=None
)


def _cas_write_phase(phase: str) -> None:
    """Advance the private bounded observer when one is active."""
    observer = _CAS_WRITE_PHASE_OBSERVER.get()
    if observer is not None:
        try:
            observer.mark(phase)
        except Exception:
            return


def _filesystem_cas_write_phase_finalize(observer: object | None, *, failed: bool) -> None:
    """Finalize one guarded writer observation without changing its outcome."""
    if type(observer) is _CASWritePhaseObservation and type(failed) is bool:
        try:
            observer.finish(failed=failed)
        except Exception:
            return


def _canonical_artifact_id_sequence(
    artifact_ids: Iterable[ArtifactID],
) -> tuple[ArtifactID, ...]:
    """Return typed IDs unique and ordered by their canonical content identity."""
    return tuple(
        sorted(
            _iter_canonical_artifact_ids(artifact_ids),
            key=lambda artifact_id: artifact_id.hex,
        )
    )


def _iter_canonical_artifact_ids(
    artifact_ids: Iterable[ArtifactID],
    *,
    stop_probe: Callable[[], None] | None = None,
) -> Iterator[ArtifactID]:
    """Yield first-seen typed IDs without draining an explicit source."""
    seen: set[str] = set()
    iterator = iter(artifact_ids)
    while True:
        _probe_batch_stop(stop_probe)
        try:
            artifact_id = next(iterator)
        except StopIteration:
            _probe_batch_stop(stop_probe)
            return
        _probe_batch_stop(stop_probe)
        identity = artifact_id.hex
        if identity in seen:
            continue
        seen.add(identity)
        yield artifact_id


_TRANSACTION_INTENT_SCHEMA = "policyos.artifact_ownership_transaction_intent.v2"
_TRANSACTION_INTENT_SCHEMA_V3 = "policyos.artifact_ownership_transaction_intent.v3"


@dataclass(frozen=True, slots=True)
class ArtifactMemberReceipt:
    """Content identity for bytes streamed from one selected CAS member."""

    member: str
    sha256: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class CASInventoryEntry:
    """One exact selected artifact view in a stable CAS inventory."""

    artifact_ref: ArtifactID | ArtifactRef
    manifest: ArtifactManifest
    blob_sha256: str
    blob_byte_size: int
    manifest_sha256: str
    manifest_byte_size: int


@dataclass(frozen=True, slots=True)
class CASInventorySnapshot:
    """Three-valued inventory verdict with declared scope and evidence inputs."""

    verdict: Literal["pass", "fail", "UNRUN"]
    inputs: tuple[str, ...]
    unresolved_by_construction: tuple[str, ...]
    owner_generation_sha256: str | None
    entries: tuple[CASInventoryEntry, ...]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CASManifestInventoryEntry:
    """One exact visible manifest view, without claiming payload verification."""

    artifact_ref: ArtifactID | ArtifactRef
    manifest: ArtifactManifest
    manifest_profile_sha256: str
    manifest_sha256: str
    manifest_byte_size: int


@dataclass(frozen=True, slots=True)
class CASManifestInventorySnapshot:
    """Three-valued stable manifest inventory with payload verification unresolved."""

    verdict: Literal["pass", "fail", "UNRUN"]
    inputs: tuple[str, ...]
    unresolved_by_construction: tuple[str, ...]
    owner_generation_sha256: str | None
    entries: tuple[CASManifestInventoryEntry, ...]
    reason: str | None = None


class _ArtifactStoreReadAttempt:
    """Mutable owner-side builder for immutable bounded-read usage receipts."""

    def __init__(self, *, stage: str) -> None:
        self._usage = _artifact_store_read_usage(
            observed_manifest_selection_bytes=0,
            observed_manifest_verification_bytes=0,
            observed_payload_bytes=0,
            observed_payload_size=None,
            payload_integrity_verified=False,
            failure_stage=stage,
        )

    @property
    def usage(self) -> ArtifactStoreReadUsage:
        """Return the latest immutable owner receipt, including partial attempts."""
        return self._usage

    def begin(self, field: str, *, stage: str) -> None:
        """Mark one transfer as attempted before control enters the read call."""
        if field not in {
            "observed_manifest_selection_bytes",
            "observed_manifest_verification_bytes",
            "observed_payload_bytes",
        }:
            raise ValueError("artifact_store_usage_field_invalid")
        self._usage = replace(self._usage, **{field: None, "failure_stage": stage})

    def complete(self, field: str, value: int, *, stage: str) -> None:
        """Record an exact owner-observed transfer count."""
        if type(value) is not int or value < 0:
            raise ValueError("artifact_store_usage_count_invalid")
        self._usage = replace(self._usage, **{field: value, "failure_stage": stage})

    def set_payload_size(self, value: int, *, stage: str) -> None:
        """Record the owner-checked selected member size before payload reads."""
        if type(value) is not int or value < 0:
            raise ValueError("artifact_store_payload_size_invalid")
        self._usage = replace(self._usage, observed_payload_size=value, failure_stage=stage)

    def stage(self, value: str) -> None:
        """Record the owner phase currently entered before a potentially failing operation."""
        if type(value) is not str or not value:
            raise ValueError("artifact_store_usage_stage_invalid")
        self._usage = replace(self._usage, failure_stage=value)

    def verified(self) -> None:
        """Mark the owner digest and size check as complete."""
        self._usage = replace(
            self._usage,
            payload_integrity_verified=True,
            failure_stage=None,
        )

    def succeeded(self) -> None:
        """Clear the in-progress phase after an exact bounded read succeeds."""
        self._usage = replace(self._usage, failure_stage=None)

    def failed(self, *, stage: str | None = None) -> None:
        """Retain a precise stage when known; never fill an unknown count."""
        self._usage = replace(
            self._usage,
            failure_stage=stage or self._usage.failure_stage or "bounded_read_attempt",
        )

    def cleanup_failed(
        self,
        error: BaseException,
        *,
        stage: str,
        primary_failure: bool,
    ) -> None:
        """Retain close failure separately from any earlier primary refusal."""
        if type(stage) is not str or not stage:
            raise ValueError("artifact_store_cleanup_stage_invalid")
        try:
            cleanup_code = getattr(error, "code", None)
        except Exception:
            cleanup_code = None
        if type(cleanup_code) is not str:
            cleanup_code = None
        failure_stage = self._usage.failure_stage
        if not primary_failure or failure_stage is None:
            failure_stage = stage if not primary_failure else "bounded_member_primary_failure"
        self._usage = replace(
            self._usage,
            failure_stage=failure_stage,
            cleanup_failure_stage=stage,
            cleanup_exception_type=type(error).__name__,
            cleanup_exception_code=cleanup_code,
        )


class _BoundedMemberOpenAttempt(AbstractContextManager["_VerifiedCASMemberStream"]):
    """Context manager whose usage receipt exists even if ``__enter__`` fails."""

    def __init__(
        self,
        store: FileSystemCAS,
        artifact_id: ArtifactRef,
        member: Literal["blob"],
        *,
        max_manifest_bytes: int,
        expected_manifest_sha256: str,
        max_member_bytes: int,
    ) -> None:
        self._store = store
        self._artifact_id = artifact_id
        self._member = member
        self._max_manifest_bytes = max_manifest_bytes
        self._expected_manifest_sha256 = expected_manifest_sha256
        self._max_member_bytes = max_member_bytes
        self._owner_attempt = _ArtifactStoreReadAttempt(stage="bounded_member_preflight")
        self._manager: AbstractContextManager[_VerifiedCASMemberStream] | None = None

    @property
    def usage(self) -> ArtifactStoreReadUsage:
        """Return the owner's exact or explicitly unknown phase measurements."""
        return self._owner_attempt.usage

    def __enter__(self) -> _VerifiedCASMemberStream:
        self._manager = self._store.open_member(
            self._artifact_id,
            self._member,
            max_manifest_bytes=self._max_manifest_bytes,
            expected_manifest_sha256=self._expected_manifest_sha256,
            max_member_bytes=self._max_member_bytes,
            _read_attempt=self._owner_attempt,
        )
        try:
            return self._manager.__enter__()
        except BaseException:
            self._owner_attempt.failed()
            raise

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool | None:
        if self._manager is None:
            self._owner_attempt.failed(stage="bounded_member_context_not_entered")
            return False
        try:
            return self._manager.__exit__(exc_type, exc, traceback)
        except BaseException:
            self._owner_attempt.failed()
            raise


class _VerifiedCASMemberStream:
    """Read-only selected stream with owner-measured bounded-read counters."""

    _CHUNK_SIZE = 1024 * 1024

    def __init__(
        self,
        raw: BinaryIO,
        *,
        member: str,
        expected_sha256: str,
        expected_size: int,
        manifest_verification_bytes: int = 0,
        max_member_bytes: int | None = None,
        opened_stat_signature: tuple[int, int, int, int, int] | None = None,
        read_attempt: _ArtifactStoreReadAttempt | None = None,
    ) -> None:
        self._raw = raw
        self._member = member
        self._expected_sha256 = expected_sha256
        self._expected_size = expected_size
        self._manifest_verification_bytes = manifest_verification_bytes
        self._max_member_bytes = max_member_bytes
        self._opened_stat_signature = opened_stat_signature
        self._read_attempt = read_attempt
        self._digest = hashlib.sha256()
        self._byte_size = 0
        self._receipt: ArtifactMemberReceipt | None = None

    @property
    def size(self) -> int:
        """Return the size recorded for this member while its lease is held."""
        return self._expected_size

    @property
    def member_size_bytes(self) -> int:
        """Return the exact file size reconciled with the selected manifest."""
        return self._expected_size

    @property
    def observed_manifest_verification_bytes(self) -> int:
        """Return selected-manifest bytes transferred by this owner-open."""
        return self._manifest_verification_bytes

    @property
    def observed_payload_bytes(self) -> int:
        """Return exact payload bytes returned to the caller so far."""
        return self._byte_size

    @property
    def payload_integrity_verified(self) -> bool:
        """Return whether this stream has a full owner-verified receipt."""
        return self._receipt is not None

    @property
    def receipt(self) -> ArtifactMemberReceipt:
        """Return the verified content receipt after the complete stream is read."""
        if self._receipt is None:
            raise RuntimeError("cas_member_stream_not_verified")
        return self._receipt

    def _record(self, payload: bytes, *, stage: str) -> None:
        self._digest.update(payload)
        self._byte_size += len(payload)
        if self._read_attempt is not None:
            self._read_attempt.complete(
                "observed_payload_bytes",
                self._byte_size,
                stage=stage,
            )

    def _read_raw(self, size: int, *, stage: str) -> bytes:
        """Read one chunk and retain unknown if the owner call itself fails."""
        if self._read_attempt is not None:
            self._read_attempt.begin("observed_payload_bytes", stage=stage)
        try:
            payload = self._raw.read(size)
        except BaseException:
            if self._read_attempt is not None:
                self._read_attempt.failed(stage=stage)
            raise
        if type(payload) is not bytes:
            if self._read_attempt is not None:
                self._read_attempt.failed(stage=stage)
            return payload
        if self._read_attempt is not None:
            self._read_attempt.complete(
                "observed_payload_bytes",
                self._byte_size + len(payload),
                stage=stage,
            )
        return payload

    def _integrity_error(self, code: str) -> ArtifactMemberReadIntegrityError:
        return ArtifactMemberReadIntegrityError(
            code,
            observed_manifest_verification_bytes=self._manifest_verification_bytes,
            observed_payload_bytes=self._byte_size,
            observed_payload_size=self._expected_size,
            payload_integrity_verified=False,
        )

    def read(self, size: int = -1) -> bytes:
        """Read no more than the remaining manifest- and caller-bounded size."""
        if self._receipt is not None:
            return b""
        if size == 0:
            return b""
        if self._byte_size >= self._expected_size:
            self.finish()
            return b""
        limit = self._CHUNK_SIZE if size is None or size < 0 else min(size, self._CHUNK_SIZE)
        limit = min(limit, self._expected_size - self._byte_size)
        if self._max_member_bytes is not None:
            if self._read_attempt is not None:
                self._read_attempt.stage("bounded_payload_bounds_validation")
            remaining = self._max_member_bytes - self._byte_size
            if remaining <= 0:
                raise ArtifactMemberReadBoundsError(
                    observed_member_size=self._expected_size,
                    max_member_bytes=self._max_member_bytes,
                    observed_manifest_verification_bytes=self._manifest_verification_bytes,
                    observed_payload_bytes=self._byte_size,
                )
            limit = min(limit, remaining)
        payload = self._read_raw(limit, stage="bounded_payload_read")
        if payload:
            self._record(payload, stage="bounded_payload_read")
            if self._max_member_bytes is not None:
                if self._read_attempt is not None:
                    self._read_attempt.stage("bounded_payload_bounds_validation")
                if self._byte_size > self._max_member_bytes:
                    raise ArtifactMemberReadBoundsError(
                        observed_member_size=self._expected_size,
                        max_member_bytes=self._max_member_bytes,
                        observed_manifest_verification_bytes=self._manifest_verification_bytes,
                        observed_payload_bytes=self._byte_size,
                    )
            if self._byte_size == self._expected_size:
                self.finish()
        else:
            self.finish()
        return payload

    def finish(self) -> ArtifactMemberReceipt:
        """Read only the manifest-sized remainder and verify before lease release."""
        if self._receipt is not None:
            return self._receipt
        if self._max_member_bytes is None:
            while payload := self._read_raw(
                self._CHUNK_SIZE,
                stage="bounded_payload_finish_read",
            ):
                self._record(payload, stage="bounded_payload_finish_read")
        else:
            while self._byte_size < self._expected_size:
                remaining = min(
                    self._CHUNK_SIZE,
                    self._max_member_bytes - self._byte_size,
                    self._expected_size - self._byte_size,
                )
                if remaining <= 0:
                    if self._read_attempt is not None:
                        self._read_attempt.stage("bounded_payload_bounds_validation")
                    raise ArtifactMemberReadBoundsError(
                        observed_member_size=self._expected_size,
                        max_member_bytes=self._max_member_bytes,
                        observed_manifest_verification_bytes=self._manifest_verification_bytes,
                        observed_payload_bytes=self._byte_size,
                    )
                payload = self._read_raw(remaining, stage="bounded_payload_finish_read")
                if not payload:
                    raise self._integrity_error("cas_member_stream_ended_early")
                self._record(payload, stage="bounded_payload_finish_read")
        if self._read_attempt is not None:
            self._read_attempt.stage("bounded_payload_finish_validation")
        if self._max_member_bytes is not None and self._opened_stat_signature is not None:
            current = os.fstat(self._raw.fileno())
            signature = (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
                current.st_ctime_ns,
            )
            if signature != self._opened_stat_signature:
                raise self._integrity_error("cas_member_changed_while_streaming")
        actual = self._digest.hexdigest()
        if self._byte_size != self._expected_size or actual != self._expected_sha256:
            if self._max_member_bytes is not None:
                raise self._integrity_error("cas_member_integrity_mismatch")
            raise ArtifactIntegrityError(f"CAS member changed while streaming: {self._member}")
        self._receipt = ArtifactMemberReceipt(
            member=self._member,
            sha256=actual,
            byte_size=self._byte_size,
        )
        if self._read_attempt is not None:
            self._read_attempt.verified()
        return self._receipt


def _default_tracer() -> PolicyOSTracer:
    return get_tracer()


def _default_metrics() -> MetricsRegistry:
    return get_metrics()


def _file_content_hash(path: Path) -> str:
    """Hash a CAS blob from disk without buffering the complete payload."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_inventory_byte_limit(
    *,
    operation: str,
    constraints: RuntimeMapping[str, int | None],
    requested: int | None,
    profile_version: str,
) -> ResolvedLimit:
    """Resolve scratch and manifest budgets through one retained, lazy import."""
    from ..contracts.resource_policy import resolve_limit

    return resolve_limit(
        operation=operation,
        unit="bytes",
        constraints=constraints,
        requested=requested,
        profile_version=profile_version,
    )


def _current_access_scope() -> object | None:
    from polisyos.core.security.tenant_context import get_current_access_scope_or_none

    return get_current_access_scope_or_none()


def _current_tenant_id() -> str | None:
    from polisyos.core.security.tenant_context import get_current_tenant_id_or_none

    return get_current_tenant_id_or_none()


def _current_cell_id() -> str | None:
    from polisyos.core.security.tenant_context import get_current_cell_id

    return get_current_cell_id()


def _revalidate_input_ref(value: InputRef) -> InputRef:
    """Revalidate an existing input edge from its raw model fields."""
    if type(value) is not InputRef:
        raise TypeError("transactional CAS input selector requires InputRef")
    fields = dict(value.__dict__)
    if set(fields) != {"artifact_id", "role", "manifest_profile_sha256"}:
        raise ValueError("transactional CAS input selector fields are invalid")
    raw_artifact_id = fields.get("artifact_id")
    if type.__subclasscheck__(ArtifactID, type(raw_artifact_id)):
        raw_artifact_id = raw_artifact_id.root
    artifact_id = ArtifactID.model_validate(raw_artifact_id)
    role = fields.get("role")
    if type(role) is not str:
        raise TypeError("transactional CAS input role must be a string")
    profile = fields.get("manifest_profile_sha256")
    if profile is not None and (
        type(profile) is not str or re.fullmatch(r"sha256:[0-9a-f]{64}", profile) is None
    ):
        raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")
    return InputRef.model_validate(
        {
            "artifact_id": artifact_id,
            "role": role,
            "manifest_profile_sha256": profile,
        }
    )


def _transactional_read_selector(
    value: object,
) -> ArtifactID | ArtifactRef | InputRef | str:
    """Normalize compatible selector models through the existing Core adapter."""
    if type(value) is InputRef:
        return _revalidate_input_ref(value)
    if (
        type.__subclasscheck__(ArtifactID, type(value))
        or type.__subclasscheck__(ArtifactRef, type(value))
        or type.__subclasscheck__(str, type(value))
    ):
        return cast("ArtifactID | ArtifactRef | str", value)

    from .ir_adapter import _coerce_core_artifact_selector

    try:
        return _coerce_core_artifact_selector(value)
    except (TypeError, ValueError) as exc:
        raise TypeError("transactional CAS read requires an artifact selector") from exc


def _selector_annotation_accepts_full_reference(annotation: object) -> bool:
    """Return whether a reader's declared selector union accepts a Core ref."""
    if annotation is ArtifactRef:
        return True
    origin = get_origin(annotation)
    if origin is Annotated:
        arguments = get_args(annotation)
        return bool(arguments) and _selector_annotation_accepts_full_reference(arguments[0])
    if origin in (Union, UnionType):
        return any(
            _selector_annotation_accepts_full_reference(argument)
            for argument in get_args(annotation)
        )
    return False


def _selector_annotation_accepts_input_reference(annotation: object) -> bool:
    """Return whether a reader's declared selector accepts an input edge."""
    if annotation is InputRef:
        return True
    origin = get_origin(annotation)
    if origin is Annotated:
        arguments = get_args(annotation)
        return bool(arguments) and _selector_annotation_accepts_input_reference(arguments[0])
    if origin in (Union, UnionType):
        return any(
            _selector_annotation_accepts_input_reference(argument)
            for argument in get_args(annotation)
        )
    return False


def _transactional_read_profile(
    value: object,
    *,
    parameter_name: str,
    allow_none: bool,
    selected_profile: str | None,
) -> str | None:
    """Validate an explicit profile and reconcile it with a selected ref."""
    if value is None:
        if not allow_none:
            raise TypeError(f"transactional CAS read {parameter_name} must be a string")
        return selected_profile
    if not isinstance(value, str):
        raise TypeError(f"transactional CAS read {parameter_name} must be a string")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise ValueError(f"{parameter_name} must be sha256:<64 lowercase hex>")
    if selected_profile is not None and selected_profile != value:
        raise ValueError("conflicting manifest profile selectors")
    return value


def _transactional_read(
    *,
    profile_argument_index: int | None = None,
    signature_surface: bool = False,
) -> Callable[
    [Callable[_TransactionalParams, _TransactionalResult]],
    Callable[_TransactionalParams, _TransactionalResult],
]:
    """Hold a shared artifact lease across an entire public CAS read."""

    def decorate(
        method: Callable[_TransactionalParams, _TransactionalResult],
    ) -> Callable[_TransactionalParams, _TransactionalResult]:
        method_signature = signature(method)
        method_parameters = tuple(method_signature.parameters.values())
        if len(method_parameters) < 2:
            raise TypeError("transactional CAS read requires receiver and selector parameters")
        receiver_parameter_name = method_parameters[0].name
        selector_parameter = method_parameters[1]
        selector_parameter_name = selector_parameter.name
        try:
            selector_annotation = get_type_hints(method).get(selector_parameter_name)
        except (NameError, TypeError) as exc:
            raise TypeError("transactional CAS read selector annotation is not resolvable") from exc
        selector_accepts_full_reference = _selector_annotation_accepts_full_reference(
            selector_annotation
        )
        selector_position = 1
        profile_position = (
            selector_position + 1 + profile_argument_index
            if profile_argument_index is not None
            else None
        )
        if profile_position is not None and profile_position >= len(method_parameters):
            raise TypeError("transactional CAS read profile parameter is missing")
        profile_parameter = (
            method_parameters[profile_position] if profile_position is not None else None
        )

        @wraps(method)
        def wrapped(
            *args: _TransactionalParams.args,
            **kwargs: _TransactionalParams.kwargs,
        ) -> _TransactionalResult:
            bound_call = method_signature.bind(*args, **kwargs)
            arguments = bound_call.arguments
            store_value: object = arguments[receiver_parameter_name]
            raw_selector_value: object = arguments[selector_parameter_name]
            if not isinstance(store_value, FileSystemCAS):
                raise TypeError("transactional CAS read requires a FileSystemCAS receiver")
            selector_value = _transactional_read_selector(raw_selector_value)
            if isinstance(selector_value, ArtifactRef) and not selector_accepts_full_reference:
                raise TypeError(
                    "transactional CAS read selector contract "
                    "does not accept full artifact references"
                )
            if isinstance(selector_value, InputRef):
                if not _selector_annotation_accepts_input_reference(selector_annotation):
                    raise TypeError(
                        "transactional CAS read selector contract does not accept input references"
                    )
                aid = selector_value.artifact_id
                profile_sha256 = selector_value.manifest_profile_sha256
            else:
                aid, profile_sha256, _ref = _artifact_reference(selector_value)
            if profile_parameter is not None:
                requested_profile = arguments.get(profile_parameter.name, profile_sha256)
                profile_sha256 = _transactional_read_profile(
                    requested_profile,
                    parameter_name=profile_parameter.name,
                    allow_none=profile_parameter.default is None,
                    selected_profile=profile_sha256,
                )
            transactional_method: Callable[..., _TransactionalResult] = method
            store = store_value
            with store._coordinator.artifact_lease(
                aid,
                exclusive=False,
                create_lock_files=not store._read_only,
            ):
                store._ownership_index.require_no_pending_transaction(
                    aid,
                    manifest_profile_sha256=profile_sha256,
                    signature_profile=(profile_sha256 or "default") if signature_surface else None,
                )
                operation_token = _PUBLIC_READ_OPERATION.set(method.__name__)
                try:
                    if selector_value is raw_selector_value:
                        result = transactional_method(*args, **kwargs)
                    elif len(args) > selector_position:
                        normalized_args = (
                            *args[:selector_position],
                            selector_value,
                            *args[selector_position + 1 :],
                        )
                        result = transactional_method(*normalized_args, **kwargs)
                    else:
                        normalized_kwargs = {
                            **kwargs,
                            selector_parameter_name: selector_value,
                        }
                        result = transactional_method(*args, **normalized_kwargs)
                finally:
                    _PUBLIC_READ_OPERATION.reset(operation_token)
                store._capture_public_read_operation(method.__name__, selector_value)
                return result

        return wrapped

    return decorate


def _is_exact_filesystem_cas(store: object) -> TypeGuard[FileSystemCAS]:
    """Identify the native filesystem owner by exact type."""
    return type(store) is FileSystemCAS


def _has_ambient_filesystem_cas_ownership(store: object) -> TypeGuard[FileSystemCAS]:
    """Identify the exact CAS configured to enforce the ambient owner."""
    return (
        _is_exact_filesystem_cas(store)
        and store._ownership_enforced is True
        and store._tenant_id is None
        and store._cell_id is None
    )


def _filesystem_cas_read_method_name(reader: object, names: Iterable[str]) -> str | None:
    """Identify a requested CAS operation through the defining class method."""
    target = (
        MethodType.__getattribute__(reader, "__func__") if type(reader) is MethodType else reader
    )
    if type(target) is not FunctionType:
        return None
    namespace = type.__getattribute__(FileSystemCAS, "__dict__")
    return next((name for name in names if namespace.get(name) is target), None)


def _filesystem_cas_write_method_name(writer: object) -> str | None:
    """Identify only an unmodified bound write method on the stock filesystem CAS."""
    if type(writer) is not MethodType:
        return None
    owner = MethodType.__getattribute__(writer, "__self__")
    if type(owner) is not _FILESYSTEM_CAS_OWNER_TYPE:
        return None
    target = MethodType.__getattribute__(writer, "__func__")
    class_namespace = type.__getattribute__(_FILESYSTEM_CAS_OWNER_TYPE, "__dict__")
    instance_namespace = object.__getattribute__(owner, "__dict__")
    if (
        "put_json" in instance_namespace
        or target is not _FILESYSTEM_CAS_STOCK_PUT_JSON_METHOD
        or any(
            name in instance_namespace or class_namespace.get(name) is not stock_method
            for name, stock_method in _FILESYSTEM_CAS_STOCK_WRITE_CHAIN
        )
    ):
        return None
    return "put_json"


def _filesystem_cas_write_phase_observer(writer: object) -> object | None:
    """Create a private phase observer only for the exact stock JSON writer."""
    if _filesystem_cas_write_method_name(writer) != "put_json":
        return None
    return _CASWritePhaseObservation()


@contextmanager
def _filesystem_cas_write_observation_scope(
    writer: object, observer: object | None
) -> Iterator[None]:
    """Bind one observer only while the exact stock JSON write context is copied."""
    if (
        _filesystem_cas_write_method_name(writer) != "put_json"
        or type(observer) is not _CASWritePhaseObservation
    ):
        yield
        return
    token = _CAS_WRITE_PHASE_OBSERVER.set(observer)
    try:
        yield
    finally:
        _CAS_WRITE_PHASE_OBSERVER.reset(token)


def _filesystem_cas_write_phase_snapshot(observer: object | None) -> dict[str, object] | None:
    """Return bounded fixed-label timings from one stock writer observation."""
    if type(observer) is not _CASWritePhaseObservation:
        return None
    try:
        return observer.snapshot()
    except Exception:
        return None


def _filesystem_cas_ambient_read_scope(
    store: object, operation: str, reader: object
) -> tuple[bool, str, str | None] | None:
    """Observe the current owner of an exact, stock, bound CAS read."""
    if (
        not _has_ambient_filesystem_cas_ownership(store)
        or not FileSystemCAS.has_stock_component_types(store)
        or type(reader) is not MethodType
        or MethodType.__getattribute__(reader, "__self__") is not store
        or _filesystem_cas_read_method_name(reader, (operation,)) is None
    ):
        return None
    bound_reader = getattr(store, operation, None)
    if type(bound_reader) is not MethodType or bound_reader != reader:
        return None
    instance_namespace = object.__getattribute__(store, "__dict__")
    if "_resolve_owner" in instance_namespace or "has_stock_component_types" in instance_namespace:
        return None
    try:
        tenant_id, cell_id = FileSystemCAS._resolve_owner(store, required=False)
    except Exception:
        return None
    if tenant_id is None:
        return None
    return store._ownership_requires_scope, tenant_id, cell_id


def _filesystem_read_owner_refusal(
    store: object, *, tenant_id: str | None, cell_id: str | None
) -> (
    Literal[
        "owner_resolution_not_established",
        "effective_owner_scope_mismatch",
        "owner_enforcement_not_established",
    ]
    | None
):
    """Check the exact filesystem resolver against a caller-established read scope."""
    if not _is_exact_filesystem_cas(store):
        return "owner_resolution_not_established"
    effective_owner = FileSystemCAS._resolve_owner(store, required=False)
    if effective_owner != (tenant_id, cell_id):
        return "effective_owner_scope_mismatch"
    if not store._ownership_enforced:
        return "owner_enforcement_not_established"
    return None


def _stock_filesystem_enforcement_refusal(
    store: object,
) -> (
    Literal[
        "cas_provider_not_stock",
        "enforcement_provider_not_stock",
        "cas_root_not_canonical",
        "enforcement_provider_root_or_config_mismatch",
    ]
    | None
):
    """Check the complete stock enforcement relation before protected reads."""
    if not _is_exact_filesystem_cas(store):
        return "cas_provider_not_stock"
    if not FileSystemCAS.has_stock_component_types(store):
        return "enforcement_provider_not_stock"
    root = store.root
    path_type = type(Path("."))
    if type(root) is not path_type or not root.is_absolute() or root.resolve(strict=True) != root:
        return "cas_root_not_canonical"
    index, coordinator = store._ownership_index, store._coordinator
    directory = root / "artifacts" / "ownership"
    transaction_root = directory / "transactions"
    # Preserve the constructors' full path and configuration relation.
    expected_paths = (
        (index.root, root),
        (index.directory, directory),
        (index.path, directory / "index.json"),
        (index.signature_path, directory / "index.signature.json"),
        (index._lock_path, directory / "index.lock"),
        (coordinator.root, root),
        (coordinator.transaction_root, transaction_root),
        (coordinator.lock_directory, transaction_root / "locks"),
        (coordinator.root_lock_path, transaction_root / "root.lock"),
        (store._layout.root, root),
        (store._layout.base, root / "artifacts" / "sha256"),
        (store.base, root / "artifacts" / "sha256"),
    )
    if (
        index._coordinator is not coordinator
        or type(store._read_only) is not bool
        or type(index.read_only) is not bool
        or index.read_only is not store._read_only
        or store._ownership_enforced is not True
        or any(
            type(actual) is not path_type or actual != expected
            for actual, expected in expected_paths
        )
    ):
        return "enforcement_provider_root_or_config_mismatch"
    return None


class FileSystemCAS:
    """Store immutable artifacts in a sharded filesystem content-addressed store.

    The stable on-disk ABI is:
    - `<root>/artifacts/sha256/ab/cd/<hex>.blob`
    - `<root>/artifacts/sha256/ab/cd/<hex>.manifest.json`
    - `<root>/artifacts/sha256/ab/cd/<hex>.sig` for optional detached signatures

    `put_json` and `put_bytes` derive `ArtifactID` from payload bytes, persist an
    `ArtifactManifest` sidecar, and optionally sign on write according to
    `SigningConfig`. Read/verify helpers raise standard Python IO/validation
    exceptions for missing or malformed artifacts.
    """

    CONNECTOR_CACHE_NAMESPACE = "connector_cache"

    def __init__(
        self,
        root: Path,
        *,
        signing_config: SigningConfig | None = None,
        metrics: MetricsRegistry | None = None,
        tracer: PolicyOSTracer | None = None,
        tenant_id: str | None = None,
        cell_id: str | None = None,
        ownership_enforced: bool | None = None,
        ownership_requires_scope: bool = True,
        ownership_index: ArtifactOwnershipIndex | None = None,
    ) -> None:
        self._initialize(
            root,
            signing_config=signing_config,
            metrics=metrics,
            tracer=tracer,
            tenant_id=tenant_id,
            cell_id=cell_id,
            ownership_enforced=ownership_enforced,
            ownership_requires_scope=ownership_requires_scope,
            ownership_index=ownership_index,
            read_only=False,
        )

    def has_stock_component_types(self) -> bool:
        """Check the exact stock component classes of this filesystem CAS.

        This checks type shape only; callers must independently establish
        configuration, filesystem relations, access enforcement, and authority.

        Returns:
            Whether this owner and its five components use the exact stock types.
        """
        from .ownership import _RootTransactionCoordinator

        return (
            type(self) is FileSystemCAS
            and type(self._ownership_index) is ArtifactOwnershipIndex
            and type(self._coordinator) is _RootTransactionCoordinator
            and type(self._layout) is _CASPathLayout
            and type(self._files) is _AtomicFileWriter
            and type(self._manifests) is _ManifestLifecycle
        )

    def has_scoped_read_owner(self, *, tenant_id: str, cell_id: str | None) -> bool:
        """Verify stock enforcement for the exact effective artifact read scope.

        Args:
            tenant_id: Tenant selected independently by the caller.
            cell_id: Exact cell selected by the caller.

        Returns:
            Whether this store enforces the selected tenant and cell.
        """
        return _stock_filesystem_enforcement_refusal(self) is None and (
            _filesystem_read_owner_refusal(self, tenant_id=tenant_id, cell_id=cell_id) is None
        )

    def manifest_owned_only_outside_scope(
        self,
        artifact_id: ArtifactID,
        *,
        manifest_profile_sha256: str | None,
    ) -> bool:
        """Confirm another scope exclusively owns this exact manifest selector.

        A default manifest, a selected profile and a blob reader are distinct
        claims. A missing claim or a co-owner within scope cannot excuse an
        omission from a scoped inventory. No owner identity is returned.
        """
        tenant, cell = self._resolve_owner(required=True)
        if not self.has_scoped_read_owner(tenant_id=tenant, cell_id=cell):
            return False
        claimed = False
        for row in self._ownership_index.owners_for(artifact_id):
            if row.get("manifest_profile_sha256") != manifest_profile_sha256:
                continue
            if row["tenant_id"] == tenant and _normal_cell_id(row.get("cell_id")) == cell:
                return False
            claimed = True
        return claimed

    @classmethod
    def open_existing_read_only(cls, root: Path) -> ReadOnlyFileSystemCAS:
        """Open an existing CAS through only content-validating read methods.

        The returned handle refuses when its existing root, layout, or root
        transaction lock cannot be opened without creating filesystem state.
        """
        store = cls.__new__(cls)
        store._initialize(
            root,
            signing_config=None,
            metrics=None,
            tracer=None,
            tenant_id=None,
            cell_id=None,
            ownership_enforced=False,
            ownership_requires_scope=True,
            ownership_index=None,
            read_only=True,
        )
        store._coordinator.validate_existing_root_lock()
        return ReadOnlyFileSystemCAS(store, _token=_READ_ONLY_READER_TOKEN)

    @classmethod
    def open_existing_read_only_for_tenant(
        cls,
        root: Path,
        *,
        tenant_id: str,
        cell_id: str | None = None,
    ) -> ReadOnlyFileSystemCAS:
        """Open an existing CAS through a stock, exact tenant-scoped reader.

        Unlike the unscoped compatibility opener, this handle enforces the
        caller-selected tenant and cell on every artifact read. It never
        creates or repairs filesystem state.
        """
        if cls is not FileSystemCAS:
            raise TypeError("scoped_read_only_opener_requires_stock_filesystem_cas")
        if (
            type(tenant_id) is not str
            or not tenant_id.strip()
            or _normal_tenant_id(tenant_id) != tenant_id
            or (
                cell_id is not None
                and (
                    type(cell_id) is not str
                    or not cell_id.strip()
                    or _normal_cell_id(cell_id) != cell_id
                )
            )
        ):
            raise ValueError("cas_tenant_scope_invalid")
        store = cls.__new__(cls)
        store._initialize(
            root,
            signing_config=None,
            metrics=None,
            tracer=None,
            tenant_id=tenant_id,
            cell_id=cell_id,
            ownership_enforced=True,
            ownership_requires_scope=True,
            ownership_index=None,
            read_only=True,
        )
        store._coordinator.validate_existing_root_lock()
        reader = ReadOnlyFileSystemCAS(store, _token=_READ_ONLY_READER_TOKEN)
        if not reader.has_scoped_read_owner(tenant_id=tenant_id, cell_id=cell_id):
            raise ArtifactReadOnlyUnavailableError("cas_scoped_read_owner_unavailable")
        return reader

    def _initialize(
        self,
        root: Path,
        *,
        signing_config: SigningConfig | None,
        metrics: MetricsRegistry | None,
        tracer: PolicyOSTracer | None,
        tenant_id: str | None,
        cell_id: str | None,
        ownership_enforced: bool | None,
        ownership_requires_scope: bool,
        ownership_index: ArtifactOwnershipIndex | None,
        read_only: bool,
    ) -> None:
        self._read_only = read_only
        requested_root = Path(root)
        if read_only:
            if requested_root.is_symlink() or not requested_root.is_dir():
                raise ArtifactReadOnlyUnavailableError("cas_root_missing_or_invalid")
            canonical_root = requested_root.resolve(strict=True)
        else:
            requested_root.mkdir(parents=True, exist_ok=True)
            canonical_root = requested_root.resolve(strict=True)
        self._ownership_index = ownership_index or ArtifactOwnershipIndex(
            canonical_root,
            read_only=read_only,
        )
        if self._ownership_index.root != canonical_root:
            raise ValueError("filesystem_cas_ownership_root_mismatch")
        self.root = canonical_root
        self._public_read_store_identity = (
            "sha256:" + hashlib.sha256(os.fsencode(str(self.root))).hexdigest()
        )
        self._public_read_store_token = object()
        self._governed_public_read_owner_tokens: set[object] = set()
        self._coordinator = self._ownership_index._coordinator
        self._layout = _CASPathLayout(self.root)
        self.base = self._layout.base
        if read_only:
            if (
                self.base.is_symlink()
                or not self.base.is_dir()
                or self._ownership_index._path_has_symlink_component(self.base)
            ):
                raise ArtifactReadOnlyUnavailableError("cas_layout_missing_or_invalid")
        else:
            self.base.mkdir(parents=True, exist_ok=True)
        self._files = _AtomicFileWriter()
        self._manifests = _ManifestLifecycle()
        if read_only:
            self._tracer = None
            self._metrics = None
        else:
            observability_enabled = is_hpc_observability_enabled()
            self._tracer = (
                tracer
                if tracer is not None
                else (_default_tracer() if observability_enabled else None)
            )
            self._metrics = (
                metrics
                if metrics is not None
                else (_default_metrics() if observability_enabled else None)
            )
        self._hpc_enabled = self._tracer is not None or self._metrics is not None
        self._signing_config = signing_config or (
            SigningConfig() if read_only else SigningConfig.from_env()
        )
        self._default_signer: Ed25519Signer | None = None
        self._signer_lock = threading.Lock()
        self._storage_admission: _CASStorageAdmission | None = None
        self._tenant_id = tenant_id
        self._cell_id = cell_id
        self._ownership_enforced = (
            tenant_id is not None if ownership_enforced is None else bool(ownership_enforced)
        )
        self._ownership_requires_scope = bool(ownership_requires_scope)
        if not read_only:
            self._ownership_index.recover_orphan_stages()

    @contextmanager
    def _capture_public_read_set(self) -> Iterator[_PublicReadSetCapture]:
        """Capture successful typed CAS reads made by this exact store instance."""
        if _PUBLIC_READ_CAPTURE.get() is not None:
            raise RuntimeError("nested_public_read_set_capture_not_supported")
        capture = _PublicReadSetCapture(
            store_token=self._public_read_store_token,
            operation_refs=set(),
        )
        token = _PUBLIC_READ_CAPTURE.set(capture)
        try:
            yield capture
        finally:
            _PUBLIC_READ_CAPTURE.reset(token)

    def _register_governed_public_read_owner(self) -> object:
        """Bind a private owner token to this exact CAS instance."""
        token = object()
        self._governed_public_read_owner_tokens.add(token)
        return token

    @contextmanager
    def _authorize_governed_public_read(
        self,
        record_id: str,
        *,
        owner_token: object,
    ) -> Iterator[_GovernedPublicReadCapability]:
        """Install one current owner-index closure for the exact store and record."""
        if (
            not self._ownership_enforced
            or owner_token not in self._governed_public_read_owner_tokens
        ):
            raise ArtifactPublicReadClosureUnavailableError(
                record_id,
                operation="owner_read_capability",
            )
        if _GOVERNED_PUBLIC_READ.get() is not None:
            raise RuntimeError("nested_governed_public_read_not_supported")
        closure = self._ownership_index._get_public_read_closure(record_id)
        if (
            closure is None
            or closure["status"] != "active"
            or closure["purpose"] != "governed_public_record_replay"
            or closure["audience"] != "governed_public_owner_internal"
            or closure["store_identity"] != self._public_read_store_identity
        ):
            raise ArtifactPublicReadClosureUnavailableError(
                record_id,
                operation="owner_read_capability",
            )
        operation_refs = frozenset(
            (
                row["operation"],
                row["artifact_id"],
                row["kind"],
                row["media_type"],
                row["manifest_profile_sha256"],
            )
            for row in closure["operation_refs"]
        )
        capability = _GovernedPublicReadCapability(
            store_token=self._public_read_store_token,
            record_id=record_id,
            store_identity=self._public_read_store_identity,
            epoch=closure["epoch"],
            operation_refs=operation_refs,
        )
        token = _GOVERNED_PUBLIC_READ.set(capability)
        try:
            yield capability
        finally:
            _GOVERNED_PUBLIC_READ.reset(token)

    def _record_governed_public_read_closure(
        self,
        record_id: str,
        capture: _PublicReadSetCapture,
        *,
        owner_token: object,
    ) -> dict[str, Any]:
        """Persist only a read set captured from this store's successful owner calls."""
        if (
            capture.store_token is not self._public_read_store_token
            or owner_token not in self._governed_public_read_owner_tokens
        ):
            raise ValueError("public_read_capture_store_mismatch")
        return self._ownership_index._record_public_read_closure(
            record_id,
            store_identity=self._public_read_store_identity,
            operation_refs=capture.serialized_operation_refs(),
        )

    def _revoke_governed_public_read_closure(
        self,
        record_id: str,
        *,
        owner_token: object,
    ) -> bool:
        """Withdraw one record's current closure through the canonical owner index."""
        if owner_token not in self._governed_public_read_owner_tokens:
            raise ArtifactPublicReadClosureUnavailableError(
                record_id,
                operation="closure_withdrawal",
            )
        return self._ownership_index._revoke_public_read_closure(record_id)

    def _capture_public_read_operation(
        self,
        operation: str,
        artifact_id: ArtifactID | ArtifactRef | str,
    ) -> None:
        capture = _PUBLIC_READ_CAPTURE.get()
        if capture is None or capture.store_token is not self._public_read_store_token:
            return
        _aid, _profile, ref = _artifact_reference(artifact_id)
        if ref is None:
            raise ValueError("public_read_capture_requires_full_artifact_ref")
        identity = artifact_ref_identity_key(ref)
        capture.operation_refs.add((operation, *identity))

    def _require_governed_public_read(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str | None,
        *,
        operation: str,
        ref: ArtifactRef | None,
    ) -> None:
        capability = _GOVERNED_PUBLIC_READ.get()
        current_operation = _PUBLIC_READ_OPERATION.get()
        if (
            capability is None
            or capability.store_token is not self._public_read_store_token
            or ref is None
            or current_operation is None
        ):
            raise ArtifactPublicReadClosureUnavailableError(
                capability.record_id if capability is not None else "",
                operation=operation,
            )
        identity = artifact_ref_identity_key(ref)
        if (
            identity[0] != str(artifact_id)
            or identity[3] != manifest_profile_sha256
            or current_operation
            not in {row[0] for row in capability.operation_refs if row[1:] == identity}
            or not self._ownership_index._public_read_closure_matches(
                capability.record_id,
                store_identity=capability.store_identity,
                epoch=capability.epoch,
                operation=current_operation,
                ref_identity=identity,
            )
        ):
            raise ArtifactPublicReadClosureUnavailableError(
                capability.record_id,
                operation=operation,
            )

    def _paths(self, artifact_id: ArtifactID) -> tuple[Path, Path]:
        return self._layout.paths(artifact_id)

    def _member_path(
        self,
        artifact_id: ArtifactID,
        member: ArtifactMemberKind,
        manifest_profile_sha256: str | None,
    ) -> Path:
        if member == "blob":
            return self._paths(artifact_id)[0]
        if member == "manifest":
            return self._manifest_path_for_ref(artifact_id, manifest_profile_sha256)
        if member == "signature":
            return self._sig_path(artifact_id, manifest_profile_sha256)
        raise ValueError("cas_member_kind_invalid")

    def _member_name(
        self,
        artifact_id: ArtifactID,
        member: ArtifactMemberKind,
        manifest_profile_sha256: str | None,
    ) -> str:
        """Return a stable archive locator without exposing the local path."""
        path = self._member_path(artifact_id, member, manifest_profile_sha256)
        return path.relative_to(self.root).as_posix()

    def apply_if_unprotected_artifact(
        self,
        ref: ArtifactRef,
        *,
        protected_kinds: frozenset[str],
        allowed_protected_ref: ArtifactRef | None,
        max_manifest_bytes: int,
        max_total_manifest_bytes: int,
        max_scanned_entries: int,
        stop_probe: Callable[[], None],
        apply: Callable[[], _ArtifactReadResult],
        allowed_same_kind_schema: SchemaInfo | None = None,
    ) -> _ArtifactReadResult:
        """Census all same-ID profiles and apply under one artifact lease.

        The caller must select ``protected_kinds`` and any allowed exact profile
        from an independent authority. No profile names, counts, or protected
        kinds are returned. A protected sibling, unavailable census, malformed
        manifest, or exhausted budget yields the same unavailable result. The
        census includes other tenant views, so shared content can cause a
        cross-tenant denial; no stronger noninterference is claimed here. The
        existing owner index may materialize a signed generation in memory.

        ``stop_probe`` must signal a closed handoff and its exception propagates.
        ``apply`` runs on this same thread while the exclusive lease remains
        held. The caller owns cancellation and delivery barriers inside it.

        Args:
            ref: Authorized selected view whose content will be used.
            protected_kinds: Trusted kinds that require an independent grant.
            allowed_protected_ref: Exact independently admitted protected view.
            allowed_same_kind_schema: Independently admitted schema whose other
                profiles may coexist with that exact protected view.
            max_manifest_bytes: Ceiling for each manifest read.
            max_total_manifest_bytes: Ceiling for all manifest reads combined.
            max_scanned_entries: Ceiling for shard entries and owner claims.
            stop_probe: Raise if the owner's delivery handoff is closed.
            apply: Complete the authorized operation before releasing the lease.

        Returns:
            The completed, non-lazy result of ``apply``.

        Raises:
            ArtifactUnavailableError: The owner, census, budget, or view is unavailable.
        """
        if (
            type(ref) is not ArtifactRef
            or type(protected_kinds) is not frozenset
            or not protected_kinds
            or any(
                type(kind) is not str or not kind or kind != kind.strip()
                for kind in protected_kinds
            )
            or any(
                type(value) is not int or value < 1
                for value in (max_manifest_bytes, max_total_manifest_bytes, max_scanned_entries)
            )
            or not callable(stop_probe)
            or not callable(apply)
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        interrupted: list[BaseException] = []

        def probe() -> None:
            try:
                stop_probe()
            except BaseException as exc:
                interrupted.append(exc)
                raise

        probe()
        try:
            if _stock_filesystem_enforcement_refusal(self) is not None:
                raise ArtifactUnavailableError("artifact_unavailable")
            if not _has_stock_public_census(self):
                raise ArtifactUnavailableError("artifact_unavailable")
            aid, selected_profile, selected = _artifact_reference(ref)
            if selected is None:
                raise ArtifactUnavailableError("artifact_unavailable")
            allowed = None
            same_kind_schema = None
            if allowed_protected_ref is not None:
                if type(allowed_protected_ref) is not ArtifactRef:
                    raise ArtifactUnavailableError("artifact_unavailable")
                _allowed_id, _allowed_profile, allowed = _artifact_reference(allowed_protected_ref)
                if (
                    allowed is None
                    or allowed.manifest_profile_sha256 is None
                    or allowed != selected
                    or allowed.kind not in protected_kinds
                ):
                    raise ArtifactUnavailableError("artifact_unavailable")
            if allowed_same_kind_schema is not None:
                if type(allowed_same_kind_schema) is not SchemaInfo or allowed is None:
                    raise ArtifactUnavailableError("artifact_unavailable")
                same_kind_schema = SchemaInfo.model_validate(allowed_same_kind_schema.model_dump())
                if not same_kind_schema.name or not same_kind_schema.version:
                    raise ArtifactUnavailableError("artifact_unavailable")
        except (OSError, ValueError, TypeError, RuntimeError, ArtifactOwnershipError):
            raise ArtifactUnavailableError("artifact_unavailable") from None

        with self._coordinator.artifact_lease(
            aid, exclusive=True, create_lock_files=not self._read_only
        ):
            try:
                self._ownership_index.require_no_pending_transaction(
                    aid, manifest_profile_sha256=selected_profile
                )
                self._require_blob_owner(aid, operation="bounded_public_census", ref=selected)
                if selected_profile is None:
                    self._require_default_manifest_access(
                        aid, operation="bounded_public_census_manifest", ref=selected
                    )
                else:
                    self._require_manifest_view_owner(
                        aid,
                        selected_profile,
                        operation="bounded_public_census_manifest",
                        ref=selected,
                    )
                shard = self.base / aid.hex[:2] / aid.hex[2:4]
                if self._ownership_index._path_has_symlink_component(shard):
                    raise ArtifactUnavailableError("artifact_unavailable")
                pattern = re.compile(
                    rf"^{aid.hex}(?:\.view\.(?P<profile>[0-9a-f]{{64}}))?"
                    r"\.(?P<member>blob|manifest\.json|sig)$"
                )
                entries = total = 0
                found_blob = found_default = found_selected = False
                with os.scandir(shard) as scan:
                    for entry in scan:
                        probe()
                        entries += 1
                        if entries > max_scanned_entries:
                            raise ArtifactUnavailableError("artifact_unavailable")
                        if entry.name != aid.hex and not entry.name.startswith(aid.hex + "."):
                            continue
                        match = pattern.fullmatch(entry.name)
                        if (
                            match is None
                            or entry.is_symlink()
                            or not entry.is_file(follow_symlinks=False)
                        ):
                            raise ArtifactUnavailableError("artifact_unavailable")
                        member = match.group("member")
                        named_profile = match.group("profile")
                        if member == "blob":
                            if named_profile is not None:
                                raise ArtifactUnavailableError("artifact_unavailable")
                            found_blob = True
                            continue
                        if member != "manifest.json":
                            continue
                        remaining = max_total_manifest_bytes - total
                        if remaining < 1:
                            raise ArtifactUnavailableError("artifact_unavailable")
                        raw = self._read_cas_file_no_follow(
                            Path(entry.path),
                            member="manifest",
                            max_bytes=min(max_manifest_bytes, remaining),
                            raise_read_limit=True,
                        )
                        total += len(raw)
                        manifest = ArtifactManifest.model_validate_json(raw)
                        _validate_manifest_identity(aid, manifest)
                        actual_profile = self._manifests.profile_sha256(manifest)
                        if (
                            named_profile is not None
                            and actual_profile != "sha256:" + named_profile
                        ):
                            raise ArtifactUnavailableError("artifact_unavailable")
                        if named_profile is None:
                            found_default = True
                        if (
                            None if named_profile is None else "sha256:" + named_profile
                        ) == selected_profile:
                            found_selected = (
                                manifest.kind == selected.kind
                                and manifest.media_type == selected.media_type
                            )
                            if same_kind_schema is not None and (
                                manifest.artifact_schema != same_kind_schema
                            ):
                                raise ArtifactUnavailableError("artifact_unavailable")
                        if manifest.kind in protected_kinds:
                            exact_allowed = (
                                allowed is not None
                                and actual_profile == allowed.manifest_profile_sha256
                                and manifest.kind == allowed.kind
                                and manifest.media_type == allowed.media_type
                            )
                            equivalent_root = (
                                allowed is not None
                                and same_kind_schema is not None
                                and manifest.kind == allowed.kind
                                and manifest.media_type == allowed.media_type
                                and manifest.artifact_schema == same_kind_schema
                            )
                            if not exact_allowed and not equivalent_root:
                                raise ArtifactUnavailableError("artifact_unavailable")
                if not (found_blob and found_selected):
                    raise ArtifactUnavailableError("artifact_unavailable")
                if not found_default and selected_profile is None:
                    raise ArtifactUnavailableError("artifact_unavailable")
                # Exact-view transfers do not necessarily include a default
                # manifest. Admit that layout only with current exact ownership.
                exact_owner = None if found_default else self._resolve_owner(required=True)
                found_exact_owner = False
                owner_snapshot = self._ownership_index._load_snapshot_for_claim_query()
                owner_map = owner_snapshot.payload.get("artifacts")
                if not isinstance(owner_map, RuntimeMapping):
                    raise ArtifactUnavailableError("artifact_unavailable")
                owner_rows = owner_map.get(str(aid), ())
                if not isinstance(owner_rows, (list, tuple)) or (
                    entries + len(owner_rows) > max_scanned_entries
                ):
                    raise ArtifactUnavailableError("artifact_unavailable")
                for row in owner_rows:
                    probe()
                    if not isinstance(row, RuntimeMapping):
                        raise ArtifactUnavailableError("artifact_unavailable")
                    if "manifest_profile_sha256" not in row:
                        if not found_default:
                            raise ArtifactUnavailableError("artifact_unavailable")
                        continue
                    profile = row["manifest_profile_sha256"]
                    if (
                        type(profile) is not str
                        or re.fullmatch(r"sha256:[0-9a-f]{64}", profile) is None
                    ):
                        raise ArtifactUnavailableError("artifact_unavailable")
                    expected = shard / f"{aid.hex}.view.{profile[7:]}.manifest.json"
                    if not stat.S_ISREG(expected.lstat().st_mode):
                        raise ArtifactUnavailableError("artifact_unavailable")
                    if exact_owner is not None and profile == selected_profile:
                        row_owner = (row.get("tenant_id"), _normal_cell_id(row.get("cell_id")))
                        found_exact_owner |= row_owner == exact_owner
                if not found_default and not found_exact_owner:
                    raise ArtifactUnavailableError("artifact_unavailable")
            except (OSError, ValueError, TypeError, RuntimeError, ArtifactOwnershipError):
                if interrupted:
                    raise interrupted[-1] from None
                raise ArtifactUnavailableError("artifact_unavailable") from None
            probe()
            result = apply()
            if isawaitable(result) or isinstance(result, (RuntimeIterator, RuntimeAsyncIterator)):
                raise ArtifactUnavailableError("artifact_unavailable")
            return result

    def _apply_if_unprotected_artifact_with_declared_destination(
        self,
        ref: ArtifactRef,
        *,
        destination_artifact_id: ArtifactID,
        protected_kinds: frozenset[str],
        allowed_protected_ref: ArtifactRef | None,
        max_manifest_bytes: int,
        max_total_manifest_bytes: int,
        max_scanned_entries: int,
        stop_probe: Callable[[], None],
        apply: Callable[[], _ArtifactReadResult],
        allowed_same_kind_schema: SchemaInfo | None = None,
    ) -> _ArtifactReadResult:
        """Census one source and permit one predeclared second artifact write.

        The source and destination must be known before the census starts. Their
        root-shared transaction and deduplicated stripes are acquired in stable
        order, so calls re-entering either declared artifact from ``apply`` do
        not take nested locks. Any other distinct nested artifact remains
        refused by ``_RootTransactionCoordinator.artifact_lease``.
        """
        if (
            type(ref) is not ArtifactRef
            or type(destination_artifact_id) is not ArtifactID
            or type(ref.artifact_id) is not ArtifactID
        ):
            raise ArtifactUnavailableError("artifact_unavailable")
        with self._coordinator._declared_artifact_lease_pair(
            ref.artifact_id, destination_artifact_id, exclusive=True
        ):
            return FileSystemCAS.apply_if_unprotected_artifact(
                self,
                ref,
                protected_kinds=protected_kinds,
                allowed_protected_ref=allowed_protected_ref,
                max_manifest_bytes=max_manifest_bytes,
                max_total_manifest_bytes=max_total_manifest_bytes,
                max_scanned_entries=max_scanned_entries,
                stop_probe=stop_probe,
                apply=apply,
                allowed_same_kind_schema=allowed_same_kind_schema,
            )

    @contextmanager
    def open_member(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        member: ArtifactMemberKind,
        *,
        max_manifest_bytes: int | None = None,
        expected_manifest_sha256: str | None = None,
        max_member_bytes: int | None = None,
        _read_attempt: _ArtifactStoreReadAttempt | None = None,
    ) -> Iterator[_VerifiedCASMemberStream]:
        """Stream one selected member under its read lease with bounded memory.

        The context yields a read-only object with no filesystem path or file
        descriptor interface. The complete member is hashed before the lease is
        released, even if the caller reads only a prefix.
        """
        if max_manifest_bytes is not None and (
            type(max_manifest_bytes) is not int or max_manifest_bytes < 1
        ):
            raise ValueError("max_manifest_bytes must be a positive integer")
        if expected_manifest_sha256 is not None and (
            max_manifest_bytes is None
            or type(expected_manifest_sha256) is not str
            or re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256) is None
        ):
            raise ValueError("expected_manifest_sha256 requires a bounded manifest read")
        if max_member_bytes is not None and (
            member != "blob"
            or type(max_member_bytes) is not int
            or max_member_bytes < 1
            or max_manifest_bytes is None
            or expected_manifest_sha256 is None
        ):
            raise ValueError("max_member_bytes requires a bounded exact-selected blob read")
        if _read_attempt is not None:
            _read_attempt.stage("bounded_member_open_preflight")
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        with self._coordinator.artifact_lease(
            aid,
            exclusive=False,
            create_lock_files=not self._read_only,
        ):
            self._ownership_index.require_no_pending_transaction(
                aid,
                manifest_profile_sha256=profile_sha256,
                signature_profile=(profile_sha256 or "default") if member == "signature" else None,
            )
            self._require_blob_owner(aid, operation=f"read_{member}", ref=ref)
            if profile_sha256 is None:
                self._require_default_manifest_access(
                    aid,
                    operation=f"read_{member}",
                    ref=ref,
                )
            else:
                self._require_manifest_view_owner(
                    aid,
                    profile_sha256,
                    operation=f"read_{member}_manifest",
                    ref=ref,
                )

            manifest_path = self._manifest_path_for_ref(aid, profile_sha256)
            if self._ownership_index._path_has_symlink_component(manifest_path):
                raise ArtifactIntegrityError("CAS manifest path crosses a symlink")
            if max_manifest_bytes is None:
                manifest_bytes = manifest_path.read_bytes()
            else:
                manifest_bytes = self._read_cas_file_no_follow(
                    manifest_path,
                    member="manifest",
                    max_bytes=max_manifest_bytes,
                    raise_read_limit=True,
                    _read_attempt=_read_attempt,
                    _usage_field="observed_manifest_verification_bytes",
                    _usage_stage="manifest_verification_transfer",
                )
            if _read_attempt is not None:
                _read_attempt.complete(
                    "observed_manifest_verification_bytes",
                    len(manifest_bytes),
                    stage="manifest_verification_complete",
                )
            if expected_manifest_sha256 is not None and (
                hashlib.sha256(manifest_bytes).hexdigest() != expected_manifest_sha256
            ):
                if max_member_bytes is not None:
                    raise ArtifactMemberReadIntegrityError(
                        "cas_member_manifest_changed",
                        observed_manifest_verification_bytes=len(manifest_bytes),
                        observed_payload_bytes=0,
                        observed_payload_size=None,
                    )
                raise ArtifactIntegrityError(
                    f"Selected manifest changed between bounded read and member open for {aid}"
                )
            if _read_attempt is not None:
                _read_attempt.stage("bounded_manifest_verification")
            manifest = ArtifactManifest.model_validate_json(manifest_bytes)
            _validate_manifest_identity(aid, manifest)
            if profile_sha256 is not None and (
                self._manifests.profile_sha256(manifest) != profile_sha256
            ):
                raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
            if ref is not None and (
                ref.kind != manifest.kind or ref.media_type != manifest.media_type
            ):
                raise ArtifactIntegrityError(
                    f"Artifact reference type does not match selected manifest for {aid}"
                )

            selected_path = self._member_path(aid, member, profile_sha256)
            if _read_attempt is not None:
                _read_attempt.stage("bounded_member_open_status")
            if self._ownership_index._path_has_symlink_component(selected_path):
                raise ArtifactIntegrityError("CAS member path crosses a symlink")
            descriptor = os.open(
                selected_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            primary_error: BaseException | None = None
            try:
                opened_stat = os.fstat(descriptor)
                if not stat.S_ISREG(opened_stat.st_mode):
                    raise ArtifactIntegrityError("CAS member is not a regular file")
                if _read_attempt is not None:
                    _read_attempt.set_payload_size(
                        opened_stat.st_size,
                        stage="bounded_member_status_checked",
                    )

                if member == "blob":
                    expected_sha256 = aid.hex
                    expected_size = manifest.byte_size
                elif member == "manifest":
                    expected_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
                    expected_size = len(manifest_bytes)
                elif member == "signature":
                    if opened_stat.st_size > 1024 * 1024:
                        raise ArtifactIntegrityError("CAS signature member exceeds its size bound")
                    signature_bytes = os.read(descriptor, opened_stat.st_size + 1)
                    if len(signature_bytes) != opened_stat.st_size:
                        raise ArtifactIntegrityError("CAS signature changed while opening")
                    signature = DetachedSignature.model_validate_json(signature_bytes)
                    if (
                        signature.artifact_id != str(aid)
                        or signature.statement.blob_sha256 != aid.hex
                        or signature.statement.manifest_sha256
                        != hashlib.sha256(manifest_bytes).hexdigest()
                    ):
                        raise ArtifactIntegrityError(f"Signature binding mismatch for {aid}")
                    expected_sha256 = hashlib.sha256(signature_bytes).hexdigest()
                    expected_size = len(signature_bytes)
                    os.lseek(descriptor, 0, os.SEEK_SET)
                else:
                    raise ValueError("cas_member_kind_invalid")

                if _read_attempt is not None:
                    _read_attempt.stage("bounded_member_size_validation")
                if opened_stat.st_size != expected_size:
                    if max_member_bytes is not None:
                        raise ArtifactMemberReadIntegrityError(
                            "cas_member_size_mismatch",
                            observed_manifest_verification_bytes=len(manifest_bytes),
                            observed_payload_bytes=0,
                            observed_payload_size=opened_stat.st_size,
                        )
                    raise ArtifactIntegrityError(f"CAS member size mismatch: {aid} {member}")
                if _read_attempt is not None:
                    _read_attempt.stage("bounded_member_bounds_validation")
                if max_member_bytes is not None and opened_stat.st_size > max_member_bytes:
                    raise ArtifactMemberReadBoundsError(
                        observed_member_size=opened_stat.st_size,
                        max_member_bytes=max_member_bytes,
                        observed_manifest_verification_bytes=len(manifest_bytes),
                    )
                opened_stat_signature = (
                    opened_stat.st_dev,
                    opened_stat.st_ino,
                    opened_stat.st_size,
                    opened_stat.st_mtime_ns,
                    opened_stat.st_ctime_ns,
                )
                raw = os.fdopen(
                    descriptor,
                    "rb",
                    buffering=0 if max_member_bytes is not None else -1,
                )
                descriptor = -1
                stream = _VerifiedCASMemberStream(
                    raw,
                    member=self._member_name(aid, member, profile_sha256),
                    expected_sha256=expected_sha256,
                    expected_size=expected_size,
                    manifest_verification_bytes=len(manifest_bytes),
                    max_member_bytes=max_member_bytes,
                    opened_stat_signature=(
                        opened_stat_signature if max_member_bytes is not None else None
                    ),
                    read_attempt=_read_attempt,
                )
                try:
                    yield stream
                except BaseException:
                    try:
                        raw.close()
                    except BaseException as close_error:
                        if _read_attempt is not None:
                            _read_attempt.cleanup_failed(
                                close_error,
                                stage="bounded_member_close",
                                primary_failure=True,
                            )
                    raise
                else:
                    try:
                        stream.finish()
                    except BaseException:
                        try:
                            raw.close()
                        except BaseException as close_error:
                            if _read_attempt is not None:
                                _read_attempt.cleanup_failed(
                                    close_error,
                                    stage="bounded_member_close",
                                    primary_failure=True,
                                )
                        raise
                    try:
                        raw.close()
                    except BaseException as close_error:
                        if _read_attempt is not None:
                            _read_attempt.cleanup_failed(
                                close_error,
                                stage="bounded_member_close",
                                primary_failure=False,
                            )
                        raise
            except BaseException as error:
                primary_error = error
                if _read_attempt is not None:
                    _read_attempt.failed(
                        stage=(_read_attempt.usage.failure_stage or "bounded_member_open_status")
                    )
                raise
            finally:
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except BaseException as close_error:
                        if _read_attempt is not None:
                            _read_attempt.cleanup_failed(
                                close_error,
                                stage="bounded_member_descriptor_close",
                                primary_failure=primary_error is not None,
                            )
                        if primary_error is None:
                            raise

    def open_member_bounded(
        self,
        artifact_id: ArtifactRef,
        member: Literal["blob"],
        *,
        max_manifest_bytes: int,
        expected_manifest_sha256: str,
        max_member_bytes: int,
    ) -> _BoundedMemberOpenAttempt:
        """Open an exact selected blob with an owner-enforced byte ceiling."""
        return _BoundedMemberOpenAttempt(
            self,
            artifact_id,
            member,
            max_manifest_bytes=max_manifest_bytes,
            expected_manifest_sha256=expected_manifest_sha256,
            max_member_bytes=max_member_bytes,
        )

    def copy_member_to(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        member: ArtifactMemberKind,
        destination: BinaryIO,
    ) -> ArtifactMemberReceipt:
        """Copy a complete owner-verified member to a caller-owned stream."""
        with self.open_member(artifact_id, member) as source:
            while payload := source.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                destination.write(payload)
            return source.receipt

    def artifact_store_config(self) -> ArtifactStoreConfig:
        """Return declarative config needed to rebuild this store instance."""
        from .backends.config import ArtifactStoreConfig

        return ArtifactStoreConfig(backend="filesystem", root=str(self.root))

    def for_tenant(self, tenant_id: str, cell_id: str | None = None) -> FileSystemCAS:
        """Return a tenant-scoped view over the same immutable CAS root."""
        return FileSystemCAS(
            self.root,
            signing_config=self._signing_config,
            metrics=self._metrics,
            tracer=self._tracer,
            tenant_id=tenant_id,
            cell_id=cell_id,
            ownership_enforced=True,
            ownership_requires_scope=True,
            ownership_index=self._ownership_index,
        )

    def with_ambient_ownership_enforcement(self) -> FileSystemCAS:
        """Return a shared-CAS view that enforces ownership when a tenant scope exists."""
        if self._ownership_enforced:
            return self
        return FileSystemCAS(
            self.root,
            signing_config=self._signing_config,
            metrics=self._metrics,
            tracer=self._tracer,
            tenant_id=self._tenant_id,
            cell_id=self._cell_id,
            ownership_enforced=True,
            ownership_requires_scope=False,
            ownership_index=self._ownership_index,
        )

    def record_artifact_owner(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
        writer: str | None = None,
    ) -> None:
        """Record a tenant ownership claim without changing the artifact ID."""
        if isinstance(artifact_id, str):
            artifact_id = ArtifactID.model_validate(artifact_id)
        owner_tenant, owner_cell = self._resolve_owner(
            tenant_id=tenant_id,
            cell_id=cell_id,
            required=True,
        )
        with self._coordinator.artifact_lease(artifact_id, exclusive=True) as lease:
            self._ownership_index.require_no_pending_transaction(artifact_id)
            self._ownership_index.record_owner(
                artifact_id,
                tenant_id=owner_tenant,
                cell_id=owner_cell,
                writer=writer,
                _lease=lease,
            )

    def _record_existing_default_owner(
        self,
        ref: ArtifactRef,
        *,
        tenant_id: str,
        cell_id: str | None,
        writer: str,
    ) -> None:
        """Record an existing local legacy default without widening any claims."""
        aid, profile, _ = _artifact_reference(ref)
        if profile is not None:
            raise ArtifactOwnershipError("legacy_default_requires_profileless_ref")
        tenant_id = _normal_tenant_id(tenant_id)
        cell_id = _normal_cell_id(cell_id)
        active_tenant, active_cell = self._resolve_owner(required=False)
        if active_tenant is not None and (
            _normal_tenant_id(active_tenant),
            _normal_cell_id(active_cell),
        ) != (tenant_id, cell_id):
            raise ArtifactOwnershipError("legacy_default_owner_scope_mismatch")

        with self._coordinator.artifact_lease(aid, exclusive=True) as lease:
            self._ownership_index.require_no_pending_transaction(aid)
            owned = self._ownership_index.is_owned_by(aid, tenant_id=tenant_id, cell_id=cell_id)
            if not owned and (
                self._ownership_enforced
                or _GOVERNED_PUBLIC_READ.get() is not None
                or self._ownership_index.has_any_tenant_claim(aid)
            ):
                raise ArtifactOwnershipError("legacy_default_owner_not_established")
            manifest = self.get_manifest(ref)
            self._require_bound_context_for_owner(
                manifest.tenant_context, {"tenant_id": tenant_id, "cell_id": cell_id}
            )
            if not stat.S_ISREG(self._paths(aid)[0].lstat().st_mode):
                raise ArtifactUnavailableError("artifact_unavailable")
            if not owned:
                self._ownership_index.record_owner(
                    aid, tenant_id=tenant_id, cell_id=cell_id, writer=writer, _lease=lease
                )

    def _read_unclaimed_local_manifest(self, ref: ArtifactRef) -> ArtifactManifest:
        """Reopen a legacy local view while ruling out every tenant claim."""
        if self._ownership_enforced or _GOVERNED_PUBLIC_READ.get() is not None:
            raise ArtifactOwnershipError("legacy_unclaimed_local_manifest_not_available")
        aid, _profile, _ = _artifact_reference(ref)
        with self._coordinator.artifact_lease(aid, exclusive=False):
            if self._ownership_index.has_any_tenant_claim(aid):
                raise ArtifactOwnershipError("legacy_local_artifact_already_claimed")
            return self.get_manifest(ref)

    def ownership_evidence(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
    ) -> dict[str, object]:
        """Return ownership-index evidence for debug and canary bundles."""
        owner_tenant, owner_cell = self._resolve_owner(
            tenant_id=tenant_id,
            cell_id=cell_id,
            required=False,
        )
        return self._ownership_index.evidence(
            tenant_id=owner_tenant,
            cell_id=owner_cell,
        )

    def ownership_scope_evidence(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
    ) -> dict[str, object]:
        """Return the tenant and cell selected by the current CAS owner scope.

        Exact stock stores validate the current ownership-index generation and
        expose only its resolved tenant and cell. Custom stores and components
        retain their existing ownership-evidence behavior.

        Args:
            tenant_id: Optional tenant override for the selected store scope.
            cell_id: Optional cell override for the selected store scope.

        Returns:
            The normalized tenant and optional cell for the selected scope.
        """
        owner_index = self._ownership_index
        owner_index_methods = getattr(owner_index, "__dict__", {})
        if (
            not self.has_stock_component_types()
            or type(owner_index).evidence is not _DEFAULT_ARTIFACT_OWNERSHIP_EVIDENCE_METHOD
            or type(owner_index)._current_generation_token
            is not _DEFAULT_ARTIFACT_OWNERSHIP_TOKEN_METHOD
            or "evidence" in owner_index_methods
            or "_current_generation_token" in owner_index_methods
            or "ownership_evidence" in getattr(self, "__dict__", {})
        ):
            evidence = self.ownership_evidence(tenant_id=tenant_id, cell_id=cell_id)
            return {key: evidence[key] for key in ("tenant_id", "cell_id") if key in evidence}

        owner_tenant, owner_cell = self._resolve_owner(
            tenant_id=tenant_id,
            cell_id=cell_id,
            required=False,
        )
        self._ownership_index._current_generation_token()
        if not owner_tenant:
            return {}
        normalized_tenant = _normal_tenant_id(owner_tenant)
        normalized_cell = _normal_cell_id(owner_cell)
        evidence: dict[str, object] = {"tenant_id": normalized_tenant}
        if normalized_cell is not None:
            evidence["cell_id"] = normalized_cell
        return evidence

    def _manifest_path_for_ref(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str | None,
    ) -> Path:
        if manifest_profile_sha256 is None:
            return self._paths(artifact_id)[1]
        return self._layout.view_manifest_path(artifact_id, manifest_profile_sha256)

    def _sig_path(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str | None = None,
    ) -> Path:
        if manifest_profile_sha256 is not None:
            return self._layout.view_sig_path(artifact_id, manifest_profile_sha256)
        return self._layout.sig_path(artifact_id)

    def _record_integrity_failure(self, *, reason: str) -> None:
        recorder = getattr(self._metrics, "record_artifact_integrity_failure", None)
        if callable(recorder):
            recorder(backend="filesystem", reason=reason)

    @overload
    def _resolve_owner(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
        required: Literal[True],
    ) -> tuple[str, str | None]: ...

    @overload
    def _resolve_owner(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
        required: bool,
    ) -> tuple[str | None, str | None]: ...

    def _resolve_owner(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
        required: bool,
    ) -> tuple[str | None, str | None]:
        owner_tenant = tenant_id or self._tenant_id
        owner_cell = cell_id if cell_id is not None else self._cell_id
        if owner_tenant is None:
            access_scope = _current_access_scope()
            if access_scope is not None:
                owner_tenant = getattr(access_scope, "tenant_id", None)
                owner_cell = owner_cell or getattr(access_scope, "cell_id", None)
        if owner_tenant is None:
            owner_tenant = _current_tenant_id()
            owner_cell = owner_cell or _current_cell_id()
        if required and not owner_tenant:
            raise ArtifactOwnershipError(
                "Tenant-scoped artifact operation requires an active tenant owner"
            )
        return owner_tenant, owner_cell

    def _require_artifact_owner(
        self,
        artifact_id: ArtifactID,
        *,
        operation: str,
        ref: ArtifactRef | None = None,
    ) -> None:
        if not self._ownership_enforced:
            return
        closure_active = self._require_current_public_read_if_active(
            artifact_id,
            ref.manifest_profile_sha256 if ref is not None else None,
            operation=operation,
            ref=ref,
        )
        tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        if tenant_id is None:
            if not closure_active:
                self._require_unclaimed_without_owner(
                    artifact_id,
                    operation=operation,
                    ref=ref,
                    manifest_profile_sha256=(
                        ref.manifest_profile_sha256 if ref is not None else None
                    ),
                )
            return
        self._ownership_index.require_owner(
            artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            operation=operation,
        )

    def _require_blob_owner(
        self,
        artifact_id: ArtifactID,
        *,
        operation: str,
        ref: ArtifactRef | None = None,
    ) -> None:
        if not self._ownership_enforced:
            return
        closure_active = self._require_current_public_read_if_active(
            artifact_id,
            ref.manifest_profile_sha256 if ref is not None else None,
            operation=operation,
            ref=ref,
        )
        tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        if tenant_id is None:
            if not closure_active:
                self._require_unclaimed_without_owner(
                    artifact_id,
                    operation=operation,
                    ref=ref,
                    manifest_profile_sha256=(
                        ref.manifest_profile_sha256 if ref is not None else None
                    ),
                )
            return
        self._ownership_index.require_blob_reader(
            artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            operation=operation,
        )

    def _require_manifest_view_owner(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str | None,
        *,
        operation: str,
        ref: ArtifactRef | None = None,
    ) -> None:
        if manifest_profile_sha256 is None:
            self._require_artifact_owner(artifact_id, operation=operation, ref=ref)
            return
        if not self._ownership_enforced:
            return
        closure_active = self._require_current_public_read_if_active(
            artifact_id,
            manifest_profile_sha256,
            operation=operation,
            ref=ref,
        )
        tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        if tenant_id is None:
            if not closure_active:
                self._require_unclaimed_without_owner(
                    artifact_id,
                    operation=operation,
                    ref=ref,
                    manifest_profile_sha256=manifest_profile_sha256,
                )
            return
        self._ownership_index.require_view_owner(
            artifact_id,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
            operation=operation,
        )

    def _require_blob_and_selected_view_owner(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str,
        *,
        blob_operation: str,
        view_operation: str,
        ref: ArtifactRef | None = None,
    ) -> bool:
        """Authorize a selected scoped read and report reusable exact stock admission."""
        if (
            self.has_stock_component_types()
            and self._ownership_enforced
            and _GOVERNED_PUBLIC_READ.get() is None
        ):
            tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
            if tenant_id is not None:
                self._ownership_index._require_blob_reader_and_view_owner(
                    artifact_id,
                    manifest_profile_sha256,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    blob_operation=blob_operation,
                    view_operation=view_operation,
                )
                return True
        self._require_blob_owner(artifact_id, operation=blob_operation, ref=ref)
        self._require_manifest_view_owner(
            artifact_id,
            manifest_profile_sha256,
            operation=view_operation,
            ref=ref,
        )
        return False

    def _require_unclaimed_without_owner(
        self,
        artifact_id: ArtifactID,
        *,
        operation: str,
        ref: ArtifactRef | None = None,
        manifest_profile_sha256: str | None = None,
    ) -> None:
        if _GOVERNED_PUBLIC_READ.get() is not None:
            self._require_governed_public_read(
                artifact_id,
                manifest_profile_sha256,
                operation=operation,
                ref=ref,
            )
            return
        if self._ownership_index.has_any_tenant_claim(artifact_id):
            raise ArtifactOwnershipError(
                f"Artifact {artifact_id} has tenant ownership claims; an active owner "
                f"is required for {operation}"
            )

    def _require_current_public_read_if_active(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str | None,
        *,
        operation: str,
        ref: ArtifactRef | None,
    ) -> bool:
        if _GOVERNED_PUBLIC_READ.get() is None:
            return False
        self._require_governed_public_read(
            artifact_id,
            manifest_profile_sha256,
            operation=operation,
            ref=ref,
        )
        return True

    def _require_default_manifest_access(
        self,
        artifact_id: ArtifactID,
        *,
        operation: str,
        ref: ArtifactRef | None = None,
    ) -> None:
        """Authorize a default-view read using ownership evidence only."""
        self._require_artifact_owner(artifact_id, operation=operation, ref=ref)

    def _record_write_owner(
        self,
        artifact_id: ArtifactID,
        *,
        default_view_created: bool,
        lease: _ArtifactTransactionLease | None = None,
    ) -> None:
        if not self._ownership_enforced:
            return
        tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        if tenant_id is None:
            return
        if default_view_created:
            self._ownership_index.record_owner(
                artifact_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                writer="FileSystemCAS",
                _lease=lease,
            )
        else:
            self._ownership_index.record_blob_reader(
                artifact_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
                writer="FileSystemCAS",
                _lease=lease,
            )

    def _record_write_view_owner(
        self,
        artifact_id: ArtifactID,
        manifest_profile_sha256: str,
        *,
        lease: _ArtifactTransactionLease | None = None,
    ) -> None:
        if not self._ownership_enforced:
            return
        tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        if tenant_id is None:
            return
        self._ownership_index.record_view_owner(
            artifact_id,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
            writer="FileSystemCAS",
            _lease=lease,
        )

    def _require_input_owners(self, opts: PutOptions) -> None:
        if not self._ownership_enforced:
            return
        for input_ref in opts.inputs or []:
            input_ref = _coerce_input_ref(input_ref)
            self._require_blob_owner(
                input_ref.artifact_id,
                operation=f"write input:{input_ref.role}",
            )
            self._require_manifest_view_owner(
                input_ref.artifact_id,
                input_ref.manifest_profile_sha256,
                operation=f"write input manifest:{input_ref.role}",
            )

    def _require_unclaimed_target_if_unscoped(
        self,
        artifact_id: ArtifactID,
        *,
        operation: str,
    ) -> None:
        if not self._ownership_enforced:
            return
        tenant_id, _cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        if tenant_id is None:
            self._require_unclaimed_without_owner(artifact_id, operation=operation)

    def _ensure_default_signer(self) -> Ed25519Signer:
        if self._default_signer is not None:
            return self._default_signer
        with self._signer_lock:
            if self._default_signer is None:
                self._default_signer = load_signer_from_config(self._signing_config)
        return self._default_signer

    def _storage_member(
        self,
        path: Path,
        *,
        sha256: str,
        byte_size: int,
    ) -> _CASStorageMember:
        """Bind a planned final member to this store root and exact content size."""
        try:
            relative = PurePosixPath(path.relative_to(self.root).as_posix())
        except ValueError as exc:
            raise ArtifactIntegrityError("CAS quota member escaped its root") from exc
        return _CASStorageMember(
            relative_path=relative,
            sha256=sha256.removeprefix("sha256:"),
            byte_size=byte_size,
        )

    def _admit_storage_members(self, members: list[_CASStorageMember]) -> None:
        """Ask the active tenant wrapper to admit one exact final-member batch."""
        if self._storage_admission is None:
            return
        unique: dict[PurePosixPath, _CASStorageMember] = {}
        for member in members:
            previous = unique.get(member.relative_path)
            if previous is not None and previous != member:
                raise ArtifactIntegrityError("CAS quota plan contains conflicting final members")
            unique[member.relative_path] = member
        self._storage_admission.admit(tuple(unique.values()))

    def _prepare_sign_on_put(
        self,
        artifact_ref: ArtifactRef,
        *,
        data: bytes,
        manifest_bytes: bytes,
    ) -> tuple[DetachedSignature | None, Exception | None]:
        """Prepare the sign-on-put sidecar before tenant quota admission."""
        config = self._signing_config
        if self._storage_admission is None or not (config.enabled and config.sign_on_put):
            return None, None
        try:
            artifact_id, profile_sha256, _reference = _artifact_reference(artifact_ref)
            signature_path = self._sig_path(artifact_id, profile_sha256)
            if signature_path.exists():
                return None, None
            signer = self._ensure_default_signer()
            signature = signer.sign(
                artifact_id,
                data,
                manifest_bytes,
                signer_identity=config.default_identity,
            )
            return signature, None
        except Exception as exc:
            return None, exc

    def _finish_sign_on_put(
        self,
        artifact_ref: ArtifactRef,
        signature: DetachedSignature | None,
        signing_error: Exception | None,
    ) -> None:
        """Keep legacy signing errors while reusing the pre-admitted signature bytes."""
        if self._storage_admission is None:
            self._maybe_sign_on_put(artifact_ref)
            return
        if signing_error is not None:
            self._raise_signing_error(signing_error)
        if signature is None:
            self._maybe_sign_on_put(artifact_ref)
            return
        try:
            self.put_signature(artifact_ref, signature)
        except Exception as exc:
            self._raise_signing_error(exc)

    def _raise_signing_error(self, exc: Exception) -> None:
        """Apply the existing sign-on-put error policy after primary publication."""
        if self._signing_config.sign_on_put_policy.strip().lower() == "warn":
            raise SigningError(
                f"Artifact write completed but sign_on_put failed under warn policy: {exc}"
            ) from exc
        raise SigningError(f"Failed to sign artifact on put: {exc}") from exc

    def _maybe_sign_on_put(self, artifact_ref: ArtifactRef) -> None:
        config = self._signing_config
        if not (config.enabled and config.sign_on_put):
            return
        try:
            if self.has_signature(artifact_ref):
                return
            signer = self._ensure_default_signer()
            self.sign_artifact(
                artifact_ref,
                signer,
                signer_identity=config.default_identity,
            )
        except Exception as exc:
            if config.sign_on_put_policy.strip().lower() == "warn":
                raise SigningError(
                    f"Artifact write completed but sign_on_put failed under warn policy: {exc}"
                ) from exc
            raise SigningError(f"Failed to sign artifact on put: {exc}") from exc

    @_transactional_read()
    def has(self, artifact_id: ArtifactID | ArtifactRef | str) -> bool:
        """Return whether the blob and selected manifest view exist."""
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        blob, _ = self._paths(aid)
        manifest = self._manifest_path_for_ref(aid, profile_sha256)
        if self._read_only:
            blob_exists = self._read_only_member_present(blob, member="blob")
            manifest_exists = self._read_only_member_present(manifest, member="manifest")
            if manifest_exists and not blob_exists:
                raise ArtifactIntegrityError("selected CAS manifest exists without its blob")
            exists = blob_exists and manifest_exists
            if exists:
                selected = ref or aid
                try:
                    self.get_manifest(selected)
                    self.get_bytes(selected)
                except FileNotFoundError as exc:
                    blob_exists = self._read_only_member_present(blob, member="blob")
                    manifest_exists = self._read_only_member_present(manifest, member="manifest")
                    if manifest_exists and not blob_exists:
                        raise ArtifactIntegrityError(
                            "selected CAS manifest exists without its blob"
                        ) from exc
                    if blob_exists and manifest_exists:
                        raise ArtifactReadOnlyUnavailableError(
                            "cas_member_changed_during_read"
                        ) from exc
                    exists = False
        else:
            exists = blob.exists() and manifest.exists()
        if exists and self._ownership_enforced:
            tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
            if tenant_id is None:
                exists = not self._ownership_index.has_any_tenant_claim(aid)
            else:
                exists = (
                    self._ownership_index.is_view_owned_by(
                        aid,
                        profile_sha256,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
                    if profile_sha256 is not None
                    else self._ownership_index.is_owned_by(
                        aid,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
                )
        if ref is not None and exists and not self._read_only:
            try:
                self.get_manifest(ref)
            except FileNotFoundError, ValueError, ArtifactOwnershipError:
                exists = False
        if self._hpc_enabled and self._metrics:
            if exists and self._metrics.artifact_cache_hits_total:
                self._metrics.artifact_cache_hits_total.add(1, {"kind": "existence_check"})
            elif not exists and self._metrics.artifact_cache_misses_total:
                self._metrics.artifact_cache_misses_total.add(1, {"kind": "existence_check"})
        return exists

    @_transactional_read(profile_argument_index=0)
    def can_read_manifest_view(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str | None = None,
        *,
        tenant_id: str,
        cell_id: str | None,
    ) -> bool:
        """Check exact scoped ownership claims without opening manifest bytes.

        This metadata-only predicate does not prove that the selected manifest
        exists or is valid. Consumers must still use a bounded manifest reader
        and preserve its absence and integrity outcomes.
        """
        aid = (
            ArtifactID.model_validate(artifact_id) if isinstance(artifact_id, str) else artifact_id
        )
        return self._ownership_index.can_read_manifest_view(
            aid,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    @_transactional_read(profile_argument_index=0)
    def has_manifest_view(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
    ) -> bool:
        """Return whether an exact manifest view is present and owned by this store.

        This optional cache-admission probe does not infer metadata access from
        shared blob ownership.
        """
        aid = (
            ArtifactID.model_validate(artifact_id) if isinstance(artifact_id, str) else artifact_id
        )
        if re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_profile_sha256) is None:
            raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")
        blob_path, _default_manifest_path = self._paths(aid)
        view_manifest_path = self._layout.view_manifest_path(aid, manifest_profile_sha256)
        if not blob_path.is_file() or not view_manifest_path.is_file():
            return False
        try:
            self._require_blob_owner(aid, operation="has_manifest_view")
            self._require_manifest_view_owner(
                aid,
                manifest_profile_sha256,
                operation="has_manifest_view",
            )
        except ArtifactOwnershipError:
            return False
        manifest = self._manifests.read(view_manifest_path)
        _validate_manifest_identity(aid, manifest)
        if self._manifests.profile_sha256(manifest) != manifest_profile_sha256:
            raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
        return True

    @_transactional_read()
    def get_bytes(self, artifact_id: ArtifactID | ArtifactRef | str) -> bytes:
        """Read artifact blob bytes and emit CAS read metrics/traces when enabled.

        Raises:
            FileNotFoundError: If the blob file is missing.
            OSError: If the blob file cannot be read.
        """
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        selected_view_owner_prechecked = False
        if profile_sha256 is None:
            self._require_blob_owner(aid, operation="read", ref=ref)
        else:
            selected_view_owner_prechecked = self._require_blob_and_selected_view_owner(
                aid,
                profile_sha256,
                blob_operation="read",
                view_operation="read_manifest",
                ref=ref,
            )
        if _PUBLIC_READ_CAPTURE.get() is not None:
            selected_view_owner_prechecked = False
        blob, _ = self._paths(aid)
        if not self._hpc_enabled or self._tracer is None:
            return self._read_verified_blob(
                aid,
                blob,
                manifest_ref=ref,
                selected_view_owner_prechecked=selected_view_owner_prechecked,
            )

        short_id = f"{aid.hex[:16]}..."
        with self._tracer.start_as_current_span(
            "cas.get_bytes",
            attributes={
                "cas.artifact_id": short_id,
                "cas.operation": "read",
            },
        ) as span:
            start = time.perf_counter()
            if not blob.exists():
                duration = time.perf_counter() - start
                if self._metrics and self._metrics.artifact_cache_misses_total:
                    self._metrics.artifact_cache_misses_total.add(1, {"kind": "blob"})
                if self._metrics and self._metrics.artifact_io_duration_seconds:
                    self._metrics.artifact_io_duration_seconds.record(
                        duration,
                        {"operation": "read", "kind": "blob", "cache_hit": "false"},
                    )
                span.set_attribute("cas.cache_hit", False)
                span.set_attribute("cas.duration_seconds", duration)
                raise FileNotFoundError(f"Artifact not found: {aid.hex}")

            data = self._read_verified_blob(
                aid,
                blob,
                manifest_ref=ref,
                selected_view_owner_prechecked=selected_view_owner_prechecked,
            )
            duration = time.perf_counter() - start
            byte_size = len(data)

            if self._metrics and self._metrics.artifact_cache_hits_total:
                self._metrics.artifact_cache_hits_total.add(1, {"kind": "blob"})
            if self._metrics and self._metrics.artifact_io_bytes:
                self._metrics.artifact_io_bytes.record(
                    byte_size, {"operation": "read", "kind": "blob"}
                )
            if self._metrics and self._metrics.artifact_io_duration_seconds:
                self._metrics.artifact_io_duration_seconds.record(
                    duration,
                    {"operation": "read", "kind": "blob", "cache_hit": "true"},
                )

            span.set_attribute("cas.cache_hit", True)
            span.set_attribute("cas.byte_size", byte_size)
            span.set_attribute("cas.duration_seconds", duration)

            return data

    def import_exact_view(
        self,
        data: bytes,
        manifest_bytes: bytes,
        *,
        artifact_id: ArtifactID | ArtifactRef | str,
        signature_bytes: bytes | None = None,
    ) -> ArtifactRef:
        """Cache one already-owned CAS view without reconstructing signed bytes.

        The manifest and optional detached signature are validated and copied as
        their original bytes. An existing selector-free default is immutable; if
        it differs, the imported view is stored under its exact profile selector.
        Publication uses the same durable intent and owner-generation transaction
        as archive imports.
        """
        aid, requested_profile, ref = _artifact_reference(artifact_id)
        if content_hash(data) != aid.hex:
            raise ArtifactIntegrityError(f"Blob sha256 mismatch for {aid}")

        manifest = ArtifactManifest.model_validate_json(manifest_bytes)
        _validate_manifest_identity(aid, manifest)
        _validate_read_integrity(aid, data, manifest)
        profile_sha256 = self._manifests.profile_sha256(manifest)
        if requested_profile is not None and requested_profile != profile_sha256:
            raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
        if ref is not None and (ref.kind != manifest.kind or ref.media_type != manifest.media_type):
            raise ArtifactIntegrityError(
                f"Artifact reference type does not match selected manifest for {aid}"
            )

        if signature_bytes is not None:
            signature = DetachedSignature.model_validate_json(signature_bytes)
            if signature.artifact_id != str(aid):
                raise ArtifactIntegrityError(f"Signature artifact ID mismatch for {aid}")
            if signature.statement.blob_sha256 != aid.hex:
                raise ArtifactIntegrityError(f"Signature blob digest mismatch for {aid}")
            if signature.statement.manifest_sha256 != hashlib.sha256(manifest_bytes).hexdigest():
                raise ArtifactIntegrityError(f"Signature manifest digest mismatch for {aid}")

        prefix = f"artifacts/sha256/{aid.hex[:2]}/{aid.hex[2:4]}/{aid.hex}"
        blob_member = f"{prefix}.blob"
        manifest_member = (
            f"{prefix}.manifest.json"
            if requested_profile is None
            else f"{prefix}.view.{profile_sha256.removeprefix('sha256:')}.manifest.json"
        )
        members = {blob_member, manifest_member}
        if signature_bytes is not None:
            members.add(manifest_member.removesuffix(".manifest.json") + ".sig")

        intake = {
            blob_member: TransferMemberSnapshot(content_hash(data), len(data)),
            manifest_member: TransferMemberSnapshot(
                content_hash(manifest_bytes), len(manifest_bytes), manifest_bytes
            ),
        }
        if signature_bytes is not None:
            signature_member = manifest_member.removesuffix(".manifest.json") + ".sig"
            intake[signature_member] = TransferMemberSnapshot(
                content_hash(signature_bytes), len(signature_bytes), signature_bytes
            )

        with self._admit_import_members(intake) as admission:
            if not admission.pending_artifact_ids:
                imported = admission.exact_refs
            else:
                staging_root = Path(tempfile.mkdtemp(prefix=".cas-import-exact-", dir=self.root))

                def write_staged_member(member: str, payload: bytes) -> None:
                    safe_path = _safe_member_path(member)
                    if safe_path is None or safe_path.as_posix() != member:
                        raise ArtifactIntegrityError("CAS exact import member path is unsafe")
                    target = staging_root / Path(*safe_path.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    descriptor = os.open(
                        target,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                    )
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())

                try:
                    write_staged_member(blob_member, data)
                    write_staged_member(manifest_member, manifest_bytes)
                    if signature_bytes is not None:
                        signature_member = manifest_member.removesuffix(".manifest.json") + ".sig"
                        write_staged_member(signature_member, signature_bytes)
                    imported = self._publish_staged_import(
                        staging_root,
                        members,
                        {str(aid)},
                    ).refs
                finally:
                    if staging_root.exists() and not staging_root.is_symlink():
                        shutil.rmtree(staging_root)

        expected_profile = requested_profile or profile_sha256
        selected = next(
            (
                imported_ref
                for imported_ref in imported
                if imported_ref.manifest_profile_sha256 == expected_profile
            ),
            None,
        )
        if requested_profile is None:
            selected = next(
                (
                    imported_ref
                    for imported_ref in imported
                    if imported_ref.manifest_profile_sha256 is None
                ),
                selected,
            )
        if selected is None:
            raise ArtifactIntegrityError("CAS exact import did not publish its selected view")
        return selected

    def read_selected_core_json_snapshot(
        self, artifact: ArtifactRef
    ) -> tuple[CanonicalProfileRead, ArtifactManifest] | None:
        """Read one exact owned Core JSON value and its verified manifest together.

        Args:
            artifact: Full selected artifact reference with its manifest profile.

        Returns:
            The selected value and manifest if the exact scoped filesystem owner
            supports this operation. Otherwise callers can use their existing read path.

        Raises:
            ArtifactOwnershipError: Ownership or a pending transaction refuses admission.
            ArtifactIntegrityError: The exact selected members fail integrity checks.
            CanonicalProfileRefusalError: The declared profile or payload is invalid.
        """
        from .canonical_profile import _decode_core_json_snapshot

        aid, profile, ref = _artifact_reference(artifact)
        if (
            ref is None
            or profile is None
            or ref.media_type != "application/json"
            or _PUBLIC_READ_CAPTURE.get() is not None
            or _GOVERNED_PUBLIC_READ.get() is not None
            or _stock_filesystem_enforcement_refusal(self) is not None
            or self._read_only
            or not _has_stock_selected_json_readers(self)
            or not _has_stock_selected_blob_view_readers(self._ownership_index)
        ):
            return None
        tenant_id, cell_id = self._resolve_owner(required=False)
        if tenant_id is None:
            return None

        index = self._ownership_index
        with self._coordinator.artifact_lease(aid, exclusive=False):
            index.require_no_pending_transaction(aid, manifest_profile_sha256=profile)
            generation = index._require_blob_reader_and_view_owner(
                aid,
                profile,
                tenant_id=tenant_id,
                cell_id=cell_id,
                blob_operation="read",
                view_operation="read_manifest",
                include_generation_token=True,
            )
            blob_path, _ = self._paths(aid)
            data, raw_manifest, manifest = self._read_selected_members_after_owner_admission(
                aid, blob_path, manifest_ref=ref
            )
            read = _decode_core_json_snapshot(data, raw_manifest, manifest)
            manifest_path = self._manifest_path_for_ref(aid, profile)
            if self._read_cas_file_no_follow(manifest_path, member="manifest") != raw_manifest:
                raise ArtifactIntegrityError("selected_core_json_manifest_changed_during_read")
            index.require_no_pending_transaction(aid, manifest_profile_sha256=profile)
            if index._current_generation_token() != generation:
                raise ArtifactOwnershipError("selected_core_json_owner_generation_changed")
        return read, manifest

    @_transactional_read()
    def get_manifest(self, artifact_id: ArtifactID | ArtifactRef | str) -> ArtifactManifest:
        """Load and validate the default or explicitly selected manifest view.

        Raises:
            FileNotFoundError: If the manifest file is missing.
            ValueError: If the manifest JSON does not match `ArtifactManifest`.
        """
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        if profile_sha256 is not None:
            self._require_manifest_view_owner(
                aid,
                profile_sha256,
                operation="read_manifest",
                ref=ref,
            )
        else:
            self._require_default_manifest_access(
                aid,
                operation="read_manifest",
                ref=ref,
            )
        manp = self._manifest_path_for_ref(aid, profile_sha256)
        if self._read_only:
            manifest_bytes = self._read_cas_file_no_follow(manp, member="manifest")
            manifest = ArtifactManifest.model_validate_json(manifest_bytes)
        else:
            manifest = self._manifests.read(manp)
        return self._validate_selected_manifest(aid, profile_sha256, ref, manifest)

    def _validate_selected_manifest(
        self,
        artifact_id: ArtifactID,
        profile_sha256: str | None,
        ref: ArtifactRef | None,
        manifest: ArtifactManifest,
    ) -> ArtifactManifest:
        """Validate one manifest against its artifact and exact selected view."""
        try:
            _validate_manifest_identity(artifact_id, manifest)
            if profile_sha256 is not None:
                actual_profile = self._manifests.profile_sha256(manifest)
                if actual_profile != profile_sha256:
                    raise ArtifactIntegrityError(
                        f"Selected manifest profile mismatch for {artifact_id}"
                    )
            if ref is not None and (
                ref.kind != manifest.kind or ref.media_type != manifest.media_type
            ):
                raise ArtifactIntegrityError(
                    f"Artifact reference type does not match selected manifest for {artifact_id}"
                )
        except ArtifactIntegrityError as exc:
            self._record_integrity_failure(reason=type(exc).__name__)
            raise
        return manifest

    @_transactional_read(profile_argument_index=0)
    def get_manifest_by_profile(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
    ) -> ArtifactManifest:
        """Resolve one selected manifest view without assuming the default kind."""
        aid = ArtifactID.model_validate(artifact_id)
        if re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_profile_sha256) is None:
            raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")
        self._require_blob_and_selected_view_owner(
            aid,
            manifest_profile_sha256,
            blob_operation="read_manifest_by_profile",
            view_operation="read_manifest_by_profile",
        )
        manifest_path = self._manifest_path_for_ref(aid, manifest_profile_sha256)
        if self._ownership_index._path_has_symlink_component(manifest_path):
            raise ArtifactIntegrityError("CAS manifest path crosses a symlink")
        manifest = self._manifests.read(manifest_path)
        _validate_manifest_identity(aid, manifest)
        if self._manifests.profile_sha256(manifest) != manifest_profile_sha256:
            raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
        return manifest

    def get_raw_manifest_bytes(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        """Read the exact selected sidecar under the applicable owner boundary."""
        token = self._public_read_store_token
        capture = _PUBLIC_READ_CAPTURE.get()
        replay = _GOVERNED_PUBLIC_READ.get()
        owned_replay = replay if replay is not None and replay.store_token is token else None
        if (capture is not None and capture.store_token is token) or owned_replay is not None:
            if not isinstance(artifact_id, ArtifactRef):
                if owned_replay is not None:
                    raise ArtifactPublicReadClosureUnavailableError(
                        owned_replay.record_id, operation="read_raw_manifest"
                    )
                raise ValueError("public_read_capture_requires_full_artifact_ref")
            selected_profile = _transactional_read_profile(
                manifest_profile_sha256,
                parameter_name="manifest_profile_sha256",
                allow_none=True,
                selected_profile=artifact_id.manifest_profile_sha256,
            )
            if selected_profile != artifact_id.manifest_profile_sha256:
                raise ValueError("governed_raw_manifest_read_requires_matching_ref_profile")
            return self.get_manifest_bytes(artifact_id)
        return self._read_raw_manifest_bytes(
            artifact_id, manifest_profile_sha256=manifest_profile_sha256
        )

    @_transactional_read(profile_argument_index=0)
    def _read_raw_manifest_bytes(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        aid, selected_profile, ref = _artifact_reference(artifact_id)
        if manifest_profile_sha256 is not None:
            if re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_profile_sha256) is None:
                raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")
            if selected_profile is not None and selected_profile != manifest_profile_sha256:
                raise ValueError("conflicting manifest profile selectors")
            selected_profile = manifest_profile_sha256
        if selected_profile is None:
            self._require_blob_owner(aid, operation="read_raw_manifest", ref=ref)
            self._require_default_manifest_access(
                aid,
                operation="read_raw_manifest",
                ref=ref,
            )
        else:
            self._require_blob_and_selected_view_owner(
                aid,
                selected_profile,
                blob_operation="read_raw_manifest",
                view_operation="read_raw_manifest_view",
                ref=ref,
            )
        manifest_path = self._manifest_path_for_ref(aid, selected_profile)
        if self._ownership_index._path_has_symlink_component(manifest_path):
            raise ArtifactIntegrityError("CAS manifest path crosses a symlink")
        descriptor = os.open(manifest_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ArtifactIntegrityError("CAS manifest is not a regular file")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return stream.read()
        finally:
            os.close(descriptor)

    def _read_raw_manifest_bytes_bounded_owned(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        max_manifest_bytes: int,
        manifest_profile_sha256: str | None,
    ) -> ArtifactBoundedManifestRead:
        """Read one default or exact manifest through its guarded owner path."""
        if type(max_manifest_bytes) is not int or max_manifest_bytes < 1:
            raise ValueError("max_manifest_bytes must be a positive integer")
        if type(artifact_id) is ArtifactRef:
            aid, selected_profile, ref = _artifact_reference(artifact_id)
            if type(selected_profile) is not str or not selected_profile:
                raise ValueError("bounded_manifest_read_requires_profile_qualified_ref")
            if manifest_profile_sha256 is not None and manifest_profile_sha256 != selected_profile:
                raise ValueError("conflicting manifest profile selectors")
        else:
            aid = ArtifactID.model_validate(artifact_id)
            selected_profile = manifest_profile_sha256
            ref = None
        if selected_profile is not None and (
            type(selected_profile) is not str
            or re.fullmatch(r"sha256:[0-9a-f]{64}", selected_profile) is None
        ):
            raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")

        self._require_blob_owner(aid, operation="read_raw_manifest_bounded", ref=ref)
        if selected_profile is None:
            self._require_default_manifest_access(
                aid,
                operation="read_raw_manifest_bounded_default",
                ref=ref,
            )
            usage_stage = "default_manifest_transfer"
            attempt_stage = "default_manifest_preflight"
        else:
            self._require_manifest_view_owner(
                aid,
                selected_profile,
                operation="read_raw_manifest_bounded_selected",
                ref=ref,
            )
            usage_stage = "selected_manifest_transfer"
            attempt_stage = "selected_manifest_preflight"
        manifest_path = self._manifest_path_for_ref(aid, selected_profile)
        attempt = _ArtifactStoreReadAttempt(stage=attempt_stage)
        try:
            data = self._read_cas_file_no_follow(
                manifest_path,
                member="manifest",
                max_bytes=max_manifest_bytes,
                raise_read_limit=True,
                _read_attempt=attempt,
                _usage_field="observed_manifest_selection_bytes",
                _usage_stage=usage_stage,
            )
        except Exception as exc:
            attempt.failed()
            raise ArtifactBoundedManifestReadError(
                "cas_bounded_manifest_read_refused",
                usage=attempt.usage,
                original_exception=exc,
            ) from exc
        attempt.succeeded()
        return ArtifactBoundedManifestRead(raw_manifest_bytes=data, usage=attempt.usage)

    @_transactional_read(profile_argument_index=1)
    def get_raw_manifest_bytes_bounded(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        max_manifest_bytes: int,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        """Read bounded default or exact raw manifest bytes without unbounded allocation."""
        return self._read_raw_manifest_bytes_bounded_owned(
            artifact_id,
            max_manifest_bytes=max_manifest_bytes,
            manifest_profile_sha256=manifest_profile_sha256,
        ).raw_manifest_bytes

    @_transactional_read(profile_argument_index=1)
    def read_raw_manifest_bytes_bounded(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        max_manifest_bytes: int,
        manifest_profile_sha256: str | None = None,
    ) -> ArtifactBoundedManifestRead:
        """Read default or exact manifest bytes with an immutable owner receipt."""
        return self._read_raw_manifest_bytes_bounded_owned(
            artifact_id,
            max_manifest_bytes=max_manifest_bytes,
            manifest_profile_sha256=manifest_profile_sha256,
        )

    @_transactional_read()
    def get_raw_manifest_bytes_bounded_for_input(
        self,
        input_ref: InputRef,
        *,
        max_manifest_bytes: int,
    ) -> bytes:
        """Read one bounded profile-qualified manifest selected by a lineage edge.

        InputRef carries no kind or media type. This method therefore selects
        only by its exact artifact ID and explicit profile digest; Core derives
        the complete ArtifactRef from the returned raw manifest bytes.
        """
        if type(max_manifest_bytes) is not int or max_manifest_bytes < 1:
            raise ValueError("max_manifest_bytes must be a positive integer")
        selected = _revalidate_input_ref(input_ref)
        aid = selected.artifact_id
        selected_profile = selected.manifest_profile_sha256
        if selected_profile is None:
            raise ValueError("bounded_manifest_read_requires_profile_qualified_input")
        self._require_blob_owner(
            aid,
            operation="read_raw_manifest_bounded_input",
        )
        self._require_manifest_view_owner(
            aid,
            selected_profile,
            operation="read_raw_manifest_bounded_input",
        )
        manifest_path = self._manifest_path_for_ref(aid, selected_profile)
        return self._read_cas_file_no_follow(
            manifest_path,
            member="manifest",
            max_bytes=max_manifest_bytes,
            raise_read_limit=True,
        )

    @_transactional_read()
    def read_raw_manifest_bytes_bounded_for_input(
        self,
        input_ref: InputRef,
        *,
        max_manifest_bytes: int,
    ) -> ArtifactBoundedManifestRead:
        """Read an input-selected manifest with an immutable owner transfer receipt."""
        if type(max_manifest_bytes) is not int or max_manifest_bytes < 1:
            raise ValueError("max_manifest_bytes must be a positive integer")
        selected = _revalidate_input_ref(input_ref)
        aid = selected.artifact_id
        selected_profile = selected.manifest_profile_sha256
        if selected_profile is None:
            raise ValueError("bounded_manifest_read_requires_profile_qualified_input")
        self._require_blob_owner(aid, operation="read_raw_manifest_bounded_input")
        self._require_manifest_view_owner(
            aid,
            selected_profile,
            operation="read_raw_manifest_bounded_input",
        )
        manifest_path = self._manifest_path_for_ref(aid, selected_profile)
        attempt = _ArtifactStoreReadAttempt(stage="selected_manifest_preflight")
        try:
            data = self._read_cas_file_no_follow(
                manifest_path,
                member="manifest",
                max_bytes=max_manifest_bytes,
                raise_read_limit=True,
                _read_attempt=attempt,
                _usage_field="observed_manifest_selection_bytes",
                _usage_stage="selected_manifest_transfer",
            )
        except Exception as exc:
            attempt.failed()
            raise ArtifactBoundedManifestReadError(
                "cas_bounded_manifest_read_refused",
                usage=attempt.usage,
                original_exception=exc,
            ) from exc
        attempt.succeeded()
        return ArtifactBoundedManifestRead(raw_manifest_bytes=data, usage=attempt.usage)

    @_transactional_read()
    def get_manifest_bytes(self, artifact_id: ArtifactID | ArtifactRef | str) -> bytes:
        """Return raw selected-manifest bytes through the owner read boundary."""
        with self.open_member(artifact_id, "manifest") as stream:
            chunks: list[bytes] = []
            while chunk := stream.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                chunks.append(chunk)
        return b"".join(chunks)

    def _resume_signature_transaction(
        self,
        *,
        intent: dict[str, Any],
        signature_bytes: bytes,
        artifact_id: ArtifactID,
        signature_selector: str,
        owner: _ResolvedOwner | None,
        lease: _ArtifactTransactionLease,
    ) -> None:
        """Resume only an exact selected-view signature request."""
        signature_specs = intent.get("signatures", [])
        if (
            intent["schema_version"] != _TRANSACTION_INTENT_SCHEMA_V3
            or intent["mode"] != "signature"
            or intent["owner"] != owner
            or intent["blob_sha256"] != f"sha256:{artifact_id.hex}"
            or len(signature_specs) != 1
            or signature_specs[0]["selector"] != signature_selector
            or signature_specs[0]["signature_sha256"] != content_hash(signature_bytes, prefix=True)
        ):
            raise ArtifactTransactionPendingError(
                artifact_id,
                surface=f"signature:{signature_selector}",
            )
        view_specs = [view for view in intent["views"] if view["selector"] == signature_selector]
        if len(view_specs) != 1:
            raise ArtifactTransactionPendingError(
                artifact_id,
                surface=f"signature:{signature_selector}",
            )
        view_spec = view_specs[0]
        manifest_path = self._manifest_path_for_ref(
            artifact_id,
            None if signature_selector == "default" else signature_selector,
        )
        manifest_bytes = manifest_path.read_bytes()
        if content_hash(manifest_bytes, prefix=True) != view_spec["manifest_sha256"]:
            raise ArtifactTransactionPendingError(
                artifact_id,
                surface=f"signature:{signature_selector}",
            )

        signature_path = self._sig_path(
            artifact_id,
            None if signature_selector == "default" else signature_selector,
        )
        stage = self._ensure_transaction_stage(
            operation_id=intent["operation_id"],
            name="signature.stage",
            recorded_path=signature_specs[0]["signature_stage"],
            data=signature_bytes,
            expected_sha256=signature_specs[0]["signature_sha256"],
            final_path=signature_path,
        )
        self._publish_transaction_member(
            stage,
            signature_path,
            expected_sha256=signature_specs[0]["signature_sha256"],
        )
        if not self._ownership_index._intent_completion_is_recomputed(intent):
            raise ArtifactIntegrityError("artifact_transaction_signature_not_recomputed")
        committed = dict(intent)
        committed["status"] = "committed"
        self._ownership_index.write_transaction_intent(
            artifact_id,
            committed,
            lease=lease,
        )
        self._ownership_index.remove_transaction_intent(artifact_id, lease=lease)
        self._remove_transaction_stage(intent["operation_id"])

    def put_signature(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        signature: DetachedSignature,
    ) -> None:
        """Transactionally publish one immutable detached-signature sidecar."""
        aid, profile_sha256, _ref = _artifact_reference(artifact_id)
        signature_selector = profile_sha256 or "default"
        signature_bytes = signature.model_dump_json(
            by_alias=True,
            exclude_none=True,
            indent=2,
        ).encode("utf-8")
        if signature.artifact_id != str(aid):
            raise ValueError("signature artifact_id mismatch")

        with (
            self._coordinator.artifact_lease(aid, exclusive=True) as lease,
            ExitStack() as publication,
        ):
            tenant_id: str | None = None
            cell_id: str | None = None
            if self._ownership_enforced:
                tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
            owner: _ResolvedOwner | None = (
                {"tenant_id": tenant_id, "cell_id": cell_id}
                if self._ownership_enforced and tenant_id is not None
                else None
            )
            pending = self._ownership_index._read_transaction_intent(aid)
            if pending is not None:
                publication.enter_context(hold_action_commit())
                if self._ownership_index._committed_intent_matches_current_state(pending):
                    self._ownership_index.remove_transaction_intent(aid, lease=lease)
                    self._remove_transaction_stage(pending["operation_id"])
                elif pending["mode"] == "signature":
                    return self._resume_signature_transaction(
                        intent=pending,
                        signature_bytes=signature_bytes,
                        artifact_id=aid,
                        signature_selector=signature_selector,
                        owner=owner,
                        lease=lease,
                    )
                else:
                    raise ArtifactTransactionPendingError(aid, surface="artifact")

            self._ownership_index.require_no_pending_transaction(aid)
            self._require_blob_owner(aid, operation="put_signature")
            if profile_sha256 is None:
                self._require_default_manifest_access(aid, operation="put_signature")
            else:
                self._require_manifest_view_owner(
                    aid,
                    profile_sha256,
                    operation="put_signature",
                )
            blob_path, _default_manifest = self._paths(aid)
            manifest_path = self._manifest_path_for_ref(aid, profile_sha256)
            if self._ownership_index._path_has_symlink_component(
                blob_path
            ) or self._ownership_index._path_has_symlink_component(manifest_path):
                raise ArtifactIntegrityError("CAS signature binding crosses a symlink")
            manifest_bytes = manifest_path.read_bytes()
            manifest = ArtifactManifest.model_validate_json(manifest_bytes)
            _validate_manifest_identity(aid, manifest)
            if profile_sha256 is not None and (
                self._manifests.profile_sha256(manifest) != profile_sha256
            ):
                raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
            if _file_content_hash(blob_path) != aid.hex:
                raise ArtifactIntegrityError(f"Blob sha256 mismatch for {aid}")
            if (
                signature.statement.blob_sha256 != aid.hex
                or signature.statement.manifest_sha256 != hashlib.sha256(manifest_bytes).hexdigest()
            ):
                raise ValueError("signature statement does not match the selected artifact view")

            signature_path = self._sig_path(aid, profile_sha256)
            if pending is None:
                publication.enter_context(hold_action_commit())
            self._prepare_import_destination(signature_path, member=signature_path.name)
            if signature_path.exists():
                existing = signature_path.read_bytes()
                if existing != signature_bytes:
                    raise ArtifactIntegrityError("immutable signature sidecar conflicts")
                return None

            claims = self._ownership_index._transaction_claims_for(
                aid,
                tenant_id=owner["tenant_id"] if owner is not None else None,
                cell_id=owner["cell_id"] if owner is not None else None,
                manifest_profile_sha256=self._manifests.profile_sha256(manifest),
            )
            if owner is None and self._ownership_index.has_any_tenant_claim(aid):
                raise ArtifactOwnershipError(
                    f"Artifact {aid} signature write requires its current tenant owner"
                )
            operation_id = uuid.uuid4().hex
            signature_sha256 = content_hash(signature_bytes, prefix=True)
            intent: dict[str, Any] = {
                "schema_version": _TRANSACTION_INTENT_SCHEMA_V3,
                "status": "pending",
                "mode": "signature",
                "operation_id": operation_id,
                "artifact_id": str(aid),
                "owner": owner,
                "blob_sha256": "sha256:" + aid.hex,
                "blob_stage": None,
                "views": [
                    {
                        "selector": signature_selector,
                        "manifest_profile_sha256": self._manifests.profile_sha256(manifest),
                        "manifest_sha256": content_hash(manifest_bytes, prefix=True),
                        "manifest_stage": None,
                    }
                ],
                "claims": claims,
                "affected": {
                    "ambient_artifact": False,
                    "manifest_profiles": [],
                    "signature_profiles": [signature_selector],
                },
                "manifest_created_at": manifest.created_at.isoformat(),
                "signatures": [
                    {
                        "selector": signature_selector,
                        "signature_sha256": signature_sha256,
                        "signature_stage": self._transaction_stage_relative(
                            operation_id,
                            "signature.stage",
                        ),
                    }
                ],
                "request_sha256": "",
            }
            intent["request_sha256"] = self._ownership_index._transaction_request_digest(intent)
            self._ownership_index.write_transaction_intent(aid, intent, lease=lease)
            stage_path = self._stage_transaction_member(
                operation_id,
                "signature.stage",
                signature_bytes,
            )
            self._publish_transaction_member(
                stage_path,
                signature_path,
                expected_sha256=signature_sha256,
            )
            if not self._ownership_index._intent_completion_is_recomputed(intent):
                raise ArtifactIntegrityError("artifact_transaction_signature_not_recomputed")
            committed = dict(intent)
            committed["status"] = "committed"
            self._ownership_index.write_transaction_intent(aid, committed, lease=lease)
            self._ownership_index.remove_transaction_intent(aid, lease=lease)
            self._remove_transaction_stage(operation_id)

    @_transactional_read(signature_surface=True)
    def get_signature(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
    ) -> DetachedSignature | None:
        """Load a detached signature sidecar or return `None` when unsigned."""
        try:
            return DetachedSignature.model_validate_json(self.get_signature_bytes(artifact_id))
        except FileNotFoundError:
            return None

    @_transactional_read(signature_surface=True)
    def get_signature_bytes(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
    ) -> bytes:
        """Return the exact detached-signature bytes for the selected manifest view."""
        aid, _profile_sha256, _ref = _artifact_reference(artifact_id)
        try:
            with self.open_member(artifact_id, "signature") as stream:
                chunks: list[bytes] = []
                while chunk := stream.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                    chunks.append(chunk)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"Signature not found for artifact {aid}") from exc
        return b"".join(chunks)

    @_transactional_read(signature_surface=True)
    def has_signature(self, artifact_id: ArtifactID | ArtifactRef | str) -> bool:
        """Return whether a detached signature sidecar exists for `artifact_id`."""
        try:
            self.get_signature_bytes(artifact_id)
        except FileNotFoundError:
            return False
        return True

    def sign_artifact(
        self,
        artifact_id: ArtifactID | ArtifactRef,
        signer: Ed25519Signer,
        *,
        signer_identity: str | None = None,
    ) -> DetachedSignature:
        """Sign one stored artifact's blob+manifest pair and persist its sidecar."""
        aid, _profile_sha256, ref = _artifact_reference(artifact_id)
        selected: ArtifactID | ArtifactRef = ref or aid
        return _sign_artifact(
            artifact_id=aid,
            signer=signer,
            signer_identity=signer_identity,
            read_blob=lambda selected_id: self.get_bytes(selected),
            read_manifest_bytes=lambda selected_id: self.get_manifest_bytes(selected),
            write_signature=lambda selected_id, signature: self.put_signature(selected, signature),
            load_snapshot=lambda selected_id: self._load_verified_snapshot(selected),
        )

    def verify_signature(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        verifier: Ed25519Verifier,
        *,
        strict_identity: bool | None = None,
    ) -> SignatureVerificationResult:
        """Normalize identity before acquiring the CAS read lease."""
        try:
            aid, _profile_sha256, ref = _artifact_reference(artifact_id)
        except ValidationError:
            supplied_id = getattr(artifact_id, "artifact_id", artifact_id)
            if type.__subclasscheck__(ArtifactID, type(supplied_id)):
                supplied_id = supplied_id.root
            result_id = supplied_id if isinstance(supplied_id, str) else "<malformed-artifact-id>"
            message = (
                "Malformed artifact reference"
                if isinstance(artifact_id, ArtifactRef)
                else "Malformed artifact ID"
            )
            return SignatureVerificationResult(
                status=SignatureVerificationStatus.ERROR,
                artifact_id=result_id,
                message=message,
            )

        # Keep the transactional decorator on the typed helper so malformed
        # public identities return ERROR before lease acquisition or CAS access.
        selected: ArtifactID | ArtifactRef = ref or aid
        return self._verify_signature_under_transaction_lease(
            selected,
            verifier,
            strict_identity=strict_identity,
        )

    @_transactional_read(signature_surface=True)
    def _verify_signature_under_transaction_lease(
        self,
        artifact_id: ArtifactID | ArtifactRef,
        verifier: Ed25519Verifier,
        *,
        strict_identity: bool | None = None,
    ) -> SignatureVerificationResult:
        """Verify a normalized selected identity while its CAS view is leased."""
        aid, _profile_sha256, ref = _artifact_reference(artifact_id)
        selected: ArtifactID | ArtifactRef = ref or aid
        loaded_snapshot: _VerifiedArtifactSnapshot | None = None

        def load_snapshot(_artifact_id: ArtifactID) -> _VerifiedArtifactSnapshot:
            nonlocal loaded_snapshot
            loaded_snapshot = self._load_verified_snapshot(selected)
            return loaded_snapshot

        def load_signature(_artifact_id: ArtifactID) -> DetachedSignature | None:
            if loaded_snapshot is None:
                raise ArtifactIntegrityError("signature_snapshot_not_loaded")
            return self._load_signature_for_snapshot(selected, loaded_snapshot)

        return _verify_signature(
            artifact_id=aid,
            verifier=verifier,
            strict_identity=strict_identity,
            verify_integrity=self.verify,
            load_signature=load_signature,
            read_blob=lambda selected_id: self.get_bytes(selected),
            read_manifest_bytes=lambda selected_id: self.get_manifest_bytes(selected),
            load_snapshot=load_snapshot,
        )

    def sign_all_artifacts(
        self,
        signer: Ed25519Signer,
        *,
        artifact_ids: Iterable[ArtifactID] | None = None,
        signer_identity: str | None = None,
        only_unsigned: bool = True,
        max_workers: int = 8,
        pending_window: int | None = None,
        cancel_event: threading.Event | None = None,
        inventory_scratch_directory: Path | None = None,
        inventory_scratch_max_bytes: int | None = None,
    ) -> BulkSigningReport:
        """Sign artifacts and summarize signed/skipped/error counts.

        The optional scratch directory and byte ceiling govern only the private
        index for implicit CAS inventory. Explicit artifact IDs do not need it.
        A full or unavailable scratch volume aborts the inventory.
        """

        def stop_probe() -> None:
            _raise_if_batch_stopped(cancel_event)

        ids = (
            self._iter_artifact_ids_lazy(
                stop_probe=stop_probe,
                scratch_directory=inventory_scratch_directory,
                scratch_max_bytes=inventory_scratch_max_bytes,
            )
            if artifact_ids is None
            else _iter_canonical_artifact_ids(artifact_ids, stop_probe=stop_probe)
        )
        return _sign_all_artifacts(
            signer=signer,
            artifact_ids=ids,
            signer_identity=signer_identity,
            only_unsigned=only_unsigned,
            max_workers=max_workers,
            has_signature_for_artifact=self.has_signature,
            read_blob=self.get_bytes,
            read_manifest_bytes=self.get_manifest_bytes,
            write_signature=self.put_signature,
            pending_window=pending_window,
            cancel_event=cancel_event,
            load_snapshot=self._load_verified_snapshot,
        )

    def verify_all_signatures(
        self,
        verifier: Ed25519Verifier,
        *,
        artifact_ids: Iterable[ArtifactID] | None = None,
        max_workers: int = 8,
        strict_identity: bool | None = None,
        pending_window: int | None = None,
        cancel_event: threading.Event | None = None,
        authorization_loss_signal: BatchAuthorizationLossSignal | None = None,
        request_authorizer: Callable[[str | None, str | None], None] | None = None,
        inventory_scratch_directory: Path | None = None,
        inventory_scratch_max_bytes: int | None = None,
    ) -> BulkVerificationReport:
        """Verify signatures with optional caller-owned request authorization.

        The authorizer receives the actual CAS tenant/cell scope. Only its typed
        ``AuthorizationDeniedError`` means request-wide loss; other failures
        remain inventory errors. Checks are cooperative admission boundaries,
        not continuous revocation or preemption of running callbacks. The
        optional scratch directory and byte ceiling govern only the private
        index for implicit CAS inventory. Explicit IDs do not need it.
        """
        if request_authorizer is not None and authorization_loss_signal is None:
            authorization_loss_signal = BatchAuthorizationLossSignal()

        def stop_probe() -> None:
            _raise_if_batch_stopped(cancel_event, authorization_loss_signal)
            if request_authorizer is not None:
                owner = self._resolve_owner(required=self._ownership_requires_scope)
                try:
                    request_authorizer(*owner)
                except AuthorizationDeniedError:
                    if authorization_loss_signal is None:
                        raise RuntimeError(
                            "request authorizer requires an authorization loss signal"
                        ) from None
                    authorization_loss_signal.request()
            _raise_if_batch_stopped(cancel_event, authorization_loss_signal)

        ids = (
            self._iter_artifact_ids_lazy(
                stop_probe=stop_probe,
                scratch_directory=inventory_scratch_directory,
                scratch_max_bytes=inventory_scratch_max_bytes,
            )
            if artifact_ids is None
            else _iter_canonical_artifact_ids(artifact_ids, stop_probe=stop_probe)
        )
        return _verify_all_signatures(
            verifier=verifier,
            artifact_ids=ids,
            max_workers=max_workers,
            strict_identity=strict_identity,
            verify_one=lambda aid, v, strict: self.verify_signature(
                aid,
                v,
                strict_identity=strict,
            ),
            pending_window=pending_window,
            cancel_event=cancel_event,
            authorization_loss_signal=authorization_loss_signal,
            stop_probe=stop_probe,
        )

    def _transaction_stage_relative(self, operation_id: str, name: str) -> str:
        return (
            (self._coordinator.transaction_root / "stage" / operation_id / name)
            .relative_to(self.root)
            .as_posix()
        )

    def _ensure_transaction_stage(
        self,
        *,
        operation_id: str,
        name: str,
        recorded_path: object,
        data: bytes,
        expected_sha256: str,
        final_path: Path,
    ) -> Path | None:
        expected_relative = self._transaction_stage_relative(operation_id, name)
        if recorded_path != expected_relative:
            raise ArtifactIntegrityError("CAS transaction stage reference mismatch")
        stage_path = self.root / expected_relative
        if self._ownership_index._path_has_symlink_component(stage_path):
            raise ArtifactIntegrityError("CAS transaction stage path crosses a symlink")
        if stage_path.is_symlink():
            raise ArtifactIntegrityError("CAS transaction stage member is a symlink")
        if stage_path.exists():
            if not stage_path.is_file() or _file_content_hash(stage_path) != (
                expected_sha256.removeprefix("sha256:")
            ):
                raise ArtifactIntegrityError("CAS transaction stage digest mismatch")
            return stage_path
        if final_path.exists():
            if (
                final_path.is_symlink()
                or not final_path.is_file()
                or _file_content_hash(final_path) != expected_sha256.removeprefix("sha256:")
            ):
                raise ArtifactIntegrityError("CAS transaction final member mismatch")
            return None
        return self._stage_transaction_member(operation_id, name, data)

    def _record_transaction_claims(
        self,
        artifact_id: ArtifactID,
        intent: dict[str, Any],
        *,
        lease: _ArtifactTransactionLease,
    ) -> None:
        owner = intent["owner"]
        if owner is None:
            return
        claims = intent["claims"]
        if claims["default_owner"]:
            self._ownership_index.record_owner(
                artifact_id,
                tenant_id=owner["tenant_id"],
                cell_id=owner["cell_id"],
                writer="FileSystemCAS",
                _lease=lease,
            )
        if claims["blob_reader"]:
            self._ownership_index.record_blob_reader(
                artifact_id,
                tenant_id=owner["tenant_id"],
                cell_id=owner["cell_id"],
                writer="FileSystemCAS",
                _lease=lease,
            )
        for profile_sha256 in claims["view_owners"]:
            self._ownership_index.record_view_owner(
                artifact_id,
                profile_sha256,
                tenant_id=owner["tenant_id"],
                cell_id=owner["cell_id"],
                writer="FileSystemCAS",
                _lease=lease,
            )

    def _resume_publish_transaction(
        self,
        *,
        intent: dict[str, Any],
        data: bytes,
        opts: PutOptions,
        artifact_id: ArtifactID,
        sha: str,
        owner: _ResolvedOwner | None,
        lease: _ArtifactTransactionLease,
        return_selected_profile: bool,
    ) -> tuple[bool, str | None, str, DetachedSignature | None, Exception | None]:
        """Resume an exact write and return its profile and pre-admitted signature."""
        if (
            intent["schema_version"]
            not in {
                "policyos.artifact_ownership_transaction_intent.v2",
                _TRANSACTION_INTENT_SCHEMA_V3,
            }
            or intent["mode"] != "publish"
            or intent["owner"] != owner
            or intent["blob_sha256"] != "sha256:" + sha
        ):
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact")

        created_at = datetime.fromisoformat(intent["manifest_created_at"])
        manifest = self._manifests.build(
            artifact_id=artifact_id,
            data=data,
            sha=sha,
            opts=opts,
            created_at=created_at,
        )
        manifest_bytes = self._manifests.to_bytes(manifest)
        profile_sha256 = self._manifests.profile_sha256(manifest)
        views = intent["views"]
        selected = [view for view in views if view["selector"] == profile_sha256]
        if len(selected) != 1 or selected[0]["manifest_profile_sha256"] != profile_sha256:
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact")
        selected_spec = selected[0]
        manifest_sha256 = content_hash(manifest_bytes, prefix=True)
        default_specs = [view for view in views if view["selector"] == "default"]
        if len(default_specs) > 1 or len(views) != 1 + len(default_specs):
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact")
        default_spec = default_specs[0] if default_specs else None

        for spec in views:
            if spec["manifest_stage"] is None:
                continue
            if (
                spec["manifest_profile_sha256"] != profile_sha256
                or spec["manifest_sha256"] != manifest_sha256
            ):
                raise ArtifactTransactionPendingError(artifact_id, surface="artifact")

        claims = intent["claims"]
        if owner is None:
            expected_claims = {
                "default_owner": False,
                "blob_reader": False,
                "view_owners": [],
            }
        else:
            default_was_created = (
                default_spec is not None and default_spec["manifest_stage"] is not None
            )
            already_default_owner = self._ownership_index.is_owned_by(
                artifact_id,
                tenant_id=owner["tenant_id"],
                cell_id=owner["cell_id"],
            )
            expected_claims = {
                "default_owner": bool(default_was_created or already_default_owner),
                "blob_reader": not default_was_created,
                "view_owners": [profile_sha256],
            }
        expected_affected = {
            "ambient_artifact": bool(
                intent["blob_stage"] is not None
                or (default_spec is not None and default_spec["manifest_stage"] is not None)
            ),
            "manifest_profiles": (
                [profile_sha256]
                if selected_spec["manifest_stage"] is not None or owner is not None
                else []
            ),
            "signature_profiles": [],
        }
        if claims != expected_claims or intent["affected"] != expected_affected:
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact")

        blob_path, default_manifest_path = self._paths(artifact_id)
        if default_spec is None or default_spec["manifest_profile_sha256"] != profile_sha256:
            reference_profile = profile_sha256
        else:
            reference_profile = None
        selected_ref_profile = profile_sha256 if return_selected_profile else reference_profile
        signing_ref = ArtifactRef(
            artifact_id=artifact_id,
            kind=opts.kind,
            media_type=opts.media_type,
            manifest_profile_sha256=selected_ref_profile,
        )
        signing_manifest_path = self._manifest_path_for_ref(artifact_id, selected_ref_profile)
        signing_manifest_bytes = (
            signing_manifest_path.read_bytes()
            if signing_manifest_path.is_file()
            else manifest_bytes
        )
        prepared_signature, signing_error = self._prepare_sign_on_put(
            signing_ref,
            data=data,
            manifest_bytes=signing_manifest_bytes,
        )
        storage_members = [
            self._storage_member(
                blob_path,
                sha256=sha,
                byte_size=len(data),
            )
        ]
        for spec in views:
            final_path = (
                default_manifest_path
                if spec["selector"] == "default"
                else self._layout.view_manifest_path(artifact_id, profile_sha256)
            )
            storage_members.append(
                self._storage_member(
                    final_path,
                    sha256=str(spec["manifest_sha256"]),
                    byte_size=len(manifest_bytes),
                )
            )
        if prepared_signature is not None:
            signature_bytes = prepared_signature.model_dump_json(
                by_alias=True,
                exclude_none=True,
                indent=2,
            ).encode("utf-8")
            signature_path = self._sig_path(artifact_id, selected_ref_profile)
            storage_members.append(
                self._storage_member(
                    signature_path,
                    sha256=hashlib.sha256(signature_bytes).hexdigest(),
                    byte_size=len(signature_bytes),
                )
            )
        self._admit_storage_members(storage_members)

        blob_stage = (
            self._ensure_transaction_stage(
                operation_id=intent["operation_id"],
                name="blob.stage",
                recorded_path=intent["blob_stage"],
                data=data,
                expected_sha256="sha256:" + sha,
                final_path=blob_path,
            )
            if intent["blob_stage"] is not None
            else None
        )
        if intent["blob_stage"] is None and not blob_path.is_file():
            raise ArtifactIntegrityError("CAS transaction blob stage is unavailable")
        self._publish_transaction_member(
            blob_stage,
            blob_path,
            expected_sha256="sha256:" + sha,
        )

        for spec in views:
            selector = spec["selector"]
            if selector == "default":
                final_path = default_manifest_path
                stage_name = "manifest-default.stage"
            else:
                final_path = self._layout.view_manifest_path(artifact_id, profile_sha256)
                stage_name = "manifest-view.stage"
            self._prepare_import_destination(
                final_path,
                member=final_path.relative_to(self.root).as_posix(),
            )
            recorded_stage = spec["manifest_stage"]
            stage_path: Path | None = None
            if recorded_stage is not None:
                stage_path = self._ensure_transaction_stage(
                    operation_id=intent["operation_id"],
                    name=stage_name,
                    recorded_path=recorded_stage,
                    data=manifest_bytes,
                    expected_sha256=spec["manifest_sha256"],
                    final_path=final_path,
                )
            elif not final_path.is_file():
                raise ArtifactIntegrityError("CAS transaction manifest stage is unavailable")
            self._publish_transaction_member(
                stage_path,
                final_path,
                expected_sha256=spec["manifest_sha256"],
            )

        self._record_transaction_claims(artifact_id, intent, lease=lease)
        if not self._ownership_index._intent_completion_is_recomputed(intent):
            raise ArtifactIntegrityError(
                "artifact_transaction_owner_generation_or_bytes_unverified"
            )
        committed_intent = dict(intent)
        committed_intent["status"] = "committed"
        self._ownership_index.write_transaction_intent(
            artifact_id,
            committed_intent,
            lease=lease,
        )
        self._ownership_index.remove_transaction_intent(artifact_id, lease=lease)
        self._remove_transaction_stage(intent["operation_id"])

        return (
            intent["blob_stage"] is None,
            reference_profile,
            profile_sha256,
            prepared_signature,
            signing_error,
        )

    def _admit_prepared_core_json_options(self, prepared: _PreparedCoreJsonWrite) -> PutOptions:
        """Recompute write options using the bounded JSON owner."""
        from .owned_json import _validate_prepared_core_json_write

        return _validate_prepared_core_json_write(self, prepared)

    def _bounded_core_json_manifest_bytes(
        self, prepared: _PreparedCoreJsonWrite, manifest: ArtifactManifest
    ) -> bytes:
        """Validate the manifest projection and serialized bytes under publication."""
        from .owned_json import (
            _preflight_prepared_core_json_manifest,
            _validate_prepared_core_json_manifest,
        )

        _preflight_prepared_core_json_manifest(self, prepared, manifest)
        raw_manifest = self._manifests.to_bytes(manifest)
        _validate_prepared_core_json_manifest(self, prepared, manifest, raw_manifest)
        return raw_manifest

    def _put_blob_and_manifest_once(
        self,
        *,
        data: bytes,
        opts: PutOptions,
        aid: ArtifactID,
        sha: str,
        return_selected_profile: bool,
        _json_write_admission: _PreparedCoreJsonWrite | None = None,
    ) -> tuple[bool, str | None, str, DetachedSignature | None, Exception | None]:
        """Publish one blob/view and return its profiles and pre-admitted signature."""
        if _json_write_admission is not None:
            admitted_options = FileSystemCAS._admit_prepared_core_json_options(
                self, _json_write_admission
            )
            if admitted_options != opts:
                raise CanonicalProfileRefusalError("core_json_writer_publication_options_mismatch")
        blob_path, default_manifest_path = self._paths(aid)

        def existing_manifest(path: Path) -> tuple[bytes, ArtifactManifest]:
            if _json_write_admission is None:
                return path.read_bytes(), self._manifests.read(path)
            maximum = _json_write_admission.policy.read_limits.max_manifest_bytes
            raw = self._read_cas_file_no_follow(
                path, member="manifest", max_bytes=maximum, raise_read_limit=True
            )
            return raw, ArtifactManifest.model_validate_json(raw)

        _cas_write_phase("artifact_lease_wait")
        with (
            self._coordinator.artifact_lease(aid, exclusive=True) as lease,
            ExitStack() as publication,
        ):
            _cas_write_phase("manifest_and_intent_prepare")
            if _json_write_admission is not None:
                # This first bounded cohort does not qualify recovery. Refuse
                # before reading/cleaning/resuming an intent, including a
                # committed one; legacy publication retains its recovery law.
                intent_path = self._ownership_index._transaction_intent_path(aid)
                if intent_path.exists() or intent_path.is_symlink():
                    raise CanonicalProfileRefusalError(
                        "core_json_writer_pending_transaction_unqualified"
                    )
            # Input ownership is mutable owner-generation state. Re-evaluate it
            # under the publication lease immediately before deriving selectors
            # and durable claims; the earlier public-boundary check is only a
            # fast rejection path.
            self._require_input_owners(opts)
            tenant_id: str | None = None
            cell_id: str | None = None
            if self._ownership_enforced:
                tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
            owner: _ResolvedOwner | None = (
                {"tenant_id": tenant_id, "cell_id": cell_id}
                if self._ownership_enforced and tenant_id is not None
                else None
            )
            self._require_bound_context_for_owner(opts.tenant_context, owner)
            prior_intent = self._ownership_index._read_transaction_intent(aid)
            if prior_intent is not None:
                publication.enter_context(hold_action_commit())
                if self._ownership_index._committed_intent_matches_current_state(prior_intent):
                    self._ownership_index.remove_transaction_intent(aid, lease=lease)
                    self._remove_transaction_stage(prior_intent["operation_id"])
                else:
                    return self._resume_publish_transaction(
                        intent=prior_intent,
                        data=data,
                        opts=opts,
                        artifact_id=aid,
                        sha=sha,
                        owner=owner,
                        lease=lease,
                        return_selected_profile=return_selected_profile,
                    )
            self._ownership_index.require_no_pending_transaction(aid)
            self._require_unclaimed_target_if_unscoped(aid, operation="write")
            self._validate_import_destination(blob_path, member=blob_path.name)
            self._validate_import_destination(
                default_manifest_path,
                member=default_manifest_path.name,
            )

            blob_preexisted = blob_path.exists()
            if blob_preexisted:
                if _json_write_admission is None:
                    existing_hash = _file_content_hash(blob_path)
                else:
                    existing_blob = self._read_cas_file_no_follow(
                        blob_path, member="blob", max_bytes=len(data), raise_read_limit=True
                    )
                    existing_hash = content_hash(existing_blob)
                if existing_hash != sha:
                    raise ArtifactIntegrityError(f"Blob sha256 mismatch for {aid}")

            manifest = self._manifests.build(
                artifact_id=aid,
                data=data,
                sha=sha,
                opts=opts,
            )
            if _json_write_admission is None:
                manifest_bytes = self._manifests.to_bytes(manifest)
            else:
                manifest_bytes = FileSystemCAS._bounded_core_json_manifest_bytes(
                    self, _json_write_admission, manifest
                )
            profile_sha256 = self._manifests.profile_sha256(manifest)

            default_owner_admitted = False
            skip_default_manifest = False
            if owner is not None:
                default_owner_admitted = self._ownership_index.is_owned_by(
                    aid,
                    tenant_id=owner["tenant_id"],
                    cell_id=owner["cell_id"],
                )
                skip_default_manifest = not default_owner_admitted and (
                    default_manifest_path.exists()
                    or self._ownership_index.has_any_tenant_claim(aid)
                )

            default_bytes: bytes | None = None
            default_profile_sha256: str | None = None
            if not skip_default_manifest and default_manifest_path.exists():
                default_bytes, default_manifest = existing_manifest(default_manifest_path)
                _validate_manifest_identity(aid, default_manifest)
                _validate_read_integrity(aid, data, default_manifest)
                default_profile_sha256 = self._manifests.profile_sha256(default_manifest)

            view_path = self._layout.view_manifest_path(aid, profile_sha256)
            self._validate_import_destination(view_path, member=view_path.name)
            view_bytes: bytes | None = None
            if view_path.exists():
                view_bytes, existing_view = existing_manifest(view_path)
                _validate_manifest_identity(aid, existing_view)
                _validate_read_integrity(aid, data, existing_view)
                if self._manifests.profile_projection(existing_view) != (
                    self._manifests.profile_projection(manifest)
                ):
                    raise ArtifactIntegrityError(f"Manifest profile digest collision for {aid}")

            will_create_default = not skip_default_manifest and default_bytes is None
            will_create_view = view_bytes is None
            operation_id = uuid.uuid4().hex
            blob_stage_rel = (
                None
                if blob_preexisted
                else self._transaction_stage_relative(
                    operation_id,
                    "blob.stage",
                )
            )
            default_stage_rel = (
                self._transaction_stage_relative(operation_id, "manifest-default.stage")
                if will_create_default
                else None
            )
            view_stage_rel = (
                self._transaction_stage_relative(operation_id, "manifest-view.stage")
                if will_create_view
                else None
            )
            intent_views: list[dict[str, object]] = []
            if not skip_default_manifest:
                expected_default_bytes = default_bytes or manifest_bytes
                intent_views.append(
                    {
                        "selector": "default",
                        "manifest_profile_sha256": (default_profile_sha256 or profile_sha256),
                        "manifest_sha256": content_hash(expected_default_bytes, prefix=True),
                        "manifest_stage": default_stage_rel,
                    }
                )
            expected_view_bytes = view_bytes or manifest_bytes
            intent_views.append(
                {
                    "selector": profile_sha256,
                    "manifest_profile_sha256": profile_sha256,
                    "manifest_sha256": content_hash(expected_view_bytes, prefix=True),
                    "manifest_stage": view_stage_rel,
                }
            )
            if owner is None:
                claims: dict[str, object] = {
                    "default_owner": False,
                    "blob_reader": False,
                    "view_owners": [],
                }
            else:
                claims = {
                    "default_owner": bool(will_create_default or default_owner_admitted),
                    "blob_reader": not will_create_default,
                    "view_owners": [profile_sha256],
                }
            affected_profiles = [profile_sha256] if will_create_view or owner is not None else []
            intent: dict[str, object] = {
                "schema_version": _TRANSACTION_INTENT_SCHEMA_V3,
                "status": "pending",
                "mode": "publish",
                "operation_id": operation_id,
                "artifact_id": str(aid),
                "owner": owner,
                "blob_sha256": "sha256:" + sha,
                "blob_stage": blob_stage_rel,
                "views": intent_views,
                "claims": claims,
                "affected": {
                    "ambient_artifact": bool(not blob_preexisted or will_create_default),
                    "manifest_profiles": affected_profiles,
                    "signature_profiles": [],
                },
                "manifest_created_at": manifest.created_at.isoformat(),
                "signatures": [],
                "request_sha256": "",
            }
            intent["request_sha256"] = self._ownership_index._transaction_request_digest(intent)
            if skip_default_manifest:
                reference_profile = profile_sha256
            elif default_profile_sha256 is None:
                reference_profile = None
            else:
                reference_profile = (
                    profile_sha256 if profile_sha256 != default_profile_sha256 else None
                )
            selected_ref_profile = profile_sha256 if return_selected_profile else reference_profile
            signing_ref = ArtifactRef(
                artifact_id=aid,
                kind=opts.kind,
                media_type=opts.media_type,
                manifest_profile_sha256=selected_ref_profile,
            )
            if selected_ref_profile is None and default_bytes is not None:
                signing_manifest_bytes = default_bytes
            elif selected_ref_profile == profile_sha256 and view_bytes is not None:
                signing_manifest_bytes = view_bytes
            else:
                signing_manifest_bytes = manifest_bytes
            prepared_signature, signing_error = self._prepare_sign_on_put(
                signing_ref,
                data=data,
                manifest_bytes=signing_manifest_bytes,
            )
            storage_members: list[_CASStorageMember] = []
            if not blob_preexisted:
                storage_members.append(
                    self._storage_member(blob_path, sha256=sha, byte_size=len(data))
                )
            if will_create_default:
                storage_members.append(
                    self._storage_member(
                        default_manifest_path,
                        sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                        byte_size=len(manifest_bytes),
                    )
                )
            if will_create_view:
                storage_members.append(
                    self._storage_member(
                        view_path,
                        sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                        byte_size=len(manifest_bytes),
                    )
                )
            if prepared_signature is not None:
                signature_bytes = prepared_signature.model_dump_json(
                    by_alias=True,
                    exclude_none=True,
                    indent=2,
                ).encode("utf-8")
                signature_path = self._sig_path(aid, selected_ref_profile)
                storage_members.append(
                    self._storage_member(
                        signature_path,
                        sha256=hashlib.sha256(signature_bytes).hexdigest(),
                        byte_size=len(signature_bytes),
                    )
                )
            # Do not hold the directory writer while waiting for the artifact
            # lease, hashing old members or preparing the signature.
            if prior_intent is None:
                publication.enter_context(hold_action_commit())
            self._admit_storage_members(storage_members)
            for path in (blob_path, default_manifest_path, view_path):
                self._prepare_import_destination(
                    path,
                    member=path.relative_to(self.root).as_posix(),
                )
            _cas_write_phase("transaction_stage_and_sync")
            self._ownership_index.write_transaction_intent(aid, intent, lease=lease)

            try:
                blob_stage = (
                    self._stage_transaction_member(operation_id, "blob.stage", data)
                    if blob_stage_rel is not None
                    else None
                )
                default_stage = (
                    self._stage_transaction_member(
                        operation_id,
                        "manifest-default.stage",
                        manifest_bytes,
                    )
                    if default_stage_rel is not None
                    else None
                )
                view_stage = (
                    self._stage_transaction_member(
                        operation_id,
                        "manifest-view.stage",
                        manifest_bytes,
                    )
                    if view_stage_rel is not None
                    else None
                )
                _cas_write_phase("publication_and_directory_sync")
                self._publish_transaction_member(
                    blob_stage,
                    blob_path,
                    expected_sha256="sha256:" + sha,
                )
                if not skip_default_manifest:
                    self._publish_transaction_member(
                        default_stage,
                        default_manifest_path,
                        expected_sha256=str(intent_views[0]["manifest_sha256"]),
                    )
                self._publish_transaction_member(
                    view_stage,
                    view_path,
                    expected_sha256=str(intent_views[-1]["manifest_sha256"]),
                )
                _cas_write_phase("ownership_claim_and_commit")
                self._record_transaction_claims(aid, intent, lease=lease)
                if not self._ownership_index._intent_completion_is_recomputed(intent):
                    raise ArtifactIntegrityError(
                        "artifact_transaction_owner_generation_or_bytes_unverified"
                    )
                committed_intent = dict(intent)
                committed_intent["status"] = "committed"
                self._ownership_index.write_transaction_intent(
                    aid,
                    committed_intent,
                    lease=lease,
                )
                self._ownership_index.remove_transaction_intent(aid, lease=lease)
                self._remove_transaction_stage(operation_id)
            except BaseException:
                # Keep the durable pending intent; visible state is never rolled back.
                raise

            return (
                blob_preexisted,
                reference_profile,
                profile_sha256,
                prepared_signature,
                signing_error,
            )

    def put_bytes(
        self,
        data: bytes,
        opts: PutOptions,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        """Store bytes, optionally returning the exact profile selected by this write.

        The default preserves the historical profileless selector for the default view.
        When requested, the returned profile comes from the manifest computed and committed
        inside this write's artifact lease; no later default-view read is used to infer it.
        """
        _validate_return_selected_profile(return_selected_profile)
        _cas_write_phase("content_hash_and_owner_check")
        sha = content_hash(data)
        aid = ArtifactID.model_validate("sha256:" + sha)
        self._require_input_owners(opts)

        if not self._hpc_enabled or self._tracer is None:
            (
                _deduplicated,
                default_ref_profile,
                selected_profile,
                prepared_signature,
                signing_error,
            ) = self._put_blob_and_manifest_once(
                data=data,
                opts=opts,
                aid=aid,
                sha=sha,
                return_selected_profile=return_selected_profile,
            )
            _cas_write_phase("write_finalize")
            ref = ArtifactRef(
                artifact_id=aid,
                kind=opts.kind,
                media_type=opts.media_type,
                manifest_profile_sha256=(
                    selected_profile if return_selected_profile else default_ref_profile
                ),
            )
            self._finish_sign_on_put(ref, prepared_signature, signing_error)
            return ref

        short_id = f"{aid.hex[:16]}..."
        byte_size = len(data)
        with self._tracer.start_as_current_span(
            "cas.put",
            attributes={
                "cas.artifact_id": short_id,
                "cas.operation": "write",
                "cas.kind": opts.kind,
                "cas.byte_size": byte_size,
            },
        ) as span:
            start = time.perf_counter()
            (
                deduplicated,
                default_ref_profile,
                selected_profile,
                prepared_signature,
                signing_error,
            ) = self._put_blob_and_manifest_once(
                data=data,
                opts=opts,
                aid=aid,
                sha=sha,
                return_selected_profile=return_selected_profile,
            )
            _cas_write_phase("write_finalize")

            duration = time.perf_counter() - start

            if self._metrics and self._metrics.artifact_operations_total:
                self._metrics.artifact_operations_total.add(
                    1, {"operation": "write", "kind": opts.kind}
                )
            if self._metrics and self._metrics.artifact_cache_hits_total and deduplicated:
                self._metrics.artifact_cache_hits_total.add(1, {"kind": "dedup"})
            if self._metrics and self._metrics.artifact_cache_misses_total and not deduplicated:
                self._metrics.artifact_cache_misses_total.add(1, {"kind": "dedup"})
            if self._metrics and self._metrics.artifact_io_bytes:
                self._metrics.artifact_io_bytes.record(
                    byte_size, {"operation": "write", "kind": opts.kind}
                )
            if self._metrics and self._metrics.artifact_io_duration_seconds:
                self._metrics.artifact_io_duration_seconds.record(
                    duration,
                    {
                        "operation": "write",
                        "kind": opts.kind,
                        "cache_hit": "true" if deduplicated else "false",
                    },
                )

            span.set_attribute("cas.deduplicated", deduplicated)
            span.set_attribute("cas.duration_seconds", duration)

            ref = ArtifactRef(
                artifact_id=aid,
                kind=opts.kind,
                media_type=opts.media_type,
                manifest_profile_sha256=(
                    selected_profile if return_selected_profile else default_ref_profile
                ),
            )
            self._finish_sign_on_put(ref, prepared_signature, signing_error)
            return ref

    def _put_bounded_core_json_write(self, prepared: _PreparedCoreJsonWrite) -> ArtifactRef:
        """Publish only Core's sealed owner/vector/reader-admitted representation."""
        opts = FileSystemCAS._admit_prepared_core_json_options(self, prepared)
        data = prepared.data
        sha = content_hash(data)
        aid = ArtifactID.model_validate("sha256:" + sha)
        self._require_input_owners(opts)
        _deduplicated, _default, profile, _signature, _signing_error = (
            self._put_blob_and_manifest_once(
                data=data,
                opts=opts,
                aid=aid,
                sha=sha,
                return_selected_profile=True,
                _json_write_admission=prepared,
            )
        )
        return ArtifactRef(
            artifact_id=aid,
            kind=opts.kind,
            media_type=opts.media_type,
            manifest_profile_sha256=profile,
        )

    def put_json(
        self,
        obj: object,
        opts: PutOptions,
        canon_spec: CanonSpec | None = None,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        """Canonicalize JSON and optionally return the exact profile from this write."""
        _cas_write_phase("json_canonicalization")
        _validate_return_selected_profile(return_selected_profile)
        canon_spec = _admit_canon_spec(
            canon_spec, CanonSpec, violation_type=CanonViolation, artifact_writer=True
        )
        canon = _canon_info_for_spec(canon_spec, opts.canon, violation_type=CanonViolation)
        data = _checked_core_json_output(
            _encode_core_canonical_bytes_raw(obj, canon_spec), canon_spec
        )
        opts2 = PutOptions(
            kind=opts.kind,
            media_type="application/json",
            schema=opts.schema,
            producer=opts.producer,
            env=opts.env,
            inputs=opts.inputs,
            canon=canon,
            governance=getattr(opts, "governance", None),
            tenant_context=getattr(opts, "tenant_context", None),
            same_input_closure=getattr(opts, "same_input_closure", None),
            authority=getattr(opts, "authority", None),
            warnings=getattr(opts, "warnings", None),
        )
        result = (
            self.put_bytes(data, opts2, return_selected_profile=True)
            if return_selected_profile
            else self.put_bytes(data, opts2)
        )
        return result

    @_transactional_read()
    def verify(self, artifact_id: ArtifactID | ArtifactRef | str) -> VerificationReport:
        """Check blob and exact selected manifest view integrity."""
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        if profile_sha256 is None:
            self._require_artifact_owner(aid, operation="verify", ref=ref)
        else:
            self._require_blob_and_selected_view_owner(
                aid,
                profile_sha256,
                blob_operation="verify",
                view_operation="verify_manifest",
                ref=ref,
            )
        blob, _default_manifest = self._paths(aid)
        manp = self._manifest_path_for_ref(aid, profile_sha256)
        if not self._hpc_enabled or self._tracer is None:
            report = _verify_filesystem_artifact(aid, blob_path=blob, manifest_path=manp)
        else:
            short_id = f"{aid.hex[:16]}..."
            with self._tracer.start_as_current_span(
                "cas.verify",
                attributes={"cas.artifact_id": short_id},
            ) as span:
                report = _verify_filesystem_artifact(
                    aid,
                    blob_path=blob,
                    manifest_path=manp,
                )
                span.set_attribute("cas.verified", report.ok)
                if report.byte_size is not None:
                    span.set_attribute("cas.byte_size", report.byte_size)

        if report.ok and ref is not None:
            try:
                self.get_manifest(ref)
            except (OSError, ValueError) as exc:
                return report.model_copy(update={"ok": False, "error": str(exc)})
        return report

    def _verify_staged_artifact(
        self,
        artifact_id: ArtifactID | ArtifactRef,
        staging_root: Path,
    ) -> VerificationReport:
        """Verify one staged pair while retaining this store's failure telemetry."""
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        blob, _default_manifest = self._paths(aid)
        manifest = self._manifest_path_for_ref(aid, profile_sha256)
        staged_blob = staging_root / blob.relative_to(self.root)
        staged_manifest = staging_root / manifest.relative_to(self.root)
        actual_sha = None
        byte_size = None
        try:
            if staged_blob.is_symlink() or staged_manifest.is_symlink():
                raise ArtifactIntegrityError("staged CAS member crosses a symlink")
            if not staged_blob.is_file() or not staged_manifest.is_file():
                raise FileNotFoundError("staged CAS member missing")
            actual_sha = _file_content_hash(staged_blob)
            byte_size = staged_blob.stat().st_size
            manifest_bytes = staged_manifest.read_bytes()
            manifest_model = ArtifactManifest.model_validate_json(manifest_bytes)
            _validate_manifest_identity(aid, manifest_model)
            if actual_sha != aid.hex:
                raise ArtifactIntegrityError(f"Blob sha256 mismatch for {aid}")
            if manifest_model.byte_size != byte_size:
                raise ArtifactIntegrityError(f"Manifest byte size mismatch for {aid}")
            if profile_sha256 is not None and (
                self._manifests.profile_sha256(manifest_model) != profile_sha256
            ):
                raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
            if ref is not None and (
                ref.kind != manifest_model.kind or ref.media_type != manifest_model.media_type
            ):
                raise ArtifactIntegrityError(
                    f"Artifact reference type does not match selected manifest for {aid}"
                )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self._record_integrity_failure(reason=type(exc).__name__)
            return VerificationReport(
                ok=False,
                artifact_id=str(aid),
                expected_sha256_hex=aid.hex,
                actual_sha256_hex=actual_sha,
                byte_size=byte_size,
                error=str(exc),
            )
        return VerificationReport(
            ok=True,
            artifact_id=str(aid),
            expected_sha256_hex=aid.hex,
            actual_sha256_hex=actual_sha,
            byte_size=byte_size,
        )

    def _validate_import_destination(self, path: Path, *, member: str) -> None:
        """Validate a final member path without creating directories or files."""
        if self.root.is_symlink():
            raise ArtifactIntegrityError("CAS root must not be a symlink")
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactIntegrityError(f"CAS member escapes root: {member}") from exc

        current = self.root
        for component in relative.parts[:-1]:
            current = current / component
            if current.is_symlink():
                raise ArtifactIntegrityError(f"CAS member crosses a symlink: {member}")
            if current.exists() and not current.is_dir():
                raise ArtifactIntegrityError(f"CAS member parent is not a directory: {member}")

        if path.is_symlink():
            raise ArtifactIntegrityError(f"CAS member must not be a symlink: {member}")
        if path.exists() and not path.is_file():
            raise ArtifactIntegrityError(f"CAS member is not a regular file: {member}")

    def _prepare_import_destination(self, path: Path, *, member: str) -> None:
        """Create safe parent components and reject symlinked CAS paths."""
        if self.root.is_symlink():
            raise ArtifactIntegrityError("CAS root must not be a symlink")
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactIntegrityError(f"CAS member escapes root: {member}") from exc

        current = self.root
        for component in relative.parts[:-1]:
            current = current / component
            if current.is_symlink():
                raise ArtifactIntegrityError(f"CAS member crosses a symlink: {member}")
            if current.exists():
                if not current.is_dir():
                    raise ArtifactIntegrityError(f"CAS member parent is not a directory: {member}")
            else:
                try:
                    current.mkdir()
                except FileExistsError:
                    if not current.is_dir():
                        raise ArtifactIntegrityError(
                            f"CAS member parent is not a directory: {member}"
                        ) from None
                _atomic_write_module.fsync_directory(current.parent)
                if current.is_symlink() or not current.is_dir():
                    raise ArtifactIntegrityError(f"CAS member parent is unsafe: {member}")

        if path.is_symlink():
            raise ArtifactIntegrityError(f"CAS member must not be a symlink: {member}")
        if path.exists() and not path.is_file():
            raise ArtifactIntegrityError(f"CAS member is not a regular file: {member}")

    @staticmethod
    def _import_manifest_profile(manifest: ArtifactManifest) -> dict[str, object]:
        """Return immutable manifest profile fields, excluding identity/time fields."""
        return manifest.model_dump(
            mode="json",
            by_alias=True,
            exclude={"artifact_id", "byte_size", "created_at", "integrity"},
        )

    def _stage_transaction_member(
        self,
        operation_id: str,
        name: str,
        data: bytes,
    ) -> Path:
        """Write one fsynced member beneath an owner-private same-filesystem stage."""
        stage_directory = self._coordinator.transaction_root / "stage" / operation_id
        if self._ownership_index._path_has_symlink_component(stage_directory):
            raise ArtifactIntegrityError("CAS transaction stage path crosses a symlink")
        _ensure_directory_durable(stage_directory)
        stage_path = stage_directory / name
        if stage_path.is_symlink() or stage_path.exists():
            raise ArtifactIntegrityError("CAS transaction stage path already exists")
        self._files.write_once(stage_path, data, durable_parent=True)
        if not stage_path.is_file() or stage_path.is_symlink():
            raise ArtifactIntegrityError("CAS transaction stage member is unsafe")
        if stage_path.stat().st_dev != self.root.stat().st_dev:
            raise ArtifactIntegrityError("CAS transaction stage is on another filesystem")
        return stage_path

    def _publish_transaction_member(
        self,
        stage_path: Path | None,
        final_path: Path,
        *,
        expected_sha256: str,
    ) -> bool:
        """Publish one immutable staged member and require its parent sync."""
        member = final_path.relative_to(self.root).as_posix()
        self._prepare_import_destination(final_path, member=member)
        if stage_path is not None:
            if (
                stage_path.is_symlink()
                or not stage_path.is_file()
                or stage_path.stat().st_dev != final_path.parent.stat().st_dev
            ):
                raise ArtifactIntegrityError("CAS transaction stage member is unsafe")
            if _file_content_hash(stage_path) != expected_sha256.removeprefix("sha256:"):
                raise ArtifactIntegrityError("CAS transaction stage digest mismatch")

        created = False
        if final_path.exists():
            if _file_content_hash(final_path) != expected_sha256.removeprefix("sha256:"):
                raise ArtifactIntegrityError(f"Immutable CAS member conflicts: {member}")
        else:
            if stage_path is None:
                raise ArtifactIntegrityError(f"CAS transaction stage is missing: {member}")
            try:
                os.link(stage_path, final_path)
                created = True
            except FileExistsError:
                if (
                    final_path.is_symlink()
                    or not final_path.is_file()
                    or _file_content_hash(final_path) != expected_sha256.removeprefix("sha256:")
                ):
                    raise ArtifactIntegrityError(
                        f"Immutable CAS member conflicts: {member}"
                    ) from None

        try:
            # This sync is strict even for a pre-existing member: a new owner
            # generation must not outrun the directory entry it relies on.
            _atomic_write_module.fsync_directory(final_path.parent)
        except OSError as exc:
            raise _AtomicFileDurabilityError(
                "CAS member exists but its parent directory sync failed",
                replaced=True,
            ) from exc
        if (
            final_path.is_symlink()
            or not final_path.is_file()
            or _file_content_hash(final_path) != expected_sha256.removeprefix("sha256:")
        ):
            raise ArtifactIntegrityError(f"CAS member digest mismatch: {member}")
        return created

    def _remove_transaction_stage(self, operation_id: str) -> None:
        stage_root = self._coordinator.transaction_root / "stage"
        stage_directory = stage_root / operation_id
        if stage_directory.is_symlink() or not stage_directory.exists():
            return
        if not stage_directory.is_dir():
            return
        if self._ownership_index._walk_private_regular_files(stage_directory) is None:
            return
        shutil.rmtree(stage_directory)
        _atomic_write_module.fsync_directory(stage_root)

    def _stage_import_source(
        self,
        *,
        operation_id: str,
        recorded_path: object,
        source_path: Path,
        final_path: Path,
        expected_sha256: str,
        resume: bool,
    ) -> Path | None:
        """Adopt one verified importer stage by hard link after durable intent."""
        if not isinstance(recorded_path, str):
            raise ArtifactIntegrityError("CAS import transaction stage reference missing")
        self._ownership_index._validate_transaction_stage_path(recorded_path, operation_id)
        stage_path = self.root / recorded_path
        if self._ownership_index._path_has_symlink_component(stage_path):
            raise ArtifactIntegrityError("CAS import transaction stage crosses a symlink")
        self._prepare_import_destination(stage_path, member=recorded_path)
        if stage_path.exists() and stage_path.is_symlink():
            raise ArtifactIntegrityError("CAS import transaction stage is a symlink")

        if final_path.exists():
            if (
                final_path.is_symlink()
                or not final_path.is_file()
                or _file_content_hash(final_path) != expected_sha256.removeprefix("sha256:")
            ):
                raise ArtifactIntegrityError("CAS import final member digest mismatch")
            return None

        try:
            source_path.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactIntegrityError("CAS import source escaped its owner root") from exc
        if (
            self._ownership_index._path_has_symlink_component(source_path)
            or source_path.is_symlink()
            or not source_path.is_file()
        ):
            raise ArtifactIntegrityError("CAS import source stage is not a regular file")
        source_stat = source_path.stat()
        if source_stat.st_uid != os.geteuid() or source_stat.st_dev != self.root.stat().st_dev:
            raise ArtifactIntegrityError("CAS import source stage is not owner-controlled")

        if stage_path.exists():
            if not stage_path.is_file() or _file_content_hash(stage_path) != (
                expected_sha256.removeprefix("sha256:")
            ):
                raise ArtifactIntegrityError(
                    "CAS import stage differs from the exact retry request"
                    if resume
                    else "CAS import stage already exists"
                )
        else:
            try:
                os.link(source_path, stage_path, follow_symlinks=False)
            except FileExistsError:
                if (
                    stage_path.is_symlink()
                    or not stage_path.is_file()
                    or _file_content_hash(stage_path) != expected_sha256.removeprefix("sha256:")
                ):
                    raise ArtifactIntegrityError("CAS import stage publication conflict") from None
            if stage_path.is_symlink() or not stage_path.is_file():
                raise ArtifactIntegrityError("CAS import stage publication is unsafe")
            _atomic_write_module.fsync_directory(stage_path.parent)

        if stage_path.stat().st_dev != self.root.stat().st_dev or _file_content_hash(
            stage_path
        ) != expected_sha256.removeprefix("sha256:"):
            raise ArtifactIntegrityError("CAS import staged member digest mismatch")
        return stage_path

    @staticmethod
    def _require_bound_context_for_owner(
        context: ArtifactTenantContextInfo | None,
        owner: _ResolvedOwner | None,
        *,
        require_bound: bool = False,
    ) -> None:
        """Match an optional persisted tenant/cell context to the active CAS owner."""
        if owner is None:
            return
        tenant_id = owner["tenant_id"]
        if context is None:
            if require_bound:
                raise ArtifactOwnershipError(
                    f"Import is not owned by tenant {tenant_id}: manifest has no bound context"
                )
            return
        if context.tenant_id != tenant_id:
            raise ArtifactOwnershipError("Manifest is bound to a different tenant")
        if context.cell_id != owner["cell_id"]:
            raise ArtifactOwnershipError("Manifest is bound to a different cell")

    def _require_import_input_owners(
        self,
        source_by_artifact: dict[str, dict[str, Any]],
        owner: _ResolvedOwner | None,
    ) -> None:
        """Resolve every imported lineage ref against an existing or incoming exact view."""
        if not self._ownership_enforced:
            return
        for source_info in source_by_artifact.values():
            for source_view in source_info["source_views"]:
                for raw_input_ref in source_view["manifest"].inputs:
                    input_ref = _coerce_input_ref(raw_input_ref)
                    input_id = input_ref.artifact_id
                    if owner is None:
                        self._require_blob_owner(
                            input_id,
                            operation=f"import input:{input_ref.role}",
                        )
                        self._require_manifest_view_owner(
                            input_id,
                            input_ref.manifest_profile_sha256,
                            operation=f"import input manifest:{input_ref.role}",
                        )
                        continue

                    if self._ownership_index.has_any_tenant_claim(input_id):
                        self._ownership_index.require_blob_reader(
                            input_id,
                            tenant_id=owner["tenant_id"],
                            cell_id=owner["cell_id"],
                            operation=f"import input:{input_ref.role}",
                        )
                        if input_ref.manifest_profile_sha256 is None:
                            self._ownership_index.require_owner(
                                input_id,
                                tenant_id=owner["tenant_id"],
                                cell_id=owner["cell_id"],
                                operation=f"import input manifest:{input_ref.role}",
                            )
                        else:
                            self._ownership_index.require_view_owner(
                                input_id,
                                input_ref.manifest_profile_sha256,
                                tenant_id=owner["tenant_id"],
                                cell_id=owner["cell_id"],
                                operation=f"import input manifest:{input_ref.role}",
                            )
                        continue

                    imported_input = source_by_artifact.get(input_id.hex)
                    if imported_input is None:
                        raise ArtifactOwnershipError(
                            f"Unclaimed import input {input_id} is not part of the same import"
                        )
                    source_profiles = {view["profile"] for view in imported_input["source_views"]}
                    has_default_view = any(
                        view["member"].endswith(f"{input_id.hex}.manifest.json")
                        for view in imported_input["source_views"]
                    )
                    if input_ref.manifest_profile_sha256 is None:
                        input_is_in_import = has_default_view
                    else:
                        input_is_in_import = input_ref.manifest_profile_sha256 in source_profiles
                    if not input_is_in_import:
                        raise ArtifactOwnershipError(
                            f"Import does not carry the selected input view for {input_id}"
                        )

    @contextmanager
    def _admit_import_members(
        self,
        members: dict[str, TransferMemberSnapshot],
    ) -> Iterator[TransferAdmission]:
        """Admit only exact owned views or fully measured unclaimed inputs.

        A claimed artifact can only be a byte-for-byte no-op for the exact
        default/profile view already owned by the active tenant. New scoped
        imports must carry a manifest bound to that active tenant and cell.
        The exclusive leases remain held until the caller finishes staging and
        publication, so admission cannot race an owner-generation change.
        """
        _validate_transfer_signatures(members)
        grouped: dict[str, dict[str, TransferMemberSnapshot]] = {}
        for member, snapshot in members.items():
            safe_path = _safe_member_path(member)
            artifact_id = _artifact_id_from_member(member)
            if safe_path is None or safe_path.as_posix() != member or artifact_id is None:
                raise ArtifactIntegrityError(f"Unsafe import intake member: {member}")
            if not member.endswith(".blob"):
                metadata_limit = (
                    8 * 1024 * 1024 if member.endswith(".manifest.json") else 1024 * 1024
                )
                if snapshot.metadata is None or snapshot.byte_size > metadata_limit:
                    raise ArtifactIntegrityError("CAS import metadata is unavailable or oversized")
                if hashlib.sha256(snapshot.metadata).hexdigest() != snapshot.sha256:
                    raise ArtifactIntegrityError("CAS import metadata digest mismatch")
            grouped.setdefault(str(artifact_id), {})[member] = snapshot

        lock_ids: dict[str, ArtifactID] = {}
        parsed: dict[str, list[dict[str, Any]]] = {}
        for value, artifact_members in grouped.items():
            artifact_id = ArtifactID.model_validate(value)
            lock_ids[artifact_id.hex] = artifact_id
            prefix = (
                f"artifacts/sha256/{artifact_id.hex[:2]}/"
                + f"{artifact_id.hex[2:4]}/{artifact_id.hex}"
            )
            blob = artifact_members.get(prefix + ".blob")
            if blob is None or blob.sha256 != artifact_id.hex:
                raise ArtifactIntegrityError(f"Import blob content does not match {artifact_id}")
            views: list[dict[str, Any]] = []
            for member, snapshot in sorted(artifact_members.items()):
                if not member.endswith(".manifest.json"):
                    continue
                if snapshot.metadata is None:
                    raise ArtifactIntegrityError("Import manifest bytes unavailable")
                manifest = ArtifactManifest.model_validate_json(snapshot.metadata)
                _validate_manifest_identity(artifact_id, manifest)
                if manifest.byte_size != blob.byte_size:
                    raise ArtifactIntegrityError(f"Manifest byte size mismatch for {artifact_id}")
                profile = self._manifests.profile_sha256(manifest)
                encoded_profile = _member_profile_sha256(member)
                if encoded_profile is not None and encoded_profile != profile:
                    raise ArtifactIntegrityError(
                        f"Selected manifest profile mismatch for {artifact_id}"
                    )
                for raw_input_ref in manifest.inputs:
                    input_ref = _coerce_input_ref(raw_input_ref)
                    lock_ids[input_ref.artifact_id.hex] = input_ref.artifact_id
                views.append(
                    {
                        "member": member,
                        "manifest": manifest,
                        "profile": profile,
                    }
                )
            if not views:
                raise ArtifactIntegrityError(f"Import is missing manifest views for {artifact_id}")
            parsed[value] = views

        with self._coordinator.artifact_leases(lock_ids.values(), exclusive=True):
            owner: _ResolvedOwner | None = None
            if self._ownership_enforced:
                tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
                if tenant_id is not None:
                    owner = {"tenant_id": tenant_id, "cell_id": cell_id}
            source_by_artifact = {
                artifact_id.hex: {
                    "source_views": [
                        {
                            "member": view["member"],
                            "manifest": view["manifest"],
                            "profile": view["profile"],
                        }
                        for view in views
                    ]
                }
                for value, views in parsed.items()
                for artifact_id in (ArtifactID.model_validate(value),)
            }
            self._require_import_input_owners(source_by_artifact, owner)

            exact_refs: list[ArtifactRef] = []
            canonical_exact_refs: list[ArtifactRef] = []
            pending_artifact_ids: set[str] = set()
            for value, artifact_members in grouped.items():
                artifact_id = ArtifactID.model_validate(value)
                for view in parsed[value]:
                    self._require_bound_context_for_owner(
                        view["manifest"].tenant_context,
                        owner,
                    )
                if not self._ownership_index.has_any_tenant_claim(artifact_id):
                    pending_artifact_ids.add(value)
                    continue
                if owner is None:
                    raise ArtifactOwnershipError(
                        f"Artifact {artifact_id} import requires its current tenant owner"
                    )
                self._ownership_index.require_no_pending_transaction(artifact_id)
                for view in parsed[value]:
                    member = view["member"]
                    profile = view["profile"]
                    selected_profile = _member_profile_sha256(member)
                    claims = self._ownership_index._transaction_claims_for(
                        artifact_id,
                        tenant_id=owner["tenant_id"],
                        cell_id=owner["cell_id"],
                        manifest_profile_sha256=profile,
                    )
                    owns_view = (
                        claims["default_owner"]
                        if selected_profile is None
                        else profile in claims["view_owners"]
                    )
                    if not owns_view:
                        raise ArtifactOwnershipError(
                            f"Artifact {artifact_id} exact view is not owned by tenant "
                            f"{owner['tenant_id']}"
                        )
                    exact_refs.append(
                        ArtifactRef(
                            artifact_id=artifact_id,
                            kind=view["manifest"].kind,
                            media_type=view["manifest"].media_type,
                            manifest_profile_sha256=selected_profile,
                        )
                    )
                    canonical_exact_refs.append(
                        ArtifactRef(
                            artifact_id=artifact_id,
                            kind=view["manifest"].kind,
                            media_type=view["manifest"].media_type,
                            manifest_profile_sha256=profile,
                        )
                    )
                for member, snapshot in artifact_members.items():
                    path = self.root / Path(*member.split("/"))
                    if self._ownership_index._path_has_symlink_component(path):
                        raise ArtifactIntegrityError("Existing imported member crosses a symlink")
                    try:
                        mode = path.lstat().st_mode
                    except FileNotFoundError:
                        raise ArtifactOwnershipError(
                            "Claimed import must already contain the exact complete view"
                        ) from None
                    if not stat.S_ISREG(mode):
                        raise ArtifactIntegrityError(
                            "Existing imported member is not a regular file"
                        )
                    if self._stream_file_digest(path) != (
                        snapshot.sha256,
                        snapshot.byte_size,
                    ):
                        raise ArtifactOwnershipError(
                            "Claimed import differs from its exact owned bytes/view"
                        )
                for view in parsed[value]:
                    owned_signature = view["member"].removesuffix(".manifest.json") + ".sig"
                    if (
                        owned_signature not in artifact_members
                        and (self.root / owned_signature).exists()
                    ):
                        raise ArtifactOwnershipError(
                            "Claimed import omits its exact owned signature"
                        )
            exact_order = sorted(
                range(len(exact_refs)),
                key=lambda index: (
                    exact_refs[index].artifact_id.hex,
                    exact_refs[index].manifest_profile_sha256 or "",
                    exact_refs[index].kind,
                    exact_refs[index].media_type,
                ),
            )
            yield TransferAdmission(
                exact_refs=tuple(exact_refs[index] for index in exact_order),
                pending_artifact_ids=frozenset(pending_artifact_ids),
                canonical_exact_refs=tuple(canonical_exact_refs[index] for index in exact_order),
            )

    def _publish_staged_import(
        self,
        staging_root: Path,
        members: set[str],
        artifact_refs: set[str],
        *,
        signature_verifier: Ed25519Verifier | None = None,
    ) -> ImportPublication:
        """Re-admit staged bytes before the durable owner transaction publishes them."""
        try:
            staging_root.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactIntegrityError("CAS import stage escaped its owner root") from exc
        if self._ownership_index._path_has_symlink_component(staging_root):
            raise ArtifactIntegrityError("CAS import staging root crosses a symlink")
        intake: dict[str, TransferMemberSnapshot] = {}
        for member in sorted(members):
            safe_path = _safe_member_path(member)
            artifact_id = _artifact_id_from_member(member)
            if safe_path is None or safe_path.as_posix() != member or artifact_id is None:
                raise ArtifactIntegrityError(f"Unsafe staged member: {member}")
            path = staging_root / Path(*safe_path.parts)
            if self._ownership_index._path_has_symlink_component(path):
                raise ArtifactIntegrityError("CAS import member crosses a symlink")
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ArtifactIntegrityError("CAS import member is not a regular file")
                intake[member] = _snapshot_transfer_member(member, stream)
        with self._admit_import_members(intake) as admission:
            if signature_verifier is not None:
                return self._publish_admitted_staged_import(
                    staging_root,
                    members,
                    artifact_refs,
                    signature_verifier=signature_verifier,
                    pending_artifact_ids=admission.pending_artifact_ids,
                    exact_reused_refs=admission.canonical_exact_refs or admission.exact_refs,
                )
            if not admission.pending_artifact_ids:
                return ImportPublication(
                    refs=admission.exact_refs,
                    published_refs=(),
                    reused_refs=admission.canonical_exact_refs or admission.exact_refs,
                    basis="exact_owned_view_admission",
                    imported_member_count=0,
                )
            if set(artifact_refs) != set(admission.pending_artifact_ids):
                raise ArtifactIntegrityError("Admitted import set differs from staged artifacts")
            return self._publish_admitted_staged_import(staging_root, members, artifact_refs)

    def _import_manifest_destinations(
        self,
        artifact_id: ArtifactID,
        source_view: dict[str, Any],
        *,
        source_info: dict[str, Any],
        default_manifest_path: Path,
        default_owned: bool,
        has_claims: bool,
        default_existing_profile: str | None,
    ) -> tuple[Path, ...]:
        """Derive one destination set without synthesizing over an explicit view.

        A default-only packet still materializes its selected-profile fallback.
        An explicit selected input instead owns that slot, including the absence
        of a sidecar; default signature bytes must not overwrite or promote it.
        """
        profile = source_view["profile"]
        is_default = _member_profile_sha256(source_view["member"]) is None
        can_use_default = (
            is_default
            and (default_owned or not has_claims)
            and (default_existing_profile is None or default_existing_profile == profile)
        )
        explicit_profiles = source_info["explicit_profiles"]
        paths = [default_manifest_path] if can_use_default else []
        if not is_default or profile not in explicit_profiles:
            paths.append(self._layout.view_manifest_path(artifact_id, profile))
        return tuple(paths)

    def _publish_admitted_staged_import(
        self,
        staging_root: Path,
        members: set[str],
        artifact_refs: set[str],
        *,
        signature_verifier: Ed25519Verifier | None = None,
        pending_artifact_ids: frozenset[str] | None = None,
        exact_reused_refs: tuple[ArtifactRef, ...] = (),
    ) -> ImportPublication:
        """Publish already-admitted members through durable owner transactions."""
        try:
            staging_root.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactIntegrityError("CAS import stage escaped its owner root") from exc
        if self._ownership_index._path_has_symlink_component(staging_root):
            raise ArtifactIntegrityError("CAS import staging root crosses a symlink")

        staged_by_artifact: dict[str, set[str]] = {}
        for member in sorted(members):
            safe_path = _safe_member_path(member)
            if safe_path is None or safe_path.as_posix() != member:
                raise ArtifactIntegrityError(f"Unsafe staged member: {member}")
            artifact_id = _artifact_id_from_member(member)
            if artifact_id is None:
                raise ArtifactIntegrityError(f"Staged member is not a CAS artifact: {member}")
            staged_by_artifact.setdefault(str(artifact_id), set()).add(member)
        if set(staged_by_artifact) != set(artifact_refs):
            raise ArtifactIntegrityError("Staged artifact set does not match transfer inventory")

        artifact_ids = tuple(ArtifactID.model_validate(value) for value in sorted(artifact_refs))
        source_by_artifact: dict[str, dict[str, Any]] = {}
        lock_ids: dict[str, ArtifactID] = {aid.hex: aid for aid in artifact_ids}
        for artifact_id in artifact_ids:
            artifact_members = staged_by_artifact[str(artifact_id)]
            prefix = (
                f"artifacts/sha256/{artifact_id.hex[:2]}/"
                + f"{artifact_id.hex[2:4]}/{artifact_id.hex}"
            )
            blob_member = f"{prefix}.blob"
            if blob_member not in artifact_members:
                raise ArtifactIntegrityError(f"Import is missing blob for {artifact_id}")
            blob_source = staging_root / Path(*blob_member.split("/"))
            if (
                self._ownership_index._path_has_symlink_component(blob_source)
                or blob_source.is_symlink()
                or not blob_source.is_file()
            ):
                raise ArtifactIntegrityError("CAS import blob stage is unsafe")
            blob_sha, blob_size = self._stream_file_digest(blob_source)
            if blob_sha != artifact_id.hex:
                raise ArtifactIntegrityError(f"Staged blob content does not match {artifact_id}")

            manifest_members = sorted(
                member for member in artifact_members if member.endswith(".manifest.json")
            )
            if not manifest_members:
                raise ArtifactIntegrityError(f"Import is missing manifest views for {artifact_id}")
            source_views: list[dict[str, Any]] = []
            for manifest_member in manifest_members:
                manifest_source = staging_root / Path(*manifest_member.split("/"))
                if (
                    self._ownership_index._path_has_symlink_component(manifest_source)
                    or manifest_source.is_symlink()
                    or not manifest_source.is_file()
                ):
                    raise ArtifactIntegrityError("CAS import manifest stage is unsafe")
                if manifest_source.stat().st_size > 8 * 1024 * 1024:
                    raise ArtifactIntegrityError("CAS import manifest exceeds its size bound")
                manifest_data = manifest_source.read_bytes()
                manifest = ArtifactManifest.model_validate_json(manifest_data)
                _validate_manifest_identity(artifact_id, manifest)
                if manifest.byte_size != blob_size:
                    raise ArtifactIntegrityError(f"Manifest byte size mismatch for {artifact_id}")
                profile_sha256 = self._manifests.profile_sha256(manifest)
                encoded_profile = _member_profile_sha256(manifest_member)
                if encoded_profile is not None and encoded_profile != profile_sha256:
                    raise ArtifactIntegrityError(
                        f"Selected manifest profile mismatch for {artifact_id}"
                    )
                for raw_input_ref in manifest.inputs:
                    input_ref = _coerce_input_ref(raw_input_ref)
                    lock_ids[input_ref.artifact_id.hex] = input_ref.artifact_id

                signature_member = manifest_member.removesuffix(".manifest.json") + ".sig"
                signature_bytes: bytes | None = None
                if signature_member in artifact_members:
                    signature_source = staging_root / Path(*signature_member.split("/"))
                    if (
                        self._ownership_index._path_has_symlink_component(signature_source)
                        or signature_source.is_symlink()
                        or not signature_source.is_file()
                        or signature_source.stat().st_size > 1024 * 1024
                    ):
                        raise ArtifactIntegrityError("CAS import signature stage is unsafe")
                    signature_bytes = signature_source.read_bytes()
                    signature = DetachedSignature.model_validate_json(signature_bytes)
                    if (
                        signature.artifact_id != str(artifact_id)
                        or signature.statement.blob_sha256 != artifact_id.hex
                        or signature.statement.manifest_sha256
                        != hashlib.sha256(manifest_data).hexdigest()
                    ):
                        raise ArtifactIntegrityError(
                            f"Imported signature does not bind manifest view {artifact_id}"
                        )
                source_views.append(
                    {
                        "member": manifest_member,
                        "source": manifest_source,
                        "manifest": manifest,
                        "manifest_data": manifest_data,
                        "profile": profile_sha256,
                        "signature_data": signature_bytes,
                    }
                )
            source_by_artifact[artifact_id.hex] = {
                "artifact_id": artifact_id,
                "blob_source": blob_source,
                "blob_sha256": f"sha256:{blob_sha}",
                "blob_size": blob_size,
                "source_views": source_views,
                "explicit_profiles": {
                    profile
                    for view in source_views
                    if (profile := _member_profile_sha256(view["member"])) is not None
                },
                "members": artifact_members,
            }

        signature_verified: dict[tuple[str, str], ArtifactRef] = {}
        if signature_verifier is not None:
            # This whole-set gate consumes the same immutable manifest/signature
            # bytes below and one owned blob snapshot at a time, before ANY intent.
            for source_info in source_by_artifact.values():
                artifact_id = source_info["artifact_id"]
                data = self._read_cas_file_no_follow(source_info["blob_source"], member="blob")
                digest = content_hash(data)
                for source_view in source_info["source_views"]:
                    reference = ArtifactRef(
                        artifact_id=artifact_id,
                        kind=source_view["manifest"].kind,
                        media_type=source_view["manifest"].media_type,
                        manifest_profile_sha256=source_view["profile"],
                    )
                    _validate_read_integrity_with_digest(
                        artifact_id,
                        data=data,
                        manifest=source_view["manifest"],
                        actual_sha256_hex=digest,
                    )
                    signature_data = source_view["signature_data"]
                    if signature_data is None:
                        result = SignatureVerificationResult(
                            status=SignatureVerificationStatus.UNSIGNED,
                            artifact_id=str(artifact_id),
                            message="Required signature is absent",
                        )
                    else:
                        result = signature_verifier.verify(
                            artifact_id,
                            data,
                            source_view["manifest_data"],
                            DetachedSignature.model_validate_json(signature_data),
                        )
                    if result.status != SignatureVerificationStatus.VALID:
                        raise ImportSignatureVerificationError(reference, result)
                    signature_verified[(artifact_id.hex, source_view["profile"])] = reference
                del data
            # Claimed exact no-op views pass the same crypto gate, but do not
            # produce transactions, rewritten signatures or new owner claims.
            if pending_artifact_ids is not None:
                source_by_artifact = {
                    key: value
                    for key, value in source_by_artifact.items()
                    if str(value["artifact_id"]) in pending_artifact_ids
                }
                artifact_ids = tuple(
                    aid for aid in artifact_ids if str(aid) in pending_artifact_ids
                )

        imported_member_count = 0
        published_views: dict[tuple[str, str | None], ArtifactRef] = {}
        manifest_published: dict[tuple[str, str, str, str], ArtifactRef] = {}
        manifest_reused: dict[tuple[str, str, str, str], ArtifactRef] = {}

        def remember_view(entry: dict[str, Any], *, staged_by_intent: bool) -> None:
            reference = ArtifactRef(
                artifact_id=entry["artifact_id"],
                kind=entry["manifest"].kind,
                media_type=entry["manifest"].media_type,
                manifest_profile_sha256=entry["profile"],
            )
            key = (
                reference.artifact_id.hex,
                reference.kind,
                reference.media_type,
                reference.manifest_profile_sha256 or "",
            )
            (manifest_published if staged_by_intent else manifest_reused)[key] = reference

        with self._coordinator.artifact_leases(lock_ids.values(), exclusive=True) as leases:
            tenant_id: str | None = None
            cell_id: str | None = None
            if self._ownership_enforced:
                tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
            owner: _ResolvedOwner | None = (
                {"tenant_id": tenant_id, "cell_id": cell_id}
                if self._ownership_enforced and tenant_id is not None
                else None
            )
            for source_info in source_by_artifact.values():
                for source_view in source_info["source_views"]:
                    self._require_bound_context_for_owner(
                        source_view["manifest"].tenant_context,
                        owner,
                    )
            self._require_import_input_owners(source_by_artifact, owner)

            storage_members: list[_CASStorageMember] = []
            for artifact_id in artifact_ids:
                self._require_unclaimed_target_if_unscoped(artifact_id, operation="import")
                source_info = source_by_artifact[artifact_id.hex]
                blob_path, default_manifest_path = self._paths(artifact_id)
                self._validate_import_destination(blob_path, member=blob_path.name)
                if blob_path.exists():
                    if _file_content_hash(blob_path) != artifact_id.hex:
                        raise ArtifactIntegrityError(
                            f"Existing CAS blob conflicts for {artifact_id}"
                        )
                else:
                    storage_members.append(
                        self._storage_member(
                            blob_path,
                            sha256=source_info["blob_sha256"],
                            byte_size=source_info["blob_size"],
                        )
                    )

                has_claims = (
                    self._ownership_enforced
                    and self._ownership_index.has_any_tenant_claim(artifact_id)
                )
                default_owned = bool(
                    owner is not None
                    and self._ownership_index.is_owned_by(
                        artifact_id,
                        tenant_id=owner["tenant_id"],
                        cell_id=owner["cell_id"],
                    )
                )
                default_existing_profile: str | None = None
                if default_manifest_path.exists():
                    self._validate_import_destination(
                        default_manifest_path,
                        member=default_manifest_path.name,
                    )
                    existing_default = ArtifactManifest.model_validate_json(
                        default_manifest_path.read_bytes()
                    )
                    _validate_manifest_identity(artifact_id, existing_default)
                    default_existing_profile = self._manifests.profile_sha256(existing_default)

                for source_view in source_info["source_views"]:
                    profile_sha256 = source_view["profile"]
                    target_paths = self._import_manifest_destinations(
                        artifact_id,
                        source_view,
                        source_info=source_info,
                        default_manifest_path=default_manifest_path,
                        default_owned=default_owned,
                        has_claims=has_claims,
                        default_existing_profile=default_existing_profile,
                    )

                    for target_path in target_paths:
                        self._validate_import_destination(
                            target_path,
                            member=target_path.relative_to(self.root).as_posix(),
                        )
                        if target_path.exists():
                            target_manifest_bytes = target_path.read_bytes()
                            target_manifest = ArtifactManifest.model_validate_json(
                                target_manifest_bytes
                            )
                            _validate_manifest_identity(artifact_id, target_manifest)
                            if self._manifests.profile_sha256(target_manifest) != profile_sha256:
                                raise ArtifactIntegrityError(
                                    f"Existing manifest profile conflicts for {artifact_id}"
                                )
                        else:
                            target_manifest_bytes = source_view["manifest_data"]
                            storage_members.append(
                                self._storage_member(
                                    target_path,
                                    sha256=hashlib.sha256(target_manifest_bytes).hexdigest(),
                                    byte_size=len(target_manifest_bytes),
                                )
                            )

                        signature_bytes = source_view["signature_data"]
                        if signature_bytes is None:
                            continue
                        signature = DetachedSignature.model_validate_json(signature_bytes)
                        if (
                            signature.statement.manifest_sha256
                            != hashlib.sha256(target_manifest_bytes).hexdigest()
                        ):
                            raise ArtifactIntegrityError(
                                f"Imported signature does not bind selected view {artifact_id}"
                            )
                        selector = (
                            "default" if target_path == default_manifest_path else profile_sha256
                        )
                        signature_path = self._sig_path(
                            artifact_id,
                            None if selector == "default" else profile_sha256,
                        )
                        self._validate_import_destination(
                            signature_path,
                            member=signature_path.relative_to(self.root).as_posix(),
                        )
                        if signature_path.exists():
                            if signature_path.read_bytes() != signature_bytes:
                                raise ArtifactIntegrityError(
                                    f"Existing signature conflicts for {artifact_id}"
                                )
                        else:
                            storage_members.append(
                                self._storage_member(
                                    signature_path,
                                    sha256=hashlib.sha256(signature_bytes).hexdigest(),
                                    byte_size=len(signature_bytes),
                                )
                            )

            self._admit_storage_members(storage_members)

            for artifact_id in artifact_ids:
                self._require_unclaimed_target_if_unscoped(artifact_id, operation="import")
                source_info = source_by_artifact[artifact_id.hex]
                blob_path, default_manifest_path = self._paths(artifact_id)
                self._prepare_import_destination(blob_path, member=blob_path.name)
                if blob_path.exists() and _file_content_hash(blob_path) != artifact_id.hex:
                    raise ArtifactIntegrityError(f"Existing CAS blob conflicts for {artifact_id}")
                blob_needs_stage = not blob_path.exists()

                has_claims = (
                    self._ownership_enforced
                    and self._ownership_index.has_any_tenant_claim(artifact_id)
                )
                default_owned = bool(
                    owner is not None
                    and self._ownership_index.is_owned_by(
                        artifact_id,
                        tenant_id=owner["tenant_id"],
                        cell_id=owner["cell_id"],
                    )
                )
                publication_default_existing_profile: str | None = None
                if default_manifest_path.exists():
                    self._prepare_import_destination(
                        default_manifest_path,
                        member=default_manifest_path.name,
                    )
                    existing_default = ArtifactManifest.model_validate_json(
                        default_manifest_path.read_bytes()
                    )
                    _validate_manifest_identity(artifact_id, existing_default)
                    publication_default_existing_profile = self._manifests.profile_sha256(
                        existing_default
                    )

                desired_views: dict[str, dict[str, Any]] = {}
                desired_signatures: dict[str, dict[str, Any]] = {}
                for source_view in source_info["source_views"]:
                    profile_sha256 = source_view["profile"]
                    view_targets = self._import_manifest_destinations(
                        artifact_id,
                        source_view,
                        source_info=source_info,
                        default_manifest_path=default_manifest_path,
                        default_owned=default_owned,
                        has_claims=has_claims,
                        default_existing_profile=publication_default_existing_profile,
                    )

                    for target_path in view_targets:
                        selector = (
                            "default" if target_path == default_manifest_path else profile_sha256
                        )
                        self._prepare_import_destination(
                            target_path,
                            member=target_path.relative_to(self.root).as_posix(),
                        )
                        source_manifest = source_view["manifest"]
                        source_bytes = source_view["manifest_data"]
                        if target_path.exists():
                            manifest_data = target_path.read_bytes()
                            manifest = ArtifactManifest.model_validate_json(manifest_data)
                            _validate_manifest_identity(artifact_id, manifest)
                            if self._manifests.profile_sha256(manifest) != profile_sha256:
                                raise ArtifactIntegrityError(
                                    f"Existing manifest profile conflicts for {artifact_id}"
                                )
                        else:
                            manifest_data = source_bytes
                            manifest = source_manifest
                        digest = content_hash(manifest_data, prefix=True)
                        entry = {
                            "artifact_id": artifact_id,
                            "selector": selector,
                            "path": target_path,
                            "manifest": manifest,
                            "manifest_data": manifest_data,
                            "profile": profile_sha256,
                            "manifest_sha256": digest,
                            "needs_stage": not target_path.exists(),
                        }
                        previous = desired_views.get(selector)
                        if previous is not None and (
                            previous["manifest_sha256"] != digest or previous["path"] != target_path
                        ):
                            raise ArtifactIntegrityError(
                                f"Conflicting imported manifest views for {artifact_id}"
                            )
                        desired_views[selector] = entry

                        signature_bytes = source_view["signature_data"]
                        if signature_bytes is None:
                            continue
                        if (
                            DetachedSignature.model_validate_json(
                                signature_bytes
                            ).statement.manifest_sha256
                            != hashlib.sha256(manifest_data).hexdigest()
                        ):
                            raise ArtifactIntegrityError(
                                f"Imported signature does not bind selected view {artifact_id}"
                            )
                        signature_path = self._sig_path(
                            artifact_id,
                            None if selector == "default" else profile_sha256,
                        )
                        self._prepare_import_destination(
                            signature_path,
                            member=signature_path.relative_to(self.root).as_posix(),
                        )
                        if (
                            signature_path.exists()
                            and signature_path.read_bytes() != signature_bytes
                        ):
                            raise ArtifactIntegrityError(
                                f"Existing signature conflicts for {artifact_id}"
                            )
                        signature_entry = {
                            "selector": selector,
                            "path": signature_path,
                            "data": signature_bytes,
                            "sha256": content_hash(signature_bytes, prefix=True),
                            "needs_stage": not signature_path.exists(),
                        }
                        existing_signature = desired_signatures.get(selector)
                        if existing_signature is not None and (
                            existing_signature["sha256"] != signature_entry["sha256"]
                        ):
                            raise ArtifactIntegrityError(
                                f"Conflicting imported signatures for {artifact_id}"
                            )
                        desired_signatures[selector] = signature_entry

                if not desired_views:
                    raise ArtifactIntegrityError(
                        f"Import has no destination views for {artifact_id}"
                    )

                current_claims = self._ownership_index._transaction_claims_for(
                    artifact_id,
                    tenant_id=owner["tenant_id"] if owner is not None else None,
                    cell_id=owner["cell_id"] if owner is not None else None,
                    manifest_profile_sha256=next(
                        iter(entry["profile"] for entry in desired_views.values())
                    ),
                )
                default_claim = bool(
                    owner is not None
                    and ("default" in desired_views or current_claims["default_owner"])
                )
                blob_reader_claim = bool(
                    owner is not None and (not default_claim or current_claims["blob_reader"])
                )
                profile_claims = (
                    sorted({entry["profile"] for entry in desired_views.values()})
                    if owner is not None
                    else []
                )
                missing_profile_claims = set()
                for profile in profile_claims:
                    profile_claim = self._ownership_index._transaction_claims_for(
                        artifact_id,
                        tenant_id=owner["tenant_id"] if owner is not None else None,
                        cell_id=owner["cell_id"] if owner is not None else None,
                        manifest_profile_sha256=profile,
                    )
                    if profile not in profile_claim["view_owners"]:
                        missing_profile_claims.add(profile)

                claims = {
                    "default_owner": default_claim,
                    "blob_reader": blob_reader_claim,
                    "view_owners": profile_claims,
                }
                affected_profiles = sorted(
                    profile
                    for profile, entry in (
                        (value["profile"], value) for value in desired_views.values()
                    )
                    if (
                        entry["needs_stage"]
                        or (entry["selector"] != "default" and profile in missing_profile_claims)
                    )
                )
                affected_profiles = list(dict.fromkeys(affected_profiles))
                ambient_affected = bool(
                    blob_needs_stage
                    or desired_views.get("default", {}).get("needs_stage", False)
                    or (default_claim and not current_claims["default_owner"])
                    or (blob_reader_claim and not current_claims["blob_reader"])
                )
                signature_specs = []
                affected_signature_profiles = []
                for selector, entry in sorted(desired_signatures.items()):
                    signature_specs.append(
                        {
                            "selector": selector,
                            "signature_sha256": entry["sha256"],
                            "signature_stage": None,
                        }
                    )
                    if entry["needs_stage"]:
                        affected_signature_profiles.append(selector)

                blob_member_sha = source_info["blob_sha256"]
                default_created_at = next(
                    iter(
                        source_view["manifest"].created_at.isoformat()
                        for source_view in source_info["source_views"]
                    )
                )
                operation_id = uuid.uuid4().hex
                stage_names = {
                    selector: (
                        "manifest-default.stage"
                        if selector == "default"
                        else f"manifest-view-{selector.removeprefix('sha256:')}.stage"
                    )
                    for selector in desired_views
                }
                intent_views = [
                    {
                        "selector": selector,
                        "manifest_profile_sha256": entry["profile"],
                        "manifest_sha256": entry["manifest_sha256"],
                        "manifest_stage": (
                            self._transaction_stage_relative(operation_id, stage_names[selector])
                            if entry["needs_stage"]
                            else None
                        ),
                    }
                    for selector, entry in sorted(desired_views.items())
                ]
                for signature_spec in signature_specs:
                    selector = signature_spec["selector"]
                    if (
                        signature_spec["signature_stage"] is None
                        and desired_signatures[selector]["needs_stage"]
                    ):
                        stage_name = (
                            "signature-default.stage"
                            if selector == "default"
                            else f"signature-view-{selector.removeprefix('sha256:')}.stage"
                        )
                        signature_spec["signature_stage"] = self._transaction_stage_relative(
                            operation_id,
                            stage_name,
                        )
                affected = {
                    "ambient_artifact": ambient_affected,
                    "manifest_profiles": affected_profiles,
                    "signature_profiles": affected_signature_profiles,
                }
                if owner is None and self._ownership_index.has_any_tenant_claim(artifact_id):
                    raise ArtifactOwnershipError(
                        f"Artifact {artifact_id} import requires its current tenant owner"
                    )

                request_intent: dict[str, Any] = {
                    "schema_version": _TRANSACTION_INTENT_SCHEMA_V3,
                    "status": "pending",
                    "mode": "import",
                    "operation_id": operation_id,
                    "artifact_id": str(artifact_id),
                    "owner": owner,
                    "blob_sha256": blob_member_sha,
                    "blob_stage": (
                        self._transaction_stage_relative(operation_id, "blob.stage")
                        if blob_needs_stage
                        else None
                    ),
                    "views": intent_views,
                    "claims": claims,
                    "affected": affected,
                    "manifest_created_at": default_created_at,
                    "signatures": signature_specs,
                    "request_sha256": "",
                }
                prior = self._ownership_index._read_transaction_intent(artifact_id)
                committed_prior = (
                    prior is not None
                    and self._ownership_index._committed_intent_matches_current_state(prior)
                )
                if prior is not None and committed_prior:
                    self._ownership_index.remove_transaction_intent(
                        artifact_id,
                        lease=leases[artifact_id.hex],
                    )
                    self._remove_transaction_stage(prior["operation_id"])
                    prior = None
                if prior is not None:
                    prior_views = {spec["selector"]: spec for spec in prior["views"]}
                    prior_signature_specs = {
                        spec["selector"]: spec for spec in prior.get("signatures", [])
                    }
                    if (
                        prior["mode"] != "import"
                        or prior["owner"] != owner
                        or set(prior_views) != set(desired_views)
                        or set(prior_signature_specs) != set(desired_signatures)
                    ):
                        raise ArtifactTransactionPendingError(artifact_id, surface="artifact")

                    retry_intent = dict(request_intent)
                    retry_intent["claims"] = prior["claims"]
                    retry_intent["affected"] = prior["affected"]
                    retry_intent["blob_stage"] = prior["blob_stage"]
                    retry_intent["views"] = [
                        {
                            "selector": selector,
                            "manifest_profile_sha256": entry["profile"],
                            "manifest_sha256": entry["manifest_sha256"],
                            "manifest_stage": prior_views[selector]["manifest_stage"],
                        }
                        for selector, entry in sorted(desired_views.items())
                    ]
                    retry_intent["signatures"] = [
                        {
                            "selector": selector,
                            "signature_sha256": entry["sha256"],
                            "signature_stage": prior_signature_specs[selector]["signature_stage"],
                        }
                        for selector, entry in sorted(desired_signatures.items())
                    ]
                    retry_intent["request_sha256"] = (
                        self._ownership_index._transaction_request_digest(retry_intent)
                    )
                    if retry_intent["request_sha256"] != prior["request_sha256"]:
                        raise ArtifactTransactionPendingError(artifact_id, surface="artifact")
                    intent = prior
                    operation_id = prior["operation_id"]
                    for selector, spec in prior_views.items():
                        desired = desired_views[selector]
                        if (
                            desired["manifest_sha256"] != spec["manifest_sha256"]
                            or desired["profile"] != spec["manifest_profile_sha256"]
                        ):
                            raise ArtifactTransactionPendingError(
                                artifact_id,
                                surface=f"manifest:{selector}",
                            )
                    for selector, spec in prior_signature_specs.items():
                        if desired_signatures[selector]["sha256"] != spec["signature_sha256"]:
                            raise ArtifactTransactionPendingError(
                                artifact_id,
                                surface=f"signature:{selector}",
                            )
                    signature_specs = list(prior_signature_specs.values())
                else:
                    request_intent["request_sha256"] = (
                        self._ownership_index._transaction_request_digest(request_intent)
                    )
                    intent = request_intent
                    if (
                        intent["blob_stage"] is None
                        and not any(view["manifest_stage"] for view in intent["views"])
                        and not any(
                            signature["signature_stage"] for signature in intent["signatures"]
                        )
                        and not ambient_affected
                        and not affected_profiles
                    ):
                        for selector, entry in desired_views.items():
                            selected_profile = None if selector == "default" else entry["profile"]
                            reference = ArtifactRef(
                                artifact_id=artifact_id,
                                kind=entry["manifest"].kind,
                                media_type=entry["manifest"].media_type,
                                manifest_profile_sha256=selected_profile,
                            )
                            published_views[(str(artifact_id), selected_profile)] = reference
                            remember_view(entry, staged_by_intent=False)
                        continue
                    self._ownership_index.write_transaction_intent(
                        artifact_id,
                        intent,
                        lease=leases[artifact_id.hex],
                    )

                signature_by_selector = {
                    signature["selector"]: signature for signature in intent.get("signatures", [])
                }
                blob_stage = None
                if intent["blob_stage"] is not None:
                    blob_stage = self._stage_import_source(
                        operation_id=operation_id,
                        recorded_path=intent["blob_stage"],
                        source_path=source_info["blob_source"],
                        final_path=blob_path,
                        expected_sha256=intent["blob_sha256"],
                        resume=prior is not None,
                    )
                self._publish_transaction_member(
                    blob_stage,
                    blob_path,
                    expected_sha256=intent["blob_sha256"],
                )
                for selector, entry in sorted(desired_views.items()):
                    spec = next(view for view in intent["views"] if view["selector"] == selector)
                    manifest_stage = None
                    if spec["manifest_stage"] is not None:
                        source_member = entry.get("source_member")
                        if source_member is None:
                            source_member = next(
                                source_view["member"]
                                for source_view in source_info["source_views"]
                                if source_view["profile"] == entry["profile"]
                            )
                        source_manifest_path = staging_root / Path(*source_member.split("/"))
                        manifest_stage = self._stage_import_source(
                            operation_id=operation_id,
                            recorded_path=spec["manifest_stage"],
                            source_path=source_manifest_path,
                            final_path=entry["path"],
                            expected_sha256=spec["manifest_sha256"],
                            resume=prior is not None,
                        )
                    self._publish_transaction_member(
                        manifest_stage,
                        entry["path"],
                        expected_sha256=spec["manifest_sha256"],
                    )
                for selector, spec in sorted(signature_by_selector.items()):
                    entry = desired_signatures[selector]
                    signature_stage = None
                    if spec["signature_stage"] is not None:
                        source_signature = next(
                            source_view
                            for source_view in source_info["source_views"]
                            if source_view["signature_data"] == entry["data"]
                        )
                        source_member = (
                            source_signature["member"].removesuffix(".manifest.json") + ".sig"
                        )
                        signature_source = staging_root / Path(*source_member.split("/"))
                        signature_stage = self._stage_import_source(
                            operation_id=operation_id,
                            recorded_path=spec["signature_stage"],
                            source_path=signature_source,
                            final_path=entry["path"],
                            expected_sha256=spec["signature_sha256"],
                            resume=prior is not None,
                        )
                    self._publish_transaction_member(
                        signature_stage,
                        entry["path"],
                        expected_sha256=spec["signature_sha256"],
                    )

                self._record_transaction_claims(
                    artifact_id,
                    intent,
                    lease=leases[artifact_id.hex],
                )
                if not self._ownership_index._intent_completion_is_recomputed(intent):
                    raise ArtifactIntegrityError(
                        "artifact_import_owner_generation_or_bytes_unverified"
                    )
                committed = dict(intent)
                committed["status"] = "committed"
                self._ownership_index.write_transaction_intent(
                    artifact_id,
                    committed,
                    lease=leases[artifact_id.hex],
                )
                self._ownership_index.remove_transaction_intent(
                    artifact_id,
                    lease=leases[artifact_id.hex],
                )
                self._remove_transaction_stage(operation_id)
                imported_member_count += len(source_info["members"])
                staged_selectors = {
                    spec["selector"]
                    for spec in intent["views"]
                    if spec["manifest_stage"] is not None
                }
                for selector, entry in desired_views.items():
                    selected_profile = None if selector == "default" else entry["profile"]
                    reference = ArtifactRef(
                        artifact_id=artifact_id,
                        kind=entry["manifest"].kind,
                        media_type=entry["manifest"].media_type,
                        manifest_profile_sha256=selected_profile,
                    )
                    published_views[(str(artifact_id), selected_profile)] = reference
                    remember_view(entry, staged_by_intent=selector in staged_selectors)

        for key in manifest_published:
            manifest_reused.pop(key, None)
        return ImportPublication(
            basis=(
                "durable_owner_manifest_stage_intent"
                if imported_member_count
                else "exact_owned_view_admission"
            ),
            imported_member_count=imported_member_count,
            refs=tuple(
                published_views[key]
                for key in sorted(published_views, key=lambda item: (item[0], item[1] or ""))
            ),
            published_refs=tuple(manifest_published[key] for key in sorted(manifest_published)),
            signature_verified_refs=tuple(
                signature_verified[key] for key in sorted(signature_verified)
            ),
            reused_refs=exact_reused_refs
            + tuple(manifest_reused[key] for key in sorted(manifest_reused)),
        )

    @staticmethod
    def _stream_file_digest(path: Path) -> tuple[str, int]:
        """Hash a regular file with bounded memory."""
        digest = hashlib.sha256()
        byte_size = 0
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                byte_size += len(chunk)
        return digest.hexdigest(), byte_size

    def _bulk_inventory_artifact_ids(self) -> tuple[ArtifactID, ...]:
        """Freeze the default-view IDs from one verified owner inventory."""
        snapshot = self.inventory_snapshot()
        if snapshot.verdict != "pass":
            raise ArtifactIntegrityError(
                "bulk_cas_inventory_not_established:"
                f"{snapshot.verdict}:{snapshot.reason or 'no_reason'}"
            )
        artifact_refs = (entry.artifact_ref for entry in snapshot.entries)
        return _canonical_artifact_id_sequence(
            cast("ArtifactID", artifact_ref)
            for artifact_ref in artifact_refs
            if type.__subclasscheck__(ArtifactID, type(artifact_ref))
        )

    def iter_artifact_ids(self) -> list[ArtifactID]:
        """List default-view IDs from one verified, stable CAS inventory."""
        return list(self._bulk_inventory_artifact_ids())

    def _owner_generation_token(self) -> str:
        owner_index = self._ownership_index
        owner_methods = getattr(owner_index, "__dict__", {})
        if (
            type(owner_index) is ArtifactOwnershipIndex
            and type(owner_index).evidence is _DEFAULT_ARTIFACT_OWNERSHIP_EVIDENCE_METHOD
            and type(owner_index)._current_generation_token
            is _DEFAULT_ARTIFACT_OWNERSHIP_TOKEN_METHOD
            and "evidence" not in owner_methods
            and "_current_generation_token" not in owner_methods
        ):
            return owner_index._current_generation_token()

        # Preserve custom owner/test seams. Only the concrete stock index uses
        # the lean token reader; replacements retain the established evidence
        # contract, including its diagnostic history projection.
        evidence = owner_index.evidence()
        generation = evidence.get("ownership_index_generation_sha256")
        if isinstance(generation, str):
            return generation
        payload_sha = str(evidence.get("ownership_index_digest") or "")
        signature_sha = str(evidence.get("ownership_index_signature_digest") or "")
        token = hashlib.sha256(f"{payload_sha}:{signature_sha}".encode()).hexdigest()
        return f"sha256:{token}"

    def _capture_inventory_member_paths(
        self,
        *,
        subject_artifact_id: ArtifactID | None = None,
        stop_probe: Callable[[], None] | None = None,
    ) -> tuple[tuple[str, ...], dict[tuple[str, str], Path]]:
        """Parse canonical member names globally or for one artifact subject."""
        names: set[str] = set()
        if subject_artifact_id is None:
            pending_directories = [self.base]
            while pending_directories:
                _probe_batch_stop(stop_probe)
                parent = pending_directories.pop()
                # Own the scandir loop so cancellation also reaches entry processing;
                # os.walk would consume a complete directory inside its opaque next().
                with os.scandir(parent) as entries:
                    while True:
                        _probe_batch_stop(stop_probe)
                        try:
                            entry = next(entries)
                        except StopIteration:
                            _probe_batch_stop(stop_probe)
                            break
                        _probe_batch_stop(stop_probe)
                        if entry.is_symlink():
                            raise ArtifactIntegrityError("cas_inventory_symlink_member")
                        if entry.is_dir(follow_symlinks=False):
                            pending_directories.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            names.add(Path(entry.path).relative_to(self.base).as_posix())
                        else:
                            raise ArtifactIntegrityError("cas_inventory_nonregular_member")
        else:
            artifact_hex = subject_artifact_id.hex
            shard = self.base / artifact_hex[:2] / artifact_hex[2:4]
            if self._ownership_index._path_has_symlink_component(shard):
                raise ArtifactIntegrityError("cas_inventory_symlink_member")
            current = self.base
            for component in (artifact_hex[:2], artifact_hex[2:4]):
                _probe_batch_stop(stop_probe)
                current = current / component
                try:
                    mode = os.lstat(current).st_mode
                except FileNotFoundError:
                    break
                if not stat.S_ISDIR(mode):
                    raise ArtifactIntegrityError("cas_inventory_nonregular_member")
            else:
                try:
                    with os.scandir(shard) as entries:
                        for entry in entries:
                            _probe_batch_stop(stop_probe)
                            if entry.name != artifact_hex and not entry.name.startswith(
                                artifact_hex + "."
                            ):
                                continue
                            if entry.is_symlink():
                                raise ArtifactIntegrityError("cas_inventory_symlink_member")
                            if not entry.is_file(follow_symlinks=False):
                                raise ArtifactIntegrityError("cas_inventory_nonregular_member")
                            names.add(Path(entry.path).relative_to(self.base).as_posix())
                except FileNotFoundError:
                    # A missing selected shard is a stable empty subject inventory.
                    pass

        members: dict[tuple[str, str], Path] = {}
        member_pattern = re.compile(
            r"^(?P<artifact>[0-9a-f]{64})(?:\.view\.(?P<profile>[0-9a-f]{64}))?"
            r"\.(?P<kind>blob|manifest\.json|sig)$"
        )
        for name in names:
            _probe_batch_stop(stop_probe)
            relative = Path(name)
            if len(relative.parts) != 3:
                raise ArtifactIntegrityError("cas_inventory_member_path_invalid")
            shard_a, shard_b, filename = relative.parts
            match = member_pattern.fullmatch(filename)
            if (
                match is None
                or shard_a != match.group("artifact")[:2]
                or shard_b != match.group("artifact")[2:4]
            ):
                raise ArtifactIntegrityError("cas_inventory_member_name_invalid")
            selector = match.group("profile") or "default"
            kind = match.group("kind")
            key = (match.group("artifact"), f"{selector}:{kind}")
            if key in members:
                raise ArtifactIntegrityError("cas_inventory_duplicate_member")
            members[key] = self.base / relative

        artifacts: set[str] = set()
        manifests: set[str] = set()
        for artifact_hex, member_key in members:
            _probe_batch_stop(stop_probe)
            artifacts.add(artifact_hex)
            if member_key.endswith(":manifest.json"):
                manifests.add(artifact_hex)
        for artifact_hex in artifacts:
            _probe_batch_stop(stop_probe)
            if (artifact_hex, "default:blob") not in members:
                raise ArtifactIntegrityError("cas_inventory_blob_missing")
            if artifact_hex not in manifests:
                raise ArtifactIntegrityError("cas_inventory_manifest_missing")
        for (artifact_hex, member_key), _path in members.items():
            _probe_batch_stop(stop_probe)
            selector, kind = member_key.split(":", 1)
            if kind == "sig" and (artifact_hex, f"{selector}:manifest.json") not in members:
                raise ArtifactIntegrityError("cas_inventory_signature_view_missing")
        _probe_batch_stop(stop_probe)

        return tuple(sorted(names)), members

    def _capture_inventory_ownership(
        self,
        *,
        tenant_id: str | None,
        cell_id: str | None,
        root_exclusive: bool,
    ) -> tuple[Callable[[ArtifactID, str | None], bool], str | None]:
        """Select visibility under the capture's existing lease and owner scope."""
        owner_index = self._ownership_index
        if (
            root_exclusive
            and self._ownership_enforced
            and tenant_id
            and FileSystemCAS.has_stock_component_types(self)
            and owner_index._coordinator is self._coordinator
        ):
            captured = _capture_stock_scoped_manifest_ownership(
                owner_index, tenant_id=tenant_id, cell_id=cell_id
            )
            if captured is not None:
                return captured

        def includes(artifact_id: ArtifactID, profile: str | None) -> bool:
            if not self._ownership_enforced:
                return True
            if tenant_id is None:
                return not owner_index.has_any_tenant_claim(artifact_id)
            if profile is None:
                return owner_index.is_owned_by(artifact_id, tenant_id=tenant_id, cell_id=cell_id)
            return owner_index.is_view_owned_by(
                artifact_id, profile, tenant_id=tenant_id, cell_id=cell_id
            )

        return includes, None

    def _capture_default_inventory_state(
        self,
        *,
        owner_scope: tuple[str | None, str | None],
        stop_probe: Callable[[], None] | None = None,
    ) -> tuple[tuple[str, ...], tuple[ArtifactID, ...], str]:
        """Capture visible default-view identities without reading manifests or blobs."""
        _all_names, members = self._capture_inventory_member_paths(stop_probe=stop_probe)
        default_ids: set[str] = set()
        for artifact_hex, selector_kind in members:
            _probe_batch_stop(stop_probe)
            if (
                selector_kind == "default:blob"
                and (artifact_hex, "default:manifest.json") in members
            ):
                default_ids.add(artifact_hex)
        tenant_id, cell_id = owner_scope
        _probe_batch_stop(stop_probe)
        includes, generation = self._capture_inventory_ownership(
            tenant_id=tenant_id, cell_id=cell_id, root_exclusive=True
        )
        visible_ids: list[ArtifactID] = []
        for artifact_hex in sorted(default_ids):
            _probe_batch_stop(stop_probe)
            artifact_id = ArtifactID.model_validate("sha256:" + artifact_hex)
            if not includes(artifact_id, None):
                continue
            _probe_batch_stop(stop_probe)
            visible_ids.append(artifact_id)
        visible_hex: set[str] = set()
        for artifact_id in visible_ids:
            _probe_batch_stop(stop_probe)
            visible_hex.add(artifact_id.hex)
        selected_names: list[str] = []
        for (artifact_hex, selector_kind), path in members.items():
            _probe_batch_stop(stop_probe)
            if artifact_hex in visible_hex and selector_kind in {
                "default:blob",
                "default:manifest.json",
            }:
                selected_names.append(path.relative_to(self.base).as_posix())
        _probe_batch_stop(stop_probe)
        default_names = tuple(sorted(selected_names))
        if generation is None:
            generation = self._owner_generation_token()
        return default_names, tuple(visible_ids), generation

    @contextmanager
    def _open_inventory_database(
        self,
        *,
        operation: str,
        scratch_directory: Path | None,
        scratch_max_bytes: int | None,
        scratch_slot_id: str | None = None,
        resource_profile: _InventoryResourceProfile | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Open one private, bounded disk index for an inventory operation."""
        if resource_profile is not None:
            if type(resource_profile) is not _InventoryResourceProfile:
                raise ArtifactIntegrityError("cas_inventory_resource_profile_invalid")
            try:
                resource_profile.__post_init__()
            except (TypeError, ValueError) as exc:
                raise ArtifactIntegrityError("cas_inventory_resource_profile_invalid") from exc
        with _inventory_scratch_workspace(scratch_directory, scratch_slot_id) as scratch:
            try:
                free_bytes = shutil.disk_usage(scratch).free
            except OSError as exc:
                raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc
            minimum_free = resource_profile.minimum_free_bytes if resource_profile else 0
            constraints: dict[str, int | None] = {"scratch_free": max(0, free_bytes - minimum_free)}
            if resource_profile is not None:
                constraints["profile"] = resource_profile.max_index_bytes
            decision = _resolve_inventory_byte_limit(
                operation=operation,
                constraints=constraints,
                requested=scratch_max_bytes,
                profile_version=resource_profile.version if resource_profile else "v1",
            )
            if decision.effective is None or decision.effective == 0:
                raise ArtifactIntegrityError("cas_batch_inventory_scratch_exhausted")
            index_path = Path(scratch) / "inventory.sqlite3"
            reservation = (
                _reserved_inventory_index(
                    index_path, size=decision.effective, profile=resource_profile
                )
                if resource_profile is not None
                else nullcontext()
            )
            with reservation:
                try:
                    db = sqlite3.connect(index_path)
                except sqlite3.Error as exc:
                    raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc
                try:
                    db.execute("PRAGMA temp_store=FILE")
                    cache_kib = (
                        resource_profile.sqlite_cache_bytes // 1024 if resource_profile else 1024
                    )
                    db.execute(f"PRAGMA cache_size=-{cache_kib}")
                    db.execute("PRAGMA mmap_size=0")
                    db.execute("PRAGMA journal_mode=OFF")
                    page_size = db.execute("PRAGMA page_size").fetchone()[0]
                    max_pages = decision.effective // page_size
                    if max_pages < 1:
                        raise ArtifactIntegrityError("cas_batch_inventory_scratch_exhausted")
                    admitted_pages = db.execute(f"PRAGMA max_page_count={max_pages}").fetchone()[0]
                    if admitted_pages > max_pages:
                        raise ArtifactIntegrityError("cas_batch_inventory_scratch_exhausted")
                    yield db
                except sqlite3.Error as exc:
                    raise ArtifactIntegrityError("cas_batch_inventory_scratch_unavailable") from exc
                finally:
                    db.set_progress_handler(None, 0)
                    db.close()

    def _authenticated_default_inventory_cursor(
        self,
        *,
        stop_probe: Callable[[], None] | None = None,
        scratch_directory: Path | None = None,
        scratch_max_bytes: int | None = None,
        resource_profile: _InventoryResourceProfile | None = None,
    ) -> Iterator[ArtifactID]:
        """Yield default IDs from the active-scope membership projection.

        A temporary disk index retains canonical member names and the selected
        identities, so the iterator does not copy the complete CAS census into
        Python memory. Each scan still validates the complete member namespace.
        The visible identity sequence is independently recaptured at exhaustion.
        Unrelated tenant claims or signature writes may advance the shared owner
        generation without changing this scope's default membership. The owner
        index itself may still materialize a signed generation in memory.

        Temporary index storage is required. An unavailable or exhausted scratch
        volume fails the inventory rather than establishing a partial result.
        Closing the iterator early removes its private index and never establishes
        exhaustion.
        """
        _probe_batch_stop(stop_probe)
        owner_scope = (
            self._resolve_owner(required=self._ownership_requires_scope)
            if self._ownership_enforced
            else (None, None)
        )
        with self._open_inventory_database(
            operation="cas.batch.inventory",
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            resource_profile=resource_profile,
        ) as db:
            interrupted: list[Exception] = []

            def progress() -> int:
                try:
                    _probe_batch_stop(stop_probe)
                except Exception as exc:
                    interrupted.append(exc)
                    return 1
                return 0

            def capture(reason: str) -> tuple[int, str]:
                db.set_progress_handler(progress, 1_000)
                try:
                    with self._coordinator.root_exclusive():
                        return self._capture_default_inventory_disk(
                            db, owner_scope=owner_scope, stop_probe=stop_probe
                        )
                except sqlite3.Error as exc:
                    if interrupted:
                        raise interrupted[-1] from exc
                    raise ArtifactIntegrityError(reason) from exc
                except (ArtifactIntegrityError, OSError, ValueError, TypeError) as exc:
                    raise ArtifactIntegrityError(reason) from exc
                finally:
                    db.set_progress_handler(None, 0)

            before = capture("cas_batch_inventory_capture_failed")

            processed_hash = hashlib.sha256()
            processed_count = 0
            for (hex_id,) in db.execute("SELECT artifact FROM visible ORDER BY artifact"):
                _probe_batch_stop(stop_probe)
                processed_hash.update(hex_id.encode("ascii") + b"\n")
                processed_count += 1
                yield ArtifactID.model_validate("sha256:" + hex_id)

            after = capture("cas_batch_inventory_recheck_failed")
            _probe_batch_stop(stop_probe)
            processed = (processed_count, processed_hash.hexdigest())
            if before != after or before != processed:
                raise ArtifactIntegrityError("cas_batch_inventory_changed_during_scan")

    def _capture_inventory_names_disk(
        self,
        db: sqlite3.Connection,
        *,
        stop_probe: Callable[[], None] | None,
    ) -> None:
        """Index and validate the complete canonical member namespace under a lease."""
        db.executescript(
            "DROP TABLE IF EXISTS pending_directories;"
            "DROP TABLE IF EXISTS members;"
            "CREATE TABLE pending_directories (path TEXT PRIMARY KEY);"
            "CREATE TABLE members (artifact TEXT, selector TEXT, kind TEXT, "
            "PRIMARY KEY (artifact, selector, kind)) WITHOUT ROWID;"
        )
        db.execute("INSERT INTO pending_directories VALUES ('')")
        member_pattern = re.compile(
            r"^(?P<artifact>[0-9a-f]{64})(?:\.view\.(?P<profile>[0-9a-f]{64}))?"
            r"\.(?P<kind>blob|manifest\.json|sig)$"
        )
        while row := db.execute(
            "SELECT path FROM pending_directories ORDER BY path LIMIT 1"
        ).fetchone():
            _probe_batch_stop(stop_probe)
            relative_parent = Path(row[0])
            db.execute("DELETE FROM pending_directories WHERE path = ?", row)
            with os.scandir(self.base / relative_parent) as entries:
                for entry in entries:
                    _probe_batch_stop(stop_probe)
                    if entry.is_symlink():
                        raise ArtifactIntegrityError("cas_inventory_symlink_member")
                    relative = relative_parent / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        db.execute(
                            "INSERT INTO pending_directories VALUES (?)", (relative.as_posix(),)
                        )
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        raise ArtifactIntegrityError("cas_inventory_nonregular_member")
                    if len(relative.parts) != 3:
                        raise ArtifactIntegrityError("cas_inventory_member_path_invalid")
                    shard_a, shard_b, filename = relative.parts
                    match = member_pattern.fullmatch(filename)
                    if (
                        match is None
                        or shard_a != match.group("artifact")[:2]
                        or shard_b != match.group("artifact")[2:4]
                    ):
                        raise ArtifactIntegrityError("cas_inventory_member_name_invalid")
                    db.execute(
                        "INSERT INTO members VALUES (?, ?, ?)",
                        (
                            match.group("artifact"),
                            match.group("profile") or "default",
                            match.group("kind"),
                        ),
                    )
        _probe_batch_stop(stop_probe)
        missing = db.execute(
            "SELECT artifact, SUM(selector = 'default' AND kind = 'blob') "
            "FROM members GROUP BY artifact HAVING "
            "SUM(selector = 'default' AND kind = 'blob') != 1 "
            "OR SUM(kind = 'manifest.json') = 0 LIMIT 1"
        ).fetchone()
        if missing:
            if missing[1] != 1:
                raise ArtifactIntegrityError("cas_inventory_blob_missing")
            raise ArtifactIntegrityError("cas_inventory_manifest_missing")
        dangling = db.execute(
            "SELECT artifact FROM members AS signature WHERE kind = 'sig' "
            "AND NOT EXISTS (SELECT 1 FROM members AS manifest "
            "WHERE manifest.artifact = signature.artifact "
            "AND manifest.selector = signature.selector AND manifest.kind = 'manifest.json') "
            "LIMIT 1"
        ).fetchone()
        if dangling:
            raise ArtifactIntegrityError("cas_inventory_signature_view_missing")

    def _capture_default_inventory_disk(
        self,
        db: sqlite3.Connection,
        *,
        owner_scope: tuple[str | None, str | None],
        stop_probe: Callable[[], None] | None,
    ) -> tuple[int, str]:
        """Capture and fingerprint the visible default IDs under a root lease.

        The connection is private to one cursor. It records member identities,
        not payloads or manifest contents. Canonical layout makes an artifact ID
        uniquely determine the default blob and manifest member names.
        """
        self._capture_inventory_names_disk(db, stop_probe=stop_probe)
        db.executescript(
            "DROP TABLE IF EXISTS visible;"
            "CREATE TABLE visible (artifact TEXT PRIMARY KEY) WITHOUT ROWID;"
        )
        tenant_id, cell_id = owner_scope
        _probe_batch_stop(stop_probe)
        includes, generation = self._capture_inventory_ownership(
            tenant_id=tenant_id, cell_id=cell_id, root_exclusive=True
        )
        if generation is None:
            _probe_batch_stop(stop_probe)
            self._owner_generation_token()
        digest = hashlib.sha256()
        count = 0
        ids = db.execute(
            "SELECT artifact FROM members WHERE selector = 'default' AND kind = 'manifest.json' "
            "ORDER BY artifact"
        )
        for (hex_id,) in ids:
            _probe_batch_stop(stop_probe)
            artifact_id = ArtifactID.model_validate("sha256:" + hex_id)
            if not includes(artifact_id, None):
                continue
            db.execute("INSERT INTO visible VALUES (?)", (hex_id,))
            digest.update(hex_id.encode("ascii") + b"\n")
            count += 1
        _probe_batch_stop(stop_probe)
        db.commit()
        return count, digest.hexdigest()

    def _capture_verified_inventory_disk(
        self,
        db: sqlite3.Connection,
        *,
        owner_scope: tuple[str | None, str | None],
        save_ids: bool,
        stop_probe: Callable[[], None] | None,
        max_manifest_bytes: int | None,
    ) -> tuple[int, str, int, str, str, int, str]:
        """Capture names, visible view identities, and owner generation under a lease."""
        self._capture_inventory_names_disk(db, stop_probe=stop_probe)
        db.executescript(
            "DROP TABLE IF EXISTS verified_views;"
            "CREATE TABLE verified_views (artifact TEXT, selector TEXT, "
            "manifest_hash TEXT, kind TEXT, media_type TEXT, "
            "PRIMARY KEY (artifact, selector)) WITHOUT ROWID;"
        )
        names_hash = hashlib.sha256()
        names_count = 0
        for artifact, selector, kind in db.execute(
            "SELECT artifact, selector, kind FROM members ORDER BY artifact, selector, kind"
        ):
            _probe_batch_stop(stop_probe)
            names_hash.update(f"{artifact}\0{selector}\0{kind}\n".encode())
            names_count += 1

        tenant_id, cell_id = owner_scope
        _probe_batch_stop(stop_probe)
        includes, generation = self._capture_inventory_ownership(
            tenant_id=tenant_id, cell_id=cell_id, root_exclusive=True
        )
        if generation is None:
            _probe_batch_stop(stop_probe)
            generation = self._owner_generation_token()
        views_hash = hashlib.sha256()
        ids_hash = hashlib.sha256()
        views_count = ids_count = 0
        for hex_id, selector in db.execute(
            "SELECT artifact, selector FROM members WHERE kind = 'manifest.json' "
            "ORDER BY artifact, selector"
        ):
            _probe_batch_stop(stop_probe)
            artifact_id = ArtifactID.model_validate("sha256:" + hex_id)
            profile = None if selector == "default" else "sha256:" + selector
            if not includes(artifact_id, profile):
                continue
            manifest_path = self._manifest_path_for_ref(artifact_id, profile)
            manifest_bytes = (
                manifest_path.read_bytes()
                if max_manifest_bytes is None
                else self._read_cas_file_no_follow(
                    manifest_path,
                    member="manifest",
                    max_bytes=max_manifest_bytes,
                    raise_read_limit=True,
                )
            )
            manifest = ArtifactManifest.model_validate_json(manifest_bytes)
            _validate_manifest_identity(artifact_id, manifest)
            actual_profile = self._manifests.profile_sha256(manifest)
            if profile is not None and actual_profile != profile:
                raise ArtifactIntegrityError("cas_inventory_manifest_profile_mismatch")
            manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
            db.execute(
                "INSERT INTO verified_views VALUES (?, ?, ?, ?, ?)",
                (hex_id, selector, manifest_hash, manifest.kind, manifest.media_type),
            )
            views_hash.update(f"{hex_id}\0{selector}\0{manifest_hash}\0{actual_profile}\n".encode())
            views_count += 1
            if profile is None:
                if save_ids:
                    db.execute("INSERT INTO stable_ids VALUES (?)", (hex_id,))
                ids_hash.update(hex_id.encode("ascii") + b"\n")
                ids_count += 1
        _probe_batch_stop(stop_probe)
        db.commit()
        return (
            names_count,
            names_hash.hexdigest(),
            views_count,
            views_hash.hexdigest(),
            generation,
            ids_count,
            ids_hash.hexdigest(),
        )

    def _can_use_verified_inventory_cursor(self) -> bool:
        """Keep customized legacy inventory dispatch on its existing path."""
        return _has_stock_verified_inventory_cursor(self)

    def _iter_verified_artifact_ids(
        self,
        *,
        stop_probe: Callable[[], None] | None = None,
        scratch_directory: Path | None = None,
        scratch_max_bytes: int | None = None,
        scratch_slot_id: str | None = None,
        max_manifest_bytes: int | None = None,
        resource_profile: _InventoryResourceProfile | None = None,
        expected_snapshot: _InventorySnapshotAnchor | None = None,
        resume_position: _InventoryCursorPosition | None = None,
        on_snapshot: Callable[[_InventorySnapshotAnchor], None] | None = None,
        on_resume_prefix: Callable[[ArtifactID, str], None] | None = None,
        on_checkpoint: Callable[[_InventorySnapshotAnchor, _InventoryCursorPosition], None]
        | None = None,
    ) -> Iterator[ArtifactID]:
        """Yield a fully verified default-ID snapshot without a full Python list.

        No identity is yielded until all visible manifest profiles and their
        blobs have been verified and the complete namespace, visible manifest
        hashes, and signed owner generation have been recaptured. This retains
        the complete-inventory meaning of ``iter_artifact_ids``. Selected files
        still require normal authorization and verification when later read.
        Direct filesystem writes outside the CAS lease protocol are unresolved.

        A checkpoint records only a consumer-asserted prefix. The callback runs
        when the caller requests the next item, after the previous yield. The
        caller must first durably save its own results and bind the checkpoint
        to them. A lost checkpoint can repeat work. On resume the exact source,
        owner scope, contents and previously traversed prefix are recomputed.
        An optional prefix observer receives each verified default manifest kind
        only after the complete saved prefix has independently been checked.
        The observer must stage its own reconciliation until cursor exhaustion.
        The caller must exhaust the cursor before using its results: exhaustion
        rechecks the namespace, visible views, and owner generation for changes.
        Restartable use requires a caller-owned scratch slot ID. The same slot
        reclaims only its own abandoned index before rebuilding under a lock.
        A supplied manifest ceiling bounds each selection and verification read.
        An owner-selected resource profile also bounds manifests, reserves work
        capacity and physically preallocates the entire selected index ceiling.
        Without either, historical unbounded manifest-read behavior remains.
        """
        from ._inventory_resume import _InventoryCursorPosition, _InventorySnapshotAnchor

        _probe_batch_stop(stop_probe)
        if max_manifest_bytes is not None and (
            type(max_manifest_bytes) is not int or max_manifest_bytes < 1
        ):
            raise ArtifactIntegrityError("cas_verified_manifest_limit_invalid")
        if resource_profile is not None:
            if type(resource_profile) is not _InventoryResourceProfile:
                raise ArtifactIntegrityError("cas_inventory_resource_profile_invalid")
            try:
                resource_profile.__post_init__()
                manifest_decision = _resolve_inventory_byte_limit(
                    operation="cas.verified.inventory.manifest",
                    constraints={"profile": resource_profile.max_manifest_bytes},
                    requested=max_manifest_bytes,
                    profile_version=resource_profile.version,
                )
            except (TypeError, ValueError) as exc:
                raise ArtifactIntegrityError("cas_inventory_resource_profile_invalid") from exc
            if manifest_decision.effective is None or manifest_decision.effective < 1:
                raise ArtifactIntegrityError("cas_verified_manifest_limit_invalid")
            max_manifest_bytes = manifest_decision.effective
        try:
            if expected_snapshot is not None:
                if type(expected_snapshot) is not _InventorySnapshotAnchor:
                    raise TypeError("inventory_snapshot_anchor_type_invalid")
                expected_snapshot = _InventorySnapshotAnchor.model_validate(
                    expected_snapshot.model_dump()
                )
            if resume_position is not None:
                if type(resume_position) is not _InventoryCursorPosition:
                    raise TypeError("inventory_resume_position_type_invalid")
                resume_position = _InventoryCursorPosition.model_validate(
                    resume_position.model_dump()
                )
                if expected_snapshot is None:
                    raise ValueError("inventory_resume_snapshot_missing")
                if resume_position.snapshot_sha256 != expected_snapshot.digest():
                    raise ValueError("inventory_resume_snapshot_mismatch")
            elif on_resume_prefix is not None:
                raise ValueError("inventory_resume_position_missing")
            if scratch_slot_id is not None and (
                type(scratch_slot_id) is not str or not scratch_slot_id
            ):
                raise ValueError("inventory_resume_scratch_slot_invalid")
            if (
                expected_snapshot is not None
                or on_snapshot is not None
                or on_checkpoint is not None
            ) and scratch_slot_id is None:
                raise ValueError("inventory_resume_scratch_slot_missing")
        except (TypeError, ValueError) as exc:
            raise ArtifactIntegrityError("cas_verified_resume_binding_invalid") from exc
        try:
            owner_scope = (
                self._resolve_owner(required=self._ownership_requires_scope)
                if self._ownership_enforced
                else (None, None)
            )
            root_before = None
            if (
                expected_snapshot is not None
                or on_snapshot is not None
                or on_checkpoint is not None
            ):
                root_before = os.stat(self.root, follow_symlinks=False)
                if not stat.S_ISDIR(root_before.st_mode):
                    raise OSError("cas_root_not_directory")
            scratch_base = (
                Path(
                    scratch_directory if scratch_directory is not None else tempfile.gettempdir()
                ).resolve(strict=True)
                if scratch_slot_id is not None
                else None
            )
        except (OSError, ValueError, TypeError) as exc:
            raise ArtifactIntegrityError("bulk_cas_inventory_not_established") from exc
        with self._open_inventory_database(
            operation="cas.verified.inventory",
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            scratch_slot_id=scratch_slot_id,
            resource_profile=resource_profile,
        ) as db:
            interrupted: list[Exception] = []

            def progress() -> int:
                try:
                    _probe_batch_stop(stop_probe)
                except Exception as exc:
                    interrupted.append(exc)
                    return 1
                return 0

            def capture(save_ids: bool) -> tuple[int, str, int, str, str, int, str]:
                db.set_progress_handler(progress, 1_000)
                try:
                    with self._coordinator.root_exclusive():
                        return self._capture_verified_inventory_disk(
                            db,
                            owner_scope=owner_scope,
                            save_ids=save_ids,
                            stop_probe=stop_probe,
                            max_manifest_bytes=max_manifest_bytes,
                        )
                except sqlite3.Error as exc:
                    if interrupted:
                        raise interrupted[-1] from exc
                    raise ArtifactIntegrityError("bulk_cas_inventory_not_established") from exc
                except (OSError, ValueError, TypeError) as exc:
                    raise ArtifactIntegrityError("bulk_cas_inventory_not_established") from exc
                finally:
                    db.set_progress_handler(None, 0)

            try:
                db.execute("CREATE TABLE stable_ids (artifact TEXT PRIMARY KEY) WITHOUT ROWID")
            except sqlite3.Error as exc:
                raise ArtifactIntegrityError("bulk_cas_inventory_not_established") from exc
            before = capture(True)
            for hex_id, selector, manifest_hash, kind, media_type in db.execute(
                "SELECT artifact, selector, manifest_hash, kind, media_type "
                "FROM verified_views ORDER BY artifact, selector"
            ):
                _probe_batch_stop(stop_probe)
                artifact_id = ArtifactID.model_validate("sha256:" + hex_id)
                ref: ArtifactID | ArtifactRef = artifact_id
                if selector != "default":
                    ref = ArtifactRef(
                        artifact_id=artifact_id,
                        kind=kind,
                        media_type=media_type,
                        manifest_profile_sha256="sha256:" + selector,
                    )
                options: dict[str, Any] = (
                    {}
                    if max_manifest_bytes is None
                    else {
                        "max_manifest_bytes": max_manifest_bytes,
                        "expected_manifest_sha256": manifest_hash,
                    }
                )
                try:
                    with self.open_member(ref, "blob", **options) as blob_stream:
                        while blob_stream.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                            _probe_batch_stop(stop_probe)
                    if blob_stream.receipt.sha256 != hex_id:
                        raise ArtifactIntegrityError("cas_inventory_blob_verification_mismatch")
                    with self.open_member(ref, "manifest", **options) as manifest_stream:
                        while manifest_stream.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                            _probe_batch_stop(stop_probe)
                    if manifest_stream.receipt.sha256 != manifest_hash:
                        raise ArtifactIntegrityError("cas_inventory_manifest_changed_during_scan")
                except ArtifactIntegrityError:
                    raise
                except (OSError, RuntimeError, ValueError, TypeError) as exc:
                    raise ArtifactIntegrityError("bulk_cas_inventory_not_established") from exc

            after = capture(False)
            _probe_batch_stop(stop_probe)
            if before != after:
                raise ArtifactIntegrityError("cas_verified_inventory_changed_during_scan")
            snapshot = None
            if root_before is not None:
                if scratch_base is None or scratch_slot_id is None:
                    raise ArtifactIntegrityError("cas_verified_resume_scratch_slot_missing")
                try:
                    root_after = os.stat(self.root, follow_symlinks=False)
                except OSError as exc:
                    raise ArtifactIntegrityError("cas_verified_inventory_root_changed") from exc
                if not stat.S_ISDIR(root_after.st_mode) or (
                    root_before.st_dev,
                    root_before.st_ino,
                ) != (root_after.st_dev, root_after.st_ino):
                    raise ArtifactIntegrityError("cas_verified_inventory_root_changed")
                snapshot = _InventorySnapshotAnchor(
                    store_path=str(self.root),
                    store_device=root_after.st_dev,
                    store_inode=root_after.st_ino,
                    tenant_id=owner_scope[0],
                    cell_id=owner_scope[1],
                    scratch_base=str(scratch_base),
                    scratch_slot_sha256=hashlib.sha256(scratch_slot_id.encode("utf-8")).hexdigest(),
                    captured_at=(
                        expected_snapshot.captured_at
                        if expected_snapshot is not None
                        else datetime.now(UTC)
                    ),
                    namespace_count=before[0],
                    namespace_sha256=before[1],
                    views_count=before[2],
                    views_sha256=before[3],
                    owner_generation=before[4],
                    default_count=before[5],
                    default_sha256=before[6],
                )
                if expected_snapshot is not None and snapshot != expected_snapshot:
                    raise ArtifactIntegrityError("cas_verified_resume_snapshot_changed")
            if resume_position is not None and resume_position.processed_count > before[5]:
                raise ArtifactIntegrityError("cas_verified_resume_prefix_invalid")
            if resume_position is not None:
                prefix_hash = hashlib.sha256()
                prefix_count = 0
                last_prefix = None
                for (hex_id,) in db.execute(
                    "SELECT artifact FROM stable_ids ORDER BY artifact LIMIT ?",
                    (resume_position.processed_count,),
                ):
                    _probe_batch_stop(stop_probe)
                    prefix_hash.update(hex_id.encode("ascii") + b"\n")
                    prefix_count += 1
                    last_prefix = "sha256:" + hex_id
                if (
                    prefix_count != resume_position.processed_count
                    or last_prefix != resume_position.last_artifact_id
                    or prefix_hash.hexdigest() != resume_position.prefix_sha256
                ):
                    raise ArtifactIntegrityError("cas_verified_resume_prefix_invalid")
            if on_snapshot is not None:
                if snapshot is None:
                    raise ArtifactIntegrityError("cas_verified_resume_snapshot_missing")
                try:
                    on_snapshot(snapshot)
                except Exception as exc:
                    raise ArtifactIntegrityError("cas_verified_snapshot_consumer_failed") from exc
            processed_hash = hashlib.sha256()
            processed_count = 0
            for (hex_id,) in db.execute("SELECT artifact FROM stable_ids ORDER BY artifact"):
                _probe_batch_stop(stop_probe)
                processed_hash.update(hex_id.encode("ascii") + b"\n")
                processed_count += 1
                artifact_id = ArtifactID.model_validate("sha256:" + hex_id)
                if (
                    resume_position is not None
                    and processed_count <= resume_position.processed_count
                ):
                    if on_resume_prefix is not None:
                        row = db.execute(
                            "SELECT kind FROM verified_views WHERE artifact = ? "
                            "AND selector = 'default'",
                            (hex_id,),
                        ).fetchone()
                        if row is None:
                            raise ArtifactIntegrityError("cas_verified_inventory_index_changed")
                        try:
                            on_resume_prefix(artifact_id, row[0])
                        except Exception as exc:
                            raise ArtifactIntegrityError(
                                "cas_verified_resume_consumer_failed"
                            ) from exc
                    continue
                yield artifact_id
                if on_checkpoint is not None:
                    if snapshot is None:
                        raise ArtifactIntegrityError("cas_verified_resume_snapshot_missing")
                    position = _InventoryCursorPosition(
                        snapshot_sha256=snapshot.digest(),
                        processed_count=processed_count,
                        last_artifact_id=str(artifact_id),
                        prefix_sha256=processed_hash.hexdigest(),
                    )
                    try:
                        on_checkpoint(snapshot, position)
                    except Exception as exc:
                        raise ArtifactIntegrityError(
                            "cas_verified_checkpoint_consumer_failed"
                        ) from exc
            if (processed_count, processed_hash.hexdigest()) != before[-2:]:
                raise ArtifactIntegrityError("cas_verified_inventory_index_changed")
            completed = capture(False)
            _probe_batch_stop(stop_probe)
            if before != completed:
                raise ArtifactIntegrityError("cas_verified_inventory_changed_during_iteration")
            if root_before is not None:
                try:
                    root_finished = os.stat(self.root, follow_symlinks=False)
                except OSError as exc:
                    raise ArtifactIntegrityError("cas_verified_inventory_root_changed") from exc
                if not stat.S_ISDIR(root_finished.st_mode) or (
                    root_before.st_dev,
                    root_before.st_ino,
                ) != (root_finished.st_dev, root_finished.st_ino):
                    raise ArtifactIntegrityError("cas_verified_inventory_root_changed")

    def _capture_inventory_membership(
        self,
        *,
        artifact_id: ArtifactID | None = None,
        subject_only: bool = False,
    ) -> tuple[
        tuple[str, ...],
        tuple[tuple[ArtifactID, str | None, Path, ArtifactManifest, bytes], ...],
        str,
    ]:
        """Capture member names, manifest views, and owner generation under a lease."""
        if subject_only:
            names, members = self._capture_inventory_member_paths(subject_artifact_id=artifact_id)
        else:
            names, members = self._capture_inventory_member_paths()

        visible_views: list[tuple[ArtifactID, str | None, Path, ArtifactManifest, bytes]] = []
        tenant_id: str | None = None
        cell_id: str | None = None
        if self._ownership_enforced:
            tenant_id, cell_id = self._resolve_owner(required=self._ownership_requires_scope)
        includes, generation = self._capture_inventory_ownership(
            tenant_id=tenant_id, cell_id=cell_id, root_exclusive=not subject_only
        )

        selected_artifact_id = artifact_id
        for (artifact_hex, selector_kind), manifest_path in sorted(members.items()):
            if selected_artifact_id is not None and artifact_hex != selected_artifact_id.hex:
                continue
            selector, kind = selector_kind.split(":", 1)
            if kind != "manifest.json":
                continue
            member_artifact_id = ArtifactID.model_validate("sha256:" + artifact_hex)
            profile_sha256 = None if selector == "default" else f"sha256:{selector}"
            if not includes(member_artifact_id, profile_sha256):
                continue
            manifest_bytes = manifest_path.read_bytes()
            manifest = ArtifactManifest.model_validate_json(manifest_bytes)
            _validate_manifest_identity(member_artifact_id, manifest)
            actual_profile = self._manifests.profile_sha256(manifest)
            if profile_sha256 is not None and actual_profile != profile_sha256:
                raise ArtifactIntegrityError("cas_inventory_manifest_profile_mismatch")
            visible_views.append(
                (
                    member_artifact_id,
                    profile_sha256,
                    manifest_path,
                    manifest,
                    manifest_bytes,
                )
            )

        if generation is None:
            generation = self._owner_generation_token()
        return names, tuple(visible_views), generation

    def inventory_snapshot(
        self,
        artifact_id: ArtifactID | str | None = None,
    ) -> CASInventorySnapshot:
        """Verify the complete root inventory, optionally reading one subject's payloads.

        Even when ``artifact_id`` is supplied, the complete canonical CAS name set
        and shared owner generation are captured and rechecked.
        """
        return self._inventory_snapshot(artifact_id, subject_only=False)

    def artifact_inventory_snapshot(self, artifact_id: ArtifactID | str) -> CASInventorySnapshot:
        """Verify all currently visible views for one artifact subject.

        The scan reads only the subject's canonical shard and same-ID members,
        while retaining before/after name and signed owner-generation cuts. It
        verifies every visible manifest and blob for the subject.
        """
        if not (
            type.__subclasscheck__(ArtifactID, type(artifact_id))
            or type.__subclasscheck__(str, type(artifact_id))
        ):
            raise TypeError("artifact inventory requires an artifact ID")
        selected_artifact_id, _, _ = _artifact_reference(artifact_id)
        if (
            type(self) is not FileSystemCAS
            and type(self).inventory_snapshot is not FileSystemCAS.inventory_snapshot
        ):
            return self.inventory_snapshot(artifact_id=selected_artifact_id)
        return self._inventory_snapshot(selected_artifact_id, subject_only=True)

    def _inventory_snapshot(
        self,
        artifact_id: ArtifactID | str | None,
        *,
        subject_only: bool,
    ) -> CASInventorySnapshot:
        selected_artifact_id = (
            None if artifact_id is None else ArtifactID.model_validate(artifact_id)
        )
        inputs = (
            (
                "canonical CAS same-ID member names in the selected shard for "
                f"{selected_artifact_id}"
                if subject_only
                else "canonical CAS root member names"
            ),
            (
                "all visible manifest bytes and profiles"
                if selected_artifact_id is None
                else f"visible manifest bytes and profiles for {selected_artifact_id}"
            ),
            (
                "all visible blobs streamed under artifact read leases"
                if selected_artifact_id is None
                else f"visible blob {selected_artifact_id} streamed under artifact read leases"
            ),
            "signed ownership-index generation",
        )
        unresolved = (
            "detached signature contents",
            "direct filesystem writers outside the CAS lease protocol",
            "other tenant views hidden by the active tenant scope",
            *(
                ("all artifact IDs and shards outside the selected subject",)
                if subject_only
                else ()
            ),
        )

        def capture() -> tuple[
            tuple[str, ...],
            tuple[tuple[ArtifactID, str | None, Path, ArtifactManifest, bytes], ...],
            str,
        ]:
            if subject_only and selected_artifact_id is not None:
                with self._coordinator.artifact_lease(
                    selected_artifact_id,
                    exclusive=False,
                    create_lock_files=not self._read_only,
                ):
                    return self._capture_inventory_membership(
                        artifact_id=selected_artifact_id, subject_only=True
                    )
            with self._coordinator.root_exclusive():
                return self._capture_inventory_membership(artifact_id=selected_artifact_id)

        try:
            names_before, views, generation_before = capture()
        except ArtifactIntegrityError as exc:
            return CASInventorySnapshot(
                verdict="fail",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=None,
                entries=(),
                reason=str(exc),
            )
        except (OSError, ValueError, TypeError) as exc:
            return CASInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=None,
                entries=(),
                reason=f"inventory_capture_unavailable:{type(exc).__name__}",
            )

        entries: list[CASInventoryEntry] = []
        try:
            for (
                artifact_id,
                profile_sha256,
                _manifest_path,
                manifest,
                manifest_bytes,
            ) in views:
                ref: ArtifactID | ArtifactRef = artifact_id
                if profile_sha256 is not None:
                    ref = ArtifactRef(
                        artifact_id=artifact_id,
                        kind=manifest.kind,
                        media_type=manifest.media_type,
                        manifest_profile_sha256=profile_sha256,
                    )
                with self.open_member(ref, "blob") as blob_stream:
                    while blob_stream.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                        pass
                blob_receipt = blob_stream.receipt
                with self.open_member(ref, "manifest") as manifest_stream:
                    while manifest_stream.read(_VerifiedCASMemberStream._CHUNK_SIZE):
                        pass
                manifest_receipt = manifest_stream.receipt
                if manifest_receipt.sha256 != hashlib.sha256(manifest_bytes).hexdigest():
                    raise ArtifactIntegrityError("cas_inventory_manifest_changed_during_scan")
                entries.append(
                    CASInventoryEntry(
                        artifact_ref=ref,
                        manifest=manifest,
                        blob_sha256="sha256:" + blob_receipt.sha256,
                        blob_byte_size=blob_receipt.byte_size,
                        manifest_sha256="sha256:" + manifest_receipt.sha256,
                        manifest_byte_size=manifest_receipt.byte_size,
                    )
                )
        except ArtifactIntegrityError as exc:
            return CASInventorySnapshot(
                verdict="fail",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_before,
                entries=tuple(entries),
                reason=str(exc),
            )
        except (OSError, ValueError, TypeError, ArtifactOwnershipError) as exc:
            return CASInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_before,
                entries=tuple(entries),
                reason=f"inventory_verify_unavailable:{type(exc).__name__}",
            )

        try:
            names_after, _views_after, generation_after = capture()
        except ArtifactIntegrityError as exc:
            return CASInventorySnapshot(
                verdict="fail",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_before,
                entries=tuple(entries),
                reason=str(exc),
            )
        except (OSError, ValueError, TypeError) as exc:
            return CASInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_before,
                entries=tuple(entries),
                reason=f"inventory_recheck_unavailable:{type(exc).__name__}",
            )
        if names_before != names_after or generation_before != generation_after:
            return CASInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_after,
                entries=tuple(entries),
                reason="inventory_changed_during_scan",
            )
        return CASInventorySnapshot(
            verdict="pass",
            inputs=inputs,
            unresolved_by_construction=unresolved,
            owner_generation_sha256=generation_after,
            entries=tuple(entries),
        )

    def manifest_inventory_snapshot(self, *, kind: str) -> CASManifestInventorySnapshot:
        """Select every visible manifest of one kind from a stable CAS metadata view.

        This method validates complete CAS member names and all visible manifest
        profiles before returning the requested kind. It does not open or verify
        any payload blob. Consumers must still resolve each selected manifest
        profile and verify selected payload bytes through their normal typed read
        before using an entry for reconciliation or admission.
        """
        inputs = (
            "complete canonical CAS root member names",
            "all active-scope manifest bytes, identities, and profiles",
            "signed ownership-index generation",
            f"all visible manifests with exact kind {kind!r}",
        )
        unresolved = (
            "all payload blob bytes and digests; selected payloads require consumer verification",
            "detached signature contents",
            "other tenant views hidden by the active tenant scope",
            "direct filesystem writers outside the CAS lease protocol",
        )
        if type(kind) is not str or not kind:
            return CASManifestInventorySnapshot(
                verdict="fail",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=None,
                entries=(),
                reason="cas_manifest_inventory_kind_invalid",
            )

        def capture() -> tuple[
            tuple[str, ...],
            tuple[tuple[ArtifactID, str | None, Path, ArtifactManifest, bytes], ...],
            str,
            tuple[tuple[str, str | None, str, str], ...],
        ]:
            with self._coordinator.root_exclusive():
                names, views, generation = self._capture_inventory_membership()
            signature = tuple(
                sorted(
                    (
                        (
                            artifact_id.hex,
                            selector,
                            hashlib.sha256(manifest_bytes).hexdigest(),
                            self._manifests.profile_sha256(manifest),
                        )
                        for artifact_id, selector, _path, manifest, manifest_bytes in views
                    ),
                    key=lambda row: (row[0], row[1] or "", row[2], row[3]),
                )
            )
            return names, views, generation, signature

        try:
            names_before, views_before, generation_before, signature_before = capture()
        except (ArtifactIntegrityError, ValidationError) as exc:
            return CASManifestInventorySnapshot(
                verdict="fail",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=None,
                entries=(),
                reason=(
                    str(exc)
                    if isinstance(exc, ArtifactIntegrityError)
                    else "cas_inventory_manifest_invalid"
                ),
            )
        except (OSError, ValueError, TypeError, ArtifactOwnershipError) as exc:
            return CASManifestInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=None,
                entries=(),
                reason=f"manifest_inventory_capture_unavailable:{type(exc).__name__}",
            )

        entries: list[CASManifestInventoryEntry] = []
        for (
            artifact_id,
            selector,
            _manifest_path,
            manifest,
            manifest_bytes,
        ) in views_before:
            if manifest.kind != kind:
                continue
            profile_sha256 = self._manifests.profile_sha256(manifest)
            artifact_ref: ArtifactID | ArtifactRef = artifact_id
            if selector is not None:
                artifact_ref = ArtifactRef(
                    artifact_id=artifact_id,
                    kind=manifest.kind,
                    media_type=manifest.media_type,
                    manifest_profile_sha256=selector,
                )
            entries.append(
                CASManifestInventoryEntry(
                    artifact_ref=artifact_ref,
                    manifest=manifest,
                    manifest_profile_sha256=profile_sha256,
                    manifest_sha256="sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
                    manifest_byte_size=len(manifest_bytes),
                )
            )

        try:
            names_after, _views_after, generation_after, signature_after = capture()
        except (ArtifactIntegrityError, ValidationError) as exc:
            return CASManifestInventorySnapshot(
                verdict="fail",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_before,
                entries=tuple(entries),
                reason=(
                    str(exc)
                    if isinstance(exc, ArtifactIntegrityError)
                    else "cas_inventory_manifest_invalid"
                ),
            )
        except (OSError, ValueError, TypeError, ArtifactOwnershipError) as exc:
            return CASManifestInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_before,
                entries=tuple(entries),
                reason=f"manifest_inventory_recheck_unavailable:{type(exc).__name__}",
            )
        if (
            names_before != names_after
            or generation_before != generation_after
            or signature_before != signature_after
        ):
            return CASManifestInventorySnapshot(
                verdict="UNRUN",
                inputs=inputs,
                unresolved_by_construction=unresolved,
                owner_generation_sha256=generation_after,
                entries=tuple(entries),
                reason="manifest_inventory_changed_during_scan",
            )
        return CASManifestInventorySnapshot(
            verdict="pass",
            inputs=inputs,
            unresolved_by_construction=unresolved,
            owner_generation_sha256=generation_after,
            entries=tuple(entries),
        )

    def _iter_artifact_ids_lazy(
        self,
        *,
        stop_probe: Callable[[], None] | None = None,
        scratch_directory: Path | None = None,
        scratch_max_bytes: int | None = None,
    ) -> Iterator[ArtifactID]:
        """Yield authenticated default IDs through the bounded batch cursor."""
        yield from self._authenticated_default_inventory_cursor(
            stop_probe=stop_probe,
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
        )

    def export_subgraph(
        self,
        artifact_ids: Iterable[ArtifactID | ArtifactRef | str],
        target: Path,
        *,
        compress: bool = True,
        include_manifests: bool = True,
        max_retained_generations: int = DEFAULT_MAX_RETAINED_GENERATIONS,
        max_retained_bytes: int = DEFAULT_MAX_RETAINED_BYTES,
    ) -> ExportReport:
        """Export a CAS subgraph to a tarball or directory using the stable CAS layout."""

        def admitted_requests() -> Iterator[ArtifactID | ArtifactRef | str]:
            for artifact_id in artifact_ids:
                aid, profile_sha256, _ref = _artifact_reference(artifact_id)
                if profile_sha256 is None:
                    self._require_artifact_owner(aid, operation="export")
                else:
                    self._require_blob_owner(aid, operation="export")
                    self._require_manifest_view_owner(
                        aid,
                        profile_sha256,
                        operation="export_manifest",
                    )
                yield artifact_id

        def member_name(request: ArtifactID | ArtifactRef, member: str) -> str:
            aid, profile_sha256, _ref = _artifact_reference(request)
            return self._member_name(aid, _artifact_member_kind(member), profile_sha256)

        @contextmanager
        def open_member_for_export(
            request: ArtifactID | ArtifactRef,
            member: str,
        ) -> Iterator[CASMemberStream]:
            with self.open_member(request, _artifact_member_kind(member)) as stream:
                yield stream

        return _export_subgraph(
            open_member=open_member_for_export,
            member_name=member_name,
            artifact_ids=admitted_requests(),
            target=target,
            compress=compress,
            include_manifests=include_manifests,
            max_retained_generations=max_retained_generations,
            max_retained_bytes=max_retained_bytes,
        )

    def import_subgraph(
        self,
        source: Path,
        *,
        verify_integrity: bool = False,
        signature_verifier: Ed25519Verifier | None = None,
    ) -> ImportReport:
        """Import a CAS export from a directory/tarball and optionally re-verify integrity."""
        if signature_verifier is not None and type(signature_verifier) is not Ed25519Verifier:
            raise TypeError("signature_verifier must be a configured Ed25519Verifier")
        return _import_subgraph(
            root=self.root,
            verify_artifact=self._verify_staged_artifact,
            publish_staged=(
                self._publish_staged_import
                if signature_verifier is None
                else lambda stage, members, refs: self._publish_staged_import(
                    stage, members, refs, signature_verifier=signature_verifier
                )
            ),
            admit_members=self._admit_import_members,
            source=source,
            verify_integrity=verify_integrity,
            signature_verification_requested=signature_verifier is not None,
        )

    @staticmethod
    def _normalize_archive_path(path: Path) -> Path:
        return _normalize_archive_path(path)

    @staticmethod
    def _safe_member_path(name: str) -> object:
        return _safe_member_path(name)

    @staticmethod
    def _artifact_id_from_member(path: str) -> ArtifactID | None:
        return _artifact_id_from_member(path)

    def _read_only_member_present(self, path: Path, *, member: str) -> bool:
        """Classify one CAS member without following links or hiding status errors."""
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactReadOnlyUnavailableError("cas_member_outside_root") from exc
        if not relative.parts:
            raise ArtifactReadOnlyUnavailableError("cas_member_path_invalid")

        current = self.root
        for index, component in enumerate(relative.parts):
            current = current / component
            try:
                member_stat = os.lstat(current)
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise ArtifactReadOnlyUnavailableError(f"cas_{member}_status_unavailable") from exc
            if stat.S_ISLNK(member_stat.st_mode):
                raise ArtifactIntegrityError(f"CAS {member} path crosses a symlink")
            if index < len(relative.parts) - 1:
                if not stat.S_ISDIR(member_stat.st_mode):
                    raise ArtifactIntegrityError(f"CAS {member} parent is not a directory")
            elif not stat.S_ISREG(member_stat.st_mode):
                raise ArtifactIntegrityError(f"CAS {member} member is not a regular file")
        return True

    def _read_cas_file_no_follow(
        self,
        path: Path,
        *,
        member: str,
        max_bytes: int | None = None,
        raise_read_limit: bool = False,
        _read_attempt: _ArtifactStoreReadAttempt | None = None,
        _usage_field: str | None = None,
        _usage_stage: str = "bounded_manifest_transfer",
    ) -> bytes:
        """Read one regular CAS member through a no-follow file descriptor."""
        descriptor = -1
        stream: BinaryIO | None = None
        data: bytes | None = None
        read_attempted = False
        transfer_prefix = _usage_stage.removesuffix("_transfer")
        phase = f"{transfer_prefix}_open_status"

        def _known_bounded_transfer_count() -> int | None:
            if type(data) is bytes:
                return len(data)
            return 0 if not read_attempted else None

        def _retain_bounded_transfer_count(error: Exception) -> None:
            if max_bytes is None:
                return
            count = _known_bounded_transfer_count()
            if count is None:
                return
            with suppress(TypeError):
                vars(error)["bytes_read"] = count

        try:
            if self._ownership_index._path_has_symlink_component(path):
                raise ArtifactIntegrityError(f"CAS {member} path crosses a symlink")
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            phase = f"{transfer_prefix}_preflight"
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ArtifactIntegrityError(f"CAS {member} member is not a regular file")
            if max_bytes is not None and before.st_size > max_bytes:
                if raise_read_limit:
                    raise ArtifactReadBoundsError(
                        member=member,
                        observed_bytes=before.st_size,
                        max_bytes=max_bytes,
                        bytes_read=0,
                    )
                raise ArtifactIntegrityError(f"CAS {member} member exceeds its size bound")
            stream = os.fdopen(descriptor, "rb")
            descriptor = -1
            try:
                phase = _usage_stage
                read_attempted = True
                if _read_attempt is not None and _usage_field is not None:
                    _read_attempt.begin(_usage_field, stage=_usage_stage)
                data = stream.read(-1 if max_bytes is None else max_bytes + 1)
                if _read_attempt is not None and _usage_field is not None:
                    _read_attempt.complete(_usage_field, len(data), stage=_usage_stage)
                phase = f"{transfer_prefix}_postread_validation"
                after = os.fstat(stream.fileno())
            except BaseException:
                stream_to_close = stream
                stream = None
                if stream_to_close is not None:
                    try:
                        stream_to_close.close()
                    except BaseException as close_error:
                        if _read_attempt is not None:
                            _read_attempt.cleanup_failed(
                                close_error,
                                stage=f"{transfer_prefix}_close",
                                primary_failure=True,
                            )
                raise
            else:
                stream_to_close = stream
                if stream_to_close is None:
                    raise RuntimeError("cas_manifest_stream_missing_after_open") from None
                stream = None
                try:
                    stream_to_close.close()
                except BaseException as close_error:
                    if _read_attempt is not None:
                        _read_attempt.cleanup_failed(
                            close_error,
                            stage=f"{transfer_prefix}_close",
                            primary_failure=False,
                        )
                    phase = f"{transfer_prefix}_close"
                    raise
            if max_bytes is not None and len(data) > max_bytes and raise_read_limit:
                raise ArtifactReadBoundsError(
                    member=member,
                    observed_bytes=len(data),
                    max_bytes=max_bytes,
                    bytes_read=len(data),
                )
            if (
                len(data) != before.st_size
                or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns
                or after.st_ctime_ns != before.st_ctime_ns
            ):
                raise ArtifactIntegrityError(f"CAS {member} member changed while reading")
            return data
        except FileNotFoundError as exc:
            _retain_bounded_transfer_count(exc)
            if _read_attempt is not None:
                _read_attempt.failed(stage=phase)
            raise
        except ArtifactIntegrityError as exc:
            _retain_bounded_transfer_count(exc)
            if _read_attempt is not None:
                _read_attempt.failed(stage=phase)
            raise
        except OSError as exc:
            _retain_bounded_transfer_count(exc)
            if _read_attempt is not None:
                _read_attempt.failed(stage=phase)
            if self._read_only:
                unavailable = ArtifactReadOnlyUnavailableError(f"cas_{member}_read_unavailable")
                _retain_bounded_transfer_count(unavailable)
                raise unavailable from exc
            raise
        except Exception as exc:
            _retain_bounded_transfer_count(exc)
            if _read_attempt is not None:
                _read_attempt.failed(stage=phase)
            raise
        finally:
            if stream is not None:
                try:
                    stream.close()
                except BaseException as close_error:
                    if _read_attempt is not None:
                        _read_attempt.cleanup_failed(
                            close_error,
                            stage=f"{transfer_prefix}_close",
                            primary_failure=True,
                        )
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except BaseException as exc:
                    if _read_attempt is not None:
                        _read_attempt.cleanup_failed(
                            exc,
                            stage=f"{transfer_prefix}_close",
                            primary_failure=True,
                        )

    def _load_signature_for_snapshot(
        self,
        artifact_ref: ArtifactID | ArtifactRef,
        snapshot: _VerifiedArtifactSnapshot,
    ) -> DetachedSignature | None:
        """Read a signature bound to the exact already-verified selected snapshot."""
        aid, profile_sha256, ref = _artifact_reference(artifact_ref)
        self._ownership_index.require_no_pending_transaction(
            aid,
            manifest_profile_sha256=profile_sha256,
            signature_profile=profile_sha256 or "default",
        )
        signature_path = self._sig_path(aid, profile_sha256)
        try:
            signature_bytes = self._read_cas_file_no_follow(
                signature_path,
                member="signature",
                max_bytes=1024 * 1024,
            )
        except FileNotFoundError:
            if not isinstance(ref, ArtifactRef) or profile_sha256 is None:
                return None
            capture = _PUBLIC_READ_CAPTURE.get()
            replay = _GOVERNED_PUBLIC_READ.get()
            if (capture is not None and capture.store_token is self._public_read_store_token) or (
                replay is not None and replay.store_token is self._public_read_store_token
            ):
                return None
            default_snapshot = self._load_verified_snapshot(aid)
            if default_snapshot.manifest_bytes != snapshot.manifest_bytes:
                return None
            return self._load_signature_for_snapshot(aid, default_snapshot)
        signature = DetachedSignature.model_validate_json(signature_bytes)
        if (
            signature.artifact_id != str(aid)
            or signature.statement.blob_sha256 != aid.hex
            or signature.statement.manifest_sha256
            != hashlib.sha256(snapshot.manifest_bytes).hexdigest()
        ):
            raise ArtifactIntegrityError(f"Signature binding mismatch for {aid}")
        return signature

    def _read_verified_blob(
        self,
        artifact_id: ArtifactID,
        blob_path: Path,
        *,
        manifest_ref: ArtifactRef | None = None,
        selected_view_owner_prechecked: bool = False,
    ) -> bytes:
        if self._read_only:
            data = self._read_cas_file_no_follow(blob_path, member="blob")
            manifest = self.get_manifest(manifest_ref or artifact_id)
            try:
                _validate_read_integrity_with_digest(
                    artifact_id,
                    data=data,
                    manifest=manifest,
                    actual_sha256_hex=content_hash(data),
                )
            except ArtifactIntegrityError as exc:
                self._record_integrity_failure(reason=type(exc).__name__)
                raise
            return data
        if selected_view_owner_prechecked:
            return self._read_selected_blob_after_owner_admission(
                artifact_id,
                blob_path,
                manifest_ref=manifest_ref,
            )
        return _read_verified_blob(
            artifact_id,
            blob_path,
            load_manifest=lambda selected_id: self.get_manifest(manifest_ref or selected_id),
            record_integrity_failure=self._record_integrity_failure,
        )

    def _read_selected_blob_after_owner_admission(
        self,
        artifact_id: ArtifactID,
        blob_path: Path,
        *,
        manifest_ref: ArtifactRef | None,
    ) -> bytes:
        """Read one exact selected view under its existing artifact lease."""
        data, _, _ = self._read_selected_members_after_owner_admission(
            artifact_id, blob_path, manifest_ref=manifest_ref
        )
        return data

    def _read_selected_members_after_owner_admission(
        self,
        artifact_id: ArtifactID,
        blob_path: Path,
        *,
        manifest_ref: ArtifactRef | None,
    ) -> tuple[bytes, bytes, ArtifactManifest]:
        """Read and bind the selected blob to the exact typed manifest bytes."""
        selector: ArtifactID | ArtifactRef = manifest_ref or artifact_id
        aid, profile_sha256, ref = _artifact_reference(selector)
        if profile_sha256 is None:
            raise RuntimeError("selected_view_owner_admission_requires_exact_profile")

        data = self._read_cas_file_no_follow(blob_path, member="blob")
        manifest_bytes = self._read_cas_file_no_follow(
            self._manifest_path_for_ref(aid, profile_sha256),
            member="manifest",
        )
        manifest = ArtifactManifest.model_validate_json(manifest_bytes)
        manifest = self._validate_selected_manifest(aid, profile_sha256, ref, manifest)
        try:
            _validate_read_integrity_with_digest(
                aid,
                data=data,
                manifest=manifest,
                actual_sha256_hex=content_hash(data),
            )
        except ArtifactIntegrityError as exc:
            self._record_integrity_failure(reason=type(exc).__name__)
            raise
        return data, manifest_bytes, manifest

    @_transactional_read()
    def _load_verified_snapshot(
        self,
        artifact_id: ArtifactID | ArtifactRef,
    ) -> _VerifiedArtifactSnapshot:
        """Load one owned, integrity-checked bytes/manifest snapshot."""
        aid, profile_sha256, ref = _artifact_reference(artifact_id)
        self._require_blob_owner(aid, operation="verify", ref=ref)
        if profile_sha256 is None:
            self._require_default_manifest_access(aid, operation="verify_manifest", ref=ref)
        else:
            self._require_manifest_view_owner(
                aid,
                profile_sha256,
                operation="verify_manifest",
                ref=ref,
            )
        blob, _default_manifest = self._paths(aid)
        manifest_path = self._manifest_path_for_ref(aid, profile_sha256)
        manifest_bytes = self._read_cas_file_no_follow(
            manifest_path,
            member="manifest",
        )
        data = self._read_cas_file_no_follow(blob, member="blob")
        manifest = ArtifactManifest.model_validate_json(manifest_bytes)
        if profile_sha256 is not None and (
            self._manifests.profile_sha256(manifest) != profile_sha256
        ):
            raise ArtifactIntegrityError(f"Selected manifest profile mismatch for {aid}")
        if ref is not None and (ref.kind != manifest.kind or ref.media_type != manifest.media_type):
            raise ArtifactIntegrityError(
                f"Artifact reference type does not match selected manifest for {aid}"
            )
        actual_sha256_hex = content_hash(data)
        try:
            _validate_read_integrity_with_digest(
                aid,
                data=data,
                manifest=manifest,
                actual_sha256_hex=actual_sha256_hex,
            )
        except ArtifactIntegrityError as exc:
            self._record_integrity_failure(reason=type(exc).__name__)
            raise
        return _VerifiedArtifactSnapshot(
            data=data,
            manifest_bytes=manifest_bytes,
            actual_sha256_hex=actual_sha256_hex,
            byte_size=len(data),
        )


_FILESYSTEM_CAS_OWNER_TYPE = FileSystemCAS
_FILESYSTEM_CAS_STOCK_PUT_JSON_METHOD = type.__getattribute__(FileSystemCAS, "__dict__")["put_json"]
_FILESYSTEM_CAS_STOCK_WRITE_CHAIN = tuple(
    (name, type.__getattribute__(FileSystemCAS, "__dict__")[name])
    for name in ("put_bytes", "_put_blob_and_manifest_once")
)
_FILESYSTEM_CAS_SELECTED_JSON_READERS = tuple(
    (name, vars(FileSystemCAS)[name])
    for name in (
        "get_bytes",
        "get_manifest",
        "get_raw_manifest_bytes",
        "_read_raw_manifest_bytes",
        "_require_blob_and_selected_view_owner",
        "_require_manifest_view_owner",
        "_read_verified_blob",
        "_read_selected_blob_after_owner_admission",
        "_resolve_owner",
    )
)
_STOCK_MANIFEST_READ = _ManifestLifecycle.read
_STOCK_MANIFEST_PROFILE = vars(_ManifestLifecycle)["profile_sha256"]
_STOCK_PUBLIC_CENSUS_METHODS = tuple(
    (name, vars(FileSystemCAS)[name])
    for name in (
        "apply_if_unprotected_artifact",
        "_apply_if_unprotected_artifact_with_declared_destination",
        "has_stock_component_types",
        "_resolve_owner",
        "_require_blob_owner",
        "_require_manifest_view_owner",
        "_require_default_manifest_access",
        "_require_current_public_read_if_active",
        "_require_unclaimed_without_owner",
        "_require_governed_public_read",
        "_read_cas_file_no_follow",
    )
)
_STOCK_PUBLIC_CENSUS_OWNERSHIP_METHODS = tuple(
    (name, vars(ArtifactOwnershipIndex)[name])
    for name in (
        "require_no_pending_transaction",
        "require_blob_reader",
        "require_view_owner",
        "require_owner",
        "_path_has_symlink_component",
    )
)
_STOCK_PUBLIC_CENSUS_COORDINATOR_METHODS = tuple(
    (name, vars(_RootTransactionCoordinator)[name])
    for name in (
        "artifact_lease",
        "artifact_leases",
        "_declared_artifact_lease_pair",
        "_lock_file",
        "_stripe",
    )
)
_STOCK_INVENTORY_SCRATCH = _inventory_scratch_workspace
_STOCK_INVENTORY_RESERVATION = _reserved_inventory_index
_STOCK_INVENTORY_MEMBER_STREAM = _VerifiedCASMemberStream
_STOCK_INVENTORY_MEMBER_STREAM_METHODS = tuple(
    (name, vars(_VerifiedCASMemberStream)[name])
    for name in ("__init__", "read", "finish", "_read_raw", "_record", "receipt", "_CHUNK_SIZE")
)
_STOCK_COMPLETE_INVENTORY_LAYOUT = tuple(
    (name, vars(_CASPathLayout)[name]) for name in ("paths", "view_manifest_path", "_profile_hex")
)
_STOCK_COMPLETE_INVENTORY_METHODS = tuple(
    (name, vars(FileSystemCAS)[name])
    for name in (
        "has_stock_component_types",
        "iter_artifact_ids",
        "_bulk_inventory_artifact_ids",
        "inventory_snapshot",
        "_inventory_snapshot",
        "_capture_inventory_membership",
        "_capture_inventory_member_paths",
        "_resolve_owner",
        "_capture_inventory_ownership",
        "_owner_generation_token",
        "open_member",
        "verify",
        "get_manifest",
        "_manifest_path_for_ref",
        "_read_cas_file_no_follow",
        "_member_path",
        "_paths",
        "_can_use_verified_inventory_cursor",
        "_iter_verified_artifact_ids",
        "_open_inventory_database",
        "_capture_inventory_names_disk",
        "_capture_verified_inventory_disk",
    )
)


def _has_stock_public_census(store: FileSystemCAS) -> bool:
    """Reject replacement of the census, selected-owner, or lease boundaries."""
    if (
        type(store) is not FileSystemCAS
        or FileSystemCAS.__getattribute__ is not object.__getattribute__
        or "__getattr__" in vars(FileSystemCAS)
        or type(store._ownership_index) is not ArtifactOwnershipIndex
        or type(store._coordinator) is not _RootTransactionCoordinator
        or not _has_stock_selected_blob_view_readers(store._ownership_index)
        or _ManifestLifecycle.__getattribute__ is not object.__getattribute__
        or "__getattr__" in vars(_ManifestLifecycle)
        or "profile_sha256" in vars(store._manifests)
        or vars(_ManifestLifecycle).get("profile_sha256") is not _STOCK_MANIFEST_PROFILE
    ):
        return False
    for instance, cls, methods in (
        (store, FileSystemCAS, _STOCK_PUBLIC_CENSUS_METHODS),
        (store._ownership_index, ArtifactOwnershipIndex, _STOCK_PUBLIC_CENSUS_OWNERSHIP_METHODS),
        (store._coordinator, _RootTransactionCoordinator, _STOCK_PUBLIC_CENSUS_COORDINATOR_METHODS),
    ):
        if any(
            name in vars(instance) or vars(cls).get(name) is not original
            for name, original in methods
        ):
            return False
    return True


def _has_stock_verified_inventory_cursor(store: FileSystemCAS) -> bool:
    """Preserve legacy dispatch when either inventory path is customized."""
    if (
        type(store) is not FileSystemCAS
        or FileSystemCAS.__getattribute__ is not object.__getattribute__
        or "__getattr__" in vars(FileSystemCAS)
    ):
        return False
    instance_members = vars(store)
    class_members = vars(FileSystemCAS)
    if any(
        name in instance_members or class_members.get(name) is not original
        for name, original in _STOCK_COMPLETE_INVENTORY_METHODS
    ):
        return False
    return (
        FileSystemCAS.has_stock_component_types(store)
        and _inventory_scratch_workspace is _STOCK_INVENTORY_SCRATCH
        and _inventory_scratch_module._inventory_scratch_workspace is _STOCK_INVENTORY_SCRATCH
        and _reserved_inventory_index is _STOCK_INVENTORY_RESERVATION
        and _inventory_scratch_module._reserved_inventory_index is _STOCK_INVENTORY_RESERVATION
        and _VerifiedCASMemberStream is _STOCK_INVENTORY_MEMBER_STREAM
        and _VerifiedCASMemberStream.__getattribute__ is object.__getattribute__
        and "__getattr__" not in vars(_VerifiedCASMemberStream)
        and all(
            vars(_VerifiedCASMemberStream).get(name) is original
            for name, original in _STOCK_INVENTORY_MEMBER_STREAM_METHODS
        )
        and store.root == store._layout.root
        and store.base == store._layout.base
        and all(
            name not in vars(store._layout) and vars(_CASPathLayout).get(name) is original
            for name, original in _STOCK_COMPLETE_INVENTORY_LAYOUT
        )
        and "profile_sha256" not in vars(store._manifests)
        and vars(_ManifestLifecycle).get("profile_sha256") is _STOCK_MANIFEST_PROFILE
    )


def _has_stock_selected_json_readers(store: FileSystemCAS) -> bool:
    """Preserve the scalar read path when an owner overrides its dispatch."""
    class_members = vars(FileSystemCAS)
    if (
        FileSystemCAS.__getattribute__ is not object.__getattribute__
        or "__getattr__" in class_members
        or _ManifestLifecycle.__getattribute__ is not object.__getattribute__
        or "__getattr__" in vars(_ManifestLifecycle)
        or _ManifestLifecycle.read is not _STOCK_MANIFEST_READ
        or "read" in vars(store._manifests)
    ):
        return False
    instance_members = vars(store)
    return all(
        name not in instance_members and class_members.get(name) is original
        for name, original in _FILESYSTEM_CAS_SELECTED_JSON_READERS
    )


class ReadOnlyFileSystemCAS(ArtifactReader):
    """Expose a FileSystemCAS read path without exposing its writer interface."""

    __slots__ = ("__store",)

    def __init__(self, store: FileSystemCAS, *, _token: object) -> None:
        if _token is not _READ_ONLY_READER_TOKEN or not store._read_only:
            raise TypeError("read_only_filesystem_cas_must_use_existing_root_opener")
        self.__store = store

    def has_scoped_read_owner(self, *, tenant_id: str, cell_id: str | None) -> bool:
        """Check that this read-only facade carries stock scope enforcement."""
        if type(self) is not ReadOnlyFileSystemCAS:
            return False
        return FileSystemCAS.has_scoped_read_owner(
            self.__store, tenant_id=tenant_id, cell_id=cell_id
        )

    def can_read_manifest_view(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str | None = None,
        *,
        tenant_id: str,
        cell_id: str | None,
    ) -> bool:
        """Check exact ownership claims without opening a manifest member."""
        return self.__store.can_read_manifest_view(
            artifact_id,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

    def has(self, artifact_id: ArtifactID | ArtifactRef | str) -> bool:
        """Return whether the selected content-bound artifact view exists."""
        return self.__store.has(artifact_id)

    def get_bytes(self, artifact_id: ArtifactID | ArtifactRef | str) -> bytes:
        """Read bytes after existing owner, transaction, and integrity checks."""
        return self.__store.get_bytes(artifact_id)

    def open_member(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        member: ArtifactMemberKind,
        *,
        max_manifest_bytes: int | None = None,
        expected_manifest_sha256: str | None = None,
        max_member_bytes: int | None = None,
    ) -> AbstractContextManager[_VerifiedCASMemberStream]:
        """Stream one exact selected member through the existing owner-verified CAS path."""
        return self.__store.open_member(
            artifact_id,
            member,
            max_manifest_bytes=max_manifest_bytes,
            expected_manifest_sha256=expected_manifest_sha256,
            max_member_bytes=max_member_bytes,
        )

    def open_member_bounded(
        self,
        artifact_id: ArtifactRef,
        member: Literal["blob"],
        *,
        max_manifest_bytes: int,
        expected_manifest_sha256: str,
        max_member_bytes: int,
    ) -> _BoundedMemberOpenAttempt:
        """Open a bounded blob through the read-only owner facade."""
        return self.__store.open_member_bounded(
            artifact_id,
            member,
            max_manifest_bytes=max_manifest_bytes,
            expected_manifest_sha256=expected_manifest_sha256,
            max_member_bytes=max_member_bytes,
        )

    def get_manifest(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
    ) -> ArtifactManifest:
        """Read and validate the selected typed manifest view."""
        return self.__store.get_manifest(artifact_id)

    def get_manifest_by_profile(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
    ) -> ArtifactManifest:
        """Resolve one exact selected manifest through the guarded store."""
        return self.__store.get_manifest_by_profile(artifact_id, manifest_profile_sha256)

    def get_raw_manifest_bytes(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        """Read exact selected sidecar bytes through the guarded store."""
        return self.__store.get_raw_manifest_bytes(
            artifact_id,
            manifest_profile_sha256=manifest_profile_sha256,
        )

    def get_raw_manifest_bytes_bounded(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        max_manifest_bytes: int,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        """Read bounded default or exact manifest bytes through the owner facade."""
        return self.__store.get_raw_manifest_bytes_bounded(
            artifact_id,
            max_manifest_bytes=max_manifest_bytes,
            manifest_profile_sha256=manifest_profile_sha256,
        )

    def get_raw_manifest_bytes_bounded_for_input(
        self,
        input_ref: InputRef,
        *,
        max_manifest_bytes: int,
    ) -> bytes:
        """Read exact bounded manifest bytes selected by one explicit input edge."""
        return self.__store.get_raw_manifest_bytes_bounded_for_input(
            input_ref,
            max_manifest_bytes=max_manifest_bytes,
        )

    def read_raw_manifest_bytes_bounded(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        max_manifest_bytes: int,
        manifest_profile_sha256: str | None = None,
    ) -> ArtifactBoundedManifestRead:
        """Read default or exact manifest bytes and owner usage through the facade."""
        return self.__store.read_raw_manifest_bytes_bounded(
            artifact_id,
            max_manifest_bytes=max_manifest_bytes,
            manifest_profile_sha256=manifest_profile_sha256,
        )

    def read_raw_manifest_bytes_bounded_for_input(
        self,
        input_ref: InputRef,
        *,
        max_manifest_bytes: int,
    ) -> ArtifactBoundedManifestRead:
        """Read an input-selected manifest with owner usage through the facade."""
        return self.__store.read_raw_manifest_bytes_bounded_for_input(
            input_ref,
            max_manifest_bytes=max_manifest_bytes,
        )

    def verify(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
    ) -> VerificationReport:
        """Verify the selected artifact view without exposing write operations."""
        return self.__store.verify(artifact_id)

    def verify_signature(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        verifier: Ed25519Verifier,
        *,
        strict_identity: bool | None = None,
    ) -> SignatureVerificationResult:
        """Verify an exact signed view through the existing read-only guarded owner."""
        return self.__store.verify_signature(artifact_id, verifier, strict_identity=strict_identity)
