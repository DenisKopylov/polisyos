"""Indexed physical-scope persistence and REST consumer admission."""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import os
import resource
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.security import AccessScope
from polisyos.fabric.connectors import ConnectionConfig, GenericRESTConnector
from polisyos.ir.connectors import FetchRequest
from polisyos.runtime.http.services.control.rest_ingestion_budget import (
    RESTIngestionHostProfile,
    RESTIngestionOperationOwner,
    select_rest_source,
)
from polisyos.runtime.http.services.run_operation_idempotency import RuntimeOperationIntentKey
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerPhysicalAttemptPolicy,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.engine.physical_attempt_store import (
    IndexedPhysicalAttemptStore,
)


def _owner(path: Path, store: IndexedPhysicalAttemptStore | None = None) -> BudgetMiddleware:
    ledger = FileBudgetLedger(path)
    ledger.load_or_bootstrap(
        BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))})
    )
    return BudgetMiddleware(BudgetState(), ledger=ledger, indexed_physical_attempt_store=store)


def _policy(scope_id: str, *, max_attempts: int = 3) -> BudgetLedgerPhysicalAttemptPolicy:
    return BudgetLedgerPhysicalAttemptPolicy(
        scope_id=scope_id,
        max_attempts=max_attempts,
        deadline_utc=datetime.now(UTC) + timedelta(minutes=10),
        scope_binding_sha256="b" * 64,
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _open_file_descriptor_count() -> int:
    """Return the current process's open descriptor count on supported hosts."""
    descriptor_directory = "/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"
    return len(os.listdir(descriptor_directory))


def _open_scope_race(
    ledger_path: str,
    backend: str,
    policy_json: str,
    start: Any,
    results: Any,
) -> None:
    path = Path(ledger_path)
    policy = BudgetLedgerPhysicalAttemptPolicy.model_validate_json(policy_json, strict=True)
    store = (
        IndexedPhysicalAttemptStore(IndexedPhysicalAttemptStore.path_for_ledger(path))
        if backend == "sqlite"
        else None
    )
    owner = _owner(path, store)
    start.wait()
    try:
        if backend == "sqlite":
            owner.open_indexed_physical_scope(policy)
        else:
            owner.open_physical_scope(policy)
        results.put("opened")
    except ValueError as exc:
        results.put(str(exc))


@pytest.mark.asyncio
async def test_indexed_scope_replays_through_rest_owner(tmp_path: Path) -> None:
    ledger_path = tmp_path / "budget.json"
    store = IndexedPhysicalAttemptStore(
        IndexedPhysicalAttemptStore.path_for_ledger(ledger_path), create=True
    )
    profile = RESTIngestionHostProfile(
        profile_id="test",
        version="1",
        max_attempts=4,
        duration_seconds=300,
        default_json_bytes=1024,
        max_json_bytes=2048,
        max_response_bytes=2048,
        max_decompressed_bytes=2048,
        physical_attempt_backend="sqlite_indexed_v1",
    )
    source = select_rest_source(
        connector_id=GenericRESTConnector().connector_id,
        connector_class=GenericRESTConnector,
        config=ConnectionConfig(url="https://example.test/api"),
        request=FetchRequest(dataset_id="districts"),
        profile=profile,
        requested_json_bytes=None,
    )
    scope = AccessScope.for_service(
        tenant_id="tenant-a", cell_id="cell-a", spiffe_id="spiffe://policyos/runtime"
    )
    actor_binding = "|".join((scope.principal_type, scope.spiffe_id, ""))
    key = RuntimeOperationIntentKey(
        purpose="runtime.rest_ingestion.v1",
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id or "",
        actor_subject_sha256=_digest(actor_binding),
        run_id="run-a",
        intent_id="intent-a",
        body_sha256="a" * 64,
        scope_kind="route",
        scope_id="control.data.ingest",
    )
    first_owner = RESTIngestionOperationOwner(budget=_owner(ledger_path, store), profile=profile)
    first = first_owner.prepare(key=key, scope=scope, sources=(source,))[
        (source.connector_id, source.dataset_id)
    ]
    await first.health_authorizer("health-a", _digest("health"), True, _digest("health-logical"))
    await first.data_authorizer(
        "page-a", _digest("page"), True, _digest("page-logical"), source.operation_binding_sha256
    )

    # A separate process-shaped owner discovers the stable sidecar and reuses
    # the original immutable deadline and admissions.
    reopened_budget = _owner(ledger_path)
    assert reopened_budget.indexed_physical_attempt_store is not None
    reopened_owner = RESTIngestionOperationOwner(budget=reopened_budget, profile=profile)
    replay = reopened_owner.prepare(
        key=key, scope=scope, sources=(source,), now=datetime.now(UTC) + timedelta(seconds=1)
    )[(source.connector_id, source.dataset_id)]
    assert replay.policy_sha256 == first.policy_sha256
    assert replay.deadline_utc == first.deadline_utc
    with pytest.raises(ValueError, match="physical_attempt_already_admitted"):
        await replay.data_authorizer(
            "page-a",
            _digest("page"),
            True,
            _digest("page-logical"),
            source.operation_binding_sha256,
        )


@pytest.mark.asyncio
async def test_indexed_attempts_use_transactional_index_and_survive_double_open(
    tmp_path: Path,
) -> None:
    original_soft_limit, hard_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    bounded_limit = 1024
    if hard_limit != resource.RLIM_INFINITY:
        bounded_limit = min(bounded_limit, hard_limit)
    if original_soft_limit != resource.RLIM_INFINITY:
        bounded_limit = min(bounded_limit, original_soft_limit)
    assert bounded_limit >= 128
    resource.setrlimit(resource.RLIMIT_NOFILE, (bounded_limit, hard_limit))
    store_path = IndexedPhysicalAttemptStore.path_for_ledger(tmp_path / "ledger.json")
    try:
        first = IndexedPhysicalAttemptStore(store_path, create=True)
        second = IndexedPhysicalAttemptStore(store_path)
        policy = _policy("large-scope", max_attempts=1100)
        assert first.open_physical_scope(policy) == policy
        assert second.open_physical_scope(policy) == policy
        data = _owner(tmp_path / "ledger.json", first).indexed_physical_attempt_authorizer(policy)
        descriptor_count_before = _open_file_descriptor_count()

        for index in range(1001):
            await data(
                f"attempt-{index}",
                _digest(f"request-{index}"),
                index % 2 == 0,
                _digest(f"logical-{index}"),
                policy.scope_binding_sha256,
            )
        assert first.get_attempt("attempt-1000") is not None
        descriptor_count_after = _open_file_descriptor_count()
        assert descriptor_count_after <= descriptor_count_before + 8, (
            "physical_attempt_store_descriptor_leak",
            descriptor_count_before,
            descriptor_count_after,
            bounded_limit,
        )

        reopened = IndexedPhysicalAttemptStore(store_path)
        assert reopened.get_physical_scope(policy.scope_id) == policy
        assert reopened.get_attempt("attempt-0") is not None
        assert reopened.get_attempt("attempt-1000") is not None
        assert _open_file_descriptor_count() <= descriptor_count_before + 8

        reopened_budget = _owner(tmp_path / "ledger.json")
        reopened_authorize = reopened_budget.indexed_physical_attempt_authorizer(policy)
        descriptor_count_before_rejection = _open_file_descriptor_count()
        with pytest.raises(ValueError, match="physical_attempt_identity_conflict"):
            await reopened_authorize(
                "attempt-1000",
                _digest("different-request"),
                True,
                _digest("logical-1000"),
                policy.scope_binding_sha256,
            )
        assert _open_file_descriptor_count() <= descriptor_count_before_rejection + 8
        monetary_snapshot = FileBudgetLedger(tmp_path / "ledger.json").snapshot()
        assert monetary_snapshot.physical_attempts in (None, {})
        assert monetary_snapshot.state.limits["run"].max_usd == Decimal("1")
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (original_soft_limit, hard_limit))


