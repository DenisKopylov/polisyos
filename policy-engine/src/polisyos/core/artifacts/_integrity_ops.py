"""Shared integrity verification helpers for artifact stores."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from ..canon import content_hash
from .manifest import ArtifactManifest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .ids import ArtifactID


class VerificationReport(BaseModel):
    """Report byte-level CAS integrity for one artifact/blob-manifest pair."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    artifact_id: str
    expected_sha256_hex: str
    actual_sha256_hex: str | None = None
    byte_size: int | None = None
    error: str | None = None


class ArtifactIntegrityError(ValueError):
    """Raised when a stored blob or manifest fails read-time integrity validation."""


class ArtifactReadBoundsError(ValueError):
    """Raised when a bounded CAS read observes a member larger than its byte limit."""

    def __init__(
        self,
        *,
        member: str,
        observed_bytes: int,
        max_bytes: int,
        bytes_read: int | None = None,
    ) -> None:
        """Retain actual member size separately from bytes transferred before refusal."""
        self.member = member
        self.observed_bytes = observed_bytes
        self.max_bytes = max_bytes
        self.bytes_read = bytes_read
        super().__init__(f"cas_{member}_read_limit_exceeded")


@dataclass(frozen=True, slots=True)
class ArtifactStoreReadUsage:
    """Immutable owner receipt for one bounded filesystem-store read attempt.

    Counts describe bytes transferred through the selected store API. They do
    not claim OS or device I/O. ``None`` means an attempted phase could not be
    measured exactly; callers must not turn it into zero or admit a positive
    aggregate budget on that basis.
    """

    observed_manifest_selection_bytes: int | None
    observed_manifest_verification_bytes: int | None
    observed_payload_bytes: int | None
    observed_payload_size: int | None
    payload_integrity_verified: bool
    failure_stage: str | None
    cleanup_failure_stage: str | None = None
    cleanup_exception_type: str | None = None
    cleanup_exception_code: str | None = None
    _seal: object | None = dataclass_field(default=None, repr=False, compare=False)

    @property
    def observed_source_bytes(self) -> int | None:
        """Return exact transfers across all phases, or ``None`` if any are unknown."""
        values = (
            self.observed_manifest_selection_bytes,
            self.observed_manifest_verification_bytes,
            self.observed_payload_bytes,
        )
        if any(type(value) is not int or value < 0 for value in values):
            return None
        return sum(values)


_ARTIFACT_STORE_READ_USAGE_SEAL = object()


def _artifact_store_read_usage(
    *,
    observed_manifest_selection_bytes: int | None,
    observed_manifest_verification_bytes: int | None,
    observed_payload_bytes: int | None,
    observed_payload_size: int | None,
    payload_integrity_verified: bool,
    failure_stage: str | None,
) -> ArtifactStoreReadUsage:
    """Create the sealed immutable receipt used by the filesystem owner."""
    return ArtifactStoreReadUsage(
        observed_manifest_selection_bytes=observed_manifest_selection_bytes,
        observed_manifest_verification_bytes=observed_manifest_verification_bytes,
        observed_payload_bytes=observed_payload_bytes,
        observed_payload_size=observed_payload_size,
        payload_integrity_verified=payload_integrity_verified,
        failure_stage=failure_stage,
        _seal=_ARTIFACT_STORE_READ_USAGE_SEAL,
    )


def _is_artifact_store_read_usage(value: object) -> bool:
    """Recognize only receipts created by this module's owner factory."""
    return (
        type(value) is ArtifactStoreReadUsage
        and value._seal is _ARTIFACT_STORE_READ_USAGE_SEAL
        and type(value.payload_integrity_verified) is bool
        and all(
            item is None or (type(item) is int and item >= 0)
            for item in (
                value.observed_manifest_selection_bytes,
                value.observed_manifest_verification_bytes,
                value.observed_payload_bytes,
                value.observed_payload_size,
            )
        )
        and (value.failure_stage is None or type(value.failure_stage) is str)
        and (value.cleanup_failure_stage is None or type(value.cleanup_failure_stage) is str)
        and (value.cleanup_exception_type is None or type(value.cleanup_exception_type) is str)
        and (value.cleanup_exception_code is None or type(value.cleanup_exception_code) is str)
    )


