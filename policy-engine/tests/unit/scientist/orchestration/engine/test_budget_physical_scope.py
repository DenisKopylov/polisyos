"""Durable scope selection before physical REST or model attempts."""

from __future__ import annotations

import json
import multiprocessing
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerPhysicalAttemptPolicy,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from tests.unit.scientist.orchestration.engine.test_budget_compute_reservations import (
    _provider_dispatch,
)


def _owner(path: Path) -> FileBudgetLedger:
    owner = FileBudgetLedger(path)
    owner.load_or_bootstrap(
        BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))})
    )
    return owner


def _policy(
    *, scope: str = "source", binding: str | None = "b" * 64
) -> BudgetLedgerPhysicalAttemptPolicy:
    return BudgetLedgerPhysicalAttemptPolicy(
        scope_id=scope,
        max_attempts=2,
        deadline_utc=datetime.now(UTC) + timedelta(minutes=10),
        scope_binding_sha256=binding,
    )


def _open_in_process(
    path: str, policy: BudgetLedgerPhysicalAttemptPolicy, start: Any, queue: Any
) -> None:
    start.wait()
    try:
        selected = FileBudgetLedger(Path(path)).open_physical_scope(policy)
        queue.put(("opened", selected.model_dump_json()))
    except ValueError as exc:
        queue.put((str(exc), ""))


