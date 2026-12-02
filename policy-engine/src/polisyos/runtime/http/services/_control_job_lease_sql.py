"""SQL ownership and renewal primitives shared by the control store and lease peer."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

type _LeaseWrite = Callable[[str, tuple[object, ...]], int]
type _LeaseTransaction = Callable[[Callable[[], None] | None], AbstractContextManager[_LeaseWrite]]


class _LeaseRenewalRefusedError(RuntimeError):
    """Roll back a renewal that loses its bounded process admission."""


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()


def _control_sqlite_timeout() -> float:
    return max(float(os.getenv("POLISYOS_CONTROL_SQLITE_TIMEOUT_SECONDS", "0.5")), 0.05)


def _existing_control_sqlite_path(path: Path) -> Path:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("control lease renewal requires an existing SQLite file")
    return path


@contextmanager
def _control_sqlite_connection(
    path: Path, *, timeout: float, existing_only: bool
) -> Iterator[sqlite3.Connection]:
    database = f"{path.as_uri()}?mode=rw" if existing_only else str(path)
    conn = sqlite3.connect(database, timeout=timeout, uri=existing_only)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
    finally:
        conn.close()


@contextmanager
def _control_sqlite_write(
    conn: sqlite3.Connection, *, commit_admission: Callable[[], None] | None
) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        if commit_admission is not None:
            commit_admission()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def _existing_sqlite_lease_transaction(
    path: Path, commit_admission: Callable[[], None] | None, *, timeout: float
) -> Iterator[_LeaseWrite]:
    """Open the existing database for exactly one admitted lease transaction."""
    with (
        _control_sqlite_connection(path, timeout=timeout, existing_only=True) as conn,
        _control_sqlite_write(conn, commit_admission=commit_admission),
    ):

        def execute(sql: str, params: tuple[object, ...]) -> int:
            return int(conn.execute(sql, params).rowcount)

        yield execute


def _renew_control_job_lease(
    *,
    job_id: str,
    worker_id: str,
    lease_seconds: int,
    expected_attempt: int | None,
    still_active: Callable[[], bool] | None,
    renewal_deadline: datetime | None,
    transaction: _LeaseTransaction,
    clock: Callable[[], datetime],
    lock_row: Callable[[str, tuple[object, ...]], object | None] | None = None,
) -> bool:
    """Advance only the current lease, using the clock after write admission."""
    attempt_clause = ""
    attempt_params: tuple[object, ...] = ()
    if expected_attempt is not None:
        if type(expected_attempt) is not int or expected_attempt < 1:
            raise ValueError("control job attempt must be a positive integer")
        attempt_clause = " AND attempt = ?"
        attempt_params = (expected_attempt,)
    if renewal_deadline is not None:
        if renewal_deadline.utcoffset() is None:
            raise ValueError("control lease renewal deadline must be timezone-aware")
        renewal_deadline = renewal_deadline.replace(microsecond=0)

    def require_active() -> None:
        if still_active is not None and not still_active():
            raise _LeaseRenewalRefusedError("control lease renewal owner is no longer active")
        if renewal_deadline is not None and clock() >= renewal_deadline:
            raise _LeaseRenewalRefusedError("control lease renewal deadline has passed")

    where = (
        "job_id = ? AND state = 'running' AND lease_owner = ? "
        f"AND lease_expires_at IS NOT NULL{attempt_clause}"
    )
    identity = (job_id, worker_id, *attempt_params)
    commit_admission = (
        require_active if still_active is not None or renewal_deadline is not None else None
    )
    try:
        with transaction(commit_admission) as execute:
            if (
                lock_row is not None
                and lock_row(
                    # Only fixed source clauses are joined. All values are parameters.
                    f"SELECT job_id FROM control_jobs WHERE {where} FOR UPDATE",  # noqa: S608
                    identity,
                )
                is None
            ):
                return False
            require_active()
            now = clock()
            lease_expires_at = now + timedelta(seconds=max(lease_seconds, 1))
            if renewal_deadline is not None:
                if renewal_deadline <= now:
                    return False
                lease_expires_at = min(lease_expires_at, renewal_deadline)
            affected_rows = execute(
                # Reuse the same fixed predicate and bind expiry separately.
                f"UPDATE control_jobs SET lease_expires_at = ? "  # noqa: S608
                f"WHERE {where} AND lease_expires_at > ?",
                (_iso(lease_expires_at), *identity, _iso(now)),
            )
    except _LeaseRenewalRefusedError:
        return False
    return affected_rows == 1