@pytest.mark.asyncio
async def test_cancelled_physical_attempt_remains_durable_and_blocks_unreconciled_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger_path = tmp_path / "budget.json"
    store_path = IndexedPhysicalAttemptStore.path_for_ledger(ledger_path)
    store = IndexedPhysicalAttemptStore(store_path, create=True)
    policy = _policy("cancelled-scope", max_attempts=2)
    _owner(ledger_path, store).open_indexed_physical_scope(policy)
    authorize = _owner(ledger_path, store).indexed_physical_attempt_authorizer(policy)

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    reserve = store.reserve_physical_attempt_once

    def delayed_reserve(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test did not release physical attempt admission")
        try:
            return reserve(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(store, "reserve_physical_attempt_once", delayed_reserve)

    async def exercise_cancellation() -> None:
        task = asyncio.create_task(
            authorize(
                "cancelled-send",
                _digest("request"),
                False,
                _digest("logical-request"),
                policy.scope_binding_sha256,
            )
        )
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)

    try:
        await exercise_cancellation()
    finally:
        release.set()

    reopened = _owner(ledger_path)
    assert reopened.indexed_physical_attempt_store is not None
    assert reopened.indexed_physical_attempt_store.get_attempt("cancelled-send") is not None
    retry = reopened.indexed_physical_attempt_authorizer(policy)
    with pytest.raises(ValueError, match="physical_attempt_request_outcome_not_reconciled"):
        await retry(
            "retry-after-cancel",
            _digest("request"),
            False,
            _digest("logical-request"),
            policy.scope_binding_sha256,
        )


@pytest.mark.asyncio
async def test_tampered_indexed_record_fails_closed_without_new_admission(tmp_path: Path) -> None:
    path = IndexedPhysicalAttemptStore.path_for_ledger(tmp_path / "budget.json")
    store = IndexedPhysicalAttemptStore(path, create=True)
    policy = _policy("tamper-scope")
    store.open_physical_scope(policy)
    owner = _owner(tmp_path / "budget.json", store)
    authorize = owner.indexed_physical_attempt_authorizer(policy)
    await authorize("first", _digest("request"), True, _digest("logical"), "b" * 64)

    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "UPDATE physical_attempts SET request_digest = ? WHERE attempt_id = ?",
            (_digest("rewritten"), "first"),
        )
        connection.commit()
    with pytest.raises(ValueError, match="physical_attempt_store_integrity_failure"):
        IndexedPhysicalAttemptStore(path)
    with closing(sqlite3.connect(path)) as connection:
        count = connection.execute("SELECT COUNT(*) FROM physical_attempts").fetchone()[0]
    assert count == 1