@dataclass(frozen=True, slots=True)
class ArtifactBoundedManifestRead:
    """Exact raw manifest bytes and the filesystem owner's transfer receipt."""

    raw_manifest_bytes: bytes
    usage: ArtifactStoreReadUsage


class ArtifactBoundedManifestReadError(ValueError):
    """Bounded manifest refusal with the exact owner usage available at failure."""

    def __init__(
        self,
        code: str,
        *,
        usage: ArtifactStoreReadUsage,
        original_exception: Exception,
    ) -> None:
        """Retain the typed owner receipt and original failure identity."""
        self.code = code
        self.usage = usage
        self.original_exception_type = type(original_exception).__name__
        self.original_exception = original_exception
        super().__init__(code)


class ArtifactMemberReadBoundsError(ArtifactReadBoundsError):
    """Refuse an oversized selected blob before unbounded member consumption."""

    def __init__(
        self,
        *,
        observed_member_size: int,
        max_member_bytes: int,
        observed_manifest_verification_bytes: int,
        observed_payload_bytes: int = 0,
    ) -> None:
        """Retain owner-measured metadata and payload transfers at refusal."""
        super().__init__(
            member="blob",
            observed_bytes=observed_member_size,
            max_bytes=max_member_bytes,
            bytes_read=observed_payload_bytes,
        )
        self.observed_member_size = observed_member_size
        self.max_member_bytes = max_member_bytes
        self.observed_manifest_verification_bytes = observed_manifest_verification_bytes
        self.observed_payload_bytes = observed_payload_bytes
        self.payload_integrity_verified = False


class ArtifactMemberReadIntegrityError(ArtifactIntegrityError):
    """Refuse a bounded member after exact-source integrity or selection drift."""

    def __init__(
        self,
        code: str,
        *,
        observed_manifest_verification_bytes: int,
        observed_payload_bytes: int,
        observed_payload_size: int | None,
        payload_integrity_verified: bool = False,
    ) -> None:
        """Retain owner-measured use without claiming the refused payload is trusted."""
        self.code = code
        self.observed_manifest_verification_bytes = observed_manifest_verification_bytes
        self.observed_payload_bytes = observed_payload_bytes
        self.observed_payload_size = observed_payload_size
        self.payload_integrity_verified = payload_integrity_verified
        super().__init__(code)


@dataclass(frozen=True)
class VerifiedArtifactSnapshot:
    """Immutable bytes/manifest view produced by one filesystem read."""

    data: bytes
    manifest_bytes: bytes
    actual_sha256_hex: str
    byte_size: int


def validate_manifest_identity(
    artifact_id: ArtifactID,
    manifest: ArtifactManifest,
) -> None:
    """Fail closed when a manifest is not bound to the requested artifact."""
    if str(manifest.artifact_id) != str(artifact_id):
        raise ArtifactIntegrityError(
            f"Manifest artifact_id mismatch for {artifact_id}: {manifest.artifact_id}"
        )
    if manifest.integrity.sha256 != artifact_id.hex:
        raise ArtifactIntegrityError(
            f"Manifest integrity mismatch for {artifact_id}: {manifest.integrity.sha256}"
        )


def validate_read_integrity(
    artifact_id: ArtifactID,
    data: bytes,
    manifest: ArtifactManifest,
) -> None:
    """Verify manifest binding, blob digest, and byte-size agreement."""
    actual = content_hash(data)
    _validate_read_integrity_with_digest(
        artifact_id,
        data=data,
        manifest=manifest,
        actual_sha256_hex=actual,
    )


def _validate_read_integrity_with_digest(
    artifact_id: ArtifactID,
    *,
    data: bytes,
    manifest: ArtifactManifest,
    actual_sha256_hex: str,
) -> None:
    """Validate a loaded pair without recomputing a caller-independent digest."""
    _validate_integrity_measurements(
        artifact_id,
        byte_size=len(data),
        manifest=manifest,
        actual_sha256_hex=actual_sha256_hex,
    )


