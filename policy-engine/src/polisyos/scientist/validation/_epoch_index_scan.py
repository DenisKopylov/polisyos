"""Bounded mechanical scans of the Decision Validity epoch owner index.

This helper only inventories and transfers owner-index bytes. It does not
decode a batch, verify CAS evidence, establish a complete authority
denominator, or publish a Claim result. The producer supplies an opaque owner
identity and generation token; callers must capture each token under the real
owner transaction and retain their own final owner fence.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    FileSystemCAS,
    InventoryResourceProfile,
    open_inventory_scratch_index,
)

_OWNER_INDEX_DIRS = (("completed", "epoch_receipts"), ("pending", "epoch_pending"))
_INDEX_NAME = re.compile(r"^[0-9a-f]{64}\.json$")
_ATOMIC_TEMP_NAME = re.compile(r"^\.[0-9a-f]{64}\.json\.[0-9a-f]{32}\.tmp$")
_CHUNK_BYTES = 64 * 1024


class _DigestAccumulator(Protocol):
    def update(self, data: bytes, /) -> None: ...

    def hexdigest(self) -> str: ...


@dataclass(frozen=True, slots=True)
class EpochIndexOwnerToken:
    """Opaque identity and generation supplied by the real owner.

    This value is a concurrency binding only. It is not a verification receipt
    or an authority claim.
    """

    owner_identity: str
    generation: str

    def __post_init__(self) -> None:
        if (
            type(self.owner_identity) is not str
            or not self.owner_identity
            or type(self.generation) is not str
            or not self.generation
        ):
            raise ValueError("epoch_index_owner_token_invalid")


@dataclass(frozen=True, slots=True)
class EpochIndexRecordBytes:
    """One bounded owner record's raw bytes for caller-owned validation."""

    phase: Literal["completed", "pending"]
    name: str
    content_sha256: str
    raw_bytes: bytes


@dataclass(frozen=True, slots=True)
class EpochIndexScanSummary:
    """Mechanical scan counters returned only after a full successful pass.

    Counts and digests describe the bytes observed by this helper. They do not
    establish owner authority or receipt validity.
    """

    owner_token: EpochIndexOwnerToken
    completed_count: int
    pending_count: int
    records_sha256: str


@dataclass(frozen=True, slots=True)
class EpochIndexScanRequest:
    """Typed owner instructions for one provisional epoch index scan."""

    owner_root: Path
    scratch_directory: Path
    scratch_slot_id: str
    scratch_max_bytes: int | None
    resource_profile: InventoryResourceProfile
    max_record_bytes: int
    capture_owner_token: Callable[[], EpochIndexOwnerToken]
    process_record: Callable[[EpochIndexRecordBytes], None]
    stop_probe: Callable[[], None] | None = None


