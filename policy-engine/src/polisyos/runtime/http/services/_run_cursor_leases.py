"""Shared SQLite leases for stable run-list cursor generations."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...


_KEY_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_GENERATION_PATTERN = _KEY_PATTERN


class RunCursorStoreError(RuntimeError):
    """The shared run-cursor store could not safely complete an operation."""


class RunCursorLeaseStore:
    """Store bounded, immutable ordered run-ID snapshots for cross-worker cursors.

    The database path and namespace belong to the runtime owner. They must refer
    to a SQLite file on storage shared by runtime workers on one host. A lease
    contains only the source generation identity and ordered run IDs.
    """

    def __init__(
        self,
        path: Path,
        *,
        namespace: str,
        ttl_seconds: float,
        capacity: int,
        _clock: Callable[[], float] | None = None,
    ) -> None:
        """Open or initialize one namespace in the owner-provided SQLite file.

        Args:
            path: Shared SQLite database path.
            namespace: Stable runtime-owner identifier that isolates lease rows.
            ttl_seconds: Fixed lifetime assigned when a lease is first issued.
            capacity: Maximum live lease records retained per namespace.
            _clock: Test seam for wall-clock expiration calculations.

        Raises:
            TypeError: If constructor arguments have the wrong types.
            ValueError: If constructor arguments are invalid.
            RunCursorStoreError: If the database cannot be initialized safely.
        """
        if not isinstance(path, Path):
            raise TypeError("run cursor lease path must be a Path")
        if type(namespace) is not str:
            raise TypeError("run cursor lease namespace must be a string")
        if not namespace or "\x00" in namespace:
            raise ValueError("run cursor lease namespace must be nonempty")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            raise TypeError("run cursor lease TTL must be numeric")
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("run cursor lease TTL must be finite and positive")
        if type(capacity) is not int:
            raise TypeError("run cursor lease capacity must be an integer")
        if capacity < 1:
            raise ValueError("run cursor lease capacity must be positive")
        if _clock is not None and not callable(_clock):
            raise TypeError("run cursor lease clock must be callable")

        try:
            self._path = path.expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            raise RunCursorStoreError("run cursor store path is unavailable") from exc
        self._namespace = namespace
        self._ttl_seconds = float(ttl_seconds)
        self._capacity = capacity
        self._clock = _clock or time.time
        try:
            self._initialize()
        except RunCursorStoreError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise RunCursorStoreError("run cursor store initialization failed") from exc

    def issue(self, generation_ref: str, run_ids: Iterable[str]) -> str:
        """Return a live key for one generation and its ordered run IDs.

        A live identical generation reuses its key without extending expiry. An
        expired or evicted generation receives a fresh random key. IDs are stored
        in ordinal rows so SQLite never needs one large serialized catalogue.

        Raises:
            TypeError: If generation or run ID values have the wrong type.
            ValueError: If values do not satisfy the cursor identity contract.
            RunCursorStoreError: If persistence or the identity binding fails.
        """
        if type(generation_ref) is not str:
            raise TypeError("run cursor generation ref must be a string")
        if _GENERATION_PATTERN.fullmatch(generation_ref) is None:
            raise ValueError("run cursor generation ref must be lowercase SHA-256 hex")
        if isinstance(run_ids, (str, bytes)):
            raise TypeError("run cursor run IDs must be an iterable of strings")
        try:
            selected_ids = iter(run_ids)
        except TypeError as exc:
            raise TypeError("run cursor run IDs must be iterable") from exc

        try:
            with self._transaction(write=True) as connection:
                now = self._now()
                expires_at = now + self._ttl_seconds
                if not math.isfinite(expires_at):
                    raise RunCursorStoreError("run cursor lease expiry is out of range")
                self._delete_expired(connection, now)
                existing = connection.execute(
                    "SELECT lease_key, run_count, run_ids_digest, expires_at, lease_digest "
                    "FROM run_cursor_leases_v1 WHERE namespace = ? AND generation_ref = ? "
                    "AND expires_at > ?",
                    (self._namespace, generation_ref, now),
                ).fetchone()
                if existing is not None:
                    key, count, stored_ids_digest, expiry, stored_lease_digest = existing
                    key = str(key)
                    self._verify_lease_row(
                        key,
                        (
                            generation_ref,
                            count,
                            stored_ids_digest,
                            expiry,
                            stored_lease_digest,
                        ),
                    )
                    self._match_stored_ids(
                        connection,
                        key,
                        selected_ids,
                        expected_count=count,
                        expected_digest=stored_ids_digest,
                    )
                    self._enforce_capacity(connection, preserve_key=str(key))
                    return str(key)

                key = secrets.token_hex(32)
                self._enforce_capacity(connection)
                empty_digest = _empty_ordered_ids_digest()
                lease_digest = _lease_digest(
                    namespace=self._namespace,
                    key=key,
                    generation_ref=generation_ref,
                    run_count=0,
                    run_ids_digest=empty_digest,
                    expires_at=expires_at,
                )
                connection.execute(
                    "INSERT INTO run_cursor_leases_v1 "
                    "(namespace, lease_key, generation_ref, run_count, run_ids_digest, "
                    "expires_at, lease_digest) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        self._namespace,
                        key,
                        generation_ref,
                        0,
                        empty_digest,
                        expires_at,
                        lease_digest,
                    ),
                )
                digest = hashlib.sha256(b"policyos.run-cursor-run-ids.v1\0")
                run_count = 0

                def ordered_rows() -> Iterator[tuple[str, str, int, str]]:
                    nonlocal run_count
                    for ordinal, candidate in enumerate(selected_ids):
                        run_id = _validate_run_id(candidate)
                        _update_ordered_ids_digest(digest, run_id)
                        run_count = ordinal + 1
                        yield self._namespace, key, ordinal, run_id

                try:
                    connection.executemany(
                        "INSERT INTO run_cursor_lease_run_ids_v1 "
                        "(namespace, lease_key, ordinal, run_id) "
                        "VALUES (?, ?, ?, ?)",
                        ordered_rows(),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("run cursor run IDs must be unique") from exc
                ids_digest = digest.hexdigest()
                connection.execute(
                    "UPDATE run_cursor_leases_v1 SET run_count = ?, run_ids_digest = ?, "
                    "lease_digest = ? WHERE namespace = ? AND lease_key = ?",
                    (
                        run_count,
                        ids_digest,
                        _lease_digest(
                            namespace=self._namespace,
                            key=key,
                            generation_ref=generation_ref,
                            run_count=run_count,
                            run_ids_digest=ids_digest,
                            expires_at=expires_at,
                        ),
                        self._namespace,
                        key,
                    ),
                )
                return key
        except RunCursorStoreError:
            raise
        except (OSError, sqlite3.Error, UnicodeError) as exc:
            raise RunCursorStoreError("run cursor lease issue failed") from exc

    def read(self, key: str) -> tuple[str, tuple[str, ...]] | None:
        """Read the generation and exact ordered IDs for a live lease.

        Invalid, expired, evicted, or other-namespace keys return ``None``.
        Corrupt stored bindings raise ``RunCursorStoreError``.
        """
        if not _valid_key(key):
            return None
        try:
            with self._transaction(write=False) as connection:
                now = self._now()
                row = self._lease_row(connection, key, now)
                if row is None:
                    return None
                generation_ref, run_count, ids_digest = self._verify_lease_row(key, row)
                selected_ids = self._read_stored_ids(
                    connection, key, expected_count=run_count, expected_digest=ids_digest
                )
                return generation_ref, selected_ids
        except RunCursorStoreError:
            raise
        except (OSError, sqlite3.Error, UnicodeError) as exc:
            raise RunCursorStoreError("run cursor lease read failed") from exc

    def is_live(self, key: str) -> bool:
        """Return whether a key has an intact, unexpired lease in this namespace."""
        if not _valid_key(key):
            return False
        try:
            with self._transaction(write=False) as connection:
                now = self._now()
                row = self._lease_row(connection, key, now)
                if row is None:
                    return False
                _generation_ref, run_count, ids_digest = self._verify_lease_row(key, row)
                observed_digest = self._stored_ids_digest(connection, key, expected_count=run_count)
                if observed_digest != ids_digest:
                    raise RunCursorStoreError("run cursor run-ID binding is corrupt")
                return True
        except RunCursorStoreError:
            raise
        except (OSError, sqlite3.Error, UnicodeError) as exc:
            raise RunCursorStoreError("run cursor lease liveness check failed") from exc

    def _initialize(self) -> None:
        if not self._path.parent.is_dir():
            raise RunCursorStoreError("run cursor store parent directory is unavailable")
        with self._connection(create=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS run_cursor_leases_v1 ("
                    "row_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "namespace TEXT NOT NULL, "
                    "lease_key TEXT NOT NULL, "
                    "generation_ref TEXT NOT NULL, "
                    "run_count INTEGER NOT NULL, "
                    "run_ids_digest TEXT NOT NULL, "
                    "expires_at REAL NOT NULL, "
                    "lease_digest TEXT NOT NULL, "
                    "UNIQUE (namespace, lease_key), "
                    "UNIQUE (namespace, generation_ref)"
                    ")"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS run_cursor_lease_run_ids_v1 ("
                    "namespace TEXT NOT NULL, "
                    "lease_key TEXT NOT NULL, "
                    "ordinal INTEGER NOT NULL, "
                    "run_id TEXT NOT NULL, "
                    "PRIMARY KEY (namespace, lease_key, ordinal), "
                    "FOREIGN KEY (namespace, lease_key) REFERENCES run_cursor_leases_v1 "
                    "(namespace, lease_key) ON DELETE CASCADE"
                    ")"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS run_cursor_lease_run_id_unique_v1 "
                    "ON run_cursor_lease_run_ids_v1 (namespace, lease_key, run_id)"
                )
                lease_columns = tuple(
                    row[1] for row in connection.execute("PRAGMA table_info(run_cursor_leases_v1)")
                )
                run_id_columns = tuple(
                    row[1]
                    for row in connection.execute("PRAGMA table_info(run_cursor_lease_run_ids_v1)")
                )
                if lease_columns != (
                    "row_id",
                    "namespace",
                    "lease_key",
                    "generation_ref",
                    "run_count",
                    "run_ids_digest",
                    "expires_at",
                    "lease_digest",
                ) or run_id_columns != ("namespace", "lease_key", "ordinal", "run_id"):
                    raise RunCursorStoreError("run cursor store schema is incompatible")
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @contextmanager
    def _connection(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        if create:
            connection = sqlite3.connect(self._path, timeout=5.0)
        else:
            uri = f"{self._path.as_uri()}?mode=rw"
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _lease_row(
        self, connection: sqlite3.Connection, key: str, now: float
    ) -> tuple[object, ...] | None:
        row = connection.execute(
            "SELECT generation_ref, run_count, run_ids_digest, expires_at, lease_digest "
            "FROM run_cursor_leases_v1 "
            "WHERE namespace = ? AND lease_key = ? AND expires_at > ?",
            (self._namespace, key, now),
        ).fetchone()
        return None if row is None else tuple(row)

    def _verify_lease_row(self, key: str, row: tuple[object, ...]) -> tuple[str, int, str]:
        generation_ref, run_count, ids_digest, expires_at, stored_digest = row
        if (
            type(generation_ref) is not str
            or _GENERATION_PATTERN.fullmatch(generation_ref) is None
            or type(run_count) is not int
            or run_count < 0
            or type(ids_digest) is not str
            or _GENERATION_PATTERN.fullmatch(ids_digest) is None
            or type(expires_at) not in {int, float}
            or not math.isfinite(expires_at)
            or type(stored_digest) is not str
            or _GENERATION_PATTERN.fullmatch(stored_digest) is None
        ):
            raise RunCursorStoreError("run cursor lease metadata is corrupt")
        expected = _lease_digest(
            namespace=self._namespace,
            key=key,
            generation_ref=generation_ref,
            run_count=run_count,
            run_ids_digest=ids_digest,
            expires_at=float(expires_at),
        )
        if stored_digest != expected:
            raise RunCursorStoreError("run cursor lease metadata is corrupt")
        return generation_ref, run_count, ids_digest

    def _stored_ids_digest(
        self,
        connection: sqlite3.Connection,
        key: str,
        *,
        expected_count: int | None = None,
        capture: list[str] | None = None,
    ) -> str:
        digest = hashlib.sha256(b"policyos.run-cursor-run-ids.v1\0")
        count = 0
        rows = connection.execute(
            "SELECT ordinal, run_id FROM run_cursor_lease_run_ids_v1 "
            "WHERE namespace = ? AND lease_key = ? ORDER BY ordinal",
            (self._namespace, key),
        )
        for ordinal, run_id in rows:
            if type(ordinal) is not int or ordinal < count:
                raise RunCursorStoreError("run cursor run-ID ordinals are corrupt")
            if ordinal > count:
                raise RunCursorStoreError("run cursor run-ID count is corrupt")
            if type(run_id) is not str or not run_id or "\x00" in run_id:
                raise RunCursorStoreError("run cursor run IDs are corrupt")
            if capture is not None:
                capture.append(run_id)
            _update_ordered_ids_digest(digest, run_id)
            count += 1
        if expected_count is not None and count != expected_count:
            raise RunCursorStoreError("run cursor run-ID count is corrupt")
        return digest.hexdigest()

    def _match_stored_ids(
        self,
        connection: sqlite3.Connection,
        key: str,
        candidates: Iterable[str],
        *,
        expected_count: int,
        expected_digest: str,
    ) -> None:
        digest = hashlib.sha256(b"policyos.run-cursor-run-ids.v1\0")
        row_count = 0
        candidate_count = 0
        candidates_match = True
        candidates_done = False
        rows = connection.execute(
            "SELECT ordinal, run_id FROM run_cursor_lease_run_ids_v1 "
            "WHERE namespace = ? AND lease_key = ? ORDER BY ordinal",
            (self._namespace, key),
        )
        for ordinal, stored_id in rows:
            if type(ordinal) is not int or ordinal < row_count:
                raise RunCursorStoreError("run cursor run-ID ordinals are corrupt")
            if ordinal > row_count:
                raise RunCursorStoreError("run cursor run-ID count is corrupt")
            stored_value = _validate_stored_run_id(stored_id)
            _update_ordered_ids_digest(digest, stored_value)
            if not candidates_done:
                try:
                    candidate = _validate_run_id(next(candidates))
                except StopIteration:
                    candidates_done = True
                else:
                    candidates_match = candidates_match and candidate == stored_value
                    candidate_count += 1
            row_count += 1
        if row_count != expected_count:
            raise RunCursorStoreError("run cursor run-ID count is corrupt")
        if digest.hexdigest() != expected_digest:
            raise RunCursorStoreError("run cursor run-ID binding is corrupt")
        if not candidates_done:
            try:
                _validate_run_id(next(candidates))
            except StopIteration:
                candidates_done = True
            else:
                candidates_match = False
                candidate_count += 1
        if candidate_count != expected_count or not candidates_match:
            raise RunCursorStoreError("run cursor generation ref was reused for different run IDs")

    def _read_stored_ids(
        self,
        connection: sqlite3.Connection,
        key: str,
        *,
        expected_count: int,
        expected_digest: str,
    ) -> tuple[str, ...]:
        run_ids: list[str] = []
        observed_digest = self._stored_ids_digest(
            connection, key, expected_count=expected_count, capture=run_ids
        )
        if observed_digest != expected_digest:
            raise RunCursorStoreError("run cursor run-ID binding is corrupt")
        return tuple(run_ids)

    def _delete_expired(self, connection: sqlite3.Connection, now: float) -> None:
        connection.execute(
            "DELETE FROM run_cursor_leases_v1 WHERE namespace = ? AND expires_at <= ?",
            (self._namespace, now),
        )

    def _enforce_capacity(
        self, connection: sqlite3.Connection, *, preserve_key: str | None = None
    ) -> None:
        rows = connection.execute(
            "SELECT lease_key FROM run_cursor_leases_v1 WHERE namespace = ? ORDER BY row_id",
            (self._namespace,),
        ).fetchall()
        candidates = [str(row[0]) for row in rows if row[0] != preserve_key]
        remove_count = max(len(candidates) - (self._capacity - 1), 0)
        for key in candidates[:remove_count]:
            connection.execute(
                "DELETE FROM run_cursor_leases_v1 WHERE namespace = ? AND lease_key = ?",
                (self._namespace, key),
            )

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RunCursorStoreError("run cursor store clock returned a nonnumeric value")
        if not math.isfinite(value):
            raise RunCursorStoreError("run cursor store clock returned a nonfinite value")
        return float(value)


def _update_ordered_ids_digest(digest: _Digest, run_id: str) -> None:
    encoded = run_id.encode("utf-8")
    digest.update(len(encoded).to_bytes(8, byteorder="big"))
    digest.update(encoded)


def _empty_ordered_ids_digest() -> str:
    return hashlib.sha256(b"policyos.run-cursor-run-ids.v1\0").hexdigest()


def _validate_run_id(candidate: object) -> str:
    if type(candidate) is not str:
        raise TypeError("run cursor run IDs must be strings")
    if not candidate or "\x00" in candidate:
        raise ValueError("run cursor run IDs must be nonempty")
    try:
        candidate.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError("run cursor run IDs must be valid Unicode") from exc
    return candidate


def _validate_stored_run_id(candidate: object) -> str:
    """Validate a persisted ID while classifying invalid bytes as store corruption."""
    if type(candidate) is not str or not candidate or "\x00" in candidate:
        raise RunCursorStoreError("run cursor run IDs are corrupt")
    try:
        candidate.encode("utf-8")
    except UnicodeError as exc:
        raise RunCursorStoreError("run cursor run IDs are corrupt") from exc
    return candidate


def _lease_digest(
    *,
    namespace: str,
    key: str,
    generation_ref: str,
    run_count: int,
    run_ids_digest: str,
    expires_at: float,
) -> str:
    payload = (
        namespace,
        key,
        generation_ref,
        run_count,
        run_ids_digest,
        format(expires_at, ".17g"),
    )
    return hashlib.sha256(
        b"policyos.run-cursor-lease.v1\0"
        + json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()


def _valid_key(key: object) -> bool:
    return type(key) is str and _KEY_PATTERN.fullmatch(key) is not None