def _validate_integrity_measurements(
    artifact_id: ArtifactID,
    *,
    byte_size: int,
    manifest: ArtifactManifest,
    actual_sha256_hex: str,
) -> None:
    """Validate measured content and manifest identity without loading the blob."""
    validate_manifest_identity(artifact_id, manifest)
    if actual_sha256_hex != artifact_id.hex:
        raise ArtifactIntegrityError(f"Blob sha256 mismatch for {artifact_id}: {actual_sha256_hex}")
    if manifest.byte_size != byte_size:
        raise ArtifactIntegrityError(
            f"Manifest byte_size mismatch for {artifact_id}: "
            f"expected {manifest.byte_size}, got {byte_size}"
        )


def read_verified_blob(
    artifact_id: ArtifactID,
    blob_path: Path,
    *,
    load_manifest: Callable[[ArtifactID], ArtifactManifest],
    record_integrity_failure: Callable[..., None] | None = None,
) -> bytes:
    """Read one blob from disk and enforce mandatory integrity validation."""
    if not blob_path.exists():
        raise FileNotFoundError(f"Artifact not found: {artifact_id.hex}")
    data = blob_path.read_bytes()
    manifest = load_manifest(artifact_id)
    try:
        validate_read_integrity(artifact_id, data, manifest)
    except ArtifactIntegrityError as exc:
        if record_integrity_failure is not None:
            record_integrity_failure(reason=type(exc).__name__)
        raise
    return data


def load_verified_artifact_snapshot(
    artifact_id: ArtifactID,
    *,
    blob_path: Path,
    manifest_path: Path,
    record_integrity_failure: Callable[..., None] | None = None,
) -> VerifiedArtifactSnapshot:
    """Read and validate one immutable blob/manifest snapshot.

    The raw manifest bytes are retained for signing so that the verifier sees
    exactly the bytes that were validated and not a re-serialized model.
    """
    if not blob_path.exists():
        raise FileNotFoundError(f"Artifact not found: {artifact_id.hex}")
    if not manifest_path.exists():
        raise FileNotFoundError(f"Manifest not found: {artifact_id.hex}")

    data = blob_path.read_bytes()
    manifest_bytes = manifest_path.read_bytes()
    manifest = ArtifactManifest.model_validate_json(manifest_bytes)
    actual = content_hash(data)
    try:
        _validate_read_integrity_with_digest(
            artifact_id,
            data=data,
            manifest=manifest,
            actual_sha256_hex=actual,
        )
    except ArtifactIntegrityError as exc:
        if record_integrity_failure is not None:
            record_integrity_failure(reason=type(exc).__name__)
        raise
    return VerifiedArtifactSnapshot(
        data=data,
        manifest_bytes=manifest_bytes,
        actual_sha256_hex=actual,
        byte_size=len(data),
    )


def verify_filesystem_artifact(
    artifact_id: ArtifactID,
    *,
    blob_path: Path,
    manifest_path: Path,
) -> VerificationReport:
    """Build a verification report for a filesystem-backed artifact pair."""
    try:
        if not blob_path.exists():
            return VerificationReport(
                ok=False,
                artifact_id=str(artifact_id),
                expected_sha256_hex=artifact_id.hex,
                error="blob missing",
            )
        if not manifest_path.exists():
            return VerificationReport(
                ok=False,
                artifact_id=str(artifact_id),
                expected_sha256_hex=artifact_id.hex,
                error="manifest missing",
            )

        digest = hashlib.sha256()
        byte_size = 0
        with blob_path.open("rb") as blob:
            opened = os.fstat(blob.fileno())
            while chunk := blob.read(1024 * 1024):
                digest.update(chunk)
                byte_size += len(chunk)
            after = os.fstat(blob.fileno())
            selected = blob_path.stat()

        def signature(st: os.stat_result) -> tuple[int, int, int, int, int]:
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

        if signature(opened) != signature(after) or signature(after) != signature(selected):
            return VerificationReport(
                ok=False,
                artifact_id=str(artifact_id),
                expected_sha256_hex=artifact_id.hex,
                byte_size=byte_size,
                error="blob changed during verification",
            )
        actual = digest.hexdigest()
        if actual != artifact_id.hex:
            return VerificationReport(
                ok=False,
                artifact_id=str(artifact_id),
                expected_sha256_hex=artifact_id.hex,
                actual_sha256_hex=actual,
                byte_size=byte_size,
                error="sha256 mismatch",
            )

        try:
            manifest = ArtifactManifest.model_validate_json(manifest_path.read_text("utf-8"))
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return VerificationReport(
                ok=False,
                artifact_id=str(artifact_id),
                expected_sha256_hex=artifact_id.hex,
                actual_sha256_hex=actual,
                byte_size=byte_size,
                error=f"manifest invalid: {exc}",
            )

        try:
            _validate_integrity_measurements(
                artifact_id, byte_size=byte_size, manifest=manifest, actual_sha256_hex=actual
            )
        except ArtifactIntegrityError as exc:
            return VerificationReport(
                ok=False,
                artifact_id=str(artifact_id),
                expected_sha256_hex=artifact_id.hex,
                actual_sha256_hex=actual,
                byte_size=byte_size,
                error=_normalize_verification_error(str(exc)),
            )
        return VerificationReport(
            ok=True,
            artifact_id=str(artifact_id),
            expected_sha256_hex=artifact_id.hex,
            actual_sha256_hex=actual,
            byte_size=byte_size,
        )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return VerificationReport(
            ok=False,
            artifact_id=str(artifact_id),
            expected_sha256_hex=artifact_id.hex,
            error=str(exc),
        )