def scan_epoch_owner_index(
    *,
    owner_root: Path,
    scratch_owner: FileSystemCAS,
    scratch_directory: Path,
    scratch_slot_id: str,
    scratch_max_bytes: int | None,
    resource_profile: InventoryResourceProfile,
    max_record_bytes: int,
    capture_owner_token: Callable[[], EpochIndexOwnerToken],
    process_record: Callable[[EpochIndexRecordBytes], None],
    stop_probe: Callable[[], None] | None = None,
) -> EpochIndexScanSummary:
    """Process both epoch index directories with bounded scratch and memory.

    The SQLite scratch database stores only `(phase, filename)` values and
    imposes deterministic ordering. Record payloads are read through
    ``O_NOFOLLOW`` file descriptors, individually bounded by the required
    ``max_record_bytes`` ceiling, and passed to ``process_record`` one at a
    time. A second names-and-bytes pass detects changes during the scan.

    Callers must stage callback results as provisional. They may publish or
    treat them as current only after this function returns successfully and a
    final, independently acquired owner fence confirms the same token. A
    crashed scan is restarted from the beginning; this helper does not claim
    checkpoint or resume semantics.

    Args:
        owner_root: Exact owner directory containing ``epoch_receipts`` and
            ``epoch_pending``.
        scratch_owner: Stock CAS that owns the bounded inventory scratch slot.
        scratch_directory: Selected scratch filesystem.
        scratch_slot_id: Stable caller-owned slot ID for crash cleanup.
        scratch_max_bytes: Optional caller ceiling that may narrow the profile.
        resource_profile: Required owner-selected memory, disk, and reserve
            profile for SQLite scratch.
        max_record_bytes: Required per-record read ceiling, independent from
            the number of owner records.
        capture_owner_token: Callback that obtains the producer's owner
            identity and generation under the real owner transaction.
        process_record: Caller-owned decoder/verifier/consumer for one record.
            Its effects must remain provisional until a successful return.
        stop_probe: Optional cancellation or authorization-loss check.

    Returns:
        Mechanical row counts and a digest, only after complete exhaustion and
        matching pre/post source and owner tokens.

    Raises:
        ArtifactIntegrityError: An invalid source, resource refusal, changed
            inventory, cancellation, callback failure, or incomplete pass.
        ValueError: A malformed caller-selected resource ceiling or token.
    """
    if not isinstance(owner_root, Path) or not isinstance(scratch_directory, Path):
        raise ValueError("epoch_index_path_invalid")
    if type(scratch_slot_id) is not str or not scratch_slot_id:
        raise ValueError("epoch_index_scratch_slot_invalid")
    if type(max_record_bytes) is not int or max_record_bytes < 1:
        raise ValueError("epoch_index_record_limit_invalid")
    if type(resource_profile) is not InventoryResourceProfile:
        raise ValueError("epoch_index_resource_profile_invalid")
    if scratch_max_bytes is not None and (
        type(scratch_max_bytes) is not int or scratch_max_bytes < 1
    ):
        raise ValueError("epoch_index_scratch_limit_invalid")
    if (
        resource_profile.work.memory_bytes_per_unit
        < 2 * max_record_bytes + resource_profile.sqlite_cache_bytes
    ):
        raise ValueError("epoch_index_record_limit_exceeds_work_profile")

    token_before = _capture_token(capture_owner_token)
    root_path = Path(os.path.abspath(owner_root))
    root_fd, directory_fds, directory_identities = _open_owner_directories(root_path)
    try:
        digest = hashlib.sha256()
        completed_count = 0
        pending_count = 0
        with open_inventory_scratch_index(
            scratch_owner,
            operation="decision_validity.epoch_owner_index",
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            scratch_slot_id=scratch_slot_id,
            resource_profile=resource_profile,
        ) as database:
            _create_name_table(database, "epoch_names")
            for phase, directory_name in _OWNER_INDEX_DIRS:
                _capture_names(
                    database,
                    table="epoch_names",
                    phase=phase,
                    directory_name=directory_name,
                    owner_fd=root_fd,
                    expected_identity=directory_identities[directory_name],
                    stop_probe=stop_probe,
                )
            _commit(database)

            for phase, name in _ordered_names(database, "epoch_names"):
                _probe(stop_probe)
                directory_name = _directory_for_phase(phase)
                raw_bytes = _read_owner_record(
                    directory_fds[directory_name],
                    name,
                    max_record_bytes=max_record_bytes,
                    stop_probe=stop_probe,
                )
                content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                _update_scan_digest(digest, phase, name, raw_bytes, content_sha256)
                record = EpochIndexRecordBytes(
                    phase=phase,
                    name=name,
                    content_sha256="sha256:" + content_sha256,
                    raw_bytes=raw_bytes,
                )
                try:
                    process_record(record)
                except Exception as error:
                    raise ArtifactIntegrityError("epoch_index_record_consumer_failed") from error
                if phase == "completed":
                    completed_count += 1
                else:
                    pending_count += 1

            processed_digest = digest.hexdigest()
            _create_name_table(database, "epoch_names_after")
            for phase, directory_name in _OWNER_INDEX_DIRS:
                _capture_names(
                    database,
                    table="epoch_names_after",
                    phase=phase,
                    directory_name=directory_name,
                    owner_fd=root_fd,
                    expected_identity=directory_identities[directory_name],
                    stop_probe=stop_probe,
                )
            _commit(database)
            if _tables_differ(database, "epoch_names", "epoch_names_after"):
                raise ArtifactIntegrityError("epoch_index_names_changed_during_scan")

            rechecked_digest = hashlib.sha256()
            for phase, name in _ordered_names(database, "epoch_names"):
                _probe(stop_probe)
                directory_name = _directory_for_phase(phase)
                raw_bytes = _read_owner_record(
                    directory_fds[directory_name],
                    name,
                    max_record_bytes=max_record_bytes,
                    stop_probe=stop_probe,
                )
                content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                _update_scan_digest(rechecked_digest, phase, name, raw_bytes, content_sha256)
            if rechecked_digest.hexdigest() != processed_digest:
                raise ArtifactIntegrityError("epoch_index_bytes_changed_during_scan")

        _check_owner_directories(root_path, root_fd, directory_identities)
        token_after = _capture_token(capture_owner_token)
        if token_after != token_before:
            raise ArtifactIntegrityError("epoch_index_owner_changed_during_scan")
        return EpochIndexScanSummary(
            owner_token=token_before,
            completed_count=completed_count,
            pending_count=pending_count,
            records_sha256="sha256:" + processed_digest,
        )
    finally:
        for descriptor in directory_fds.values():
            os.close(descriptor)
        os.close(root_fd)


