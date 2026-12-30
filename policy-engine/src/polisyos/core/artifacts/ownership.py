"""Tenant ownership index for shared immutable CAS artifacts."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import threading
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from polisyos.core.canon.canon_json import CanonSpec, to_canonical_bytes

from ._atomic_write import (
    AtomicFileDurabilityError,
    AtomicFileWriter,
    ensure_directory_durable,
    fsync_directory,
)
from .ids import ArtifactID

OWNERSHIP_INDEX_SCHEMA_VERSION = "policyos.artifact_ownership_index.v3"
OWNERSHIP_SIGNATURE_SCHEMA_VERSION = "policyos.artifact_ownership_index_signature.v3"
OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION = "policyos.artifact_ownership_index_pointer.v1"
OWNERSHIP_INDEX_GENERATION_SCHEMA_VERSION = "policyos.artifact_ownership_index_generation.v1"
OWNERSHIP_EVIDENCE_SCHEMA_VERSION_V3 = "policyos.artifact_ownership_evidence.v3"
OWNERSHIP_INDEX_FORMAT_POINTER_GENERATION_V1 = "pointer_generation_v1"
_OWNERSHIP_INDEX_SCHEMA_VERSION_V1 = "policyos.artifact_ownership_index.v1"
_OWNERSHIP_SIGNATURE_SCHEMA_VERSION_V1 = "policyos.artifact_ownership_index_signature.v1"
_OWNERSHIP_INDEX_SCHEMA_VERSION_V2 = "policyos.artifact_ownership_index.v2"
_OWNERSHIP_SIGNATURE_SCHEMA_VERSION_V2 = "policyos.artifact_ownership_index_signature.v2"
_PUBLIC_READ_CLOSURE_SCHEMA_VERSION = "policyos.governed_public_read_closure.v1"
_PUBLIC_READ_OPERATIONS = frozenset(
    {
        "get_bytes",
        "get_manifest",
        "get_manifest_bytes",
        "get_signature_bytes",
        "verify",
        "_load_verified_snapshot",
        "_verify_signature_under_transaction_lease",
    }
)
_PUBLIC_RECORD_ID = re.compile(r"^gpr_[A-Za-z0-9_-]{32}$")
OWNERSHIP_MODE_SHARED_CAS = "shared_immutable_cas"
_FileIdentity = tuple[int, ...] | None
_HEX_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_TRANSACTION_INTENT_SCHEMA_V1 = "policyos.artifact_ownership_transaction_intent.v1"
_TRANSACTION_INTENT_SCHEMA = "policyos.artifact_ownership_transaction_intent.v2"
_TRANSACTION_INTENT_SCHEMA_V3 = "policyos.artifact_ownership_transaction_intent.v3"
_TRANSACTION_INTENT_FIELDS_V1 = frozenset(
    {
        "schema_version",
        "status",
        "mode",
        "operation_id",
        "artifact_id",
        "owner",
        "blob_sha256",
        "blob_stage",
        "views",
        "claims",
        "affected",
        "request_sha256",
    }
)
_TRANSACTION_INTENT_FIELDS = _TRANSACTION_INTENT_FIELDS_V1 | {"manifest_created_at"}
_TRANSACTION_INTENT_FIELDS_V3 = _TRANSACTION_INTENT_FIELDS | {"signatures"}


class _DuplicateJSONKeyError(ValueError):
    """Raised when an ownership index document contains ambiguous JSON keys."""


@dataclass(frozen=True)
class _OwnershipSnapshot:
    """One validated ownership view and the exact bytes needed to migrate it."""

    payload: dict[str, Any]
    signature: dict[str, Any] | None
    source_format: str
    persisted: bool
    legacy_index_bytes: bytes | None = None
    legacy_signature_bytes: bytes | None = None
    generation_sha256: str | None = None
    generation_path: Path | None = None
    pointer_sha256: str | None = None
    payload_sha256: str | None = None
    signature_sha256: str | None = None


@dataclass(frozen=True)
class _CachedOwnershipSnapshot:
    """Deeply immutable validated projection keyed by exact active contents."""

    key: tuple[str, str, str]
    payload: Mapping[str, Any]
    signature: Mapping[str, Any] | None
    source_format: str
    persisted: bool
    legacy_index_bytes: bytes | None
    legacy_signature_bytes: bytes | None
    generation_sha256: str | None
    generation_path: Path | None
    pointer_sha256: str | None
    payload_sha256: str | None
    signature_sha256: str | None


def _freeze_json(value: object) -> object:
    """Build a detached immutable tree from JSON-shaped validated data."""
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _thaw_json(value: object) -> object:
    """Return a detached mutable JSON-shaped tree from an immutable cache value."""
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


def _cache_ownership_snapshot(
    key: tuple[str, str, str],
    snapshot: _OwnershipSnapshot,
) -> _CachedOwnershipSnapshot:
    """Freeze an independently owned projection of one validated generation."""
    payload = _freeze_json(snapshot.payload)
    signature = _freeze_json(snapshot.signature) if snapshot.signature is not None else None
    if not isinstance(payload, Mapping) or (
        signature is not None and not isinstance(signature, Mapping)
    ):
        raise ValueError("ownership_index_generation_invalid")
    return _CachedOwnershipSnapshot(
        key=key,
        payload=cast("Mapping[str, Any]", payload),
        signature=(cast("Mapping[str, Any]", signature) if signature is not None else None),
        source_format=snapshot.source_format,
        persisted=snapshot.persisted,
        legacy_index_bytes=snapshot.legacy_index_bytes,
        legacy_signature_bytes=snapshot.legacy_signature_bytes,
        generation_sha256=snapshot.generation_sha256,
        generation_path=snapshot.generation_path,
        pointer_sha256=snapshot.pointer_sha256,
        payload_sha256=snapshot.payload_sha256,
        signature_sha256=snapshot.signature_sha256,
    )


def _detached_ownership_snapshot(
    cached: _CachedOwnershipSnapshot,
) -> _OwnershipSnapshot:
    """Give a caller fresh mutable containers without exposing cache storage."""
    payload = _thaw_json(cached.payload)
    signature = _thaw_json(cached.signature) if cached.signature is not None else None
    if not isinstance(payload, dict) or (signature is not None and not isinstance(signature, dict)):
        raise ValueError("ownership_index_generation_invalid")
    return _OwnershipSnapshot(
        payload=payload,
        signature=signature,
        source_format=cached.source_format,
        persisted=cached.persisted,
        legacy_index_bytes=cached.legacy_index_bytes,
        legacy_signature_bytes=cached.legacy_signature_bytes,
        generation_sha256=cached.generation_sha256,
        generation_path=cached.generation_path,
        pointer_sha256=cached.pointer_sha256,
        payload_sha256=cached.payload_sha256,
        signature_sha256=cached.signature_sha256,
    )


class OwnershipIndexPublicationIndeterminateError(RuntimeError):
    """A pointer was replaced but its durable directory sync was not confirmed."""

    def __init__(self, generation_sha256: str, observed_generation_sha256: str | None) -> None:
        super().__init__("ownership_index_publication_indeterminate")
        self.generation_sha256 = generation_sha256
        self.observed_generation_sha256 = observed_generation_sha256


class ArtifactOwnershipError(PermissionError):
    """Raised when a tenant attempts to access an artifact it does not own."""


class ArtifactUnavailableError(ArtifactOwnershipError):
    """An ownership or selected-view operation cannot currently be established."""


class ArtifactReadOnlyUnavailableError(ArtifactUnavailableError):
    """Raised when a read-only CAS cannot use its already-existing filesystem state."""

    code = "artifact_read_only_unavailable"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"{self.code}: {reason}")


class ArtifactTransactionPendingError(ArtifactUnavailableError):
    """A requested artifact surface has an unresolved publication transaction."""

    code = "artifact_transaction_pending"

    def __init__(self, artifact_id: ArtifactID, *, surface: str) -> None:
        self.artifact_id = artifact_id
        self.surface = surface
        super().__init__(
            f"artifact_transaction_pending: {artifact_id} publication surface {surface} "
            "has not been reconciled with the current owner generation"
        )


class ArtifactPublicReadClosureUnavailableError(ArtifactUnavailableError):
    """An owner-scoped public read lacks a current exact closure."""

    code = "public_read_closure_not_established"

    def __init__(self, record_id: str, *, operation: str) -> None:
        self.record_id = record_id
        self.operation = operation
        super().__init__(self.code)


def raise_artifact_read_access_error(exc: BaseException) -> None:
    """Preserve an actual access error through an owner wrapper's cause chain.

    Typed unavailability is not itself an ownership denial. An explicit nested
    denial remains a denial, and a filesystem permission error remains distinct
    from typed ownership for the caller. No identity is inferred from text.
    """
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, PermissionError) and not isinstance(
            current, ArtifactUnavailableError
        ):
            raise current
        if current.__cause__ is not None:
            pending.append(current.__cause__)


@dataclass(frozen=True)
class _ArtifactTransactionLease:
    """Opaque proof that one root/artifact transaction boundary is held."""

    coordinator: _RootTransactionCoordinator
    artifact_hex: str
    exclusive: bool
    nonce: object


class _WriterPreferringRWLock:
    """Small writer-preferring gate for root-wide snapshots and ordinary operations."""

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer_active = False
        self._waiting_writers = 0

    @contextmanager
    def shared(self) -> Iterator[None]:
        with self._condition:
            while self._writer_active or self._waiting_writers:
                self._condition.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._condition:
                self._readers -= 1
                if self._readers == 0:
                    self._condition.notify_all()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        with self._condition:
            self._waiting_writers += 1
            try:
                while self._writer_active or self._readers:
                    self._condition.wait()
                self._writer_active = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._condition:
                self._writer_active = False
                self._condition.notify_all()


class _RootTransactionCoordinator:
    """Coordinate bounded in-process and cross-process CAS lock stripes per root."""

    STRIPE_COUNT = 64

    def __init__(self, root: Path, *, initialize: bool = True) -> None:
        self.root = root
        self.transaction_root = root / "artifacts" / "ownership" / "transactions"
        self.lock_directory = self.transaction_root / "locks"
        self.root_lock_path = self.transaction_root / "root.lock"
        self._initialization_lock = threading.Lock()
        self._initialized = False
        self._root_gate = _WriterPreferringRWLock()
        self._artifact_locks = tuple(threading.RLock() for _ in range(self.STRIPE_COUNT))
        self._active = threading.local()
        self._stage_recovery_lock = threading.Lock()
        self._stage_recovery_complete = False
        if initialize:
            self.initialize()

    def initialize(self) -> None:
        """Create the durable lock root for a writer, once per shared coordinator."""
        with self._initialization_lock:
            if self._initialized:
                return
            ensure_directory_durable(self.transaction_root)
            ensure_directory_durable(self.lock_directory)
            AtomicFileWriter.write_once(self.root_lock_path, b"", durable_parent=True)
            self._initialized = True

    def validate_existing_root_lock(self) -> None:
        """Require an already-created root lock without creating or repairing it."""
        with self._lock_file(
            self.root_lock_path,
            fcntl.LOCK_SH,
            create_missing=False,
        ):
            return None

    def _stripe(self, artifact_id: ArtifactID) -> int:
        return int(artifact_id.hex, 16) % self.STRIPE_COUNT

    def _open_existing_lock(self, path: Path) -> int:
        """Open one existing regular lock without following or creating any path."""
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ArtifactReadOnlyUnavailableError("lock_path_outside_root") from exc
        current = self.root
        try:
            if not stat.S_ISDIR(os.lstat(current).st_mode):
                raise ArtifactReadOnlyUnavailableError("cas_root_not_directory")
            for component in relative.parts[:-1]:
                current = current / component
                mode = os.lstat(current).st_mode
                if not stat.S_ISDIR(mode):
                    raise ArtifactReadOnlyUnavailableError("lock_parent_not_directory")
            mode = os.lstat(path).st_mode
            if not stat.S_ISREG(mode):
                raise ArtifactReadOnlyUnavailableError("lock_file_not_regular")
            if not hasattr(os, "O_NOFOLLOW"):
                raise ArtifactReadOnlyUnavailableError("no_follow_open_unavailable")
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                os.close(descriptor)
                raise ArtifactReadOnlyUnavailableError("lock_file_not_regular")
            return descriptor
        except ArtifactReadOnlyUnavailableError:
            raise
        except OSError as exc:
            raise ArtifactReadOnlyUnavailableError("required_lock_file_unavailable") from exc

    @contextmanager
    def _lock_file(
        self,
        path: Path,
        operation: int,
        *,
        create_missing: bool = True,
    ) -> Iterator[object]:
        if create_missing:
            ensure_directory_durable(path.parent)
            AtomicFileWriter.write_once(path, b"", durable_parent=True)
            lock_file = path.open("a+b")
        else:
            if operation != fcntl.LOCK_SH:
                raise ArtifactReadOnlyUnavailableError("exclusive_read_only_lock_refused")
            lock_file = os.fdopen(self._open_existing_lock(path), "rb")
        locked = False
        try:
            try:
                fcntl.flock(lock_file.fileno(), operation)
                locked = True
            except OSError as exc:
                if not create_missing:
                    raise ArtifactReadOnlyUnavailableError("shared_lock_unavailable") from exc
                raise
            yield lock_file
        finally:
            try:
                if locked:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()

    @contextmanager
    def root_exclusive(self) -> Iterator[None]:
        """Hold the permanent root barrier exclusively for bounded maintenance."""
        with (
            self._root_gate.exclusive(),
            self._lock_file(
                self.root_lock_path,
                fcntl.LOCK_EX,
            ),
        ):
            yield

    @contextmanager
    def artifact_lease(
        self,
        artifact_id: ArtifactID,
        *,
        exclusive: bool,
        create_lock_files: bool = True,
    ) -> Iterator[_ArtifactTransactionLease]:
        """Hold root-shared then one stable artifact stripe in lock-order sequence."""
        active = getattr(self._active, "leases", None)
        if active is None:
            active = {}
            self._active.leases = active
        existing = active.get(artifact_id.hex)
        if existing is not None:
            if exclusive and not existing.exclusive:
                raise RuntimeError("artifact_transaction_lock_upgrade_not_supported")
            yield existing
            return
        if active:
            raise RuntimeError("artifact_transaction_nested_distinct_id_not_supported")

        stripe = self._stripe(artifact_id)
        stripe_path = self.lock_directory / f"stripe-{stripe:02d}.lock"
        file_operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        with (
            self._root_gate.shared(),
            self._lock_file(
                self.root_lock_path,
                fcntl.LOCK_SH,
                create_missing=create_lock_files,
            ),
            self._artifact_locks[stripe],
            self._lock_file(
                stripe_path,
                file_operation,
                create_missing=create_lock_files,
            ),
        ):
            lease = _ArtifactTransactionLease(
                coordinator=self,
                artifact_hex=artifact_id.hex,
                exclusive=exclusive,
                nonce=object(),
            )
            active[artifact_id.hex] = lease
            try:
                yield lease
            finally:
                active.pop(artifact_id.hex, None)

    @contextmanager
    def artifact_leases(
        self,
        artifact_ids: Iterable[ArtifactID],
        *,
        exclusive: bool,
    ) -> Iterator[dict[str, _ArtifactTransactionLease]]:
        """Hold a deterministic set of artifact stripes under one root lease."""
        ids = tuple({artifact_id.hex: artifact_id for artifact_id in artifact_ids}.values())
        stripes = sorted({self._stripe(artifact_id) for artifact_id in ids})
        active = getattr(self._active, "leases", None)
        if active is None:
            active = {}
            self._active.leases = active
        if active:
            if all(artifact_id.hex in active for artifact_id in ids):
                leases = {artifact_id.hex: active[artifact_id.hex] for artifact_id in ids}
                if exclusive and any(not lease.exclusive for lease in leases.values()):
                    raise RuntimeError("artifact_transaction_lock_upgrade_not_supported")
                yield leases
                return
            raise RuntimeError("artifact_transaction_nested_batch_not_supported")

        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        leases: dict[str, _ArtifactTransactionLease] = {}
        with self._root_gate.shared(), ExitStack() as stack:
            stack.enter_context(self._lock_file(self.root_lock_path, fcntl.LOCK_SH))
            for stripe in stripes:
                stack.enter_context(self._artifact_locks[stripe])
                stripe_path = self.lock_directory / f"stripe-{stripe:02d}.lock"
                stack.enter_context(self._lock_file(stripe_path, operation))
            for artifact_id in ids:
                lease = _ArtifactTransactionLease(
                    coordinator=self,
                    artifact_hex=artifact_id.hex,
                    exclusive=exclusive,
                    nonce=object(),
                )
                active[artifact_id.hex] = lease
                leases[artifact_id.hex] = lease
            try:
                yield leases
            finally:
                for artifact_id in ids:
                    active.pop(artifact_id.hex, None)

    @contextmanager
    def _declared_artifact_lease_pair(
        self,
        first: ArtifactID,
        second: ArtifactID,
        *,
        exclusive: bool,
    ) -> Iterator[dict[str, _ArtifactTransactionLease]]:
        """Lease one predeclared two-ID operation with exact nested membership.

        `artifact_leases` owns the single root-shared transaction and acquires
        distinct stripes in stable order. This private entry point narrows its
        re-entry rule to exactly the declared IDs, including the one-ID case
        when both values name the same artifact.
        """
        if type(first) is not ArtifactID or type(second) is not ArtifactID:
            raise TypeError("declared artifact lease pair requires exact ArtifactID values")
        ids = {first.hex, second.hex}
        active = getattr(self._active, "leases", None)
        if active and set(active) != ids:
            raise RuntimeError("artifact_transaction_nested_batch_not_supported")
        with self.artifact_leases((first, second), exclusive=exclusive) as leases:
            yield leases

    def validate_lease(
        self,
        lease: _ArtifactTransactionLease,
        artifact_id: ArtifactID,
        *,
        exclusive: bool,
    ) -> None:
        active = getattr(self._active, "leases", {})
        if (
            lease.coordinator is not self
            or lease.artifact_hex != artifact_id.hex
            or (exclusive and not lease.exclusive)
            or active.get(artifact_id.hex) is not lease
        ):
            raise RuntimeError("artifact_transaction_lease_invalid")


_COORDINATOR_REGISTRY_LOCK = threading.Lock()
_COORDINATORS: weakref.WeakValueDictionary[str, _RootTransactionCoordinator] = (
    weakref.WeakValueDictionary()
)


def _coordinator_for_root(
    root: Path,
    *,
    initialize: bool = True,
) -> _RootTransactionCoordinator:
    key = str(root)
    with _COORDINATOR_REGISTRY_LOCK:
        coordinator = _COORDINATORS.get(key)
        if coordinator is None:
            coordinator = _RootTransactionCoordinator(root, initialize=initialize)
            _COORDINATORS[key] = coordinator
        elif initialize:
            coordinator.initialize()
        return coordinator


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _normal_tenant_id(value: str | None) -> str:
    tenant_id = str(value or "").strip()
    if not tenant_id:
        raise ArtifactOwnershipError("Tenant-scoped artifact access requires a tenant_id")
    return tenant_id


def _normal_cell_id(value: str | None) -> str | None:
    cell_id = str(value or "").strip()
    return cell_id or None


def _record_matches_owner(
    record: Mapping[str, Any],
    *,
    tenant_id: str,
    cell_id: str | None,
) -> bool:
    if "manifest_profile_sha256" in record:
        return False
    if record.get("tenant_id") != tenant_id:
        return False
    recorded_cell = _normal_cell_id(record.get("cell_id"))
    return recorded_cell == cell_id


def _record_matches_view_owner(
    record: Mapping[str, Any],
    *,
    manifest_profile_sha256: str,
    tenant_id: str,
    cell_id: str | None,
) -> bool:
    return (
        record.get("manifest_profile_sha256") == manifest_profile_sha256
        and record.get("tenant_id") == tenant_id
        and _normal_cell_id(record.get("cell_id")) == cell_id
    )


def _validate_profile_sha256(value: str) -> None:
    prefix, separator, digest = str(value).partition(":")
    if (
        prefix != "sha256"
        or not separator
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")


class ArtifactOwnershipIndex:
    """Persist tenant ownership claims next to a shared immutable filesystem CAS.

    The index is intentionally separate from blob/manifests so artifact IDs stay
    canonical content hashes across tenants. A write claims ownership for the
    current tenant; reads require a matching claim when the CAS is tenant-scoped.
    """

    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        requested_root = Path(root)
        if read_only:
            if requested_root.is_symlink() or not requested_root.is_dir():
                raise ArtifactReadOnlyUnavailableError("cas_root_missing_or_invalid")
            self.root = requested_root.resolve(strict=True)
        else:
            ensure_directory_durable(requested_root)
            self.root = requested_root.resolve(strict=True)
        self.read_only = read_only
        self._coordinator = _coordinator_for_root(self.root, initialize=not read_only)
        self.directory = self.root / "artifacts" / "ownership"
        self.path = self.directory / "index.json"
        self.signature_path = self.directory / "index.signature.json"
        self._lock_path = self.directory / "index.lock"
        self._lock = threading.Lock()
        self._claim_file_identities: tuple[_FileIdentity, ...] | None = None
        self._claim_ids_cache: frozenset[str] | None = None
        self._snapshot_cache: _CachedOwnershipSnapshot | None = None

    @property
    def transaction_root(self) -> Path:
        """Return the private operational journal root for this CAS owner."""
        return self._coordinator.transaction_root

    def _transaction_intent_path(self, artifact_id: ArtifactID) -> Path:
        return self.transaction_root / "intents" / artifact_id.hex[:2] / f"{artifact_id.hex}.json"

    def _read_transaction_intent(self, artifact_id: ArtifactID) -> dict[str, Any] | None:
        path = self._transaction_intent_path(artifact_id)
        if self._path_has_symlink_component(path):
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact")
        try:
            raw = self._read_private_file_no_follow(path)
        except FileNotFoundError:
            return None
        except OSError:
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact") from None
        try:
            document = _decode_json(raw, reject_duplicate_keys=True)
            self._validate_transaction_intent(document, artifact_id)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            raise ArtifactTransactionPendingError(artifact_id, surface="artifact") from None
        return cast("dict[str, Any]", document)

    def _validate_transaction_intent(
        self,
        document: object,
        artifact_id: ArtifactID,
    ) -> None:
        if not isinstance(document, dict):
            raise ValueError("artifact_ownership_transaction_intent_invalid")
        schema_version = document.get("schema_version")
        legacy_v1 = schema_version == _TRANSACTION_INTENT_SCHEMA_V1
        legacy_v2 = schema_version == _TRANSACTION_INTENT_SCHEMA
        expected_fields = (
            _TRANSACTION_INTENT_FIELDS_V1
            if legacy_v1
            else _TRANSACTION_INTENT_FIELDS
            if legacy_v2
            else _TRANSACTION_INTENT_FIELDS_V3
        )
        if set(document) != expected_fields:
            raise ValueError("artifact_ownership_transaction_intent_invalid")
        allowed_modes = (
            {"publish"}
            if legacy_v1 or legacy_v2
            else {
                "publish",
                "import",
                "signature",
            }
        )
        if (
            schema_version
            not in {
                _TRANSACTION_INTENT_SCHEMA_V1,
                _TRANSACTION_INTENT_SCHEMA,
                _TRANSACTION_INTENT_SCHEMA_V3,
            }
            or document["status"] not in {"pending", "committed"}
            or document["mode"] not in allowed_modes
            or document["artifact_id"] != str(artifact_id)
            or not isinstance(document["operation_id"], str)
            or re.fullmatch(r"[0-9a-f]{32}", document["operation_id"]) is None
            or not isinstance(document["blob_sha256"], str)
            or _HEX_SHA256.fullmatch(document["blob_sha256"]) is None
            or not isinstance(document["request_sha256"], str)
            or _HEX_SHA256.fullmatch(document["request_sha256"]) is None
        ):
            raise ValueError("artifact_ownership_transaction_intent_invalid")

        owner = document["owner"]
        if owner is not None and (
            not isinstance(owner, dict)
            or set(owner) != {"tenant_id", "cell_id"}
            or not isinstance(owner["tenant_id"], str)
            or not owner["tenant_id"].strip()
            or (owner["cell_id"] is not None and not isinstance(owner["cell_id"], str))
        ):
            raise ValueError("artifact_ownership_transaction_intent_invalid")

        self._validate_transaction_stage_path(document["blob_stage"], document["operation_id"])
        views = document["views"]
        if not isinstance(views, list) or not views:
            raise ValueError("artifact_ownership_transaction_intent_invalid")
        selectors: set[str] = set()
        for view in views:
            if (
                not isinstance(view, dict)
                or set(view)
                != {
                    "selector",
                    "manifest_profile_sha256",
                    "manifest_sha256",
                    "manifest_stage",
                }
                or (
                    view["selector"] != "default"
                    and not _HEX_SHA256.fullmatch(str(view["selector"]))
                )
                or not isinstance(view["manifest_profile_sha256"], str)
                or _HEX_SHA256.fullmatch(view["manifest_profile_sha256"]) is None
                or not isinstance(view["manifest_sha256"], str)
                or _HEX_SHA256.fullmatch(view["manifest_sha256"]) is None
            ):
                raise ValueError("artifact_ownership_transaction_intent_invalid")
            selector = view["selector"]
            if selector in selectors or (
                selector != "default" and selector != view["manifest_profile_sha256"]
            ):
                raise ValueError("artifact_ownership_transaction_intent_invalid")
            selectors.add(selector)
            self._validate_transaction_stage_path(
                view["manifest_stage"],
                document["operation_id"],
            )

        signatures = document.get("signatures", [])
        if not isinstance(signatures, list):
            raise ValueError("artifact_ownership_transaction_intent_invalid")
        signature_selectors: set[str] = set()
        for signature in signatures:
            if (
                not isinstance(signature, dict)
                or set(signature) != {"selector", "signature_sha256", "signature_stage"}
                or (
                    signature["selector"] != "default"
                    and not _HEX_SHA256.fullmatch(str(signature["selector"]))
                )
                or not isinstance(signature["signature_sha256"], str)
                or _HEX_SHA256.fullmatch(signature["signature_sha256"]) is None
            ):
                raise ValueError("artifact_ownership_transaction_intent_invalid")
            selector = signature["selector"]
            if selector in signature_selectors:
                raise ValueError("artifact_ownership_transaction_intent_invalid")
            signature_selectors.add(selector)
            self._validate_transaction_stage_path(
                signature["signature_stage"],
                document["operation_id"],
            )

        mode = document["mode"]
        if (
            (mode == "signature" and len(signatures) != 1)
            or (mode == "signature" and signatures[0]["signature_stage"] is None)
            or (
                mode == "signature"
                and (
                    document["blob_stage"] is not None
                    or any(view["manifest_stage"] is not None for view in views)
                )
            )
        ):
            raise ValueError("artifact_ownership_transaction_intent_invalid")

        claims = document["claims"]
        if (
            not isinstance(claims, dict)
            or set(claims) != {"default_owner", "blob_reader", "view_owners"}
            or type(claims["default_owner"]) is not bool
            or type(claims["blob_reader"]) is not bool
            or not isinstance(claims["view_owners"], list)
            or any(
                not isinstance(profile, str) or _HEX_SHA256.fullmatch(profile) is None
                for profile in claims["view_owners"]
            )
            or len(set(claims["view_owners"])) != len(claims["view_owners"])
        ):
            raise ValueError("artifact_ownership_transaction_intent_invalid")
        affected = document["affected"]
        if (
            not isinstance(affected, dict)
            or set(affected) != {"ambient_artifact", "manifest_profiles", "signature_profiles"}
            or type(affected["ambient_artifact"]) is not bool
            or not isinstance(affected["manifest_profiles"], list)
            or not isinstance(affected["signature_profiles"], list)
            or any(
                not isinstance(profile, str) or _HEX_SHA256.fullmatch(profile) is None
                for profile in affected["manifest_profiles"]
            )
            or any(
                not isinstance(selector, str)
                or (selector != "default" and _HEX_SHA256.fullmatch(selector) is None)
                for selector in affected["signature_profiles"]
            )
            or len(set(affected["manifest_profiles"])) != len(affected["manifest_profiles"])
            or len(set(affected["signature_profiles"])) != len(affected["signature_profiles"])
        ):
            raise ValueError("artifact_ownership_transaction_intent_invalid")

        if owner is None:
            if claims["default_owner"] or claims["blob_reader"] or claims["view_owners"]:
                raise ValueError("artifact_ownership_transaction_intent_invalid")
        else:
            profiles = {view["manifest_profile_sha256"] for view in views}
            if not set(claims["view_owners"]).issubset(profiles):
                raise ValueError("artifact_ownership_transaction_intent_invalid")
        profiles = {view["manifest_profile_sha256"] for view in views}
        view_selectors = {view["selector"] for view in views}
        staged_signature_selectors = {
            signature["selector"]
            for signature in signatures
            if signature["signature_stage"] is not None
        }
        if (
            not signature_selectors.issubset(view_selectors)
            or (mode == "signature" and affected["manifest_profiles"])
            or (mode == "signature" and affected["ambient_artifact"])
            or not set(affected["manifest_profiles"]).issubset(profiles)
            or (document["blob_stage"] is not None and not affected["ambient_artifact"])
            or any(
                view["manifest_stage"] is not None
                and not (
                    affected["ambient_artifact"]
                    if view["selector"] == "default"
                    else view["manifest_profile_sha256"] in affected["manifest_profiles"]
                )
                for view in views
            )
            or staged_signature_selectors != set(affected["signature_profiles"])
        ):
            raise ValueError("artifact_ownership_transaction_intent_invalid")

        if not legacy_v1:
            created_at = document["manifest_created_at"]
            if not isinstance(created_at, str):
                raise ValueError("artifact_ownership_transaction_intent_invalid")
            try:
                parsed_created_at = datetime.fromisoformat(created_at)
            except ValueError as exc:
                raise ValueError("artifact_ownership_transaction_intent_invalid") from exc
            if parsed_created_at.tzinfo is None or parsed_created_at.utcoffset() is None:
                raise ValueError("artifact_ownership_transaction_intent_invalid")

        digest = (
            self._transaction_request_digest_v1(document)
            if legacy_v1
            else self._transaction_request_digest(document)
        )
        if digest != document["request_sha256"]:
            raise ValueError("artifact_ownership_transaction_intent_digest_mismatch")

    def _validate_transaction_stage_path(self, value: object, operation_id: str) -> None:
        if value is None:
            return
        if not isinstance(value, str):
            raise ValueError("artifact_ownership_transaction_stage_path_invalid")
        relative = Path(value)
        expected_prefix = Path("artifacts/ownership/transactions/stage")
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or relative.parts[: len(expected_prefix.parts)] != expected_prefix.parts
            or len(relative.parts) != len(expected_prefix.parts) + 2
            or relative.parts[len(expected_prefix.parts)] != operation_id
        ):
            raise ValueError("artifact_ownership_transaction_stage_path_invalid")

    def _path_has_symlink_component(self, path: Path) -> bool:
        try:
            relative = path.relative_to(self.root)
        except ValueError:
            return True
        current = self.root
        for component in relative.parts:
            current = current / component
            if current.is_symlink():
                return True
        return False

    @staticmethod
    def _transaction_request_digest(document: dict[str, Any]) -> str:
        views = [
            {
                "selector": view["selector"],
                "manifest_profile_sha256": view["manifest_profile_sha256"],
                **(
                    {"manifest_sha256": view["manifest_sha256"]}
                    if document.get("schema_version") == _TRANSACTION_INTENT_SCHEMA_V3
                    else {}
                ),
            }
            for view in document["views"]
        ]
        request = {
            "mode": document["mode"],
            "artifact_id": document["artifact_id"],
            "owner": document["owner"],
            "blob_sha256": document["blob_sha256"],
            "views": views,
            "claims": document["claims"],
            "affected": document["affected"],
        }
        if "signatures" in document:
            request["signatures"] = [
                {
                    "selector": signature["selector"],
                    "signature_sha256": signature["signature_sha256"],
                }
                for signature in document["signatures"]
            ]
        return _digest_payload(request)

    @staticmethod
    def _transaction_request_digest_v1(document: dict[str, Any]) -> str:
        views = [
            {
                "selector": view["selector"],
                "manifest_profile_sha256": view["manifest_profile_sha256"],
                "manifest_sha256": view["manifest_sha256"],
            }
            for view in document["views"]
        ]
        request = {
            "mode": document["mode"],
            "artifact_id": document["artifact_id"],
            "owner": document["owner"],
            "blob_sha256": document["blob_sha256"],
            "views": views,
            "claims": document["claims"],
            "affected": document["affected"],
        }
        return _digest_payload(request)

    def _intent_completion_is_recomputed(self, document: dict[str, Any]) -> bool:
        artifact_id = ArtifactID.model_validate(document["artifact_id"])
        directory = self.root / "artifacts" / "sha256" / artifact_id.hex[:2] / artifact_id.hex[2:4]
        blob_path = directory / f"{artifact_id.hex}.blob"
        try:
            if self._path_has_symlink_component(blob_path):
                return False
            if _file_sha256(blob_path) != document["blob_sha256"]:
                return False
            for view in document["views"]:
                selector = view["selector"]
                if selector == "default":
                    manifest_path = directory / f"{artifact_id.hex}.manifest.json"
                else:
                    profile_hex = selector.removeprefix("sha256:")
                    manifest_path = (
                        directory / f"{artifact_id.hex}.view.{profile_hex}.manifest.json"
                    )
                if self._path_has_symlink_component(manifest_path):
                    return False
                if _file_sha256(manifest_path) != view["manifest_sha256"]:
                    return False
            for signature in document.get("signatures", []):
                selector = signature["selector"]
                suffix = (
                    ".sig"
                    if selector == "default"
                    else f".view.{selector.removeprefix('sha256:')}.sig"
                )
                signature_path = directory / f"{artifact_id.hex}{suffix}"
                if self._path_has_symlink_component(signature_path):
                    return False
                if _file_sha256(signature_path) != signature["signature_sha256"]:
                    return False
        except OSError:
            return False

        owner = document["owner"]
        claims = document["claims"]
        if owner is None:
            if claims["default_owner"] or claims["blob_reader"] or claims["view_owners"]:
                return False
            try:
                return not self.has_any_tenant_claim(artifact_id)
            except (OSError, ValueError, TypeError):
                return False

        try:
            # All expected rows must be present in one validated owner generation.
            payload = self._load_snapshot().payload
            owner_records = _artifacts_mapping(payload).get(str(artifact_id), [])
            blob_reader_records = _blob_readers_mapping(payload).get(str(artifact_id), [])
        except (OSError, ValueError, TypeError):
            return False
        tenant_id = owner["tenant_id"]
        cell_id = owner["cell_id"]
        if claims["default_owner"] and not any(
            _record_matches_owner(record, tenant_id=tenant_id, cell_id=cell_id)
            for record in owner_records
        ):
            return False
        if claims["blob_reader"] and not any(
            _record_matches_owner(record, tenant_id=tenant_id, cell_id=cell_id)
            for record in blob_reader_records
        ):
            return False
        return all(
            any(
                _record_matches_view_owner(
                    record,
                    manifest_profile_sha256=profile,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
                for record in owner_records
            )
            for profile in claims["view_owners"]
        )

    def _committed_intent_matches_current_state(self, document: dict[str, Any]) -> bool:
        """Require the same durable intent to be committed and still fully recomputed."""
        return document["status"] == "committed" and self._intent_completion_is_recomputed(document)

    def require_no_pending_transaction(
        self,
        artifact_id: ArtifactID | str,
        *,
        manifest_profile_sha256: str | None = None,
        signature_profile: str | None = None,
    ) -> None:
        """Deny reads of only the surfaces affected by an unresolved operation."""
        aid = _coerce_artifact_id(artifact_id)
        document = self._read_transaction_intent(aid)
        if document is None:
            return
        if self._committed_intent_matches_current_state(document):
            return
        # Pending is deny-only: an owner row can predate this request, so matching
        # bytes and claims cannot complete a different operation on its behalf.
        affected = document["affected"]
        signature_is_affected = (
            signature_profile is not None and signature_profile in affected["signature_profiles"]
        )
        if (
            affected["ambient_artifact"]
            or (
                manifest_profile_sha256 is not None
                and manifest_profile_sha256 in affected["manifest_profiles"]
            )
            or signature_is_affected
        ):
            surface = (
                f"signature:{signature_profile}"
                if signature_is_affected
                else manifest_profile_sha256 or "artifact"
            )
            raise ArtifactTransactionPendingError(aid, surface=surface)

    def write_transaction_intent(
        self,
        artifact_id: ArtifactID,
        document: dict[str, Any],
        *,
        lease: _ArtifactTransactionLease,
    ) -> Path:
        """Durably write the deny-only intent while the matching artifact lease is held."""
        self._coordinator.validate_lease(lease, artifact_id, exclusive=True)
        self._validate_transaction_intent(document, artifact_id)
        path = self._transaction_intent_path(artifact_id)
        ensure_directory_durable(path.parent)
        AtomicFileWriter.write_atomic(path, _json_bytes(document), durable_parent=True)
        return path

    def remove_transaction_intent(
        self,
        artifact_id: ArtifactID,
        *,
        lease: _ArtifactTransactionLease,
    ) -> None:
        """Durably remove a reconciled intent without changing owner authority."""
        self._coordinator.validate_lease(lease, artifact_id, exclusive=True)
        path = self._transaction_intent_path(artifact_id)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        fsync_directory(path.parent)

    def recover_orphan_stages(self) -> None:
        """Remove stage directories that no durable intent can still reference."""
        coordinator = self._coordinator
        with coordinator._stage_recovery_lock:
            if coordinator._stage_recovery_complete:
                return
            with coordinator.root_exclusive():
                self._recover_orphan_stages_locked()
            coordinator._stage_recovery_complete = True

    def _recover_orphan_stages_locked(self) -> None:
        stage_root = self.transaction_root / "stage"
        intent_root = self.transaction_root / "intents"
        if self._path_has_symlink_component(stage_root) or self._path_has_symlink_component(
            intent_root
        ):
            return
        if not stage_root.is_dir():
            return
        referenced: set[str] = set()
        try:
            intent_paths = self._walk_private_regular_files(intent_root)
            if intent_paths is None:
                return
            for intent_path in intent_paths:
                if intent_path.suffix != ".json":
                    continue
                document = _decode_json(
                    self._read_private_file_no_follow(intent_path),
                    reject_duplicate_keys=True,
                )
                artifact_text = document.get("artifact_id") if isinstance(document, dict) else None
                artifact_id = ArtifactID.model_validate(artifact_text)
                self._validate_transaction_intent(document, artifact_id)
                document = cast("dict[str, Any]", document)
                if intent_path != self._transaction_intent_path(artifact_id):
                    return
                operation_id = document["operation_id"]
                if document["blob_stage"] is not None:
                    referenced.add(operation_id)
                if any(view["manifest_stage"] is not None for view in document["views"]) or any(
                    signature["signature_stage"] is not None
                    for signature in document.get("signatures", [])
                ):
                    referenced.add(operation_id)
        except (OSError, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            return

        removed_any = False
        for stage_path in stage_root.iterdir():
            if stage_path.is_symlink() or not stage_path.is_dir():
                continue
            if stage_path.name in referenced:
                continue
            if self._walk_private_regular_files(stage_path) is None:
                continue
            shutil.rmtree(stage_path)
            removed_any = True
        if removed_any:
            fsync_directory(stage_root)

    def _walk_private_regular_files(self, root: Path) -> tuple[Path, ...] | None:
        """List a private tree without following symlinks or special files."""
        if self._path_has_symlink_component(root):
            return None
        if not root.exists():
            return ()
        files: list[Path] = []
        pending = [root]
        try:
            while pending:
                directory = pending.pop()
                for child in directory.iterdir():
                    if child.is_symlink():
                        return None
                    if child.is_dir():
                        pending.append(child)
                    elif child.is_file():
                        files.append(child)
                    else:
                        return None
        except OSError:
            return None
        return tuple(files)

    @staticmethod
    def _read_private_file_no_follow(path: Path) -> bytes:
        """Read one private journal file without following a final symlink."""
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        finally:
            os.close(descriptor)

    def record_owner(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
        writer: str | None = None,
        _lease: _ArtifactTransactionLease | None = None,
    ) -> None:
        """Upsert one tenant ownership claim for an immutable CAS artifact."""
        aid = _coerce_artifact_id(artifact_id)
        if _lease is None:
            with self._coordinator.artifact_lease(aid, exclusive=True) as lease:
                self.require_no_pending_transaction(aid)
                self.record_owner(
                    aid,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    writer=writer,
                    _lease=lease,
                )
            return
        self._coordinator.validate_lease(_lease, aid, exclusive=True)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        with self._lock, self._cross_instance_write_lock():
            snapshot = self._load_snapshot()
            payload = snapshot.payload
            artifacts = _artifacts_mapping(payload)
            records = list(artifacts.get(str(aid), []))
            if any(
                _record_matches_owner(
                    record,
                    tenant_id=normalized_tenant,
                    cell_id=normalized_cell,
                )
                for record in records
            ):
                return
            record: dict[str, Any] = {
                "tenant_id": normalized_tenant,
                "claimed_at": _utc_now(),
            }
            if normalized_cell is not None:
                record["cell_id"] = normalized_cell
            if writer:
                record["writer"] = str(writer)
            records.append(record)
            artifacts[str(aid)] = sorted(
                records,
                key=lambda item: (
                    str(item.get("tenant_id") or ""),
                    str(item.get("cell_id") or ""),
                    str(item.get("claimed_at") or ""),
                ),
            )
            payload["artifacts"] = dict(sorted(artifacts.items()))
            self._write_payload(payload, previous_snapshot=snapshot)

    def record_blob_reader(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
        writer: str | None = None,
        _lease: _ArtifactTransactionLease | None = None,
    ) -> None:
        """Admit a tenant to shared payload bytes without granting default-view access."""
        aid = _coerce_artifact_id(artifact_id)
        if _lease is None:
            with self._coordinator.artifact_lease(aid, exclusive=True) as lease:
                self.require_no_pending_transaction(aid)
                self.record_blob_reader(
                    aid,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    writer=writer,
                    _lease=lease,
                )
            return
        self._coordinator.validate_lease(_lease, aid, exclusive=True)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        with self._lock, self._cross_instance_write_lock():
            snapshot = self._load_snapshot()
            payload = snapshot.payload
            blob_readers = _blob_readers_mapping(payload)
            records = list(blob_readers.get(str(aid), []))
            if any(
                _record_matches_owner(
                    record,
                    tenant_id=normalized_tenant,
                    cell_id=normalized_cell,
                )
                for record in records
            ):
                return
            record: dict[str, Any] = {
                "tenant_id": normalized_tenant,
                "claimed_at": _utc_now(),
            }
            if normalized_cell is not None:
                record["cell_id"] = normalized_cell
            if writer:
                record["writer"] = str(writer)
            records.append(record)
            blob_readers[str(aid)] = sorted(
                records,
                key=lambda item: (
                    str(item.get("tenant_id") or ""),
                    str(item.get("cell_id") or ""),
                    str(item.get("claimed_at") or ""),
                ),
            )
            payload["blob_readers"] = dict(sorted(blob_readers.items()))
            self._write_payload(payload, previous_snapshot=snapshot)

    def is_blob_readable_by(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
    ) -> bool:
        """Return whether a tenant may read payload bytes for an artifact."""
        aid = _coerce_artifact_id(artifact_id)
        if self.is_owned_by(aid, tenant_id=tenant_id, cell_id=cell_id):
            return True
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        records = self._claim_rows_for_query(aid, blob_readers=True)
        return any(
            _record_matches_owner(
                record,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
            for record in records
        )

    def require_blob_reader(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
        operation: str = "read",
    ) -> None:
        """Fail closed unless the tenant may read this blob's payload bytes."""
        aid = _coerce_artifact_id(artifact_id)
        if self.is_blob_readable_by(aid, tenant_id=tenant_id, cell_id=cell_id):
            return
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        raise ArtifactOwnershipError(
            f"Artifact {aid} payload is not readable by tenant "
            f"{_owner_label(normalized_tenant, normalized_cell)} for {operation}"
        )

    def _record_public_read_closure(
        self,
        record_id: str,
        *,
        store_identity: str,
        operation_refs: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        """Persist the actual owner-replayed read set for one governed public record.

        This is an owner-internal record, not an authenticator. Production use
        remains conditional on separately established ownership-root custody.
        """
        normalized = _normalize_public_read_operation_refs(operation_refs)
        if not normalized:
            raise ValueError("public_read_closure_empty")
        if (
            not _PUBLIC_RECORD_ID.fullmatch(record_id)
            or _HEX_SHA256.fullmatch(store_identity) is None
        ):
            raise ValueError("public_read_closure_identity_invalid")
        with self._lock, self._cross_instance_write_lock():
            snapshot = self._load_snapshot()
            payload = snapshot.payload
            closures = dict(_public_read_closures_mapping(payload))
            previous = closures.get(record_id)
            if previous is not None:
                if (
                    previous["status"] == "active"
                    and previous["store_identity"] == store_identity
                    and previous["operation_refs"] == normalized
                ):
                    return _copy_public_read_closure(previous)
                raise ValueError("public_read_closure_already_exists")
            closure = {
                "schema_version": _PUBLIC_READ_CLOSURE_SCHEMA_VERSION,
                "record_id": record_id,
                "purpose": "governed_public_record_replay",
                "audience": "governed_public_owner_internal",
                "store_identity": store_identity,
                "status": "active",
                "epoch": 1,
                "operation_refs": normalized,
                "issued_at": _utc_now(),
                "revoked_at": None,
            }
            closures[record_id] = closure
            payload["public_read_closures"] = dict(sorted(closures.items()))
            self._write_payload(payload, previous_snapshot=snapshot)
            return _copy_public_read_closure(closure)

    def _revoke_public_read_closure(self, record_id: str) -> bool:
        """Withdraw the current per-record closure through the canonical owner index."""
        if not _PUBLIC_RECORD_ID.fullmatch(record_id):
            raise ValueError("public_read_closure_identity_invalid")
        with self._lock, self._cross_instance_write_lock():
            snapshot = self._load_snapshot()
            payload = snapshot.payload
            closures = dict(_public_read_closures_mapping(payload))
            closure = closures.get(record_id)
            if closure is None or closure["status"] == "revoked":
                return False
            revoked = _copy_public_read_closure(closure)
            revoked["status"] = "revoked"
            revoked["epoch"] += 1
            revoked["revoked_at"] = _utc_now()
            closures[record_id] = revoked
            payload["public_read_closures"] = dict(sorted(closures.items()))
            self._write_payload(payload, previous_snapshot=snapshot)
            return True

    def _get_public_read_closure(self, record_id: str) -> dict[str, Any] | None:
        """Return a copied, schema-validated closure row from the latest snapshot."""
        if not _PUBLIC_RECORD_ID.fullmatch(record_id):
            return None
        with self._lock:
            closure = _public_read_closures_mapping(self._load_snapshot().payload).get(record_id)
            return _copy_public_read_closure(closure) if closure is not None else None

    def _public_read_closure_matches(
        self,
        record_id: str,
        *,
        store_identity: str,
        epoch: int,
        operation: str,
        ref_identity: tuple[str, str, str, str | None],
    ) -> bool:
        """Recompute one current record/ref/operation admission from the latest owner index."""
        closure = self._get_public_read_closure(record_id)
        if (
            closure is None
            or closure["status"] != "active"
            or closure["epoch"] != epoch
            or closure["store_identity"] != store_identity
        ):
            return False
        expected = _public_read_operation_ref(operation, ref_identity)
        return expected in closure["operation_refs"]

    def record_view_owner(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
        writer: str | None = None,
        _lease: _ArtifactTransactionLease | None = None,
    ) -> None:
        """Admit one tenant to one exact manifest view of a shared blob."""
        aid = _coerce_artifact_id(artifact_id)
        if _lease is None:
            with self._coordinator.artifact_lease(aid, exclusive=True) as lease:
                self.require_no_pending_transaction(
                    aid,
                    manifest_profile_sha256=manifest_profile_sha256,
                )
                self.record_view_owner(
                    aid,
                    manifest_profile_sha256,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    writer=writer,
                    _lease=lease,
                )
            return
        self._coordinator.validate_lease(_lease, aid, exclusive=True)
        _validate_profile_sha256(manifest_profile_sha256)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        with self._lock, self._cross_instance_write_lock():
            snapshot = self._load_snapshot()
            payload = snapshot.payload
            artifacts = _artifacts_mapping(payload)
            records = list(artifacts.get(str(aid), []))
            if any(
                _record_matches_view_owner(
                    record,
                    manifest_profile_sha256=manifest_profile_sha256,
                    tenant_id=normalized_tenant,
                    cell_id=normalized_cell,
                )
                for record in records
            ):
                return
            record: dict[str, Any] = {
                "tenant_id": normalized_tenant,
                "manifest_profile_sha256": manifest_profile_sha256,
                "claimed_at": _utc_now(),
            }
            if normalized_cell is not None:
                record["cell_id"] = normalized_cell
            if writer:
                record["writer"] = str(writer)
            records.append(record)
            artifacts[str(aid)] = sorted(
                records,
                key=lambda item: (
                    str(item.get("tenant_id") or ""),
                    str(item.get("cell_id") or ""),
                    str(item.get("manifest_profile_sha256") or ""),
                    str(item.get("claimed_at") or ""),
                ),
            )
            payload["artifacts"] = dict(sorted(artifacts.items()))
            self._write_payload(payload, previous_snapshot=snapshot)

    def is_view_owned_by(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
    ) -> bool:
        """Return whether this tenant was admitted to the exact profile view."""
        aid = _coerce_artifact_id(artifact_id)
        _validate_profile_sha256(manifest_profile_sha256)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        return any(
            _record_matches_view_owner(
                record,
                manifest_profile_sha256=manifest_profile_sha256,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
            for record in self.owners_for(aid)
        )

    def can_read_manifest_view(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str | None,
        *,
        tenant_id: str,
        cell_id: str | None,
    ) -> bool:
        """Check one scoped view grant without opening the artifact manifest.

        A positive result establishes only a current ownership-index claim. It
        does not establish that the manifest file exists or that its contents
        are valid; readers must retain their bounded read and integrity checks.
        """
        aid = _coerce_artifact_id(artifact_id)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        if not normalized_tenant or normalized_cell is None:
            return False
        if manifest_profile_sha256 is None:
            return self.is_owned_by(
                aid,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
        _validate_profile_sha256(manifest_profile_sha256)
        try:
            self._require_blob_reader_and_view_owner(
                aid,
                manifest_profile_sha256,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
                blob_operation="authorize_manifest_view_read",
                view_operation="authorize_manifest_view_read",
            )
        except ArtifactOwnershipError:
            return False
        return True

    def require_view_owner(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
        operation: str = "read",
    ) -> None:
        """Fail closed unless the tenant owns this exact metadata view."""
        aid = _coerce_artifact_id(artifact_id)
        if self.is_view_owned_by(
            aid,
            manifest_profile_sha256,
            tenant_id=tenant_id,
            cell_id=cell_id,
        ):
            return
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        raise ArtifactOwnershipError(
            f"Manifest view {manifest_profile_sha256} for artifact {aid} is not owned "
            f"by tenant {_owner_label(normalized_tenant, normalized_cell)} for {operation}"
        )

    def owners_for(self, artifact_id: ArtifactID | str) -> list[dict[str, Any]]:
        """Return detached ownership records for one artifact, newest index view first."""
        aid = _coerce_artifact_id(artifact_id)
        return self._claim_rows_for_query(aid, blob_readers=False)

    def _claim_rows_for_query(
        self,
        artifact_id: ArtifactID,
        *,
        blob_readers: bool,
    ) -> list[dict[str, Any]]:
        """Read detached rows from a fully validated current owner generation."""
        # Subclasses retain their existing _load_payload dispatch. The cached
        # projection below is available only for this concrete index owner.
        if type(self) is not ArtifactOwnershipIndex:
            payload = self._load_payload()
        else:
            snapshot = self._load_snapshot_for_claim_query()
            if isinstance(snapshot, _CachedOwnershipSnapshot):
                field = "blob_readers" if blob_readers else "artifacts"
                rows = snapshot.payload[field].get(str(artifact_id), ())
                return [dict(record) for record in rows]
            payload = snapshot.payload
        mapping = _blob_readers_mapping(payload) if blob_readers else _artifacts_mapping(payload)
        return [dict(record) for record in mapping.get(str(artifact_id), [])]

    def _require_blob_reader_and_view_owner(
        self,
        artifact_id: ArtifactID | str,
        manifest_profile_sha256: str,
        *,
        tenant_id: str,
        cell_id: str | None,
        blob_operation: str,
        view_operation: str,
        include_generation_token: bool = False,
    ) -> str | None:
        """Authorize one scoped blob and view, optionally returning its generation."""
        aid = _coerce_artifact_id(artifact_id)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        snapshot = self._load_snapshot_for_claim_query()
        if isinstance(snapshot, _CachedOwnershipSnapshot):
            artifact_records = snapshot.payload["artifacts"].get(str(aid), ())
            blob_reader_records = snapshot.payload["blob_readers"].get(str(aid), ())
        else:
            artifact_records = _artifacts_mapping(snapshot.payload).get(str(aid), ())
            blob_reader_records = _blob_readers_mapping(snapshot.payload).get(str(aid), ())

        blob_readable = any(
            _record_matches_owner(
                record,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
            for record in artifact_records
        ) or any(
            _record_matches_owner(
                record,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
            for record in blob_reader_records
        )
        if not blob_readable:
            raise ArtifactOwnershipError(
                f"Artifact {aid} payload is not readable by tenant "
                f"{_owner_label(normalized_tenant, normalized_cell)} for {blob_operation}"
            )

        _validate_profile_sha256(manifest_profile_sha256)
        if any(
            _record_matches_view_owner(
                record,
                manifest_profile_sha256=manifest_profile_sha256,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
            for record in artifact_records
        ):
            return (
                self._generation_token_for_snapshot(snapshot) if include_generation_token else None
            )
        raise ArtifactOwnershipError(
            f"Manifest view {manifest_profile_sha256} for artifact {aid} is not owned "
            f"by tenant {_owner_label(normalized_tenant, normalized_cell)} for {view_operation}"
        )

    def _transaction_claims_for(
        self,
        artifact_id: ArtifactID,
        *,
        tenant_id: str | None,
        cell_id: str | None,
        manifest_profile_sha256: str,
    ) -> dict[str, Any]:
        """Capture exact existing claim rows for one already-authorized transaction."""
        if tenant_id is None:
            return {"default_owner": False, "blob_reader": False, "view_owners": []}
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        payload = self._load_snapshot().payload
        owner_records = _artifacts_mapping(payload).get(str(artifact_id), [])
        blob_reader_records = _blob_readers_mapping(payload).get(str(artifact_id), [])
        return {
            "default_owner": any(
                _record_matches_owner(
                    record,
                    tenant_id=normalized_tenant,
                    cell_id=normalized_cell,
                )
                for record in owner_records
            ),
            "blob_reader": any(
                _record_matches_owner(
                    record,
                    tenant_id=normalized_tenant,
                    cell_id=normalized_cell,
                )
                for record in blob_reader_records
            ),
            "view_owners": (
                [manifest_profile_sha256]
                if any(
                    _record_matches_view_owner(
                        record,
                        manifest_profile_sha256=manifest_profile_sha256,
                        tenant_id=normalized_tenant,
                        cell_id=normalized_cell,
                    )
                    for record in owner_records
                )
                else []
            ),
        }

    def has_any_tenant_claim(self, artifact_id: ArtifactID | str) -> bool:
        """Return whether any tenant claim covers this artifact or its blob.

        This is a read-only aggregate query for ambient callers without an
        established owner. It validates every signed v1/v2 claim row before
        returning a negative result, so malformed rows cannot become an
        unclaimed-candidate classification. Historical index and signature
        bytes are never rewritten by this query.
        """
        aid = _coerce_artifact_id(artifact_id)
        return str(aid) in self._validated_claimed_artifact_ids()

    def claimed_artifact_ids(self) -> set[str]:
        """Return every artifact ID covered by any validated tenant claim."""
        return set(self._validated_claimed_artifact_ids())

    def _validated_claimed_artifact_ids(self) -> frozenset[str]:
        """Cache validated claim IDs until either signed file identity changes."""
        with self._lock:
            for _attempt in range(3):
                before = self._current_file_identities()
                if self._claim_ids_cache is not None and before == self._claim_file_identities:
                    return self._claim_ids_cache

                payload = self._load_payload()
                artifacts = _artifacts_mapping(payload)
                blob_readers = _blob_readers_mapping(payload)
                claimed_ids = frozenset(artifacts).union(blob_readers)
                after = self._current_file_identities()
                if before == after:
                    self._claim_file_identities = after
                    self._claim_ids_cache = claimed_ids
                    return claimed_ids

            self._invalidate_claim_cache()
            raise ValueError("ownership_index_changed_during_validation")

    def _current_file_identities(
        self,
    ) -> tuple[_FileIdentity, ...]:
        pointer = _load_json_file(self.path)
        generation_identity: _FileIdentity = None
        if (
            isinstance(pointer, dict)
            and pointer.get("schema_version") == OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION
        ):
            generation_sha256 = pointer.get("generation_sha256")
            if isinstance(generation_sha256, str) and _HEX_SHA256.fullmatch(generation_sha256):
                generation_path = self._generation_path(generation_sha256)
                generation_identity = self._file_identity(generation_path)
        return (
            self._file_identity(self.path),
            self._file_identity(self.signature_path),
            generation_identity,
        )

    def _generation_path(self, generation_sha256: str) -> Path:
        if not _HEX_SHA256.fullmatch(generation_sha256):
            raise ValueError("ownership_index_pointer_invalid")
        generation_hex = generation_sha256.removeprefix("sha256:")
        return self.directory / "generations" / f"{generation_hex}.json"

    @staticmethod
    def _file_identity(path: Path) -> _FileIdentity:
        try:
            stat_result = path.stat()
        except FileNotFoundError:
            return None
        return (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            stat_result.st_ctime_ns,
        )

    def _invalidate_claim_cache(self) -> None:
        self._claim_file_identities = None
        self._claim_ids_cache = None

    def _invalidate_snapshot_cache(self) -> None:
        """Discard the immutable decoded projection after a local write attempt."""
        self._snapshot_cache = None

    @contextmanager
    def _cross_instance_write_lock(self) -> Iterator[None]:
        """Serialize ownership-index read/modify/write across instances and processes."""
        ensure_directory_durable(self.directory)
        with self._lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def is_owned_by(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
    ) -> bool:
        """Return whether the artifact has a matching tenant ownership claim."""
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        return any(
            _record_matches_owner(
                record,
                tenant_id=normalized_tenant,
                cell_id=normalized_cell,
            )
            for record in self.owners_for(artifact_id)
        )

    def require_owner(
        self,
        artifact_id: ArtifactID | str,
        *,
        tenant_id: str,
        cell_id: str | None = None,
        operation: str = "read",
    ) -> None:
        """Fail closed unless the tenant owns the artifact."""
        aid = _coerce_artifact_id(artifact_id)
        normalized_tenant = _normal_tenant_id(tenant_id)
        normalized_cell = _normal_cell_id(cell_id)
        if self.is_owned_by(aid, tenant_id=normalized_tenant, cell_id=normalized_cell):
            return
        owners = self.owners_for(aid)
        owner_labels = [
            _owner_label(record.get("tenant_id"), record.get("cell_id")) for record in owners
        ]
        owner_text = ", ".join(owner_labels) if owner_labels else "unowned"
        raise ArtifactOwnershipError(
            f"Artifact {aid} is not owned by tenant "
            f"{_owner_label(normalized_tenant, normalized_cell)} for {operation}; "
            f"current owners: {owner_text}"
        )

    def evidence(
        self,
        *,
        tenant_id: str | None = None,
        cell_id: str | None = None,
    ) -> dict[str, Any]:
        """Return evidence metadata suitable for canary/debug bundles."""
        with self._lock:
            snapshot = self._load_snapshot()
            payload = snapshot.payload
            artifacts = _artifacts_mapping(payload)
            blob_readers = _blob_readers_mapping(payload)
            digest = snapshot.payload_sha256 or _digest_payload(payload)
            signature = snapshot.signature or self._signature_payload(payload, digest=digest)
        evidence: dict[str, Any] = {
            "mode": OWNERSHIP_MODE_SHARED_CAS,
            "schema_version": str(payload["schema_version"]),
            "ownership_index_path": str(self.path),
            "ownership_index_digest": digest,
            "ownership_index_signature_digest": (
                snapshot.signature_sha256 or _digest_payload(signature)
            ),
            "artifact_count": len(artifacts),
            "blob_reader_claim_count": sum(len(records) for records in blob_readers.values()),
            "manifest_view_claim_count": sum(
                1
                for records in artifacts.values()
                for record in records
                if isinstance(record.get("manifest_profile_sha256"), str)
            ),
        }
        if snapshot.source_format in {
            _OWNERSHIP_INDEX_SCHEMA_VERSION_V1,
            _OWNERSHIP_INDEX_SCHEMA_VERSION_V2,
            OWNERSHIP_INDEX_SCHEMA_VERSION,
        }:
            evidence["ownership_index_signature_path"] = str(self.signature_path)
        if snapshot.source_format == OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION:
            if (
                snapshot.generation_sha256 is None
                or snapshot.generation_path is None
                or snapshot.pointer_sha256 is None
            ):
                raise ValueError("ownership_index_generation_invalid")
            evidence.update(
                {
                    "ownership_evidence_schema_version": (OWNERSHIP_EVIDENCE_SCHEMA_VERSION_V3),
                    "ownership_index_format": (OWNERSHIP_INDEX_FORMAT_POINTER_GENERATION_V1),
                    "ownership_index_pointer_schema_version": (
                        OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION
                    ),
                    "ownership_index_pointer_sha256": snapshot.pointer_sha256,
                    "ownership_index_generation_schema_version": (
                        OWNERSHIP_INDEX_GENERATION_SCHEMA_VERSION
                    ),
                    "ownership_index_generation_path": str(snapshot.generation_path),
                    "ownership_index_generation_sha256": snapshot.generation_sha256,
                    "ownership_index_signature_locator": {
                        "container_ref": snapshot.generation_sha256,
                        "member": "signature",
                    },
                    "ownership_index_pre_v3_history_status": (
                        self._pre_v3_history_status(snapshot.generation_sha256)
                    ),
                }
            )
        elif snapshot.source_format == "ephemeral_empty_v2":
            evidence.update(
                {
                    "ownership_evidence_schema_version": (OWNERSHIP_EVIDENCE_SCHEMA_VERSION_V3),
                    "ownership_index_format": "ephemeral_empty_v2",
                    "ownership_index_persisted": False,
                    "ownership_index_signature_path": None,
                    "ownership_index_pointer_schema_version": None,
                    "ownership_index_pointer_sha256": None,
                    "ownership_index_generation_schema_version": None,
                    "ownership_index_generation_path": None,
                    "ownership_index_generation_sha256": None,
                    "ownership_index_signature_locator": None,
                    "ownership_index_pre_v3_history_status": "no_pre_v3_pair",
                }
            )
        if tenant_id:
            normalized_tenant = _normal_tenant_id(tenant_id)
            normalized_cell = _normal_cell_id(cell_id)
            evidence["tenant_id"] = normalized_tenant
            if normalized_cell is not None:
                evidence["cell_id"] = normalized_cell
            evidence["tenant_artifact_count"] = sum(
                1
                for records in artifacts.values()
                if any(
                    _record_matches_owner(
                        record,
                        tenant_id=normalized_tenant,
                        cell_id=normalized_cell,
                    )
                    for record in records
                )
            )
        return evidence

    def _capture_scoped_manifest_ownership(
        self,
        *,
        tenant_id: str,
        cell_id: str | None,
    ) -> tuple[Callable[[ArtifactID, str | None], bool], str]:
        """Bind inventory visibility and its token to a fresh verified generation."""
        tenant = _normal_tenant_id(tenant_id)
        cell = _normal_cell_id(cell_id)
        with self._lock:
            snapshot = self._load_snapshot_for_claim_query()
            generation = self._generation_token_for_snapshot(snapshot)
            claims: Mapping[str, Sequence[Mapping[str, Any]]] = (
                snapshot.payload["artifacts"]
                if isinstance(snapshot, _CachedOwnershipSnapshot)
                else _artifacts_mapping(snapshot.payload)
            )

        def includes(artifact_id: ArtifactID, profile: str | None) -> bool:
            rows = claims.get(str(artifact_id), ())
            if profile is None:
                return any(
                    _record_matches_owner(row, tenant_id=tenant, cell_id=cell) for row in rows
                )
            return any(
                _record_matches_view_owner(
                    row, manifest_profile_sha256=profile, tenant_id=tenant, cell_id=cell
                )
                for row in rows
            )

        return includes, generation

    def _current_generation_token(self) -> str:
        """Return a fresh token for the current validated owner-index state.

        Pointer-generation stores reread and hash the current pointer and
        generation on every call. Legacy signed pairs are reread and signature
        verified on every call. Unlike :meth:`evidence`, this method does not
        walk the full parent history; use that method when history diagnostics
        are required.

        Returns:
            A content-bound SHA-256 token for the current owner-index state.

        Raises:
            ValueError: The current pointer, generation, or signature is invalid.
        """
        with self._lock:
            return self._generation_token_for_snapshot(self._load_snapshot_for_claim_query())

    def _generation_token_for_snapshot(
        self, snapshot: _OwnershipSnapshot | _CachedOwnershipSnapshot
    ) -> str:
        if snapshot.source_format == OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION:
            if snapshot.generation_sha256 is None:
                raise ValueError("ownership_index_generation_invalid")
            return snapshot.generation_sha256

        payload_sha256 = snapshot.payload_sha256 or _digest_payload(snapshot.payload)
        signature_sha256 = snapshot.signature_sha256
        if signature_sha256 is None:
            signature = snapshot.signature
            if signature is None:
                if snapshot.source_format != "ephemeral_empty_v2":
                    raise ValueError("ownership_index_signature_invalid")
                signature = self._signature_payload(
                    snapshot.payload,
                    digest=payload_sha256,
                )
            signature_sha256 = _digest_payload(signature)

        token_input = f"{payload_sha256}:{signature_sha256}"
        if snapshot.source_format == "ephemeral_empty_v2":
            # A missing index is distinct from a persisted empty signed
            # pair with the same projected payload.
            token_input = "ephemeral_empty_v2:" + token_input
        return "sha256:" + hashlib.sha256(token_input.encode()).hexdigest()

    def _pre_v3_history_status(self, generation_sha256: str) -> str:
        """Classify only the pre-v3 history proven by the retained parent chain."""
        visited: set[str] = set()
        current_sha256 = generation_sha256
        while True:
            if current_sha256 in visited or _HEX_SHA256.fullmatch(current_sha256) is None:
                return "pre_v3_history_unresolved"
            visited.add(current_sha256)
            try:
                generation_bytes = self._generation_path(current_sha256).read_bytes()
                if _sha256_bytes(generation_bytes) != current_sha256:
                    return "pre_v3_history_unresolved"
                generation = _decode_json(
                    generation_bytes,
                    reject_duplicate_keys=True,
                )
                self._parse_generation(generation)
                generation = cast("dict[str, Any]", generation)
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
            ):
                return "pre_v3_history_unresolved"

            if generation["legacy_source"] is not None:
                return "current_pair_captured; earlier_overwritten_generations_unresolved"
            parent_sha256 = generation["parent_generation_sha256"]
            if parent_sha256 is None:
                return "no_pre_v3_pair"
            current_sha256 = parent_sha256

    def _load_payload(self) -> dict[str, Any]:
        return self._load_snapshot().payload

    def _load_snapshot(self) -> _OwnershipSnapshot:
        """Return a detached snapshot for callers that may mutate its payload."""
        snapshot = self._load_snapshot_for_claim_query()
        if isinstance(snapshot, _CachedOwnershipSnapshot):
            return _detached_ownership_snapshot(snapshot)
        return snapshot

    def _load_snapshot_for_claim_query(
        self,
    ) -> _OwnershipSnapshot | _CachedOwnershipSnapshot:
        """Read current owner bytes before returning a validated projection."""
        try:
            index_bytes = self.path.read_bytes()
        except FileNotFoundError:
            if self.signature_path.exists():
                raise ValueError("ownership_index_signature_invalid") from None
            return _OwnershipSnapshot(
                payload={
                    "schema_version": OWNERSHIP_INDEX_SCHEMA_VERSION,
                    "mode": OWNERSHIP_MODE_SHARED_CAS,
                    "artifacts": {},
                    "blob_readers": {},
                    "public_read_closures": {},
                },
                signature=None,
                source_format="ephemeral_empty_v2",
                persisted=False,
            )
        try:
            raw = _decode_json(index_bytes, reject_duplicate_keys=True)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise ValueError("ownership_index_document_invalid") from None
        if isinstance(raw, dict) and raw.get("schema_version") == (
            OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION
        ):
            return self._load_generation_snapshot(index_bytes)
        try:
            signature_bytes = self.signature_path.read_bytes()
        except FileNotFoundError:
            raise ValueError("ownership_index_signature_invalid") from None
        return self._parse_legacy_pair(index_bytes, signature_bytes)

    def _parse_legacy_pair(
        self,
        index_bytes: bytes,
        signature_bytes: bytes,
    ) -> _OwnershipSnapshot:
        try:
            raw = _decode_json(index_bytes, reject_duplicate_keys=True)
            signature = _decode_json(signature_bytes, reject_duplicate_keys=True)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise ValueError("ownership_index_signature_invalid") from None
        if not isinstance(raw, dict):
            raise ValueError("ownership_index_signature_invalid")
        schema_version = raw.get("schema_version")
        if "schema_version" not in raw:
            # Historical v1 signatures cover a canonical projection with defaults.
            raw["schema_version"] = _OWNERSHIP_INDEX_SCHEMA_VERSION_V1
            schema_version = _OWNERSHIP_INDEX_SCHEMA_VERSION_V1
        if schema_version == _OWNERSHIP_INDEX_SCHEMA_VERSION_V1:
            raw.setdefault("mode", OWNERSHIP_MODE_SHARED_CAS)
            raw.setdefault("artifacts", {})
            if "blob_readers" in raw or not set(raw).issubset(
                {"schema_version", "mode", "artifacts"}
            ):
                raise ValueError("ownership_index_signature_invalid")
        elif schema_version == _OWNERSHIP_INDEX_SCHEMA_VERSION_V2:
            required_v2_fields = {
                "schema_version",
                "mode",
                "artifacts",
                "blob_readers",
            }
            if not required_v2_fields.issubset(raw):
                raise ValueError("ownership_index_signature_invalid")
            if not isinstance(raw.get("blob_readers"), dict) or not set(raw).issubset(
                required_v2_fields
            ):
                raise ValueError("ownership_index_signature_invalid")
        elif schema_version == OWNERSHIP_INDEX_SCHEMA_VERSION:
            required_v3_fields = {
                "schema_version",
                "mode",
                "artifacts",
                "blob_readers",
                "public_read_closures",
            }
            if set(raw) != required_v3_fields:
                raise ValueError("ownership_index_signature_invalid")
            if not isinstance(raw.get("blob_readers"), dict):
                raise ValueError("ownership_index_signature_invalid")
            try:
                _public_read_closures_mapping(raw)
            except (TypeError, ValueError):
                raise ValueError("ownership_index_signature_invalid") from None
        else:
            raise ValueError("ownership_index_signature_invalid")
        if raw.get("mode") != OWNERSHIP_MODE_SHARED_CAS:
            raise ValueError("ownership_index_signature_invalid")
        try:
            _artifacts_mapping(raw)
            if schema_version in {
                _OWNERSHIP_INDEX_SCHEMA_VERSION_V2,
                OWNERSHIP_INDEX_SCHEMA_VERSION,
            }:
                _blob_readers_mapping(raw)
        except (TypeError, ValueError):
            raise ValueError("ownership_index_signature_invalid") from None
        expected_signature = self._signature_payload(raw, digest=_digest_payload(raw))
        if not isinstance(signature, dict) or signature != expected_signature:
            raise ValueError("ownership_index_signature_invalid")
        return _OwnershipSnapshot(
            payload=raw,
            signature=signature,
            source_format=str(schema_version),
            persisted=True,
            legacy_index_bytes=index_bytes,
            legacy_signature_bytes=signature_bytes,
            payload_sha256=_digest_payload(raw),
            signature_sha256=_digest_payload(signature),
        )

    def _load_generation_snapshot(self, pointer_bytes: bytes) -> _CachedOwnershipSnapshot:
        try:
            pointer = _decode_json(pointer_bytes, reject_duplicate_keys=True)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise ValueError("ownership_index_pointer_invalid") from None
        if (
            not isinstance(pointer, dict)
            or set(pointer) != {"schema_version", "mode", "generation_sha256"}
            or pointer.get("schema_version") != OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION
            or pointer.get("mode") != OWNERSHIP_MODE_SHARED_CAS
            or not isinstance(pointer.get("generation_sha256"), str)
            or _HEX_SHA256.fullmatch(pointer["generation_sha256"]) is None
        ):
            raise ValueError("ownership_index_pointer_invalid")
        generation_sha256 = pointer["generation_sha256"]
        generation_path = self._generation_path(generation_sha256)
        pointer_sha256 = _sha256_bytes(pointer_bytes)
        cache_key = (str(self.root), pointer_sha256, generation_sha256)
        cached = self._snapshot_cache
        try:
            if cached is not None and cached.key == cache_key:
                # Recheck every byte before reusing the decoded projection.
                with generation_path.open("rb", buffering=0) as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if f"sha256:{digest}" != generation_sha256:
                    raise ValueError("ownership_index_generation_invalid")
                return cached

            generation_bytes = generation_path.read_bytes()
            if _sha256_bytes(generation_bytes) != generation_sha256:
                raise ValueError("ownership_index_generation_invalid")
            generation = _decode_json(generation_bytes, reject_duplicate_keys=True)
            snapshot = self._parse_generation(generation)
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ):
            raise ValueError("ownership_index_generation_invalid") from None
        result = _OwnershipSnapshot(
            payload=snapshot.payload,
            signature=snapshot.signature,
            source_format=OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION,
            persisted=True,
            generation_sha256=generation_sha256,
            generation_path=generation_path,
            pointer_sha256=pointer_sha256,
            payload_sha256=snapshot.payload_sha256,
            signature_sha256=snapshot.signature_sha256,
        )
        cached = _cache_ownership_snapshot(cache_key, result)
        self._snapshot_cache = cached
        return cached

    def _parse_generation(self, generation: object) -> _OwnershipSnapshot:
        expected_fields = {
            "schema_version",
            "mode",
            "parent_generation_sha256",
            "payload",
            "payload_sha256",
            "signature",
            "legacy_source",
        }
        if (
            not isinstance(generation, dict)
            or set(generation) != expected_fields
            or generation.get("schema_version") != OWNERSHIP_INDEX_GENERATION_SCHEMA_VERSION
            or generation.get("mode") != OWNERSHIP_MODE_SHARED_CAS
        ):
            raise ValueError("ownership_index_generation_invalid")
        parent_generation_sha256 = generation.get("parent_generation_sha256")
        if parent_generation_sha256 is not None and (
            not isinstance(parent_generation_sha256, str)
            or _HEX_SHA256.fullmatch(parent_generation_sha256) is None
        ):
            raise ValueError("ownership_index_generation_invalid")

        payload = generation.get("payload")
        self._validate_payload(payload)
        payload_sha256 = generation.get("payload_sha256")
        if (
            not isinstance(payload_sha256, str)
            or _HEX_SHA256.fullmatch(payload_sha256) is None
            or _digest_payload(payload) != payload_sha256
        ):
            raise ValueError("ownership_index_generation_invalid")
        signature = generation.get("signature")
        expected_signature = self._signature_payload(payload, digest=payload_sha256)
        if not isinstance(signature, dict) or signature != expected_signature:
            raise ValueError("ownership_index_generation_invalid")

        legacy_source = generation.get("legacy_source")
        if legacy_source is not None:
            if parent_generation_sha256 is not None:
                raise ValueError("ownership_index_generation_invalid")
            legacy_snapshot = self._validate_legacy_source(legacy_source)
            self._validate_legacy_claims_preserved(legacy_snapshot.payload, payload)
        return _OwnershipSnapshot(
            payload=payload,
            signature=signature,
            source_format=OWNERSHIP_INDEX_GENERATION_SCHEMA_VERSION,
            persisted=True,
            payload_sha256=payload_sha256,
            signature_sha256=_digest_payload(signature),
        )

    def _validate_v2_payload(self, payload: object) -> None:
        required_fields = {"schema_version", "mode", "artifacts", "blob_readers"}
        if (
            not isinstance(payload, dict)
            or set(payload) != required_fields
            or payload.get("schema_version") != _OWNERSHIP_INDEX_SCHEMA_VERSION_V2
            or payload.get("mode") != OWNERSHIP_MODE_SHARED_CAS
        ):
            raise ValueError("ownership_index_generation_invalid")
        try:
            _artifacts_mapping(payload)
            _blob_readers_mapping(payload)
        except (TypeError, ValueError):
            raise ValueError("ownership_index_generation_invalid") from None

    def _validate_v3_payload(self, payload: object) -> None:
        required_fields = {
            "schema_version",
            "mode",
            "artifacts",
            "blob_readers",
            "public_read_closures",
        }
        if (
            not isinstance(payload, dict)
            or set(payload) != required_fields
            or payload.get("schema_version") != OWNERSHIP_INDEX_SCHEMA_VERSION
            or payload.get("mode") != OWNERSHIP_MODE_SHARED_CAS
        ):
            raise ValueError("ownership_index_generation_invalid")
        try:
            _artifacts_mapping(payload)
            _blob_readers_mapping(payload)
            _public_read_closures_mapping(payload)
        except (TypeError, ValueError):
            raise ValueError("ownership_index_generation_invalid") from None

    def _validate_payload(self, payload: object) -> None:
        if isinstance(payload, dict) and payload.get("schema_version") == (
            _OWNERSHIP_INDEX_SCHEMA_VERSION_V2
        ):
            self._validate_v2_payload(payload)
            return
        self._validate_v3_payload(payload)

    def _validate_legacy_source(self, legacy_source: object) -> _OwnershipSnapshot:
        fields = {
            "index_bytes_base64",
            "index_bytes_sha256",
            "signature_bytes_base64",
            "signature_bytes_sha256",
        }
        if not isinstance(legacy_source, dict) or set(legacy_source) != fields:
            raise ValueError("ownership_index_generation_invalid")
        try:
            index_bytes = base64.b64decode(legacy_source["index_bytes_base64"], validate=True)
            signature_bytes = base64.b64decode(
                legacy_source["signature_bytes_base64"], validate=True
            )
        except (TypeError, ValueError):
            raise ValueError("ownership_index_generation_invalid") from None
        if (
            base64.b64encode(index_bytes).decode("ascii") != legacy_source["index_bytes_base64"]
            or base64.b64encode(signature_bytes).decode("ascii")
            != legacy_source["signature_bytes_base64"]
            or _sha256_bytes(index_bytes) != legacy_source["index_bytes_sha256"]
            or _sha256_bytes(signature_bytes) != legacy_source["signature_bytes_sha256"]
        ):
            raise ValueError("ownership_index_generation_invalid")
        return self._parse_legacy_pair(index_bytes, signature_bytes)

    @staticmethod
    def _validate_legacy_claims_preserved(
        legacy_payload: dict[str, Any],
        generation_payload: dict[str, Any],
    ) -> None:
        """Require migration to retain every row admitted by the exact old pair."""
        for field, get_mapping in (
            ("artifacts", _artifacts_mapping),
            ("blob_readers", _blob_readers_mapping),
        ):
            legacy_rows_by_id = get_mapping(legacy_payload)
            generation_rows_by_id = get_mapping(generation_payload)
            for artifact_id, legacy_rows in legacy_rows_by_id.items():
                remaining_rows = list(generation_rows_by_id.get(artifact_id, []))
                for legacy_row in legacy_rows:
                    try:
                        remaining_rows.remove(legacy_row)
                    except ValueError:
                        raise ValueError(
                            f"ownership_index_generation_{field}_history_lost"
                        ) from None

    def _write_payload(
        self,
        payload: dict[str, Any],
        *,
        previous_snapshot: _OwnershipSnapshot | None = None,
    ) -> None:
        self._invalidate_claim_cache()
        self._invalidate_snapshot_cache()
        previous = previous_snapshot if previous_snapshot is not None else self._load_snapshot()
        next_payload = dict(payload)
        next_payload["schema_version"] = OWNERSHIP_INDEX_SCHEMA_VERSION
        next_payload["mode"] = OWNERSHIP_MODE_SHARED_CAS
        next_payload.setdefault("artifacts", {})
        next_payload.setdefault("blob_readers", {})
        next_payload.setdefault("public_read_closures", {})
        self._validate_v3_payload(next_payload)

        payload_sha256 = _digest_payload(next_payload)
        signature = self._signature_payload(next_payload, digest=payload_sha256)
        if previous.source_format == OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION:
            parent_generation_sha256 = previous.generation_sha256
            legacy_source: dict[str, str] | None = None
        elif previous.persisted:
            if previous.legacy_index_bytes is None or previous.legacy_signature_bytes is None:
                raise ValueError("ownership_index_signature_invalid")
            parent_generation_sha256 = None
            legacy_source = {
                "index_bytes_base64": base64.b64encode(previous.legacy_index_bytes).decode("ascii"),
                "index_bytes_sha256": _sha256_bytes(previous.legacy_index_bytes),
                "signature_bytes_base64": base64.b64encode(previous.legacy_signature_bytes).decode(
                    "ascii"
                ),
                "signature_bytes_sha256": _sha256_bytes(previous.legacy_signature_bytes),
            }
        else:
            parent_generation_sha256 = None
            legacy_source = None

        generation = {
            "schema_version": OWNERSHIP_INDEX_GENERATION_SCHEMA_VERSION,
            "mode": OWNERSHIP_MODE_SHARED_CAS,
            "parent_generation_sha256": parent_generation_sha256,
            "payload": next_payload,
            "payload_sha256": payload_sha256,
            "signature": signature,
            "legacy_source": legacy_source,
        }
        generation_bytes = _json_bytes(generation)
        generation_sha256 = _sha256_bytes(generation_bytes)
        generation_path = self._generation_path(generation_sha256)
        generations_directory = generation_path.parent
        ensure_directory_durable(generations_directory)
        created = AtomicFileWriter.write_once(
            generation_path,
            generation_bytes,
            durable_parent=True,
        )
        if not created:
            try:
                existing_bytes = generation_path.read_bytes()
            except OSError:
                raise ValueError("ownership_index_generation_invalid") from None
            if existing_bytes != generation_bytes:
                raise ValueError("ownership_index_generation_invalid")
            fsync_directory(generations_directory)

        pointer = {
            "schema_version": OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION,
            "mode": OWNERSHIP_MODE_SHARED_CAS,
            "generation_sha256": generation_sha256,
        }
        pointer_bytes = _json_bytes(pointer)
        try:
            AtomicFileWriter.write_atomic(self.path, pointer_bytes, durable_parent=True)
        except AtomicFileDurabilityError as exc:
            if not exc.replaced:
                raise
            observed_generation_sha256: str | None = None
            try:
                observed = self._load_snapshot()
                observed_generation_sha256 = observed.generation_sha256
            except (OSError, TypeError, ValueError):
                pass
            self._invalidate_snapshot_cache()
            raise OwnershipIndexPublicationIndeterminateError(
                generation_sha256,
                observed_generation_sha256,
            ) from exc
        self._invalidate_claim_cache()
        self._invalidate_snapshot_cache()

    def _signature_payload(self, payload: dict[str, Any], *, digest: str) -> dict[str, Any]:
        index_schema_version = str(payload.get("schema_version") or OWNERSHIP_INDEX_SCHEMA_VERSION)
        if index_schema_version == _OWNERSHIP_INDEX_SCHEMA_VERSION_V1:
            signature_schema_version = _OWNERSHIP_SIGNATURE_SCHEMA_VERSION_V1
        elif index_schema_version == _OWNERSHIP_INDEX_SCHEMA_VERSION_V2:
            signature_schema_version = _OWNERSHIP_SIGNATURE_SCHEMA_VERSION_V2
        elif index_schema_version == OWNERSHIP_INDEX_SCHEMA_VERSION:
            signature_schema_version = OWNERSHIP_SIGNATURE_SCHEMA_VERSION
        else:
            raise ValueError("ownership_index_signature_invalid")
        signed_statement = {
            "schema_version": signature_schema_version,
            "mode": OWNERSHIP_MODE_SHARED_CAS,
            "index_sha256": digest,
            "index_schema_version": index_schema_version,
            "algorithm": "sha256-local-integrity",
            "key_id": "local-cas-ownership-index",
        }
        signature = _digest_payload(signed_statement)
        return {**signed_statement, "signature": signature}


# Include the full receiver dispatch of the per-view reader and generation token.
# A pointer generation can also validate its embedded historical pair.
_STOCK_MANIFEST_OWNERSHIP_READERS = tuple(
    (name, vars(ArtifactOwnershipIndex)[name])
    for name in (
        "evidence",
        "is_owned_by",
        "is_view_owned_by",
        "owners_for",
        "_claim_rows_for_query",
        "_capture_scoped_manifest_ownership",
        "_current_generation_token",
        "_generation_token_for_snapshot",
        "_load_snapshot_for_claim_query",
        "_load_generation_snapshot",
        "_generation_path",
        "_parse_generation",
        "_validate_payload",
        "_validate_v2_payload",
        "_validate_v3_payload",
        "_signature_payload",
        "_validate_legacy_source",
        "_parse_legacy_pair",
        "_validate_legacy_claims_preserved",
    )
)

_STOCK_SELECTED_BLOB_VIEW_READERS = _STOCK_MANIFEST_OWNERSHIP_READERS + tuple(
    (name, vars(ArtifactOwnershipIndex)[name])
    for name in (
        "require_blob_reader",
        "is_blob_readable_by",
        "require_view_owner",
        "_require_blob_reader_and_view_owner",
    )
)


def _has_stock_ownership_readers(
    index: ArtifactOwnershipIndex,
    readers: tuple[tuple[str, object], ...],
) -> bool:
    if type(index) is not ArtifactOwnershipIndex:
        return False
    class_members = vars(ArtifactOwnershipIndex)
    if (
        ArtifactOwnershipIndex.__getattribute__ is not object.__getattribute__
        or "__getattr__" in class_members
    ):
        return False
    instance_members = vars(index)
    return all(
        name not in instance_members and class_members.get(name) is original
        for name, original in readers
    )


def _has_stock_selected_blob_view_readers(index: ArtifactOwnershipIndex) -> bool:
    """Identify the unmodified reader for an owned blob and exact view pair."""
    return _has_stock_ownership_readers(index, _STOCK_SELECTED_BLOB_VIEW_READERS)


def _capture_stock_scoped_manifest_ownership(
    index: ArtifactOwnershipIndex,
    *,
    tenant_id: str,
    cell_id: str | None,
) -> tuple[Callable[[ArtifactID, str | None], bool], str] | None:
    """Use one generation when the complete ownership read path is stock."""
    if not _has_stock_ownership_readers(index, _STOCK_MANIFEST_OWNERSHIP_READERS):
        return None
    return index._capture_scoped_manifest_ownership(tenant_id=tenant_id, cell_id=cell_id)


def _coerce_artifact_id(value: ArtifactID | str) -> ArtifactID:
    if type.__subclasscheck__(ArtifactID, type(value)):
        return cast("ArtifactID", value)
    return ArtifactID.model_validate(value)


def _artifacts_mapping(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return _validated_claim_mapping(
        payload.get("artifacts"),
        allow_manifest_views=True,
    )


def _blob_readers_mapping(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    if payload.get("schema_version") == _OWNERSHIP_INDEX_SCHEMA_VERSION_V1:
        return {}
    return _validated_claim_mapping(
        payload.get("blob_readers"),
        allow_manifest_views=False,
    )


def _public_read_closures_mapping(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Validate the current per-record release closures without treating them as signatures."""
    raw = payload.get("public_read_closures")
    if raw is None and payload.get("schema_version") in {
        _OWNERSHIP_INDEX_SCHEMA_VERSION_V1,
        _OWNERSHIP_INDEX_SCHEMA_VERSION_V2,
    }:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("public_read_closures_invalid")
    for record_id, closure in raw.items():
        if not _PUBLIC_RECORD_ID.fullmatch(record_id):
            raise ValueError("public_read_closure_identity_invalid")
        fields = {
            "schema_version",
            "record_id",
            "purpose",
            "audience",
            "store_identity",
            "status",
            "epoch",
            "operation_refs",
            "issued_at",
            "revoked_at",
        }
        if (
            not isinstance(closure, dict)
            or set(closure) != fields
            or closure.get("schema_version") != _PUBLIC_READ_CLOSURE_SCHEMA_VERSION
            or closure.get("record_id") != record_id
            or closure.get("purpose") != "governed_public_record_replay"
            or closure.get("audience") != "governed_public_owner_internal"
            or not isinstance(closure.get("store_identity"), str)
            or _HEX_SHA256.fullmatch(closure["store_identity"]) is None
            or closure.get("status") not in {"active", "revoked"}
            or type(closure.get("epoch")) is not int
            or closure["epoch"] < 1
            or not isinstance(closure.get("issued_at"), str)
            or not closure["issued_at"].strip()
        ):
            raise ValueError("public_read_closure_invalid")
        operation_refs = closure.get("operation_refs")
        if not isinstance(operation_refs, list) or not operation_refs:
            raise ValueError("public_read_closure_invalid")
        if _normalize_public_read_operation_refs(operation_refs) != operation_refs:
            raise ValueError("public_read_closure_operation_refs_invalid")
        revoked_at = closure.get("revoked_at")
        if closure["status"] == "active" and revoked_at is not None:
            raise ValueError("public_read_closure_revocation_invalid")
        if closure["status"] == "revoked" and (
            not isinstance(revoked_at, str) or not revoked_at.strip()
        ):
            raise ValueError("public_read_closure_revocation_invalid")
    return raw


def _normalize_public_read_operation_refs(
    operation_refs: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    items = list(operation_refs)
    rows: set[tuple[str, str, str, str, str | None]] = set()
    for row in items:
        if not isinstance(row, dict) or set(row) != {
            "operation",
            "artifact_id",
            "kind",
            "media_type",
            "manifest_profile_sha256",
        }:
            raise ValueError("public_read_closure_operation_ref_invalid")
        operation = row["operation"]
        if not isinstance(operation, str) or operation not in _PUBLIC_READ_OPERATIONS:
            raise ValueError("public_read_closure_operation_invalid")
        try:
            artifact_id = str(ArtifactID.model_validate(row["artifact_id"]))
        except (TypeError, ValueError):
            raise ValueError("public_read_closure_artifact_id_invalid") from None
        kind = row["kind"]
        media_type = row["media_type"]
        profile = row["manifest_profile_sha256"]
        if (
            not isinstance(kind, str)
            or not kind.strip()
            or not isinstance(media_type, str)
            or not media_type.strip()
            or (
                profile is not None
                and (not isinstance(profile, str) or _HEX_SHA256.fullmatch(profile) is None)
            )
        ):
            raise ValueError("public_read_closure_artifact_ref_invalid")
        rows.add((operation, artifact_id, kind, media_type, profile))
    if len(rows) != len(items):
        raise ValueError("public_read_closure_operation_ref_duplicate")
    return [
        {
            "operation": operation,
            "artifact_id": artifact_id,
            "kind": kind,
            "media_type": media_type,
            "manifest_profile_sha256": profile,
        }
        for operation, artifact_id, kind, media_type, profile in sorted(
            rows,
            key=lambda item: (
                item[0],
                item[1],
                item[2],
                item[3],
                item[4] or "",
            ),
        )
    ]


def _public_read_operation_ref(
    operation: str,
    ref_identity: tuple[str, str, str, str | None],
) -> dict[str, Any]:
    artifact_id, kind, media_type, profile = ref_identity
    return {
        "operation": operation,
        "artifact_id": artifact_id,
        "kind": kind,
        "media_type": media_type,
        "manifest_profile_sha256": profile,
    }


def _copy_public_read_closure(closure: dict[str, Any]) -> dict[str, Any]:
    return {
        **closure,
        "operation_refs": [dict(row) for row in closure["operation_refs"]],
    }


def _validated_claim_mapping(
    raw: object,
    *,
    allow_manifest_views: bool,
) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(raw, dict):
        raise ValueError("ownership_index_signature_invalid")
    result: dict[str, list[dict[str, Any]]] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError("ownership_index_signature_invalid")
        try:
            artifact_id = str(_coerce_artifact_id(key))
        except (TypeError, ValueError):
            raise ValueError("ownership_index_signature_invalid") from None
        if artifact_id != key or not isinstance(value, list) or not value:
            raise ValueError("ownership_index_signature_invalid")
        records: list[dict[str, Any]] = []
        for record in value:
            if not isinstance(record, dict):
                raise ValueError("ownership_index_signature_invalid")
            allowed_fields = {"tenant_id", "claimed_at", "cell_id", "writer"}
            if allow_manifest_views:
                allowed_fields.add("manifest_profile_sha256")
            if set(record).difference(allowed_fields):
                raise ValueError("ownership_index_signature_invalid")
            tenant_id = record.get("tenant_id")
            claimed_at = record.get("claimed_at")
            if (
                not isinstance(tenant_id, str)
                or not tenant_id.strip()
                or not isinstance(claimed_at, str)
                or not claimed_at.strip()
            ):
                raise ValueError("ownership_index_signature_invalid")
            if "cell_id" in record and (
                not isinstance(record["cell_id"], str) or not record["cell_id"].strip()
            ):
                raise ValueError("ownership_index_signature_invalid")
            if "writer" in record and (
                not isinstance(record["writer"], str) or not record["writer"].strip()
            ):
                raise ValueError("ownership_index_signature_invalid")
            if "manifest_profile_sha256" in record:
                try:
                    _validate_profile_sha256(record["manifest_profile_sha256"])
                except (TypeError, ValueError):
                    raise ValueError("ownership_index_signature_invalid") from None
            records.append(dict(record))
        result[artifact_id] = records
    return result


def _owner_label(tenant_id: object, cell_id: object | None = None) -> str:
    tenant = str(tenant_id or "").strip() or "<missing>"
    cell = _normal_cell_id(str(cell_id)) if cell_id is not None else None
    return f"{tenant}/{cell}" if cell else tenant


def _digest_payload(payload: object) -> str:
    data = to_canonical_bytes(payload, CanonSpec(forbid_floats=False))
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()
    except OSError:
        return None


def _decode_json(data: bytes, *, reject_duplicate_keys: bool = False) -> object:
    text = data.decode("utf-8")
    if not reject_duplicate_keys:
        return json.loads(text)

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise _DuplicateJSONKeyError("duplicate_json_key")
            value[key] = item
        return value

    return json.loads(text, object_pairs_hook=unique_object)


def _load_json_file(path: Path) -> object:
    try:
        return _decode_json(path.read_bytes(), reject_duplicate_keys=True)
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    except _DuplicateJSONKeyError:
        raise ValueError("ownership_index_document_invalid") from None


__all__ = [
    "OWNERSHIP_EVIDENCE_SCHEMA_VERSION_V3",
    "OWNERSHIP_INDEX_FORMAT_POINTER_GENERATION_V1",
    "OWNERSHIP_INDEX_GENERATION_SCHEMA_VERSION",
    "OWNERSHIP_INDEX_POINTER_SCHEMA_VERSION",
    "OWNERSHIP_INDEX_SCHEMA_VERSION",
    "OWNERSHIP_MODE_SHARED_CAS",
    "OWNERSHIP_SIGNATURE_SCHEMA_VERSION",
    "ArtifactOwnershipError",
    "ArtifactOwnershipIndex",
    "OwnershipIndexPublicationIndeterminateError",
]
