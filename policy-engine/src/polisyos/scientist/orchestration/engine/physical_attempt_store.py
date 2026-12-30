"""Indexed transactional storage for dedicated physical-attempt scopes.

The ordinary budget ledger remains authoritative for monetary settlement. This
store holds only immutable non-monetary scope policies and pre-send attempt
admissions for explicitly selected REST scopes.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerPhysicalAttempt,
    BudgetLedgerPhysicalAttemptPolicy,
    BudgetLedgerSettlementOutcomeUnknownError,
    _normalize_public_event_id,
)

__all__ = ["IndexedPhysicalAttemptStore"]

_ZERO_HASH = "0" * 64
_SCHEMA_VERSION = 2
_OWNER_LOCKS: dict[str, threading.RLock] = {}
_OWNER_LOCKS_GUARD = threading.Lock()
_OWNER_LOCK_DEPTH = threading.local()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(previous: str, payload: str) -> str:
    return hashlib.sha256((previous + payload).encode("utf-8")).hexdigest()


@contextmanager
def _owner_lock(path: Path) -> Iterator[None]:
    """Serialize backend selection and anchor publication across owners/processes."""
    key = str(path.absolute())
    with _OWNER_LOCKS_GUARD:
        lock = _OWNER_LOCKS.setdefault(key, threading.RLock())
    with lock:
        depths = getattr(_OWNER_LOCK_DEPTH, "values", None)
        if depths is None:
            depths = {}
            _OWNER_LOCK_DEPTH.values = depths
        depth = depths.get(key, 0)
        descriptor = -1
        if depth == 0:
            lock_path = path.with_name(path.name + ".rest-physical.owner.lock")
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        depths[key] = depth + 1
        try:
            yield
        finally:
            depths[key] -= 1
            if depths[key] == 0:
                del depths[key]
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)


class IndexedPhysicalAttemptStore:
    """Durable indexed scope and attempt records for opted-in REST operations.

    Each admission is one SQLite ``BEGIN IMMEDIATE`` transaction. An append-only
    hash chain provides replayable integrity; opening a store reconciles that
    chain with the indexed tables before the store can admit requests. Within a
    running process, quota checks use the transactional per-scope counter and
    attempt-ID index instead of replaying the full history for every request.
    """

    def __init__(self, path: Path, *, create: bool = False) -> None:
        if not isinstance(path, Path) or not path.is_absolute():
            raise ValueError("physical_attempt_store_path_must_be_absolute")
        if path.is_symlink() or not path.parent.is_dir():
            raise ValueError("physical_attempt_store_path_not_owned")
        self.path = path
        self._ledger_path = self.ledger_path_for_store(path)
        self.anchor_path = self.anchor_path_for_store(path)
        self._anchor: tuple[str, int, str] | None = None
        self._verified_policies: dict[str, BudgetLedgerPhysicalAttemptPolicy] = {}
        self._verified_opened_revisions: dict[str, int] = {}
        self._verified_counts: dict[str, int] = {}
        self._verified_retry_authorities: dict[tuple[str, str], bool] = {}
        with _owner_lock(self._ledger_path):
            anchor_exists = self.anchor_path.exists()
            if not path.exists():
                if not create or anchor_exists:
                    raise ValueError("physical_attempt_store_missing_after_selection")
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
            if path.stat().st_mode & 0o077:
                raise ValueError("physical_attempt_store_permissions_invalid")
            self._initialize_or_verify(create=create, anchor_exists=anchor_exists)

    @staticmethod
    def path_for_ledger(ledger_path: Path) -> Path:
        """Return the stable sidecar path used to prevent backend switching."""
        absolute = ledger_path if ledger_path.is_absolute() else ledger_path.absolute()
        return absolute.with_name(absolute.name + ".rest-physical.sqlite3")

    @staticmethod
    def ledger_path_for_store(path: Path) -> Path:
        """Recover the owning ledger path from its canonical sidecar name."""
        suffix = ".rest-physical.sqlite3"
        if not path.name.endswith(suffix):
            raise ValueError("physical_attempt_store_path_not_canonical")
        return path.with_name(path.name[: -len(suffix)])

    @staticmethod
    def anchor_path_for_ledger(ledger_path: Path) -> Path:
        """Return the persistent non-reset marker for an opted-in ledger."""
        return IndexedPhysicalAttemptStore.path_for_ledger(ledger_path).with_name(
            IndexedPhysicalAttemptStore.path_for_ledger(ledger_path).name + ".anchor.json"
        )

    @staticmethod
    def anchor_path_for_store(path: Path) -> Path:
        """Return the store's persistent replay anchor path."""
        return path.with_name(path.name + ".anchor.json")

    @staticmethod
    def owner_lock(ledger_path: Path) -> AbstractContextManager[None]:
        """Return the cross-process lock shared by JSON and indexed selectors."""
        absolute = ledger_path if ledger_path.is_absolute() else ledger_path.absolute()
        return _owner_lock(absolute)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if not self.path.exists() or self.path.is_symlink():
            raise ValueError("physical_attempt_store_missing_after_selection")
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode=rw",
            timeout=20,
            isolation_level=None,
            uri=True,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 20000")
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize_or_verify(self, *, create: bool, anchor_exists: bool) -> None:
        try:
            with self._connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = FULL")
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                if not tables:
                    if anchor_exists or not create:
                        raise ValueError("physical_attempt_store_uninitialized_after_selection")
                    store_id = uuid.uuid4().hex
                    connection.executescript(
                        f"""
                        CREATE TABLE store_meta (
                            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                            schema_version INTEGER NOT NULL,
                            revision INTEGER NOT NULL,
                            head_hash TEXT NOT NULL,
                            store_id TEXT NOT NULL
                        );
                        CREATE TABLE physical_scopes (
                            scope_id TEXT PRIMARY KEY,
                            policy_json TEXT NOT NULL,
                            opened_revision INTEGER NOT NULL,
                            attempt_count INTEGER NOT NULL DEFAULT 0
                        );
                        CREATE TABLE physical_attempts (
                            attempt_id TEXT PRIMARY KEY,
                            scope_id TEXT NOT NULL REFERENCES physical_scopes(scope_id),
                            logical_request_id TEXT NOT NULL,
                            request_digest TEXT NOT NULL,
                            attempt_json TEXT NOT NULL,
                            revision INTEGER NOT NULL
                        );
                        CREATE INDEX physical_attempts_scope_idx
                            ON physical_attempts(scope_id, revision);
                        CREATE INDEX physical_attempts_logical_idx
                            ON physical_attempts(scope_id, logical_request_id, revision);
                        CREATE TABLE physical_events (
                            revision INTEGER PRIMARY KEY,
                            previous_hash TEXT NOT NULL,
                            payload_json TEXT NOT NULL,
                            event_hash TEXT NOT NULL UNIQUE,
                            attempt_id TEXT UNIQUE
                        );
                        INSERT INTO store_meta(singleton, schema_version, revision, head_hash, store_id)
                            VALUES (1, {_SCHEMA_VERSION}, 0, '{_ZERO_HASH}', '{store_id}');
                        """
                    )
                meta = self._verify_connection(connection)
                anchor = self._read_anchor() if anchor_exists else None
                if anchor is None:
                    if not create:
                        raise ValueError("physical_attempt_store_anchor_missing")
                    self._write_anchor(meta["store_id"], meta["revision"], meta["head_hash"])
                    self._anchor = (meta["store_id"], meta["revision"], meta["head_hash"])
                else:
                    self._validate_anchor(connection, anchor, meta)
                    self._anchor = anchor
                    if meta["revision"] > anchor[1]:
                        self._write_anchor(meta["store_id"], meta["revision"], meta["head_hash"])
                        self._anchor = (meta["store_id"], meta["revision"], meta["head_hash"])
        except sqlite3.DatabaseError as exc:
            raise ValueError("physical_attempt_store_integrity_failure") from exc

    def _read_anchor(self) -> tuple[str, int, str] | None:
        try:
            if self.anchor_path.is_symlink() or self.anchor_path.stat().st_mode & 0o077:
                raise ValueError("invalid anchor file ownership")
            value = json.loads(self.anchor_path.read_text(encoding="utf-8"))
            if (
                value.get("schema_version") != _SCHEMA_VERSION
                or not isinstance(value.get("store_id"), str)
                or type(value.get("revision")) is not int
                or value["revision"] < 0
                or not isinstance(value.get("head_hash"), str)
                or len(value["head_hash"]) != 64
            ):
                raise ValueError("invalid anchor")
            return value["store_id"], value["revision"], value["head_hash"]
        except FileNotFoundError:
            return None
        except (AttributeError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("physical_attempt_store_anchor_invalid") from exc

    def _write_anchor(self, store_id: str, revision: int, head_hash: str) -> None:
        payload = _json(
            {
                "schema_version": _SCHEMA_VERSION,
                "store_id": store_id,
                "revision": revision,
                "head_hash": head_hash,
            }
        ).encode("utf-8")
        temporary = self.anchor_path.with_name(
            self.anchor_path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex}"
        )
        descriptor = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
        )
        try:
            offset = 0
            while offset < len(payload):
                written = os.write(descriptor, payload[offset:])
                if written <= 0:
                    raise OSError("physical attempt anchor write made no progress")
                offset += written
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, self.anchor_path)
        directory = os.open(self.anchor_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _validate_anchor(
        self,
        connection: sqlite3.Connection,
        anchor: tuple[str, int, str],
        meta: sqlite3.Row,
    ) -> None:
        store_id, revision, head_hash = anchor
        if store_id != meta["store_id"] or revision > meta["revision"]:
            raise ValueError("physical_attempt_store_rollback_detected")
        if revision == 0:
            if head_hash != _ZERO_HASH:
                raise ValueError("physical_attempt_store_anchor_conflict")
            return
        event = connection.execute(
            "SELECT event_hash FROM physical_events WHERE revision = ?", (revision,)
        ).fetchone()
        if event is None or event["event_hash"] != head_hash:
            raise ValueError("physical_attempt_store_rollback_detected")

    def verify_ready(self) -> None:
        """Confirm metadata and the recent event suffix remain reconciled.

        Full SQLite integrity and event replay run during construction and by
        :meth:`verify_integrity`; this request-path probe stays proportional to
        events written by other owners since this instance's checkpoint.
        """
        try:
            with _owner_lock(self._ledger_path), self._connect() as connection:
                meta = connection.execute(
                    "SELECT schema_version, revision, head_hash, store_id "
                    "FROM store_meta WHERE singleton = 1"
                ).fetchone()
                if (
                    meta is None
                    or meta["schema_version"] != _SCHEMA_VERSION
                    or meta["revision"] < 0
                    or len(meta["head_hash"]) != 64
                ):
                    raise ValueError("physical_attempt_store_integrity_failure")
                self._reconcile_anchor(connection, meta)
        except sqlite3.DatabaseError as exc:
            raise ValueError("physical_attempt_store_integrity_failure") from exc

    def verify_integrity(self) -> None:
        """Run an explicit full SQLite, event-chain, and projection audit."""
        try:
            with _owner_lock(self._ledger_path), self._connect() as connection:
                meta = self._verify_connection(connection)
                anchor = self._read_anchor()
                if anchor is None:
                    raise ValueError("physical_attempt_store_anchor_missing")
                self._validate_anchor(connection, anchor, meta)
                latest = (meta["store_id"], meta["revision"], meta["head_hash"])
                if anchor[1] < meta["revision"]:
                    self._write_anchor(*latest)
                self._anchor = latest
        except sqlite3.DatabaseError as exc:
            raise ValueError("physical_attempt_store_integrity_failure") from exc

    def _verify_connection(self, connection: sqlite3.Connection) -> sqlite3.Row:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise ValueError("physical_attempt_store_integrity_failure")
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise ValueError("physical_attempt_store_integrity_failure")
        meta = connection.execute(
            "SELECT schema_version, revision, head_hash, store_id "
            "FROM store_meta WHERE singleton = 1"
        ).fetchone()
        if meta is None or meta["schema_version"] != _SCHEMA_VERSION:
            raise ValueError("physical_attempt_store_schema_unsupported")

        expected_hash = _ZERO_HASH
        expected_revision = 0
        policies: dict[str, tuple[BudgetLedgerPhysicalAttemptPolicy, int]] = {}
        attempts: dict[str, BudgetLedgerPhysicalAttempt] = {}
        counts: dict[str, int] = {}
        retry_authorities: dict[tuple[str, str], bool] = {}
        for event in connection.execute(
            "SELECT revision, previous_hash, payload_json, event_hash, attempt_id "
            "FROM physical_events ORDER BY revision"
        ):
            expected_revision += 1
            payload = event["payload_json"]
            if (
                event["revision"] != expected_revision
                or event["previous_hash"] != expected_hash
                or _digest(expected_hash, payload) != event["event_hash"]
            ):
                raise ValueError("physical_attempt_store_integrity_failure")
            try:
                item = json.loads(payload)
                if item.get("kind") == "scope_opened":
                    policy = BudgetLedgerPhysicalAttemptPolicy.model_validate_json(
                        _json(item["policy"]), strict=True
                    )
                    if policy.scope_id in policies:
                        raise ValueError("duplicate scope event")
                    policies[policy.scope_id] = (policy, expected_revision)
                    counts[policy.scope_id] = 0
                    if event["attempt_id"] is not None:
                        raise ValueError("scope event attempt identity")
                elif item.get("kind") == "attempt_reserved":
                    attempt = BudgetLedgerPhysicalAttempt.model_validate_json(
                        _json(item["attempt"]), strict=True
                    )
                    policy_record = policies.get(attempt.policy.scope_id)
                    if (
                        policy_record is None
                        or policy_record[0] != attempt.policy
                        or attempt.revision != expected_revision
                        or attempt.attempt_id in attempts
                        or counts[attempt.policy.scope_id] >= attempt.policy.max_attempts
                    ):
                        raise ValueError("invalid attempt event")
                    logical_key = (attempt.policy.scope_id, attempt.logical_request_id)
                    prior_retryable = retry_authorities.get(logical_key)
                    if prior_retryable is not None and (
                        prior_retryable is not attempt.retryable or not attempt.retryable
                    ):
                        raise ValueError("invalid retry sequence")
                    retry_authorities[logical_key] = attempt.retryable
                    if event["attempt_id"] != attempt.attempt_id:
                        raise ValueError("attempt event identity mismatch")
                    attempts[attempt.attempt_id] = attempt
                    counts[attempt.policy.scope_id] += 1
                else:
                    raise ValueError("unknown event")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError("physical_attempt_store_integrity_failure") from exc
            expected_hash = event["event_hash"]

        if meta["revision"] != expected_revision or meta["head_hash"] != expected_hash:
            raise ValueError("physical_attempt_store_integrity_failure")
        stored_scopes = {
            row["scope_id"]: (row["policy_json"], row["opened_revision"], row["attempt_count"])
            for row in connection.execute(
                "SELECT scope_id, policy_json, opened_revision, attempt_count FROM physical_scopes"
            )
        }
        if stored_scopes != {
            scope_id: (_json(policy.model_dump(mode="json")), revision, counts[scope_id])
            for scope_id, (policy, revision) in policies.items()
        }:
            raise ValueError("physical_attempt_store_integrity_failure")
        stored_attempts = {
            row["attempt_id"]: (
                row["attempt_json"],
                row["scope_id"],
                row["logical_request_id"],
                row["request_digest"],
                row["revision"],
            )
            for row in connection.execute(
                "SELECT attempt_id, attempt_json, scope_id, logical_request_id, "
                "request_digest, revision FROM physical_attempts"
            )
        }
        if stored_attempts != {
            attempt_id: (
                _json(attempt.model_dump(mode="json")),
                attempt.policy.scope_id,
                attempt.logical_request_id,
                attempt.request_digest,
                attempt.revision,
            )
            for attempt_id, attempt in attempts.items()
        }:
            raise ValueError("physical_attempt_store_integrity_failure")
        self._verified_policies = {scope_id: value[0] for scope_id, value in policies.items()}
        self._verified_opened_revisions = {
            scope_id: value[1] for scope_id, value in policies.items()
        }
        self._verified_counts = counts
        self._verified_retry_authorities = retry_authorities
        return meta

    def _verify_suffix(
        self,
        connection: sqlite3.Connection,
        *,
        after_revision: int,
        through_revision: int,
        previous_hash: str,
    ) -> tuple[int, str]:
        """Verify only events beyond this process's last fully checked prefix."""
        if through_revision < after_revision:
            raise ValueError("physical_attempt_store_rollback_detected")
        expected_revision = after_revision
        expected_hash = previous_hash
        changed_scope_ids: set[str] = set()
        new_policies: dict[str, BudgetLedgerPhysicalAttemptPolicy] = {}
        new_opened_revisions: dict[str, int] = {}
        count_deltas: dict[str, int] = {}
        retry_updates: dict[tuple[str, str], bool] = {}

        def policy_for(scope_id: str) -> BudgetLedgerPhysicalAttemptPolicy | None:
            return new_policies.get(scope_id, self._verified_policies.get(scope_id))

        def count_for(scope_id: str) -> int | None:
            count = self._verified_counts.get(scope_id)
            if count is None and scope_id not in new_policies:
                return None
            return (count or 0) + count_deltas.get(scope_id, 0)

        def retryable_for(key: tuple[str, str]) -> bool | None:
            return retry_updates.get(key, self._verified_retry_authorities.get(key))

        try:
            events = connection.execute(
                "SELECT revision, previous_hash, payload_json, event_hash, attempt_id "
                "FROM physical_events WHERE revision > ? AND revision <= ? ORDER BY revision",
                (after_revision, through_revision),
            )
            for event in events:
                expected_revision += 1
                payload = event["payload_json"]
                if (
                    event["revision"] != expected_revision
                    or event["previous_hash"] != expected_hash
                    or _digest(expected_hash, payload) != event["event_hash"]
                ):
                    raise ValueError("bad suffix chain")
                item = json.loads(payload)
                if item.get("kind") == "scope_opened":
                    policy = BudgetLedgerPhysicalAttemptPolicy.model_validate_json(
                        _json(item["policy"]), strict=True
                    )
                    if policy_for(policy.scope_id) is not None or event["attempt_id"] is not None:
                        raise ValueError("duplicate scope event")
                    scope_row = connection.execute(
                        "SELECT policy_json, opened_revision FROM physical_scopes "
                        "WHERE scope_id = ?",
                        (policy.scope_id,),
                    ).fetchone()
                    if (
                        scope_row is None
                        or scope_row["policy_json"] != _json(policy.model_dump(mode="json"))
                        or scope_row["opened_revision"] != expected_revision
                    ):
                        raise ValueError("scope projection mismatch")
                    new_policies[policy.scope_id] = policy
                    new_opened_revisions[policy.scope_id] = expected_revision
                    changed_scope_ids.add(policy.scope_id)
                elif item.get("kind") == "attempt_reserved":
                    attempt = BudgetLedgerPhysicalAttempt.model_validate_json(
                        _json(item["attempt"]), strict=True
                    )
                    scope_id = attempt.policy.scope_id
                    current_count = count_for(scope_id)
                    if (
                        policy_for(scope_id) != attempt.policy
                        or attempt.revision != expected_revision
                        or event["attempt_id"] != attempt.attempt_id
                        or current_count is None
                        or current_count >= attempt.policy.max_attempts
                    ):
                        raise ValueError("invalid attempt suffix event")
                    attempt_row = connection.execute(
                        "SELECT attempt_json, scope_id, logical_request_id, request_digest, "
                        "revision FROM physical_attempts WHERE attempt_id = ?",
                        (attempt.attempt_id,),
                    ).fetchone()
                    if attempt_row is None or (
                        attempt_row["attempt_json"] != _json(attempt.model_dump(mode="json"))
                        or attempt_row["scope_id"] != scope_id
                        or attempt_row["logical_request_id"] != attempt.logical_request_id
                        or attempt_row["request_digest"] != attempt.request_digest
                        or attempt_row["revision"] != expected_revision
                    ):
                        raise ValueError("attempt projection mismatch")
                    logical_key = (scope_id, attempt.logical_request_id)
                    prior_retryable = retryable_for(logical_key)
                    if prior_retryable is not None and (
                        prior_retryable is not attempt.retryable or not prior_retryable
                    ):
                        raise ValueError("invalid retry suffix")
                    retry_updates[logical_key] = attempt.retryable
                    count_deltas[scope_id] = count_deltas.get(scope_id, 0) + 1
                    changed_scope_ids.add(scope_id)
                else:
                    raise ValueError("unknown suffix event")
                expected_hash = event["event_hash"]
        except (
            KeyError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
            sqlite3.DatabaseError,
        ) as exc:
            raise ValueError("physical_attempt_store_integrity_failure") from exc
        if expected_revision != through_revision:
            raise ValueError("physical_attempt_store_integrity_failure")
        for scope_id in changed_scope_ids:
            row = connection.execute(
                "SELECT policy_json, opened_revision, attempt_count FROM physical_scopes "
                "WHERE scope_id = ?",
                (scope_id,),
            ).fetchone()
            policy = policy_for(scope_id)
            opened_revision = new_opened_revisions.get(
                scope_id, self._verified_opened_revisions.get(scope_id)
            )
            count = count_for(scope_id)
            if row is None or (
                policy is None
                or row["policy_json"] != _json(policy.model_dump(mode="json"))
                or row["opened_revision"] != opened_revision
                or row["attempt_count"] != count
            ):
                raise ValueError("physical_attempt_store_integrity_failure")
        self._verified_policies.update(new_policies)
        self._verified_opened_revisions.update(new_opened_revisions)
        for scope_id in new_policies:
            self._verified_counts.setdefault(scope_id, 0)
        for scope_id, delta in count_deltas.items():
            self._verified_counts[scope_id] = self._verified_counts.get(scope_id, 0) + delta
        self._verified_retry_authorities.update(retry_updates)
        return expected_revision, expected_hash

    def _reconcile_anchor(self, connection: sqlite3.Connection, meta: sqlite3.Row) -> None:
        anchor = self._read_anchor()
        if anchor is None:
            raise ValueError("physical_attempt_store_anchor_missing")
        if meta["schema_version"] != _SCHEMA_VERSION:
            raise ValueError("physical_attempt_store_schema_unsupported")
        if self._anchor is not None:
            if anchor[0] != self._anchor[0] or anchor[1] < self._anchor[1]:
                raise ValueError("physical_attempt_store_rollback_detected")
            if meta["revision"] < self._anchor[1]:
                raise ValueError("physical_attempt_store_rollback_detected")
        self._validate_anchor(connection, anchor, meta)
        if self._anchor is None:
            # Construction performs a complete replay before setting this marker.
            if meta["revision"] != anchor[1] or meta["head_hash"] != anchor[2]:
                raise ValueError("physical_attempt_store_integrity_failure")
            self._anchor = anchor
            return
        if meta["revision"] < self._anchor[1] or (
            meta["revision"] == self._anchor[1] and meta["head_hash"] != self._anchor[2]
        ):
            raise ValueError("physical_attempt_store_rollback_detected")
        if meta["revision"] > self._anchor[1]:
            revision, head_hash = self._verify_suffix(
                connection,
                after_revision=self._anchor[1],
                through_revision=meta["revision"],
                previous_hash=self._anchor[2],
            )
            if revision != meta["revision"] or head_hash != meta["head_hash"]:
                raise ValueError("physical_attempt_store_integrity_failure")
        latest = (meta["store_id"], meta["revision"], meta["head_hash"])
        if anchor[1] < meta["revision"]:
            self._write_anchor(*latest)
        self._anchor = latest

    def _assert_scope_projection(
        self,
        scope_id: str,
        scope_row: sqlite3.Row,
    ) -> BudgetLedgerPhysicalAttemptPolicy:
        """Reject altered quota or policy projections before using them."""
        policy = self._verified_policies.get(scope_id)
        if (
            policy is None
            or scope_row["policy_json"] != _json(policy.model_dump(mode="json"))
            or scope_row["opened_revision"] != self._verified_opened_revisions.get(scope_id)
            or scope_row["attempt_count"] != self._verified_counts.get(scope_id)
        ):
            raise ValueError("physical_attempt_store_integrity_failure")
        return policy

    def get_physical_scope(self, scope_id: str) -> BudgetLedgerPhysicalAttemptPolicy | None:
        """Read one selected immutable policy using its primary-key index."""
        with _owner_lock(self._ledger_path), self._connect() as connection:
            meta = connection.execute(
                "SELECT schema_version, revision, head_hash, store_id "
                "FROM store_meta WHERE singleton = 1"
            ).fetchone()
            if meta is None:
                raise ValueError("physical_attempt_store_integrity_failure")
            self._reconcile_anchor(connection, meta)
            row = connection.execute(
                "SELECT policy_json, opened_revision, attempt_count FROM physical_scopes "
                "WHERE scope_id = ?",
                (scope_id,),
            ).fetchone()
            if row is None:
                return None
            return self._assert_scope_projection(scope_id, row)

    def open_physical_scope(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptPolicy:
        """Select an immutable scope in a cross-process SQLite transaction."""
        if type(policy) is not BudgetLedgerPhysicalAttemptPolicy:
            raise TypeError("physical_attempt_policy_untyped")
        with _owner_lock(self._ledger_path), self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current_meta = connection.execute(
                "SELECT schema_version, revision, head_hash, store_id "
                "FROM store_meta WHERE singleton = 1"
            ).fetchone()
            if current_meta is None:
                connection.rollback()
                raise ValueError("physical_attempt_store_integrity_failure")
            self._reconcile_anchor(connection, current_meta)
            existing = connection.execute(
                "SELECT policy_json, opened_revision, attempt_count FROM physical_scopes "
                "WHERE scope_id = ?",
                (policy.scope_id,),
            ).fetchone()
            if existing is not None:
                selected = self._assert_scope_projection(policy.scope_id, existing)
                if selected != policy:
                    connection.rollback()
                    raise ValueError("physical_attempt_scope_conflict")
                connection.commit()
                return selected
            meta = connection.execute(
                "SELECT revision, head_hash FROM store_meta WHERE singleton = 1"
            ).fetchone()
            revision = meta["revision"] + 1
            payload = _json({"kind": "scope_opened", "policy": policy.model_dump(mode="json")})
            event_hash = _digest(meta["head_hash"], payload)
            commit_started = False
            try:
                connection.execute(
                    "INSERT INTO physical_events "
                    "(revision, previous_hash, payload_json, event_hash, attempt_id) "
                    "VALUES (?, ?, ?, ?, NULL)",
                    (revision, meta["head_hash"], payload, event_hash),
                )
                connection.execute(
                    "INSERT INTO physical_scopes VALUES (?, ?, ?, 0)",
                    (policy.scope_id, _json(policy.model_dump(mode="json")), revision),
                )
                connection.execute(
                    "UPDATE store_meta SET revision = ?, head_hash = ? WHERE singleton = 1",
                    (revision, event_hash),
                )
                commit_started = True
                connection.commit()
                self._write_anchor(current_meta["store_id"], revision, event_hash)
                self._anchor = (current_meta["store_id"], revision, event_hash)
                self._verified_policies[policy.scope_id] = policy
                self._verified_opened_revisions[policy.scope_id] = revision
                self._verified_counts[policy.scope_id] = 0
            except Exception as exc:
                connection.rollback()
                if commit_started:
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        policy.scope_id, hashlib.sha256(payload.encode("utf-8")).hexdigest()
                    ) from exc
                raise
        selected = self.get_physical_scope(policy.scope_id)
        if selected != policy:
            raise BudgetLedgerSettlementOutcomeUnknownError(
                policy.scope_id, hashlib.sha256(payload.encode("utf-8")).hexdigest()
            )
        return selected

    def reserve_physical_attempt_once(
        self,
        attempt_id: str,
        request_digest: str,
        *,
        policy: BudgetLedgerPhysicalAttemptPolicy,
        logical_request_id: str,
        retryable: bool,
        purpose: Literal["data", "health"] | None,
        operation_binding_digest: str | None,
    ) -> tuple[BudgetLedgerPhysicalAttempt, bool]:
        """Atomically consume one physical attempt before its possible send."""
        if type(policy) is not BudgetLedgerPhysicalAttemptPolicy:
            raise TypeError("physical_attempt_policy_untyped")
        attempt_id = _normalize_public_event_id(attempt_id)
        with _owner_lock(self._ledger_path), self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current_meta = connection.execute(
                "SELECT schema_version, revision, head_hash, store_id "
                "FROM store_meta WHERE singleton = 1"
            ).fetchone()
            if current_meta is None:
                connection.rollback()
                raise ValueError("physical_attempt_store_integrity_failure")
            self._reconcile_anchor(connection, current_meta)
            scope_row = connection.execute(
                "SELECT policy_json, opened_revision, attempt_count FROM physical_scopes "
                "WHERE scope_id = ?",
                (policy.scope_id,),
            ).fetchone()
            if scope_row is None:
                connection.rollback()
                raise ValueError("physical_attempt_scope_not_open")
            selected = self._assert_scope_projection(policy.scope_id, scope_row)
            if selected != policy:
                connection.rollback()
                raise ValueError("physical_attempt_scope_conflict")
            previous = connection.execute(
                "SELECT attempt_json FROM physical_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if previous is not None:
                existing = BudgetLedgerPhysicalAttempt.model_validate_json(
                    previous["attempt_json"], strict=True
                )
                if (
                    existing.request_digest != request_digest
                    or existing.logical_request_id != logical_request_id
                    or existing.policy != policy
                    or existing.retryable is not retryable
                    or existing.purpose != purpose
                    or existing.operation_binding_digest != operation_binding_digest
                ):
                    connection.rollback()
                    raise ValueError("physical_attempt_identity_conflict")
                connection.commit()
                return existing, False
            if datetime.now(UTC) >= policy.deadline_utc.astimezone(UTC):
                connection.rollback()
                raise ValueError("physical_attempt_deadline_expired")
            if scope_row["attempt_count"] >= policy.max_attempts:
                connection.rollback()
                raise ValueError("physical_attempt_limit_exhausted")
            prior_retryable = self._verified_retry_authorities.get(
                (policy.scope_id, logical_request_id)
            )
            if prior_retryable is not None and prior_retryable is not retryable:
                connection.rollback()
                raise ValueError("physical_attempt_retry_authority_conflict")
            if prior_retryable is False:
                connection.rollback()
                raise ValueError("physical_attempt_request_outcome_not_reconciled")
            meta = connection.execute(
                "SELECT revision, head_hash FROM store_meta WHERE singleton = 1"
            ).fetchone()
            revision = meta["revision"] + 1
            attempt = BudgetLedgerPhysicalAttempt(
                attempt_id=attempt_id,
                request_digest=request_digest,
                logical_request_id=logical_request_id,
                policy=policy,
                retryable=retryable,
                purpose=purpose,
                operation_binding_digest=operation_binding_digest,
                revision=revision,
            )
            payload = _json(
                {"kind": "attempt_reserved", "attempt": attempt.model_dump(mode="json")}
            )
            event_hash = _digest(meta["head_hash"], payload)
            commit_started = False
            try:
                connection.execute(
                    "INSERT INTO physical_events "
                    "(revision, previous_hash, payload_json, event_hash, attempt_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (revision, meta["head_hash"], payload, event_hash, attempt_id),
                )
                connection.execute(
                    "INSERT INTO physical_attempts VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        attempt_id,
                        policy.scope_id,
                        logical_request_id,
                        request_digest,
                        _json(attempt.model_dump(mode="json")),
                        revision,
                    ),
                )
                connection.execute(
                    "UPDATE physical_scopes SET attempt_count = attempt_count + 1 "
                    "WHERE scope_id = ?",
                    (policy.scope_id,),
                )
                connection.execute(
                    "UPDATE store_meta SET revision = ?, head_hash = ? WHERE singleton = 1",
                    (revision, event_hash),
                )
                commit_started = True
                connection.commit()
                self._write_anchor(current_meta["store_id"], revision, event_hash)
                self._anchor = (current_meta["store_id"], revision, event_hash)
                self._verified_counts[policy.scope_id] += 1
                self._verified_retry_authorities[(policy.scope_id, logical_request_id)] = retryable
            except Exception as exc:
                connection.rollback()
                if commit_started:
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        attempt_id, request_digest
                    ) from exc
                raise
        confirmed = self.get_attempt(attempt_id)
        if confirmed != attempt:
            raise BudgetLedgerSettlementOutcomeUnknownError(attempt_id, request_digest)
        return confirmed, True

    def get_attempt(self, attempt_id: str) -> BudgetLedgerPhysicalAttempt | None:
        """Read one admitted attempt through its unique index."""
        with _owner_lock(self._ledger_path), self._connect() as connection:
            meta = connection.execute(
                "SELECT schema_version, revision, head_hash, store_id "
                "FROM store_meta WHERE singleton = 1"
            ).fetchone()
            if meta is None:
                raise ValueError("physical_attempt_store_integrity_failure")
            self._reconcile_anchor(connection, meta)
            row = connection.execute(
                "SELECT attempt_json FROM physical_attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
        if row is None:
            return None
        return BudgetLedgerPhysicalAttempt.model_validate_json(row["attempt_json"], strict=True)