@pytest.mark.asyncio
async def test_unknown_nonretryable_send_cannot_be_replayed_after_restart(tmp_path: Path) -> None:
    ledger_path = tmp_path / "budget.json"
    store = IndexedPhysicalAttemptStore(
        IndexedPhysicalAttemptStore.path_for_ledger(ledger_path), create=True
    )
    policy = _policy("unknown-send-scope")
    _owner(ledger_path, store).open_indexed_physical_scope(policy)
    first = _owner(ledger_path, store).indexed_physical_attempt_authorizer(policy)
    logical_id = _digest("same-logical-send")
    await first("unknown-send", _digest("request"), False, logical_id, "b" * 64)

    reopened = _owner(ledger_path)
    replay = reopened.indexed_physical_attempt_authorizer(policy)
    with pytest.raises(ValueError, match="physical_attempt_request_outcome_not_reconciled"):
        await replay("new-send-id", _digest("request"), False, logical_id, "b" * 64)
    with pytest.raises(ValueError, match="physical_attempt_retry_authority_conflict"):
        await replay(
            "retry-with-different-authority", _digest("request"), True, logical_id, "b" * 64
        )


@pytest.mark.parametrize("damage", ["deleted", "empty", "older_valid"])
def test_selected_indexed_backend_never_resets_after_database_loss_or_rollback(
    tmp_path: Path, damage: str
) -> None:
    ledger_path = tmp_path / "budget.json"
    path = IndexedPhysicalAttemptStore.path_for_ledger(ledger_path)
    store = IndexedPhysicalAttemptStore(path, create=True)
    policy = _policy("no-reset-scope")
    store.open_physical_scope(policy)
    prior_db = tmp_path / "prior.sqlite3"
    with closing(sqlite3.connect(path)) as current, closing(sqlite3.connect(prior_db)) as prior:
        current.backup(prior)
    store.reserve_physical_attempt_once(
        "sent-before-restart",
        _digest("request"),
        policy=policy,
        logical_request_id=_digest("logical"),
        retryable=True,
        purpose="data",
        operation_binding_digest=policy.scope_binding_sha256,
    )
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    if damage == "deleted":
        path.unlink()
    elif damage == "empty":
        path.write_bytes(b"")
    else:
        with closing(sqlite3.connect(prior_db)) as prior, closing(sqlite3.connect(path)) as current:
            prior.backup(current)

    with pytest.raises(ValueError):
        IndexedPhysicalAttemptStore(path, create=True)
    # The ordinary JSON path sees the persistent selection anchor and refuses
    # to create a second budget for this request.
    with pytest.raises(ValueError):
        _owner(ledger_path).open_physical_scope(policy)


