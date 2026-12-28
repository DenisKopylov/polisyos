"""Behavioral witnesses for identified compute accounting; synthetic costs only."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from queue import Empty

import pytest
from _helpers.budget_ledger_process import reserve_in_process

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.core.llm import LLMProducerOperationBinding, producer_operation_binding_digest
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeProviderDispatch,
    BudgetLedgerComputeReservation,
    BudgetLedgerPhysicalAttemptPolicy,
    BudgetLedgerSettlementOutcomeUnknownError,
    FileBudgetLedger,
)

REQUEST = "1" * 64
SETTLEMENT = "2" * 64


def _physical_attempt_process(
    path: str, ready: object, park: object, results: object, operation: str, deadline: datetime
) -> None:
    """Race independent process owners against the same physical admission."""
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="one-logical-operation", max_attempts=1, deadline_utc=deadline
    )
    dispatch = _provider_dispatch("test.operation", operation_id=operation).model_copy(
        update={"physical_attempt_policy": policy}
    )
    ready.wait()  # type: ignore[attr-defined]
    try:
        _, created = FileBudgetLedger(Path(path)).reserve_compute_once(
            operation, REQUEST, "run", Decimal("0.1"), provider_dispatch=dispatch
        )
        if created:
            with (Path(path).parent / "physical-posts.txt").open("a") as sent:
                sent.write(operation + "\n")
                sent.flush()
                os.fsync(sent.fileno())
        results.put((operation, "admitted" if created else "replayed"))  # type: ignore[attr-defined]
        if created:
            park.wait()  # type: ignore[attr-defined]
    except ValueError as exc:
        results.put((operation, str(exc)))  # type: ignore[attr-defined]


def _selected_ref(kind: str, seed: str) -> SelectedArtifactRef:
    return SelectedArtifactRef(
        artifact_id=ArtifactID("sha256:" + seed * 64),
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:"
        + (seed.translate(str.maketrans("0123456789abcdef", "fedcba9876543210")) * 64),
    )


def _provider_dispatch(
    operation_kind: str,
    *,
    permission_kind: str = "scientist.gateway.capability_probe_permission",
    permission_seed: str = "5",
    profile_id: str = "probe-profile",
    profile_fingerprint: str = "b" * 64,
    operation_id: str = "probe-operation",
    spend_identity: str = "run",
) -> BudgetLedgerComputeProviderDispatch:
    payload_sha256 = hashlib.sha256(operation_id.encode()).hexdigest()
    binding = LLMProducerOperationBinding(
        operation_ref=_selected_ref(operation_kind, "1"),
        input_refs=(_selected_ref("scientist.gateway.capability_probe_input", "2"),),
        input_sha256=f"sha256:{payload_sha256}",
        result_schema_ref=_selected_ref("scientist.gateway.capability_probe_schema", "3"),
        consumer_ref=_selected_ref("scientist.gateway.capability_probe_consumer", "4"),
        permission_ref=_selected_ref(permission_kind, permission_seed),
        profile_id=profile_id,
        profile_fingerprint=f"sha256:{profile_fingerprint}",
        endpoint_fingerprint=f"sha256:{'c' * 64}",
        operation_id=operation_id,
        spend_identity=spend_identity,
    )
    return BudgetLedgerComputeProviderDispatch(
        profile_sha256=profile_fingerprint,
        control_job_attempt=1,
        payload_sha256=payload_sha256,
        operation_binding=binding,
    )


def _owner(path: Path, keys: tuple[str, ...] = ("run",)) -> FileBudgetLedger:
    ledger = FileBudgetLedger(path)
    ledger.load_or_bootstrap(
        BudgetState(limits={key: BudgetLimit(key=key, max_usd=Decimal("1")) for key in keys})
    )
    return ledger


def _live_probe_reserve(
    owner: FileBudgetLedger,
    *,
    event_id: str,
    operation_kind: str,
    key: str,
    grant_seed: str = "5",
    profile_id: str = "probe-profile",
    profile_fingerprint: str = "b" * 64,
) -> tuple[BudgetLedgerComputeReservation, bool]:
    dispatch = _provider_dispatch(
        operation_kind,
        permission_kind="scientist.gateway.live_probe_grant.v1",
        permission_seed=grant_seed,
        profile_id=profile_id,
        profile_fingerprint=profile_fingerprint,
        operation_id=event_id,
        spend_identity=key,
    )
    return owner.reserve_compute_once(
        event_id,
        hashlib.sha256(f"request:{event_id}".encode()).hexdigest(),
        key,
        Decimal("0.1"),
        provider_dispatch=dispatch,
    )


def test_physical_attempt_policy_survives_race_unknown_and_reconciliation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    park = ctx.Event()
    results = ctx.Queue()
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    workers = [
        ctx.Process(
            target=_physical_attempt_process,
            args=(str(path), ready, park, results, f"page-{index}", deadline),
        )
        for index in (1, 2)
    ]
    for worker in workers:
        worker.start()
    ready.set()
    try:
        observed = [results.get(timeout=15) for _ in workers]
        winner = next(event for event, result in observed if result == "admitted")
        for index, worker in enumerate(workers, start=1):
            if f"page-{index}" == winner:
                worker.terminate()
            worker.join(timeout=15)
            assert worker.exitcode is not None
            assert (worker.exitcode != 0) == (f"page-{index}" == winner)
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        results.close()
    assert sorted(result for _, result in observed) == [
        "admitted",
        "physical_attempt_limit_exhausted",
    ]
    winning_event = next(event for event, result in observed if result == "admitted")
    assert (tmp_path / "physical-posts.txt").read_text().splitlines() == [winning_event]
    reopened = FileBudgetLedger(path)
    dispatch = reopened.resolve_compute(winning_event).provider_dispatch
    assert dispatch is not None
    current, created = reopened.reserve_compute_once(
        winning_event, REQUEST, "run", Decimal("0.1"), provider_dispatch=dispatch
    )
    assert not created
    assert current.status == "reserved"
    reopened.mark_compute_unknown(winning_event, REQUEST)
    assert FileBudgetLedger(path).snapshot().state.reserved["run"] == Decimal("0.1")
    receipt = _selected_ref("scientist.gateway.provider_receipt", "8")
    reopened.settle_compute(
        winning_event, REQUEST, SETTLEMENT, Decimal("0.04"), selected_receipt_ref=receipt
    )
    reopened.settle_compute(
        winning_event, REQUEST, SETTLEMENT, Decimal("0.04"), selected_receipt_ref=receipt
    )
    assert owner.snapshot().state.spent["run"] == Decimal("0.04")
    next_dispatch = _provider_dispatch("test.operation", operation_id="page-3").model_copy(
        update={"physical_attempt_policy": dispatch.physical_attempt_policy}
    )
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        owner.reserve_compute_once(
            "page-3", REQUEST, "run", Decimal("0.1"), provider_dispatch=next_dispatch
        )


def test_physical_scope_counts_pages_and_rejects_cap_or_mode_changes(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="one-search", max_attempts=3, deadline_utc=datetime.now(UTC) + timedelta(hours=1)
    )
    for index in range(3):
        dispatch = _provider_dispatch("test.operation", operation_id=f"page-{index}").model_copy(
            update={"physical_attempt_policy": policy}
        )
        owner.reserve_compute_once(
            f"page-{index}", REQUEST, "run", Decimal("0.1"), provider_dispatch=dispatch
        )
    owner.mark_compute_unknown("page-0", REQUEST)
    fresh = FileBudgetLedger(path)
    fourth = _provider_dispatch("test.operation", operation_id="page-3").model_copy(
        update={"physical_attempt_policy": policy}
    )
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        fresh.reserve_compute_once(
            "page-3", REQUEST, "run", Decimal("0.1"), provider_dispatch=fourth
        )
    enlarged = fourth.model_copy(
        update={"physical_attempt_policy": policy.model_copy(update={"max_attempts": 4})}
    )
    with pytest.raises(ValueError, match="physical_attempt_scope_conflict"):
        fresh.reserve_compute_once(
            "page-3", REQUEST, "run", Decimal("0.1"), provider_dispatch=enlarged
        )
    downgraded = _provider_dispatch("test.operation", operation_id="page-0")
    with pytest.raises(ValueError, match="physical_attempt_scope_mode_conflict"):
        fresh.reserve_compute_once(
            "another-page-0", REQUEST, "run", Decimal("0.1"), provider_dispatch=downgraded
        )
    assert len(fresh.snapshot().compute_reservations) == 3
    assert fresh.snapshot().state.reserved["run"] == Decimal("0.3")


def test_physical_scope_refuses_expired_deadline_without_reservation(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="expired", max_attempts=3, deadline_utc=datetime.now(UTC) - timedelta(seconds=1)
    )
    dispatch = _provider_dispatch("test.operation").model_copy(
        update={"physical_attempt_policy": policy}
    )
    with pytest.raises(ValueError, match="physical_attempt_deadline_expired"):
        owner.reserve_compute_once(
            "late", REQUEST, "run", Decimal("0.1"), provider_dispatch=dispatch
        )
    assert owner.snapshot().compute_reservations == {}


def test_monetary_physical_scope_binding_is_checked_before_reservation(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    dispatch = _provider_dispatch("test.operation", operation_id="bound-operation")
    binding = dispatch.operation_binding
    assert binding is not None
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="bound-monetary-operation",
        max_attempts=2,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
        scope_binding_sha256=producer_operation_binding_digest(binding),
    )
    matching = dispatch.model_copy(update={"physical_attempt_policy": policy})
    owner.reserve_compute_once(
        "bound-event", REQUEST, "run", Decimal("0.1"), provider_dispatch=matching
    )

    mismatched_policy = policy.model_copy(update={"scope_binding_sha256": "c" * 64})
    mismatched_dispatch = dispatch.model_copy(update={"physical_attempt_policy": mismatched_policy})
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_mismatch"):
        owner.reserve_compute_once(
            "mismatched-event",
            REQUEST,
            "run",
            Decimal("0.1"),
            provider_dispatch=mismatched_dispatch,
        )
    snapshot = owner.snapshot()
    assert set(snapshot.compute_reservations) == {"bound-event"}
    assert snapshot.state.reserved["run"] == Decimal("0.1")


def test_monetary_physical_scope_binding_tampering_fails_ledger_readback(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    dispatch = _provider_dispatch("test.operation", operation_id="tamper-bound-operation")
    binding = dispatch.operation_binding
    assert binding is not None
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="bound-monetary-operation",
        max_attempts=2,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
        scope_binding_sha256=producer_operation_binding_digest(binding),
    )
    owner.reserve_compute_once(
        "bound-event",
        REQUEST,
        "run",
        Decimal("0.1"),
        provider_dispatch=dispatch.model_copy(update={"physical_attempt_policy": policy}),
    )
    raw = json.loads(path.read_text())
    raw["compute_reservations"]["bound-event"]["provider_dispatch"]["physical_attempt_policy"][
        "scope_binding_sha256"
    ] = "c" * 64
    path.write_text(json.dumps(raw))

    with pytest.raises(ValueError, match="physical_attempt_scope_binding_mismatch"):
        FileBudgetLedger(path).resolve_compute("bound-event")


def test_physical_scope_deadline_has_stable_utc_identity() -> None:
    deadline = datetime.now(UTC) + timedelta(hours=1)
    first = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="scope", max_attempts=2, deadline_utc=deadline
    )
    second = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="scope",
        max_attempts=2,
        deadline_utc=deadline.astimezone(timezone(timedelta(hours=5, minutes=30))),
    )
    assert first == second
    assert first.model_dump_json() == second.model_dump_json()


@pytest.mark.asyncio
async def test_general_attempt_callback_reopens_and_restricts_retries(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="source-search",
        max_attempts=3,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
    )
    first = owner.physical_attempt_authorizer(policy)
    fresh = FileBudgetLedger(path).physical_attempt_authorizer(policy)
    await first("source-1", REQUEST, False, "a" * 64)
    with pytest.raises(ValueError, match="physical_attempt_already_admitted"):
        await fresh("source-1", REQUEST, False, "a" * 64)
    with pytest.raises(ValueError, match="physical_attempt_request_outcome_not_reconciled"):
        await fresh("source-2", "c" * 64, False, "a" * 64)
    with pytest.raises(ValueError, match="physical_attempt_retry_authority_conflict"):
        await fresh("source-2", "c" * 64, True, "a" * 64)
    await fresh("source-2", "c" * 64, True, "b" * 64)
    await fresh("source-3", "d" * 64, True, "b" * 64)
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        await fresh("source-4", "e" * 64, True, "b" * 64)
    snap = FileBudgetLedger(path).snapshot()
    assert snap.schema_version == "1.11"
    assert len(snap.physical_attempts or {}) == 3
    assert snap.state.reserved == {} and snap.state.spent == {}


@pytest.mark.asyncio
async def test_bound_data_and_health_share_scope_without_configuration_downgrade(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="source-search",
        max_attempts=3,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
        scope_binding_sha256="b" * 64,
    )
    data = owner.physical_attempt_authorizer(policy)
    health = owner.physical_health_attempt_authorizer(policy)
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_mismatch"):
        await data("bad-data", REQUEST, False, "a" * 64, "c" * 64)
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_mismatch"):
        await data("missing-data", REQUEST, False, "a" * 64)
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_required"):
        await health("bad-health", REQUEST, True, "d" * 64, "b" * 64)
    assert owner.snapshot().physical_attempts is None
    await health("health-1", REQUEST, True, "d" * 64, None)
    await data("data-1", "e" * 64, False, "a" * 64, "b" * 64)
    reopened = FileBudgetLedger(path)
    snapshot = reopened.snapshot()
    assert snapshot.schema_version == "1.12"
    assert snapshot.physical_attempts is not None
    assert snapshot.physical_attempts["health-1"].purpose == "health"
    assert snapshot.physical_attempts["data-1"].purpose == "data"
    assert snapshot.physical_attempts["data-1"].operation_binding_digest == "b" * 64
    different_scope = policy.model_copy(update={"scope_id": "separate-run"})
    other = reopened.physical_attempt_authorizer(different_scope)
    with pytest.raises(ValueError, match="physical_attempt_identity_conflict"):
        await other("data-1", "e" * 64, False, "a" * 64, "b" * 64)
    await other("data-2", "e" * 64, False, "a" * 64, "b" * 64)
    changed_config = policy.model_copy(update={"scope_binding_sha256": "c" * 64})
    changed = reopened.physical_attempt_authorizer(changed_config)
    with pytest.raises(ValueError, match="physical_attempt_scope_conflict"):
        await changed("data-3", "f" * 64, False, "f" * 64, "c" * 64)


@pytest.mark.asyncio
async def test_unbound_legacy_callback_cannot_accept_a_claimed_data_binding(
    tmp_path: Path,
) -> None:
    owner = _owner(tmp_path / "budget.json")
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="legacy-source",
        max_attempts=2,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
    )
    callback = owner.physical_attempt_authorizer(policy)
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_not_selected"):
        await callback("source-1", REQUEST, False, "a" * 64, "b" * 64)
    await callback("source-1", REQUEST, False, "a" * 64)
    assert owner.snapshot().schema_version == "1.11"


def test_bound_snapshot_refuses_erased_or_downgraded_configuration(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="bound-source",
        max_attempts=2,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
        scope_binding_sha256="b" * 64,
    )
    owner.reserve_physical_attempt_once(
        "source-1",
        REQUEST,
        policy=policy,
        logical_request_id="a" * 64,
        purpose="data",
        operation_binding_digest="b" * 64,
    )
    original = json.loads(path.read_text())
    assert original["schema_version"] == "1.12"
    downgraded = dict(original, schema_version="1.11")
    path.write_text(json.dumps(downgraded))
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_requires_version_1_12"):
        FileBudgetLedger(path).snapshot()
    del original["physical_attempts"]["source-1"]["policy"]["scope_binding_sha256"]
    path.write_text(json.dumps(original))
    with pytest.raises(ValueError, match="physical_attempt_scope_binding_requires_version_1_12"):
        FileBudgetLedger(path).snapshot()


def test_general_and_monetary_requests_share_one_physical_ceiling(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="joint-work", max_attempts=2, deadline_utc=datetime.now(UTC) + timedelta(hours=1)
    )
    owner.reserve_physical_attempt_once(
        "source-1", REQUEST, policy=policy, logical_request_id="a" * 64
    )
    dispatch = _provider_dispatch("test.operation").model_copy(
        update={"physical_attempt_policy": policy}
    )
    owner.reserve_compute_once(
        "model-1", REQUEST, "run", Decimal("0.1"), provider_dispatch=dispatch
    )
    with pytest.raises(ValueError, match="physical_attempt_limit_exhausted"):
        owner.reserve_physical_attempt_once(
            "source-2", "c" * 64, policy=policy, logical_request_id="b" * 64
        )
    assert owner.snapshot().schema_version == "1.11"
    assert owner.snapshot().state.reserved["run"] == Decimal("0.1")


def test_physical_scope_snapshot_requires_new_version_and_consistent_counter(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    policy = BudgetLedgerPhysicalAttemptPolicy(
        scope_id="versioned", max_attempts=2, deadline_utc=datetime.now(UTC) + timedelta(hours=1)
    )
    for index in range(2):
        dispatch = _provider_dispatch("test.operation", operation_id=f"page-{index}").model_copy(
            update={"physical_attempt_policy": policy}
        )
        owner.reserve_compute_once(
            f"page-{index}", REQUEST, "run", Decimal("0.1"), provider_dispatch=dispatch
        )
    original = json.loads(path.read_text())
    assert original["schema_version"] == "1.10"
    old_version = dict(original, schema_version="1.8")
    path.write_text(json.dumps(old_version))
    with pytest.raises(ValueError, match="physical_attempt_policy_requires_version_1_10"):
        FileBudgetLedger(path).snapshot()
    for record in original["compute_reservations"].values():
        record["provider_dispatch"]["physical_attempt_policy"]["max_attempts"] = 1
    path.write_text(json.dumps(original))
    with pytest.raises(ValueError, match="physical_attempt_scope_exceeded"):
        FileBudgetLedger(path).snapshot()


def test_two_racing_reservations_share_the_actual_ledger_lock(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    other = FileBudgetLedger(path)

    def attempt(event: str) -> str:
        try:
            other.reserve_compute(event, REQUEST, "run", Decimal("0.75"))
        except ValueError:
            return "refused"
        return "reserved"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, ("event-a", "event-b")))
    assert sorted(outcomes) == ["refused", "reserved"]
    snapshot = owner.snapshot()
    assert snapshot.state.reserved["run"] == Decimal("0.75")
    assert len(snapshot.compute_reservations) == 1


def test_same_work_reservation_grants_dispatch_only_to_its_creator(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)

    def claim(_worker: int) -> tuple[BudgetLedgerComputeReservation, bool]:
        ledger = FileBudgetLedger(path)
        return ledger.reserve_compute_once("evaluation", REQUEST, "run", Decimal("0.75"))

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(claim, (0, 1))
    assert first[0] == second[0]
    assert {first[1], second[1]} == {True, False}
    unbound_wire = json.loads(path.read_text())["compute_reservations"]["evaluation"]
    assert "selected_observation_ref" not in unbound_wire

    settled = owner.settle_compute("evaluation", REQUEST, SETTLEMENT, Decimal("0"))
    assert claim(2) == (settled, False)
    assert owner.reserve_compute("evaluation", REQUEST, "run", Decimal("0.75")) == settled
    assert owner.snapshot().state.reserved["run"] == Decimal("0")


def test_request_ceiling_counts_live_spend_and_reserve_before_dispatch(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    owner.record_spend("run", Decimal("0.6"))
    assert owner.reserve("run", Decimal("0.2")).reserved is True
    worker = FileBudgetLedger(path)
    original = worker.snapshot()

    with pytest.raises(ValueError, match="compute_request_budget_exhausted"):
        worker.reserve_compute_once(
            "evaluation", REQUEST, "run", Decimal("0.1"), request_limit_usd=Decimal("0.89")
        )
    assert owner.snapshot() == original

    exact, created = worker.reserve_compute_once(
        "evaluation", REQUEST, "run", Decimal("0.1"), request_limit_usd=Decimal("0.90")
    )
    assert created is True
    assert exact.request_limit_usd == Decimal("0.90")
    assert owner.snapshot().state.reserved["run"] == Decimal("0.3")
    fresh = FileBudgetLedger(path)
    assert fresh.reserve_compute_once(
        "evaluation", REQUEST, "run", Decimal("0.1"), request_limit_usd=Decimal("0.90")
    ) == (exact, False)
    with pytest.raises(ValueError, match="compute_reservation_event_conflict"):
        fresh.reserve_compute_once(
            "evaluation", REQUEST, "run", Decimal("0.1"), request_limit_usd=Decimal("0.99")
        )
    assert fresh.resolve_compute("evaluation") == exact


def test_settlement_is_atomic_and_exact_retries_charge_once(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    owner.reserve_compute("event", REQUEST, "run", Decimal("0.75"))
    with pytest.raises(ValueError, match="legacy_mutation_cannot_consume"):
        owner.release("run", Decimal("0.75"))
    first = owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.4"))
    again = owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.4"))
    assert again == first
    state = owner.snapshot().state
    assert state.spent["run"] == Decimal("0.4")
    assert state.reserved["run"] == Decimal("0")
    with pytest.raises(ValueError, match="compute_settlement_event_conflict"):
        owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.5"))


def test_compute_settlement_reopens_exact_selected_receipt_once(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    owner.reserve_compute_once("evaluation", REQUEST, "run", Decimal("0.75"))
    selected = SelectedArtifactRef(
        artifact_id=ArtifactID("sha256:" + "3" * 64),
        kind="scientist.autotune.paid_methodjob_receipt",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "4" * 64,
    )

    settled = owner.settle_compute(
        "evaluation", REQUEST, SETTLEMENT, Decimal("0.4"), selected_receipt_ref=selected
    )
    fresh = FileBudgetLedger(path)
    assert fresh.resolve_compute("evaluation") == settled
    assert settled.selected_receipt_ref == selected
    assert (
        fresh.settle_compute(
            "evaluation", REQUEST, SETTLEMENT, Decimal("0.4"), selected_receipt_ref=selected
        )
        == settled
    )

    alternate = selected.model_copy(update={"manifest_profile_sha256": "sha256:" + "5" * 64})
    with pytest.raises(ValueError, match="compute_settlement_event_conflict"):
        fresh.settle_compute(
            "evaluation", REQUEST, SETTLEMENT, Decimal("0.4"), selected_receipt_ref=alternate
        )
    assert fresh.snapshot().state.spent["run"] == Decimal("0.4")


@pytest.mark.parametrize(
    "operation_kind",
    [
        "scientist.gateway.chat_probe",
        "scientist.gateway.schema_probe",
        "scientist.gateway.tool_probe",
        "scientist.gateway.framing_probe",
    ],
)
def test_synthetic_probe_observation_pin_survives_unknown_and_settlement(
    tmp_path: Path, operation_kind: str
) -> None:
    path = tmp_path / f"{operation_kind.rsplit('.', 1)[-1]}.json"
    owner = _owner(path)
    event_id = "synthetic-probe"
    dispatch = _provider_dispatch(operation_kind)
    reservation, created = owner.reserve_compute_once(
        event_id,
        REQUEST,
        "run",
        Decimal("0.25"),
        provider_dispatch=dispatch,
    )
    assert created is True

    observation = _selected_ref("scientist.gateway.capability_observation", "6")
    pinned = owner.bind_provider_observation(event_id, REQUEST, observation)
    assert pinned.selected_observation_ref == observation
    assert pinned.status == "reserved"
    assert owner.snapshot().state.reserved["run"] == Decimal("0.25")
    assert owner.snapshot().state.spent == {}
    assert event_id not in owner.snapshot().spend_receipts

    assert owner.bind_provider_observation(event_id, REQUEST, observation) == pinned
    replacement = _selected_ref("scientist.gateway.capability_observation", "7")
    with pytest.raises(ValueError, match="compute_provider_observation_conflict"):
        owner.bind_provider_observation(event_id, REQUEST, replacement)

    reopened = FileBudgetLedger(path)
    assert reopened.resolve_compute(event_id) == pinned
    unknown = reopened.mark_compute_unknown(event_id, REQUEST)
    assert unknown.selected_observation_ref == observation and unknown.status == "unknown"
    after_unknown = FileBudgetLedger(path).resolve_compute(event_id)
    assert after_unknown == unknown

    receipt = _selected_ref("scientist.gateway.provider_receipt", "8")
    settled = FileBudgetLedger(path).settle_compute(
        event_id,
        REQUEST,
        SETTLEMENT,
        Decimal("0.1"),
        selected_receipt_ref=receipt,
    )
    assert settled.status == "settled"
    assert settled.selected_observation_ref == observation
    assert settled.selected_receipt_ref == receipt
    assert FileBudgetLedger(path).resolve_compute(event_id) == settled
    assert FileBudgetLedger(path).bind_provider_observation(event_id, REQUEST, observation) == (
        settled
    )


def test_provider_observation_pin_rejects_missing_wrong_and_late_records(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    observation = _selected_ref("scientist.gateway.capability_observation", "6")
    with pytest.raises(ValueError, match="compute_reservation_missing_or_conflicting"):
        owner.bind_provider_observation("missing", REQUEST, observation)

    with pytest.raises(ValueError, match="compute_provider_observation_ref_kind_invalid"):
        owner.bind_provider_observation(
            "missing", REQUEST, _selected_ref("scientist.gateway.provider_receipt", "8")
        )

    owner.reserve_compute_once(
        "ordinary-operation",
        REQUEST,
        "run",
        Decimal("0.1"),
        provider_dispatch=_provider_dispatch("scientist.gateway.ordinary_call"),
    )
    with pytest.raises(ValueError, match="compute_provider_observation_operation_not_synthetic"):
        owner.bind_provider_observation("ordinary-operation", REQUEST, observation)
    owner.settle_compute(
        "ordinary-operation",
        REQUEST,
        SETTLEMENT,
        Decimal("0.05"),
        selected_receipt_ref=_selected_ref("scientist.gateway.provider_receipt", "8"),
    )

    owner.reserve_compute_once(
        "already-settled",
        REQUEST,
        "run",
        Decimal("0.1"),
        provider_dispatch=_provider_dispatch("scientist.gateway.chat_probe"),
    )
    owner.settle_compute(
        "already-settled",
        REQUEST,
        SETTLEMENT,
        Decimal("0.05"),
        selected_receipt_ref=_selected_ref("scientist.gateway.provider_receipt", "8"),
    )
    with pytest.raises(ValueError, match="compute_provider_observation_reservation_not_open"):
        owner.bind_provider_observation("already-settled", REQUEST, observation)


def test_lost_settlement_ack_is_reconciled_without_second_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    owner.reserve_compute("event", REQUEST, "run", Decimal("0.75"))
    persist = owner._persist_snapshot

    def write_then_lose_ack(snapshot):
        persist(snapshot)
        raise OSError("synthetic lost acknowledgement")

    monkeypatch.setattr(owner, "_persist_snapshot", write_then_lose_ack)
    with pytest.raises(BudgetLedgerSettlementOutcomeUnknownError):
        owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.4"))
    fresh = FileBudgetLedger(path)
    resolved = fresh.resolve_compute("event")
    assert resolved is not None and resolved.status == "settled"
    assert fresh.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.4")) == resolved
    assert fresh.snapshot().state.spent["run"] == Decimal("0.4")


def test_unknown_cost_keeps_reservation_and_blocks_next_work(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    owner.reserve_compute("event", REQUEST, "run", Decimal("0.2"))
    assert owner.mark_compute_unknown("event", REQUEST).status == "unknown"
    with pytest.raises(ValueError, match="unresolved_reservation"):
        owner.reserve_compute("next", REQUEST, "run", Decimal("0.1"))
    assert owner.snapshot().state.reserved["run"] == Decimal("0.2")
    owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.1"))
    assert owner.reserve_compute("next", REQUEST, "run", Decimal("0.1")).status == "reserved"


def test_v15_legacy_and_other_writers_preserve_identified_records(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    data = json.loads(path.read_text())
    data["schema_version"] = "1.5"
    del data["compute_reservations"]
    path.write_text(json.dumps(data))
    reopened = FileBudgetLedger(path)
    assert reopened.snapshot().compute_reservations == {}
    reopened.reserve_compute("event", REQUEST, "run", Decimal("0.2"))
    reopened.record_spend("other", Decimal("0.1"))
    reopened.begin_producer_event("llm", REQUEST, "other", "model", "provider")
    reopened.settle_producer_event(
        "llm",
        REQUEST,
        SETTLEMENT,
        "other",
        "model",
        "provider",
        Decimal("0.1"),
        "reported",
        None,
    )
    assert reopened.resolve_compute("event").status == "reserved"


def test_lost_reservation_ack_recovers_without_new_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    persist = owner._persist_snapshot

    def write_then_lose_ack(snapshot):
        persist(snapshot)
        raise OSError("synthetic lost acknowledgement")

    monkeypatch.setattr(owner, "_persist_snapshot", write_then_lose_ack)
    with pytest.raises(BudgetLedgerSettlementOutcomeUnknownError):
        owner.reserve_compute("event", REQUEST, "run", Decimal("0.7"))
    fresh = FileBudgetLedger(path)
    record = fresh.resolve_compute("event")
    assert record is not None and record.status == "reserved"
    assert fresh.reserve_compute("event", REQUEST, "run", Decimal("0.7")) == record
    assert fresh.snapshot().state.reserved["run"] == Decimal("0.7")
    with pytest.raises(ValueError, match="event_conflict"):
        fresh.reserve_compute("event", REQUEST, "run", Decimal("0.6"))


def test_unknown_ack_readback_cannot_become_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.scientist.orchestration.engine import budget_ledger

    path = tmp_path / "budget.json"
    owner = _owner(path)
    owner.reserve_compute("event", REQUEST, "run", Decimal("0.2"))

    def cannot_sync(_path: Path) -> None:
        raise OSError("synthetic durability outage")

    monkeypatch.setattr(budget_ledger, "_fsync_dir", cannot_sync)
    with pytest.raises(BudgetLedgerSettlementOutcomeUnknownError):
        owner.resolve_compute("event")
    with pytest.raises(BudgetLedgerSettlementOutcomeUnknownError):
        owner.reserve_compute("event", REQUEST, "run", Decimal("0.2"))


def test_corrupt_reservation_balance_and_missing_new_field_refuse(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    owner.reserve_compute("event", REQUEST, "run", Decimal("0.2"))
    data = json.loads(path.read_text())
    data["state"]["reserved"]["run"] = "0"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="identified reservations exceed"):
        FileBudgetLedger(path).snapshot()
    del data["compute_reservations"]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="missing snapshot.compute_reservations"):
        FileBudgetLedger(path).snapshot()


def test_compute_and_legacy_receipt_kinds_cannot_alias(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json")
    owner.reserve_compute("event", REQUEST, "run", Decimal("0.3"))
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.settle_spend("event", "run", Decimal("0.2"), payload_digest=SETTLEMENT)
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.begin_producer_event("event", REQUEST, "run", "model", "provider")
    owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.2"))
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.settle_spend("event", "run", Decimal("0.2"), payload_digest=SETTLEMENT)
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.settle_producer_event(
            "event",
            REQUEST,
            SETTLEMENT,
            "run",
            "model",
            "provider",
            Decimal("0.2"),
            "reported",
            None,
        )
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.resolve_spend("event")
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.resolve_producer_event("event")
    assert owner.snapshot().state.spent["run"] == Decimal("0.2")

    owner.settle_spend("legacy", "run", Decimal("0.1"), payload_digest=SETTLEMENT)
    with pytest.raises(ValueError, match="compute_reservation_event_conflict"):
        owner.reserve_compute("legacy", REQUEST, "run", Decimal("0.1"))
    with pytest.raises(ValueError, match="budget_event_kind_conflict"):
        owner.resolve_compute("legacy")
    owner.begin_producer_event("producer", REQUEST, "run", "model", "provider")
    with pytest.raises(ValueError, match="compute_reservation_event_conflict"):
        owner.reserve_compute("producer", REQUEST, "run", Decimal("0.1"))


@pytest.mark.parametrize("compute_first", [False, True])
@pytest.mark.parametrize("operation", ["release", "commit"])
def test_legacy_and_identified_reservations_keep_separate_floor(
    tmp_path: Path, *, compute_first: bool, operation: str
) -> None:
    owner = _owner(tmp_path / "budget.json")
    if compute_first:
        owner.reserve_compute("event", REQUEST, "run", Decimal("0.2"))
    assert owner.reserve("run", Decimal("0.1")).reserved
    if not compute_first:
        owner.reserve_compute("event", REQUEST, "run", Decimal("0.2"))
    mutate = owner.release if operation == "release" else owner.commit_reservation
    with pytest.raises(ValueError, match="legacy_mutation_cannot_consume"):
        mutate("run", Decimal("0.2"))
    assert mutate("run", Decimal("0.1")).applied_amount == Decimal("0.1")
    assert owner.snapshot().state.reserved["run"] == Decimal("0.2")
    owner.settle_compute("event", REQUEST, SETTLEMENT, Decimal("0.15"))
    assert owner.snapshot().state.reserved["run"] == Decimal("0")


def test_two_processes_compete_on_one_durable_owner(tmp_path: Path) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    result = ctx.Queue()
    processes = [
        ctx.Process(target=reserve_in_process, args=(str(path), event, REQUEST, barrier, result))
        for event in ("event-a", "event-b")
    ]
    try:
        for process in processes:
            process.start()
        try:
            outcomes = [result.get(timeout=30) for _ in processes]
        except Empty as exc:
            states = [(process.pid, process.exitcode, process.is_alive()) for process in processes]
            raise AssertionError(
                f"reservation worker output timed out: {states}; barrier waiting={barrier.n_waiting}"
            ) from exc
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
    assert sorted(item[0] for item in outcomes) == ["refused", "reserved"]
    assert [item[1] for item in outcomes if item[0] == "refused"] == [
        "compute_budget_unresolved_reservation"
    ]
    snapshot = owner.snapshot()
    assert len(snapshot.compute_reservations) == 1
    assert snapshot.state.reserved["run"] == Decimal("0.75")


def test_live_probe_connection_grant_is_atomic_per_profile_and_two_attempts_total(
    tmp_path: Path,
) -> None:
    owner = _owner(tmp_path / "budget.json", ("connection",))
    _, first_created = _live_probe_reserve(
        owner,
        event_id="chat-one",
        operation_kind="scientist.gateway.chat_probe",
        key="connection",
        profile_id="profile-a",
        profile_fingerprint="a" * 64,
    )
    assert first_created
    with pytest.raises(ValueError, match="compute_live_probe_profile_repeated"):
        _live_probe_reserve(
            FileBudgetLedger(tmp_path / "budget.json"),
            event_id="chat-one-again",
            operation_kind="scientist.gateway.chat_probe",
            key="connection",
            profile_id="profile-a",
            profile_fingerprint="a" * 64,
        )

    _, second_created = _live_probe_reserve(
        FileBudgetLedger(tmp_path / "budget.json"),
        event_id="chat-two",
        operation_kind="scientist.gateway.chat_probe",
        key="connection",
        profile_id="profile-b",
        profile_fingerprint="b" * 64,
    )
    assert second_created
    with pytest.raises(ValueError, match="compute_live_probe_attempt_limit_exhausted"):
        _live_probe_reserve(
            FileBudgetLedger(tmp_path / "budget.json"),
            event_id="chat-three",
            operation_kind="scientist.gateway.chat_probe",
            key="connection",
            profile_id="profile-c",
            profile_fingerprint="c" * 64,
        )
    assert len(owner.snapshot().compute_reservations) == 2


def test_live_probe_semantic_grant_is_limited_per_profile_and_operation(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json", ("semantic",))
    _, created = _live_probe_reserve(
        owner,
        event_id="tool-one",
        operation_kind="scientist.gateway.tool_probe",
        key="semantic",
        profile_id="profile-a",
        profile_fingerprint="a" * 64,
    )
    assert created
    with pytest.raises(ValueError, match="compute_live_probe_semantic_attempt_repeated"):
        _live_probe_reserve(
            FileBudgetLedger(tmp_path / "budget.json"),
            event_id="tool-one-again",
            operation_kind="scientist.gateway.tool_probe",
            key="semantic",
            profile_id="profile-a",
            profile_fingerprint="a" * 64,
        )

    # Another capability and another profile are each independently countable
    # within this semantic-stage grant and its dedicated account.
    assert _live_probe_reserve(
        FileBudgetLedger(tmp_path / "budget.json"),
        event_id="schema-one",
        operation_kind="scientist.gateway.schema_probe",
        key="semantic",
        profile_id="profile-a",
        profile_fingerprint="a" * 64,
    )[1]
    assert _live_probe_reserve(
        FileBudgetLedger(tmp_path / "budget.json"),
        event_id="tool-two",
        operation_kind="scientist.gateway.tool_probe",
        key="semantic",
        profile_id="profile-b",
        profile_fingerprint="b" * 64,
    )[1]


def test_live_probe_grant_cannot_change_stage_or_spend_account(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json", ("connection", "renamed", "semantic"))
    _live_probe_reserve(
        owner,
        event_id="chat-one",
        operation_kind="scientist.gateway.chat_probe",
        key="connection",
    )
    with pytest.raises(ValueError, match="compute_live_probe_spend_identity_conflict"):
        _live_probe_reserve(
            FileBudgetLedger(tmp_path / "budget.json"),
            event_id="chat-renamed-account",
            operation_kind="scientist.gateway.chat_probe",
            key="renamed",
        )
    with pytest.raises(ValueError, match="compute_live_probe_grant_stage_conflict"):
        _live_probe_reserve(
            FileBudgetLedger(tmp_path / "budget.json"),
            event_id="tool-same-grant",
            operation_kind="scientist.gateway.tool_probe",
            key="semantic",
        )


def test_live_probe_stage_accounts_refuse_unrelated_reservations(tmp_path: Path) -> None:
    before_path = tmp_path / "unscoped-first.json"
    before = _owner(before_path, ("stage",))
    before.reserve_compute("old-unscoped", REQUEST, "stage", Decimal("0.1"))
    with pytest.raises(ValueError, match="compute_live_probe_account_not_exclusive"):
        _live_probe_reserve(
            FileBudgetLedger(before_path),
            event_id="scoped-after-unscoped",
            operation_kind="scientist.gateway.chat_probe",
            key="stage",
        )

    after_path = tmp_path / "scoped-first.json"
    after = _owner(after_path, ("stage",))
    _live_probe_reserve(
        after,
        event_id="scoped-first",
        operation_kind="scientist.gateway.chat_probe",
        key="stage",
    )
    with pytest.raises(ValueError, match="compute_live_probe_account_not_exclusive"):
        FileBudgetLedger(after_path).reserve_compute(
            "unscoped-after", REQUEST, "stage", Decimal("0.1")
        )
    with pytest.raises(ValueError, match="compute_live_probe_account_not_exclusive"):
        _live_probe_reserve(
            FileBudgetLedger(after_path),
            event_id="other-grant-same-stage-account",
            operation_kind="scientist.gateway.chat_probe",
            key="stage",
            grant_seed="6",
            profile_id="profile-other",
            profile_fingerprint="c" * 64,
        )


@pytest.mark.parametrize("status", ["unknown", "settled"])
def test_live_probe_attempt_remains_consumed_after_unknown_or_settlement(
    tmp_path: Path, status: str
) -> None:
    path = tmp_path / f"{status}.json"
    owner = _owner(path, ("stage",))
    reservation, created = _live_probe_reserve(
        owner,
        event_id="first-attempt",
        operation_kind="scientist.gateway.chat_probe",
        key="stage",
    )
    assert created
    if status == "unknown":
        owner.mark_compute_unknown(reservation.event_id, reservation.request_digest)
    else:
        owner.settle_compute(
            reservation.event_id,
            reservation.request_digest,
            SETTLEMENT,
            Decimal("0.03"),
            selected_receipt_ref=_selected_ref("scientist.gateway.provider_receipt", "8"),
        )

    with pytest.raises(ValueError, match="compute_live_probe_profile_repeated"):
        _live_probe_reserve(
            FileBudgetLedger(path),
            event_id="second-attempt",
            operation_kind="scientist.gateway.chat_probe",
            key="stage",
        )
    with pytest.raises(ValueError, match="compute_live_probe_spend_identity_conflict"):
        _live_probe_reserve(
            FileBudgetLedger(path),
            event_id="renamed-account-attempt",
            operation_kind="scientist.gateway.chat_probe",
            key="renamed-stage-account",
            profile_id="different-profile",
            profile_fingerprint="c" * 64,
        )


def test_live_probe_grant_rejects_unadmitted_operation_kind(tmp_path: Path) -> None:
    owner = _owner(tmp_path / "budget.json", ("stage",))
    dispatch = _provider_dispatch(
        "scientist.gateway.other_probe",
        permission_kind="scientist.gateway.live_probe_grant.v1",
        operation_id="not-admitted",
        spend_identity="stage",
    )
    with pytest.raises(ValueError, match="compute_live_probe_operation_not_admitted"):
        owner.reserve_compute_once(
            "not-admitted",
            hashlib.sha256(b"request:not-admitted").hexdigest(),
            "stage",
            Decimal("0.1"),
            provider_dispatch=dispatch,
        )


def test_live_probe_racing_distinct_physical_attempts_share_one_grant_lock(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget.json"
    owner = _owner(path, ("stage",))

    def attempt(event_id: str) -> str:
        try:
            _, created = _live_probe_reserve(
                FileBudgetLedger(path),
                event_id=event_id,
                operation_kind="scientist.gateway.chat_probe",
                key="stage",
            )
        except ValueError as exc:
            return str(exc)
        return "created" if created else "replayed"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, ("racing-attempt-a", "racing-attempt-b")))
    assert outcomes.count("created") == 1
    assert outcomes.count("compute_live_probe_profile_repeated") == 1
    assert len(owner.snapshot().compute_reservations) == 1
