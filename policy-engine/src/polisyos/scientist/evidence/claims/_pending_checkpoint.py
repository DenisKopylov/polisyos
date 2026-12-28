"""Durable, non-authoritative consumer state for long Claim pending scans.

This store can preserve work between runs, but its cursor position is supplied
by the consumer. A caller must recheck every skipped CAS member against the
same complete inventory and consume the cursor to its final verification point
before it can use the projection. Nothing stored here establishes authority.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self

_SLOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ARTIFACT_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX = re.compile(r"^[0-9a-f]{64}$")
_DATABASE_NAME = "checkpoint.sqlite3"
_LOCK_NAME = "checkpoint.lock"
_MIN_DATABASE_BYTES = 8_192
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


class PendingCheckpointError(RuntimeError):
    """The checkpoint could not be trusted or updated safely."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PendingCheckpointCapacityError(PendingCheckpointError):
    """A caller-selected size budget cannot contain the checkpoint state."""


@dataclass(frozen=True, slots=True)
class PendingCheckpointState:
    """Exact saved consumer bytes and counts; these are not an authority proof."""

    snapshot: bytes
    position: bytes
    context: bytes
    processed_count: int
    pending_count: int
    pending_payload_bytes: int
    predicate_class: str = "consumer_asserted"


class ClaimPendingCheckpointStore:
    """Persist one bounded Claim pending consumer checkpoint outside the CAS.

    Construct via :meth:`open` with explicit size and disk-reserve budgets.
    The slot directory is private to the current user. Each operation is
    serialized in-process and across processes, and state plus processed
    pending records commit in one SQLite transaction.
    """

    def __init__(
        self,
        *,
        base_directory: Path,
        slot_id: str,
        max_bytes: int,
        disk_reserve_bytes: int,
        directory_fd: int,
        lock_fd: int,
        database_path: Path,
        database_identity: tuple[int, int],
        process_lock: threading.RLock,
    ) -> None:
        self._base_directory = base_directory
        self._slot_id = slot_id
        self._max_bytes = max_bytes
        self._disk_reserve_bytes = disk_reserve_bytes
        self._directory_fd = directory_fd
        self._lock_fd = lock_fd
        self._database_path = database_path
        self._database_identity = database_identity
        self._process_lock = process_lock
        self._closed = False

    @classmethod
    def open(
        cls,
        directory: Path,
        *,
        slot_id: str,
        max_bytes: int,
        disk_reserve_bytes: int,
    ) -> Self:
        """Open or create one owner-scoped slot below an existing private directory.

        ``directory`` and each parent component must be real directories, not
        symlinks. The slot and its regular lock/database files are created with
        owner-only permissions. The two budgets are mandatory so callers own
        their operational resource policy explicitly.
        """
        if type(slot_id) is not str or not _SLOT_ID.fullmatch(slot_id):
            raise ValueError("claim_pending_checkpoint_slot_invalid")
        if type(max_bytes) is not int or max_bytes < _MIN_DATABASE_BYTES:
            raise ValueError("claim_pending_checkpoint_budget_invalid")
        if type(disk_reserve_bytes) is not int or disk_reserve_bytes < 0:
            raise ValueError("claim_pending_checkpoint_disk_reserve_invalid")
        if not isinstance(directory, Path) or not directory.is_absolute():
            raise ValueError("claim_pending_checkpoint_directory_must_be_absolute")

        directory_fd = _open_directory_chain(directory)
        slot_fd: int | None = None
        lock_fd: int | None = None
        result: ClaimPendingCheckpointStore | None = None
        try:
            _check_disk_reserve(directory, disk_reserve_bytes)
            try:
                os.mkdir(slot_id, mode=0o700, dir_fd=directory_fd)
                os.fsync(directory_fd)
            except FileExistsError:
                pass
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            slot_fd = os.open(slot_id, flags, dir_fd=directory_fd)
            slot_stat = os.fstat(slot_fd)
            if (
                not stat.S_ISDIR(slot_stat.st_mode)
                or slot_stat.st_uid != os.getuid()
                or stat.S_IMODE(slot_stat.st_mode) & 0o077
            ):
                raise PendingCheckpointError("claim_pending_checkpoint_slot_not_private")

            lock_flags = (
                os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            )
            lock_fd = os.open(_LOCK_NAME, lock_flags, 0o600, dir_fd=slot_fd)
            os.fchmod(lock_fd, 0o600)
            lock_stat = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
                raise PendingCheckpointError("claim_pending_checkpoint_lock_not_regular")

            database_flags = (
                os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            )
            database_fd = os.open(_DATABASE_NAME, database_flags, 0o600, dir_fd=slot_fd)
            try:
                os.fchmod(database_fd, 0o600)
                database_stat = os.fstat(database_fd)
                if not stat.S_ISREG(database_stat.st_mode) or database_stat.st_uid != os.getuid():
                    raise PendingCheckpointError("claim_pending_checkpoint_database_not_regular")
                named_stat = os.stat(_DATABASE_NAME, dir_fd=slot_fd, follow_symlinks=False)
                if (named_stat.st_dev, named_stat.st_ino) != (
                    database_stat.st_dev,
                    database_stat.st_ino,
                ):
                    raise PendingCheckpointError("claim_pending_checkpoint_database_replaced")
                os.fsync(database_fd)
                database_identity = (database_stat.st_dev, database_stat.st_ino)
            finally:
                os.close(database_fd)

            canonical_directory = directory
            process_key = str(canonical_directory / slot_id / _DATABASE_NAME)
            with _PROCESS_LOCKS_GUARD:
                process_lock = _PROCESS_LOCKS.setdefault(process_key, threading.RLock())
            result = cls(
                base_directory=canonical_directory,
                slot_id=slot_id,
                max_bytes=max_bytes,
                disk_reserve_bytes=disk_reserve_bytes,
                directory_fd=slot_fd,
                lock_fd=lock_fd,
                database_path=canonical_directory / slot_id / _DATABASE_NAME,
                database_identity=database_identity,
                process_lock=process_lock,
            )
            slot_fd = None
            lock_fd = None
            result._initialize()
            return result
        except BaseException:
            if result is not None:
                result.close()
            if lock_fd is not None:
                os.close(lock_fd)
            if slot_fd is not None:
                os.close(slot_fd)
            os.close(directory_fd)
            raise

    @property
    def slot_id(self) -> str:
        """Return the caller-selected slot label."""
        return self._slot_id

    @property
    def max_bytes(self) -> int:
        """Return the caller-selected SQLite database budget."""
        return self._max_bytes

    def close(self) -> None:
        """Close this handle; saved bytes remain in this slot."""
        if self._closed:
            return
        self._closed = True
        os.close(self._lock_fd)
        os.close(self._directory_fd)

    def __enter__(self) -> Self:
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        del exc_type, exc, traceback
        self.close()

    def load(self) -> PendingCheckpointState | None:
        """Read exact saved cursor bytes and count metadata, or return empty."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT snapshot, snapshot_sha256, position, position_sha256, "
                "context, context_sha256, "
                "processed_count, pending_count, pending_payload_bytes "
                "FROM checkpoint_state WHERE singleton = 1"
            ).fetchone()
            if row is None:
                if (
                    connection.execute("SELECT 1 FROM pending_entries LIMIT 1").fetchone()
                    is not None
                ):
                    raise PendingCheckpointError("claim_pending_checkpoint_orphaned_entries")
                return None
            (
                snapshot,
                snapshot_hash,
                position,
                position_hash,
                context,
                context_hash,
                count,
                row_count,
                payload_bytes,
            ) = row
            _verify_digest(snapshot, snapshot_hash, "snapshot")
            _verify_digest(position, position_hash, "position")
            _verify_digest(context, context_hash, "context")
            observed_count = _position_count(snapshot, position)
            if observed_count != count:
                raise PendingCheckpointError("claim_pending_checkpoint_position_count_mismatch")
            actual_count, actual_payload_bytes = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM pending_entries"
            ).fetchone()
            if (actual_count, actual_payload_bytes) != (row_count, payload_bytes):
                raise PendingCheckpointError("claim_pending_checkpoint_entry_count_mismatch")
            return PendingCheckpointState(
                snapshot=bytes(snapshot),
                position=bytes(position),
                context=bytes(context),
                processed_count=count,
                pending_count=row_count,
                pending_payload_bytes=payload_bytes,
            )

    def commit(
        self,
        snapshot: bytes,
        position: bytes,
        pending_entries: Iterable[tuple[str, bytes]],
        *,
        context: bytes = b"",
    ) -> PendingCheckpointState:
        """Atomically save one exact cursor prefix with its emitted pending rows.

        The opaque snapshot and position bytes are retained byte-for-byte. The
        position must be a serialized CAS verified-inventory cursor position,
        which is explicitly consumer asserted. Rows for the same artifact ID
        are idempotent only when their exact bytes match.
        """
        snapshot, position, count = _validate_pair(snapshot, position)
        if type(context) is not bytes:
            raise ValueError("claim_pending_checkpoint_context_invalid")
        if len(snapshot) + len(position) + len(context) > self._max_bytes:
            raise PendingCheckpointCapacityError("claim_pending_checkpoint_budget_exceeded")
        try:
            with self._transaction() as connection:
                row = connection.execute(
                    "SELECT snapshot, position, context, processed_count "
                    "FROM checkpoint_state "
                    "WHERE singleton = 1"
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO checkpoint_state "
                        "(singleton, schema_version, slot_id, snapshot, snapshot_sha256, "
                        "position, position_sha256, context, context_sha256, "
                        "processed_count, pending_count, pending_payload_bytes) "
                        "VALUES (1, 2, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
                        (
                            self._slot_id,
                            snapshot,
                            _sha256(snapshot),
                            position,
                            _sha256(position),
                            context,
                            _sha256(context),
                            count,
                        ),
                    )
                    previous_count = 0
                else:
                    old_snapshot, old_position, old_context, previous_count = row
                    if old_snapshot != snapshot:
                        raise PendingCheckpointError("claim_pending_checkpoint_snapshot_conflict")
                    if old_context != context:
                        raise PendingCheckpointError("claim_pending_checkpoint_context_conflict")
                    if count < previous_count:
                        raise PendingCheckpointError("claim_pending_checkpoint_position_regressed")
                    if count == previous_count and old_position != position:
                        raise PendingCheckpointError("claim_pending_checkpoint_position_conflict")

                if count == previous_count:
                    allow_new_entries = previous_count == 0
                else:
                    allow_new_entries = True
                for artifact_id, payload in pending_entries:
                    _validate_pending_entry(artifact_id, payload)
                    existing = connection.execute(
                        "SELECT payload, payload_sha256 FROM pending_entries WHERE artifact_id = ?",
                        (artifact_id,),
                    ).fetchone()
                    payload_hash = _sha256(payload)
                    if existing is not None:
                        if existing != (payload, payload_hash):
                            raise PendingCheckpointError("claim_pending_checkpoint_entry_conflict")
                        continue
                    if not allow_new_entries:
                        raise PendingCheckpointError("claim_pending_checkpoint_replay_added_entry")
                    connection.execute(
                        "INSERT INTO pending_entries "
                        "(artifact_id, payload, payload_sha256, payload_bytes) VALUES (?, ?, ?, ?)",
                        (artifact_id, payload, payload_hash, len(payload)),
                    )

                pending_count, payload_bytes = connection.execute(
                    "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM pending_entries"
                ).fetchone()
                connection.execute(
                    "UPDATE checkpoint_state SET position = ?, position_sha256 = ?, "
                    "processed_count = ?, pending_count = ?, pending_payload_bytes = ? "
                    "WHERE singleton = 1",
                    (position, _sha256(position), count, pending_count, payload_bytes),
                )
                self._check_database_budget(connection)
                self._check_disk_reserve()
                self._sync_durable_state()
            state = self.load()
            if state is None:
                raise PendingCheckpointError("claim_pending_checkpoint_commit_missing")
            return state
        except PendingCheckpointError:
            raise
        except (OSError, sqlite3.Error) as error:
            raise PendingCheckpointError("claim_pending_checkpoint_storage_unavailable") from error

    def get_pending(self, artifact_id: str) -> bytes | None:
        """Return one verified payload by exact content identity."""
        _validate_artifact_id(artifact_id)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload, payload_sha256 FROM pending_entries WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
            if row is None:
                return None
            _verify_digest(row[0], row[1], "entry")
            return bytes(row[0])

    def count_pending(self) -> int:
        """Return the exact number of consumer-saved pending records."""
        with self._connection() as connection:
            return int(connection.execute("SELECT COUNT(*) FROM pending_entries").fetchone()[0])

    def iterate_pending(self) -> Iterator[tuple[str, bytes]]:
        """Yield saved rows in identity order while retaining the local read lock.

        The iterator exposes consumer state only. Each payload hash is checked
        before it is yielded, and abandoning the iterator closes its resources.
        """
        with self._connection() as connection:
            cursor = connection.execute(
                "SELECT artifact_id, payload, payload_sha256 FROM pending_entries "
                "ORDER BY artifact_id"
            )
            try:
                while True:
                    rows = cursor.fetchmany(128)
                    if not rows:
                        break
                    for artifact_id, payload, payload_hash in rows:
                        _validate_artifact_id(artifact_id)
                        _verify_digest(payload, payload_hash, "entry")
                        yield artifact_id, bytes(payload)
            finally:
                cursor.close()

    def clear(self) -> None:
        """Remove only this slot's checkpoint rows while keeping its lock identity."""
        try:
            with self._transaction() as connection:
                connection.execute("DELETE FROM pending_entries")
                connection.execute("DELETE FROM checkpoint_state WHERE singleton = 1")
                self._check_database_budget(connection)
                self._check_disk_reserve()
                self._sync_durable_state()
        except PendingCheckpointError:
            raise
        except (OSError, sqlite3.Error) as error:
            raise PendingCheckpointError("claim_pending_checkpoint_storage_unavailable") from error

    def _initialize(self) -> None:
        try:
            with self._transaction(allow_legacy_schema=True) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS checkpoint_state ("
                    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
                    "schema_version INTEGER NOT NULL, slot_id TEXT NOT NULL, "
                    "snapshot BLOB NOT NULL, snapshot_sha256 TEXT NOT NULL, "
                    "position BLOB NOT NULL, position_sha256 TEXT NOT NULL, "
                    "context BLOB NOT NULL, context_sha256 TEXT NOT NULL, "
                    "processed_count INTEGER NOT NULL CHECK(processed_count > 0), "
                    "pending_count INTEGER NOT NULL CHECK(pending_count >= 0), "
                    "pending_payload_bytes INTEGER NOT NULL CHECK(pending_payload_bytes >= 0))"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS pending_entries ("
                    "artifact_id TEXT PRIMARY KEY, payload BLOB NOT NULL, "
                    "payload_sha256 TEXT NOT NULL, payload_bytes INTEGER NOT NULL "
                    "CHECK(payload_bytes >= 0)) WITHOUT ROWID"
                )
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                if tables != {"checkpoint_state", "pending_entries"}:
                    raise PendingCheckpointError("claim_pending_checkpoint_schema_mismatch")
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(checkpoint_state)")
                }
                current_columns = {
                    "singleton",
                    "schema_version",
                    "slot_id",
                    "snapshot",
                    "snapshot_sha256",
                    "position",
                    "position_sha256",
                    "context",
                    "context_sha256",
                    "processed_count",
                    "pending_count",
                    "pending_payload_bytes",
                }
                legacy_columns = current_columns - {"context", "context_sha256"}
                if columns == legacy_columns:
                    # Existing consumer state is preserved as explicitly
                    # unbound; its owner compares context and may clear its
                    # own slot before restarting the scan.
                    connection.execute(
                        "ALTER TABLE checkpoint_state ADD COLUMN context BLOB NOT NULL DEFAULT X''"
                    )
                    connection.execute(
                        "ALTER TABLE checkpoint_state ADD COLUMN context_sha256 TEXT NOT NULL "
                        "DEFAULT 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'"
                    )
                    connection.execute(
                        "UPDATE checkpoint_state SET schema_version = 2 WHERE singleton = 1"
                    )
                    columns = current_columns
                if columns != current_columns:
                    raise PendingCheckpointError("claim_pending_checkpoint_schema_mismatch")
                state = connection.execute(
                    "SELECT schema_version, slot_id FROM checkpoint_state WHERE singleton = 1"
                ).fetchone()
                if state is not None and state != (2, self._slot_id):
                    raise PendingCheckpointError("claim_pending_checkpoint_slot_mismatch")
                self._check_database_budget(connection)
                self._check_disk_reserve()
            self._sync_durable_state()
        except PendingCheckpointError:
            raise
        except (OSError, sqlite3.Error) as error:
            raise PendingCheckpointError("claim_pending_checkpoint_storage_unavailable") from error

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._ensure_open()
        with self._process_lock:
            self._acquire_file_lock()
            connection: sqlite3.Connection | None = None
            try:
                self._verify_database_identity()
                connection = sqlite3.connect(self._database_path, timeout=5, isolation_level=None)
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("PRAGMA query_only = ON")
                self._verify_database_identity()
                self._verify_slot_state(connection)
                yield connection
            except PendingCheckpointError:
                raise
            except (OSError, sqlite3.Error) as error:
                raise PendingCheckpointError(
                    "claim_pending_checkpoint_storage_unavailable"
                ) from error
            finally:
                if connection is not None:
                    connection.close()
                self._release_file_lock()

    @contextmanager
    def _transaction(self, *, allow_legacy_schema: bool = False) -> Iterator[sqlite3.Connection]:
        self._ensure_open()
        self._check_disk_reserve()
        with self._process_lock:
            self._acquire_file_lock()
            connection: sqlite3.Connection | None = None
            try:
                self._verify_database_identity()
                connection = sqlite3.connect(self._database_path, timeout=5, isolation_level=None)
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("PRAGMA journal_mode = DELETE")
                connection.execute("PRAGMA synchronous = FULL")
                self._verify_database_identity()
                self._verify_slot_state(
                    connection,
                    allow_uninitialized=True,
                    allow_legacy_schema=allow_legacy_schema,
                )
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(f"PRAGMA max_page_count = {self._max_page_count(connection)}")
                try:
                    yield connection
                    connection.execute("COMMIT")
                    self._sync_durable_state()
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            except PendingCheckpointError:
                raise
            except (OSError, sqlite3.Error) as error:
                if connection is not None and connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if (
                    isinstance(error, sqlite3.Error)
                    and error.sqlite_errorcode == sqlite3.SQLITE_FULL
                ):
                    raise PendingCheckpointCapacityError(
                        "claim_pending_checkpoint_budget_exceeded"
                    ) from error
                raise PendingCheckpointError(
                    "claim_pending_checkpoint_storage_unavailable"
                ) from error
            finally:
                if connection is not None:
                    connection.close()
                self._release_file_lock()

    def _verify_slot_state(
        self,
        connection: sqlite3.Connection,
        *,
        allow_uninitialized: bool = False,
        allow_legacy_schema: bool = False,
    ) -> None:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if not tables and allow_uninitialized:
            return
        if tables != {"checkpoint_state", "pending_entries"}:
            raise PendingCheckpointError("claim_pending_checkpoint_schema_mismatch")
        row = connection.execute(
            "SELECT schema_version, slot_id FROM checkpoint_state WHERE singleton = 1"
        ).fetchone()
        allowed = {(2, self._slot_id)}
        if allow_legacy_schema:
            allowed.add((1, self._slot_id))
        if row is not None and row not in allowed:
            raise PendingCheckpointError("claim_pending_checkpoint_slot_mismatch")

    def _check_database_budget(self, connection: sqlite3.Connection) -> None:
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        if page_count * page_size > self._max_bytes:
            raise PendingCheckpointCapacityError("claim_pending_checkpoint_budget_exceeded")

    def _max_page_count(self, connection: sqlite3.Connection) -> int:
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        return max(2, self._max_bytes // page_size)

    def _check_disk_reserve(self) -> None:
        _check_disk_reserve(self._base_directory, self._disk_reserve_bytes)

    def _sync_durable_state(self) -> None:
        self._verify_database_identity()
        database_fd = os.open(
            _DATABASE_NAME,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=self._directory_fd,
        )
        try:
            os.fsync(database_fd)
        finally:
            os.close(database_fd)
        os.fsync(self._directory_fd)
        self._check_disk_reserve()

    def _verify_database_identity(self) -> None:
        try:
            value = os.stat(_DATABASE_NAME, dir_fd=self._directory_fd, follow_symlinks=False)
        except OSError as error:
            raise PendingCheckpointError("claim_pending_checkpoint_database_unavailable") from error
        if (
            not stat.S_ISREG(value.st_mode)
            or value.st_uid != os.getuid()
            or (value.st_dev, value.st_ino) != self._database_identity
        ):
            raise PendingCheckpointError("claim_pending_checkpoint_database_replaced")

    def _acquire_file_lock(self) -> None:
        self._ensure_open()
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
        except OSError as error:
            raise PendingCheckpointError("claim_pending_checkpoint_lock_unavailable") from error
        try:
            lock_stat = os.fstat(self._lock_fd)
            named = os.stat(_LOCK_NAME, dir_fd=self._directory_fd, follow_symlinks=False)
            if stat.S_ISREG(lock_stat.st_mode) and (
                named.st_dev,
                named.st_ino,
            ) == (lock_stat.st_dev, lock_stat.st_ino):
                return
        except OSError as error:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            raise PendingCheckpointError("claim_pending_checkpoint_lock_unavailable") from error
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        raise PendingCheckpointError("claim_pending_checkpoint_lock_replaced")

    def _release_file_lock(self) -> None:
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)

    def _ensure_open(self) -> None:
        if self._closed:
            raise PendingCheckpointError("claim_pending_checkpoint_handle_closed")