def test_concurrent_json_and_indexed_scope_open_choose_one_backend(tmp_path: Path) -> None:
    ledger_path = tmp_path / "budget.json"
    store = IndexedPhysicalAttemptStore(
        IndexedPhysicalAttemptStore.path_for_ledger(ledger_path), create=True
    )
    _owner(ledger_path, store)
    policy = _policy("racing-scope")
    context = multiprocessing.get_context("fork")
    start = context.Event()
    results = context.Queue()
    workers = [
        context.Process(
            target=_open_scope_race,
            args=(str(ledger_path), backend, policy.model_dump_json(), start, results),
        )
        for backend in ("json", "sqlite")
    ]
    for worker in workers:
        worker.start()
    start.set()
    try:
        outcomes = [results.get(timeout=20) for _ in workers]
        for worker in workers:
            worker.join(timeout=20)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        results.close()
    assert outcomes.count("opened") == 1
    assert outcomes.count("physical_attempt_scope_backend_conflict") == 1


def test_recurring_store_readiness_does_not_replay_history(tmp_path: Path) -> None:
    path = IndexedPhysicalAttemptStore.path_for_ledger(tmp_path / "budget.json")
    store = IndexedPhysicalAttemptStore(path, create=True)
    store.open_physical_scope(_policy("readiness-scope"))

    def fail_full_replay(_connection: sqlite3.Connection) -> sqlite3.Row:
        raise AssertionError("readiness replayed the full attempt history")

    store._verify_connection = fail_full_replay  # type: ignore[method-assign]
    connect = store._connect

    class NoQuickCheckConnection:
        def __init__(self, managed_connection: Any) -> None:
            self.managed_connection = managed_connection
            self.connection: sqlite3.Connection | None = None

        def __enter__(self) -> NoQuickCheckConnection:
            self.connection = self.managed_connection.__enter__()
            return self

        def __exit__(self, *args: object) -> bool | None:
            return self.managed_connection.__exit__(*args)

        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            assert "quick_check" not in sql.lower()
            assert self.connection is not None
            return self.connection.execute(sql, *args)

    store._connect = lambda: NoQuickCheckConnection(connect())  # type: ignore[method-assign]
    for _ in range(5):
        store.verify_ready()