def test_scope_is_opened_before_any_attempt_and_persisted_without_charging(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    owner = _owner(path)
    policy = _policy()
    prior = owner.snapshot()
    assert owner.get_physical_scope(policy.scope_id) is None
    assert owner.open_physical_scope(policy) == policy

    snapshot = FileBudgetLedger(path).snapshot()
    assert snapshot.schema_version == "1.13"
    assert snapshot.revision == prior.revision + 1
    assert snapshot.physical_scope_policies == {policy.scope_id: policy}
    assert snapshot.physical_attempts == {}
    assert snapshot.compute_reservations == {}
    assert snapshot.state == prior.state
    assert FileBudgetLedger(path).get_physical_scope(policy.scope_id) == policy

    equivalent = BudgetLedgerPhysicalAttemptPolicy(
        scope_id=policy.scope_id,
        max_attempts=policy.max_attempts,
        deadline_utc=policy.deadline_utc.astimezone(timezone(timedelta(hours=5, minutes=30))),
        scope_binding_sha256=policy.scope_binding_sha256,
    )
    assert owner.open_physical_scope(equivalent) == policy
    assert owner.snapshot().revision == snapshot.revision

    for replacement in (
        policy.model_copy(update={"max_attempts": 3}),
        policy.model_copy(update={"deadline_utc": policy.deadline_utc + timedelta(seconds=1)}),
        policy.model_copy(update={"scope_binding_sha256": "c" * 64}),
    ):
        with pytest.raises(ValueError, match="physical_attempt_scope_conflict"):
            FileBudgetLedger(path).open_physical_scope(replacement)
    assert FileBudgetLedger(path).get_physical_scope(policy.scope_id) == policy


def test_two_processes_select_only_one_original_deadline(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _owner(path)
    first = _policy()
    second = first.model_copy(update={"deadline_utc": first.deadline_utc + timedelta(seconds=1)})
    ctx = multiprocessing.get_context("fork")
    start, results = ctx.Event(), ctx.Queue()
    workers = [
        ctx.Process(target=_open_in_process, args=(str(path), policy, start, results))
        for policy in (first, second)
    ]
    for worker in workers:
        worker.start()
    start.set()
    try:
        observed = [results.get(timeout=20) for _ in workers]
        for worker in workers:
            worker.join(timeout=20)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        results.close()

    assert sorted(status for status, _ in observed) == ["opened", "physical_attempt_scope_conflict"]
    accepted = BudgetLedgerPhysicalAttemptPolicy.model_validate_json(
        next(value for status, value in observed if status == "opened"), strict=True
    )
    reopened = FileBudgetLedger(path)
    assert reopened.get_physical_scope(first.scope_id) == accepted
    assert reopened.snapshot().physical_attempts == {}
    assert accepted in (first, second)


@pytest.mark.asyncio
async def test_middleware_exposes_durable_scope_and_real_attempt_admissions(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "ledger.json")
    budget = BudgetMiddleware(BudgetState(), ledger=owner)
    policy = _policy()
    assert budget.supports_durable_physical_scopes()
    assert budget.open_physical_scope(policy) == policy
    assert budget.get_physical_scope(policy.scope_id) == policy
    assert owner.snapshot().physical_attempts == {}

    health = budget.physical_health_attempt_authorizer(policy)
    data = budget.physical_attempt_authorizer(policy)
    await health("health", "a" * 64, True, "b" * 64, None)
    await data("page", "c" * 64, False, "d" * 64, policy.scope_binding_sha256)
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        await health("third", "e" * 64, True, "f" * 64, None)
    assert len(owner.snapshot().physical_attempts or {}) == 2

    unbound = BudgetMiddleware(BudgetState())
    assert not unbound.supports_durable_physical_scopes()
    for call in (
        lambda: unbound.open_physical_scope(policy),
        lambda: unbound.get_physical_scope(policy.scope_id),
        lambda: unbound.physical_attempt_authorizer(policy),
        lambda: unbound.physical_health_attempt_authorizer(policy),
    ):
        with pytest.raises(RuntimeError, match="physical_scope_durable_ledger_required"):
            call()


@pytest.mark.parametrize("bound", [False, True])
def test_legacy_attempt_supplies_its_original_scope_and_counts_after_open(
    tmp_path: Path, bound: bool
) -> None:
    path = tmp_path / "ledger.json"
    owner = _owner(path)
    policy = _policy(binding="b" * 64 if bound else None)
    owner.reserve_physical_attempt_once(
        "first",
        "a" * 64,
        policy=policy,
        logical_request_id="c" * 64,
        purpose="data" if bound else None,
        operation_binding_digest=policy.scope_binding_sha256,
    )
    old = owner.snapshot()
    assert old.schema_version == ("1.12" if bound else "1.11")
    reopened = FileBudgetLedger(path)
    assert reopened.get_physical_scope(policy.scope_id) == policy
    with pytest.raises(ValueError, match="physical_attempt_scope_conflict"):
        reopened.open_physical_scope(policy.model_copy(update={"max_attempts": 3}))
    assert reopened.open_physical_scope(policy) == policy
    assert reopened.snapshot().physical_attempts == old.physical_attempts
    reopened.reserve_physical_attempt_once(
        "second",
        "d" * 64,
        policy=policy,
        logical_request_id="e" * 64,
        purpose="data" if bound else None,
        operation_binding_digest=policy.scope_binding_sha256,
    )
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        reopened.reserve_physical_attempt_once(
            "third",
            "f" * 64,
            policy=policy,
            logical_request_id="e" * 64,
            purpose="data" if bound else None,
            operation_binding_digest=policy.scope_binding_sha256,
        )


def test_legacy_monetary_attempt_binds_the_same_opened_scope(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    owner = _owner(path)
    policy = _policy(binding=None)
    dispatch = _provider_dispatch("test.operation").model_copy(
        update={"physical_attempt_policy": policy}
    )
    owner.reserve_compute_once("model", "a" * 64, "run", Decimal("0.1"), provider_dispatch=dispatch)
    assert owner.snapshot().schema_version == "1.10"
    reopened = FileBudgetLedger(path)
    assert reopened.get_physical_scope(policy.scope_id) == policy
    assert reopened.open_physical_scope(policy) == policy
    assert reopened.snapshot().state.reserved["run"] == Decimal("0.1")
    reopened.reserve_physical_attempt_once(
        "source", "c" * 64, policy=policy, logical_request_id="d" * 64
    )
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        reopened.reserve_physical_attempt_once(
            "another", "e" * 64, policy=policy, logical_request_id="f" * 64
        )


def test_expired_scope_stays_expired_across_restart(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    owner = _owner(path)
    policy = _policy(binding=None).model_copy(
        update={"deadline_utc": datetime.now(UTC) - timedelta(seconds=1)}
    )
    owner.open_physical_scope(policy)
    reopened = FileBudgetLedger(path)
    assert reopened.get_physical_scope(policy.scope_id) == policy
    with pytest.raises(ValueError, match="physical_attempt_deadline_expired"):
        reopened.reserve_physical_attempt_once(
            "late", "a" * 64, policy=policy, logical_request_id="b" * 64
        )
    with pytest.raises(ValueError, match="physical_attempt_scope_conflict"):
        reopened.open_physical_scope(
            policy.model_copy(update={"deadline_utc": datetime.now(UTC) + timedelta(hours=1)})
        )


@pytest.mark.parametrize("damage", ["missing", "empty", "downgraded", "wrong-id"])
def test_corrupt_scope_snapshot_is_rejected(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "ledger.json"
    owner = _owner(path)
    owner.open_physical_scope(_policy())
    payload = json.loads(path.read_text())
    if damage == "missing":
        del payload["physical_scope_policies"]
    elif damage == "empty":
        payload["physical_scope_policies"] = {}
    elif damage == "downgraded":
        payload["schema_version"] = "1.12"
    else:
        payload["physical_scope_policies"]["different"] = payload["physical_scope_policies"].pop(
            "source"
        )
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        FileBudgetLedger(path).get_physical_scope("source")


def test_unvalidated_policy_copy_is_rejected_before_open(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "ledger.json")
    invalid = _policy().model_copy(update={"max_attempts": 0})
    with pytest.raises(ValueError, match="physical_attempt_policy_invalid"):
        owner.open_physical_scope(invalid)
    assert owner.snapshot().physical_scope_policies is None