def _open_directory_chain(directory: Path) -> int:
    """Open every supplied path component without following any symbolic link."""
    if any(part in {".", ".."} for part in directory.parts[1:]):
        raise ValueError("claim_pending_checkpoint_directory_component_invalid")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(directory.anchor, flags)
    try:
        for part in directory.parts[1:]:
            if not part:
                continue
            following = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        value = os.fstat(descriptor)
        if not stat.S_ISDIR(value.st_mode) or value.st_uid != os.getuid():
            raise PendingCheckpointError("claim_pending_checkpoint_directory_not_owned")
        if stat.S_IMODE(value.st_mode) & 0o022:
            raise PendingCheckpointError("claim_pending_checkpoint_directory_writable_by_others")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _check_disk_reserve(directory: Path, reserve_bytes: int) -> None:
    try:
        available = shutil.disk_usage(directory).free
    except OSError as error:
        raise PendingCheckpointError("claim_pending_checkpoint_disk_space_unknown") from error
    if available < reserve_bytes:
        raise PendingCheckpointError("claim_pending_checkpoint_disk_reserve_unavailable")


def _validate_pair(snapshot: bytes, position: bytes) -> tuple[bytes, bytes, int]:
    if type(snapshot) is not bytes or not snapshot:
        raise ValueError("claim_pending_checkpoint_snapshot_invalid")
    if type(position) is not bytes or not position:
        raise ValueError("claim_pending_checkpoint_position_invalid")
    count = _position_count(snapshot, position)
    return snapshot, position, count