def _capture_token(
    callback: Callable[[], EpochIndexOwnerToken],
) -> EpochIndexOwnerToken:
    try:
        token = callback()
    except Exception as error:
        raise ArtifactIntegrityError("epoch_index_owner_token_unavailable") from error
    if type(token) is not EpochIndexOwnerToken:
        raise ArtifactIntegrityError("epoch_index_owner_token_invalid")
    try:
        return EpochIndexOwnerToken(token.owner_identity, token.generation)
    except ValueError as error:
        raise ArtifactIntegrityError("epoch_index_owner_token_invalid") from error


def _directory_flags() -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise ArtifactIntegrityError("epoch_index_nofollow_directories_unavailable")
    return os.O_RDONLY | nofollow | directory


def _open_owner_directories(
    root_path: Path,
) -> tuple[int, dict[str, int], dict[str, tuple[int, int]]]:
    root_fd = -1
    directory_fds: dict[str, int] = {}
    identities: dict[str, tuple[int, int]] = {}
    try:
        root_fd = os.open(root_path, _directory_flags())
        root_info = os.fstat(root_fd)
        if not stat.S_ISDIR(root_info.st_mode):
            raise ArtifactIntegrityError("epoch_index_owner_root_not_directory")
        for _, directory_name in _OWNER_INDEX_DIRS:
            descriptor = os.open(directory_name, _directory_flags(), dir_fd=root_fd)
            directory_fds[directory_name] = descriptor
            info = os.fstat(descriptor)
            if not stat.S_ISDIR(info.st_mode):
                raise ArtifactIntegrityError("epoch_index_child_not_directory")
            identities[directory_name] = (info.st_dev, info.st_ino)
        return root_fd, directory_fds, identities
    except ArtifactIntegrityError:
        for descriptor in directory_fds.values():
            os.close(descriptor)
        if root_fd >= 0:
            os.close(root_fd)
        raise
    except OSError as error:
        for descriptor in directory_fds.values():
            os.close(descriptor)
        if root_fd >= 0:
            os.close(root_fd)
        raise ArtifactIntegrityError("epoch_index_owner_directories_unavailable") from error


def _create_name_table(database: sqlite3.Connection, table: str) -> None:
    if table not in {"epoch_names", "epoch_names_after"}:
        raise ValueError("epoch_index_table_name_invalid")
    try:
        database.execute(
            f"CREATE TABLE {table} (phase TEXT NOT NULL, name TEXT NOT NULL, "
            "PRIMARY KEY (phase, name)) WITHOUT ROWID"
        )
    except sqlite3.Error as error:
        raise ArtifactIntegrityError("epoch_index_scratch_table_unavailable") from error


def _ordered_names(
    database: sqlite3.Connection,
    table: Literal["epoch_names", "epoch_names_after"],
) -> Iterator[tuple[str, str]]:
    try:
        yield from database.execute(
            f"SELECT phase, name FROM {table} ORDER BY phase COLLATE BINARY, name COLLATE BINARY"
        )
    except sqlite3.Error as error:
        raise ArtifactIntegrityError("epoch_index_scratch_iteration_failed") from error


def _commit(database: sqlite3.Connection) -> None:
    try:
        database.commit()
    except sqlite3.Error as error:
        raise ArtifactIntegrityError("epoch_index_scratch_commit_failed") from error