def test_alternating_store_instances_verify_only_the_new_suffix(tmp_path: Path) -> None:
    path = IndexedPhysicalAttemptStore.path_for_ledger(tmp_path / "budget.json")
    first = IndexedPhysicalAttemptStore(path, create=True)
    policy = _policy("alternating-scope", max_attempts=24)
    first.open_physical_scope(policy)
    second = IndexedPhysicalAttemptStore(path)
    full_replays = [0, 0]
    for index, store in enumerate((first, second)):
        original = store._verify_connection

        def counted(
            connection: sqlite3.Connection,
            *,
            _index: int = index,
            _original=original,
        ) -> sqlite3.Row:
            full_replays[_index] += 1
            return _original(connection)

        store._verify_connection = counted  # type: ignore[method-assign]

    for index in range(20):
        store = first if index % 2 == 0 else second
        attempt = f"alternating-{index}"
        store.reserve_physical_attempt_once(
            attempt,
            _digest(attempt),
            policy=policy,
            logical_request_id=_digest(f"logical-{index}"),
            retryable=True,
            purpose="data",
            operation_binding_digest=policy.scope_binding_sha256,
        )
    assert full_replays == [0, 0]
    assert IndexedPhysicalAttemptStore(path).get_physical_scope(policy.scope_id) == policy


@pytest.mark.parametrize("damage", ["lower_count", "raise_count", "raise_cap"])
def test_live_quota_projection_corruption_fails_before_another_admission(
    tmp_path: Path, damage: str
) -> None:
    path = IndexedPhysicalAttemptStore.path_for_ledger(tmp_path / "budget.json")
    store = IndexedPhysicalAttemptStore(path, create=True)
    policy = _policy("live-counter-scope", max_attempts=2)
    store.open_physical_scope(policy)
    for index in range(2):
        store.reserve_physical_attempt_once(
            f"accepted-{index}",
            _digest(f"accepted-{index}"),
            policy=policy,
            logical_request_id=_digest(f"accepted-logical-{index}"),
            retryable=True,
            purpose="data",
            operation_binding_digest=policy.scope_binding_sha256,
        )
    with closing(sqlite3.connect(path)) as connection:
        if damage == "lower_count":
            connection.execute(
                "UPDATE physical_scopes SET attempt_count = 0 WHERE scope_id = ?",
                (policy.scope_id,),
            )
        elif damage == "raise_count":
            connection.execute(
                "UPDATE physical_scopes SET attempt_count = 99 WHERE scope_id = ?",
                (policy.scope_id,),
            )
        else:
            raised = policy.model_copy(update={"max_attempts": 99})
            connection.execute(
                "UPDATE physical_scopes SET policy_json = ? WHERE scope_id = ?",
                (raised.model_dump_json(), policy.scope_id),
            )
        connection.commit()
    with pytest.raises(ValueError, match="physical_attempt_store_integrity_failure"):
        store.reserve_physical_attempt_once(
            "must-not-send",
            _digest("must-not-send"),
            policy=policy,
            logical_request_id=_digest("must-not-send-logical"),
            retryable=True,
            purpose="data",
            operation_binding_digest=policy.scope_binding_sha256,
        )


def test_backend_selection_is_immutable_in_both_directions(tmp_path: Path) -> None:
    ledger_path = tmp_path / "budget.json"
    policy = _policy("same-request")

    legacy_owner = _owner(ledger_path)
    legacy_owner.open_physical_scope(policy)
    sidecar = IndexedPhysicalAttemptStore.path_for_ledger(ledger_path)
    indexed_owner = _owner(ledger_path, IndexedPhysicalAttemptStore(sidecar, create=True))
    with pytest.raises(ValueError, match="physical_attempt_scope_backend_conflict"):
        indexed_owner.open_indexed_physical_scope(policy)

    indexed_ledger = tmp_path / "indexed-budget.json"
    indexed_store = IndexedPhysicalAttemptStore(
        IndexedPhysicalAttemptStore.path_for_ledger(indexed_ledger), create=True
    )
    indexed_owner = _owner(indexed_ledger, indexed_store)
    indexed_owner.open_indexed_physical_scope(policy)
    reopened_legacy_owner = _owner(indexed_ledger)
    with pytest.raises(ValueError, match="physical_attempt_scope_backend_conflict"):
        reopened_legacy_owner.open_physical_scope(policy)