def _position_count(snapshot: bytes, position: bytes) -> int:
    try:
        value = json.loads(position)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as error:
        raise ValueError("claim_pending_checkpoint_position_invalid") from error
    if not isinstance(value, dict):
        raise ValueError("claim_pending_checkpoint_position_invalid")
    count = value.get("processed_count")
    if (
        value.get("schema_version") != "policyos.cas.verified-inventory-position.v1"
        or value.get("snapshot_sha256") != _sha256(snapshot)
        or value.get("completion_provenance") != "consumer_asserted"
        or type(count) is not int
        or count < 1
        or not isinstance(value.get("last_artifact_id"), str)
        or not _ARTIFACT_ID.fullmatch(value["last_artifact_id"])
        or not isinstance(value.get("prefix_sha256"), str)
        or not _HEX.fullmatch(value["prefix_sha256"])
    ):
        raise ValueError("claim_pending_checkpoint_position_invalid")
    return count


def _validate_pending_entry(artifact_id: str, payload: bytes) -> None:
    _validate_artifact_id(artifact_id)
    if type(payload) is not bytes or not payload:
        raise ValueError("claim_pending_checkpoint_entry_invalid")


def _validate_artifact_id(artifact_id: str) -> None:
    if type(artifact_id) is not str or not _ARTIFACT_ID.fullmatch(artifact_id):
        raise ValueError("claim_pending_checkpoint_artifact_id_invalid")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _verify_digest(value: bytes, expected: str, subject: str) -> None:
    if type(value) is not bytes or type(expected) is not str or _sha256(value) != expected:
        raise PendingCheckpointError(f"claim_pending_checkpoint_{subject}_corrupt")


__all__ = [
    "ClaimPendingCheckpointStore",
    "PendingCheckpointCapacityError",
    "PendingCheckpointError",
    "PendingCheckpointState",
]