def _capture_names(
    database: sqlite3.Connection,
    *,
    table: str,
    phase: Literal["completed", "pending"],
    directory_name: str,
    owner_fd: int,
    expected_identity: tuple[int, int],
    stop_probe: Callable[[], None] | None,
) -> None:
    if table not in {"epoch_names", "epoch_names_after"}:
        raise ValueError("epoch_index_table_name_invalid")
    descriptor = -1
    try:
        descriptor = os.open(directory_name, _directory_flags(), dir_fd=owner_fd)
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected_identity:
            raise ArtifactIntegrityError("epoch_index_directory_changed_during_scan")
        with os.scandir(descriptor) as entries:
            for entry in entries:
                _probe(stop_probe)
                name = entry.name
                entry_info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(entry_info.st_mode):
                    raise ArtifactIntegrityError("epoch_index_member_not_regular")
                if _ATOMIC_TEMP_NAME.fullmatch(name):
                    continue
                if _INDEX_NAME.fullmatch(name) is None:
                    raise ArtifactIntegrityError("epoch_index_member_name_invalid")
                database.execute(
                    f"INSERT INTO {table} (phase, name) VALUES (?, ?)",
                    (phase, name),
                )
    except ArtifactIntegrityError:
        raise
    except (OSError, sqlite3.Error) as error:
        raise ArtifactIntegrityError("epoch_index_directory_scan_failed") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_owner_record(
    directory_fd: int,
    name: str,
    *,
    max_record_bytes: int,
    stop_probe: Callable[[], None] | None,
) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        descriptor = os.open(name, flags, dir_fd=directory_fd)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ArtifactIntegrityError("epoch_index_member_not_regular")
        if before.st_size > max_record_bytes:
            raise ArtifactIntegrityError("epoch_index_record_limit_exceeded")
        chunks = bytearray()
        while len(chunks) <= max_record_bytes:
            _probe(stop_probe)
            remaining = max_record_bytes + 1 - len(chunks)
            if remaining <= 0:
                raise ArtifactIntegrityError("epoch_index_record_limit_exceeded")
            chunk = os.read(descriptor, min(_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > max_record_bytes:
                raise ArtifactIntegrityError("epoch_index_record_limit_exceeded")
        after = os.fstat(descriptor)
        if len(chunks) != before.st_size or (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ArtifactIntegrityError("epoch_index_record_changed_during_read")
        return bytes(chunks)
    except ArtifactIntegrityError:
        raise
    except OSError as error:
        raise ArtifactIntegrityError("epoch_index_record_read_failed") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _update_scan_digest(
    digest: _DigestAccumulator,
    phase: Literal["completed", "pending"],
    name: str,
    raw_bytes: bytes,
    content_sha256: str,
) -> None:
    phase_bytes = phase.encode("ascii")
    name_bytes = name.encode("ascii")
    digest.update(len(phase_bytes).to_bytes(2, "big"))
    digest.update(phase_bytes)
    digest.update(len(name_bytes).to_bytes(2, "big"))
    digest.update(name_bytes)
    digest.update(len(raw_bytes).to_bytes(8, "big"))
    digest.update(bytes.fromhex(content_sha256))


def _tables_differ(
    database: sqlite3.Connection,
    left: Literal["epoch_names", "epoch_names_after"],
    right: Literal["epoch_names", "epoch_names_after"],
) -> bool:
    if left == right:
        raise ValueError("epoch_index_tables_must_differ")
    for table in (left, right):
        if table not in {"epoch_names", "epoch_names_after"}:
            raise ValueError("epoch_index_table_name_invalid")
    try:
        return (
            database.execute(
                f"SELECT 1 FROM {left} AS source "
                f"LEFT JOIN {right} AS observed USING (phase, name) "
                "WHERE observed.name IS NULL LIMIT 1"
            ).fetchone()
            is not None
            or database.execute(
                f"SELECT 1 FROM {right} AS observed "
                f"LEFT JOIN {left} AS source USING (phase, name) "
                "WHERE source.name IS NULL LIMIT 1"
            ).fetchone()
            is not None
        )
    except sqlite3.Error as error:
        raise ArtifactIntegrityError("epoch_index_scratch_compare_failed") from error


def _directory_for_phase(phase: str) -> str:
    if phase == "completed":
        return "epoch_receipts"
    if phase == "pending":
        return "epoch_pending"
    raise ArtifactIntegrityError("epoch_index_phase_invalid")


def _check_owner_directories(
    root_path: Path,
    root_fd: int,
    directory_identities: dict[str, tuple[int, int]],
) -> None:
    try:
        root_info = os.fstat(root_fd)
        visible_root = os.stat(root_path, follow_symlinks=False)
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or not stat.S_ISDIR(visible_root.st_mode)
            or (root_info.st_dev, root_info.st_ino) != (visible_root.st_dev, visible_root.st_ino)
        ):
            raise ArtifactIntegrityError("epoch_index_owner_root_changed_during_scan")
        for _, directory_name in _OWNER_INDEX_DIRS:
            visible = os.stat(directory_name, dir_fd=root_fd, follow_symlinks=False)
            if (
                not stat.S_ISDIR(visible.st_mode)
                or (visible.st_dev, visible.st_ino) != directory_identities[directory_name]
            ):
                raise ArtifactIntegrityError("epoch_index_directory_changed_during_scan")
    except ArtifactIntegrityError:
        raise
    except OSError as error:
        raise ArtifactIntegrityError("epoch_index_owner_root_changed_during_scan") from error


def _probe(stop_probe: Callable[[], None] | None) -> None:
    if stop_probe is None:
        return
    try:
        stop_probe()
    except Exception as error:
        raise ArtifactIntegrityError("epoch_index_scan_cancelled") from error