def verify_loaded_artifact(
    artifact_id: ArtifactID,
    *,
    load_bytes: Callable[[ArtifactID], bytes],
    load_manifest: Callable[[ArtifactID], ArtifactManifest],
) -> VerificationReport:
    """Build a verification report for a backend that loads bytes/manifests via callables."""
    try:
        data = load_bytes(artifact_id)
        manifest = load_manifest(artifact_id)
    except (
        AttributeError,
        FileNotFoundError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as exc:
        return VerificationReport(
            ok=False,
            artifact_id=str(artifact_id),
            expected_sha256_hex=artifact_id.hex,
            error=str(exc),
        )
    return verification_report_from_loaded_artifact(
        artifact_id,
        data=data,
        manifest=manifest,
    )


def verification_report_from_loaded_artifact(
    artifact_id: ArtifactID,
    *,
    data: bytes,
    manifest: ArtifactManifest,
) -> VerificationReport:
    """Convert already-loaded bytes/manifest data into a stable integrity report."""
    return _verification_report_from_loaded_artifact_with_digest(
        artifact_id,
        data=data,
        manifest=manifest,
        actual_sha256_hex=content_hash(data),
    )


def _verification_report_from_loaded_artifact_with_digest(
    artifact_id: ArtifactID,
    *,
    data: bytes,
    manifest: ArtifactManifest,
    actual_sha256_hex: str,
) -> VerificationReport:
    """Build a report from a digest computed by this module's local reader."""
    actual = actual_sha256_hex
    try:
        _validate_read_integrity_with_digest(
            artifact_id,
            data=data,
            manifest=manifest,
            actual_sha256_hex=actual,
        )
    except ArtifactIntegrityError as exc:
        return VerificationReport(
            ok=False,
            artifact_id=str(artifact_id),
            expected_sha256_hex=artifact_id.hex,
            actual_sha256_hex=actual,
            byte_size=len(data),
            error=_normalize_verification_error(str(exc)),
        )
    return VerificationReport(
        ok=True,
        artifact_id=str(artifact_id),
        expected_sha256_hex=artifact_id.hex,
        actual_sha256_hex=actual,
        byte_size=len(data),
    )


def _normalize_verification_error(detail: str) -> str:
    if "Blob sha256 mismatch" in detail:
        return "sha256 mismatch"
    if "byte_size mismatch" in detail:
        return "byte_size mismatch"
    if "Manifest " in detail:
        return "manifest integrity mismatch"
    return detail


__all__ = [
    "ArtifactIntegrityError",
    "ArtifactReadBoundsError",
    "VerificationReport",
    "VerifiedArtifactSnapshot",
    "load_verified_artifact_snapshot",
    "read_verified_blob",
    "validate_manifest_identity",
    "validate_read_integrity",
    "verification_report_from_loaded_artifact",
    "verify_filesystem_artifact",
    "verify_loaded_artifact",
]
