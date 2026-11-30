"""Read the real durable owner; never equate physical work with USD."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.scientist.orchestration.engine.budget import (
    BudgetExhaustedError,
    BudgetLimit,
    BudgetState,
)
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetInvocationQuotaPolicy,
    BudgetLedgerInvocationProfile,
    BudgetLedgerProducerRunBinding,
    BudgetLedgerReentryBudgetScope,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.engine.producer_budget import (
    N5DiagnosticCapacityObservation,
    ProducerBudgetObserver,
    ProducerBudgetSourceError,
)


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _owner(tmp_path, *, cap="1"):
    ledger = FileBudgetLedger(tmp_path / "ledger.json")
    middleware = BudgetMiddleware(BudgetState(), ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="run-current",
        tenant_id="tenant-current",
        cell_id="cell-current",
        profile_id="profile-current",
        control_job_id="job-current",
    )
    state = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal(cap))})
    return middleware, binding, state


def _populated_file_ledger(tmp_path):
    ledger = FileBudgetLedger(tmp_path / "snapshot-ledger.json")
    state = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))})
    middleware = BudgetMiddleware(state, ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="snapshot-run",
        tenant_id="snapshot-tenant",
        cell_id="snapshot-cell",
        profile_id="snapshot-profile",
        control_job_id="snapshot-job",
    )
    _settle(middleware, binding, "snapshot-event", "0.2")
    return ledger, middleware


def _settle(middleware, binding, name, amount, origin="reported"):
    with middleware.producer_run_binding_scope(binding, control_job_attempt=1):
        return middleware.settle_producer_event_safe(
            name,
            _digest("request-" + name),
            _digest("response-" + name),
            key=f"nl-run:{binding.run_id}",
            model="fixture-model",
            provider="fixture-provider",
            amount=Decimal(amount) if amount is not None else None,
            cost_origin=origin,
        )


def _diagnostic_owner(
    tmp_path, *, total=3, protected=2, purpose="diagnostic", pending=False, missing=False
):
    ledger = FileBudgetLedger(tmp_path / "diagnostic-ledger.json")
    middleware = BudgetMiddleware(BudgetState(), ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="run-current",
        tenant_id="tenant-current",
        cell_id="cell-current",
        profile_id="profile-current",
        control_job_id="job-current",
    )
    policy = BudgetInvocationQuotaPolicy(
        allocation_id="diagnostic-capacity-test",
        total_units=total,
        protected_units=protected,
    )
    profile = BudgetLedgerInvocationProfile.from_policy(binding, policy)
    state = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))})
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        invocation_quota_profile=None if pending or missing else profile,
        invocation_purpose=purpose,
        invocation_selection_pending=pending,
    )
    return ledger, middleware, binding, policy, observer


def _finish_invocation(observer, policy, name, purpose, outcome="completed"):
    with observer.invocation_purpose_scope_from_selected_owner(policy, purpose=purpose):
        reservation = observer.reserve_invocation(_digest(name), _digest(name + "-request"))
        assert reservation is not None
        observer.finish_invocation(reservation.operation_id, reservation.request_digest, outcome)
    return reservation


def _diagnostic_capacity(observer):
    method = getattr(observer, "observe_diagnostic_invocation_capacity", None)
    assert callable(method), "canonical owner must expose diagnostic capacity observation"
    return method()


@pytest.mark.parametrize(
    "interruption",
    [
        "reserved",
        "completed",
        "failed",
        "unknown",
        "unrelated_mutation",
        "same_revision_reservation",
        "replaced_lock",
    ],
)
def test_reentry_recovery_reconciles_the_durable_window_at_its_open_revision(
    tmp_path: Path, interruption: str
) -> None:
    """An admitted invocation survives every outcome and closes pre-work recovery."""
    middleware, binding, state = _owner(tmp_path)
    _settle(middleware, binding, "existing-source", "0.1")
    policy = BudgetInvocationQuotaPolicy(allocation_id="reentry", total_units=7, protected_units=1)
    profile = BudgetLedgerInvocationProfile.from_policy(binding, policy)
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        invocation_quota_profile=profile,
    )
    _finish_invocation(observer, policy, "existing-physical-work", "standard")
    window = middleware.open_reentry_budget_window_safe(
        BudgetLedgerReentryBudgetScope(
            run_binding=binding,
            action_job_id="action-job",
            action_generation=2,
            route_id="sha256:" + _digest("route"),
            action_phase_ref="sha256:" + _digest("phase"),
            source_payload_ref="sha256:" + _digest("source"),
            profile_selection_ref="sha256:" + _digest("profile"),
        ),
        fresh_limit_usd=Decimal("1"),
        global_limit_usd=Decimal("1"),
    )
    resumed = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=BudgetState(limits=state.limits),
        invocation_quota_profile=profile,
        reentry_budget_scope=window.scope,
    )
    revision = middleware.snapshot_safe().revision
    assert revision == window.revision
    resumed.require_reentry_before_physical_work(window)
    assert middleware.snapshot_safe().revision == revision

    without_quota = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=BudgetState(limits=state.limits),
        reentry_budget_scope=window.scope,
    )
    with pytest.raises(ProducerBudgetSourceError, match="reentry_physical_work_not_established"):
        without_quota.require_reentry_before_physical_work(window)
    with pytest.raises(ProducerBudgetSourceError, match="reentry_physical_work_not_established"):
        resumed.require_reentry_before_physical_work(
            window.model_copy(update={"revision": window.revision + 1})
        )
    if interruption == "unrelated_mutation":
        _settle(middleware, binding, "another-settlement", "0.1")
    elif interruption == "same_revision_reservation":
        ledger_path = tmp_path / "ledger.json"
        snapshot = json.loads(ledger_path.read_bytes())
        snapshot["invocation_reservations"][_digest("existing-physical-work")]["revision"] = (
            revision
        )
        ledger_path.write_text(json.dumps(snapshot), encoding="utf-8")
    elif interruption == "replaced_lock":
        lock_path = tmp_path / "ledger.json.lock"
        lock_path.rename(tmp_path / "displaced.lock")
        lock_path.write_bytes(b"")
    else:
        record = resumed.reserve_invocation(_digest("new-work"), _digest("new-request"))
        assert record is not None
        if interruption != "reserved":
            resumed.finish_invocation(record.operation_id, record.request_digest, interruption)
    with pytest.raises(ProducerBudgetSourceError, match="reentry_physical_work_not_established"):
        resumed.require_reentry_before_physical_work(window)


def test_invocation_only_diagnostic_never_invents_a_usd_settlement(tmp_path):
    middleware, binding, state = _owner(tmp_path, cap="0")
    policy = BudgetInvocationQuotaPolicy(
        allocation_id="diagnostic-only", total_units=2, protected_units=2
    )
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        invocation_quota_profile=BudgetLedgerInvocationProfile.from_policy(binding, policy),
        invocation_purpose="diagnostic",
    )
    capacity = observer.admit_diagnostic_invocation_only()
    assert capacity.protected_remaining_units == 2
    assert middleware.snapshot_safe().producer_settlements == {}
    with pytest.raises(BudgetExhaustedError):
        observer.admit()
    reservation = observer.reserve_invocation(_digest("one"), _digest("one-request"))
    assert reservation is not None
    with pytest.raises(ProducerBudgetSourceError, match="capacity_unavailable"):
        observer.admit_diagnostic_invocation_only()
    observer.finish_invocation(reservation.operation_id, reservation.request_digest, "completed")
    assert observer.admit_diagnostic_invocation_only().protected_remaining_units == 1
    second = observer.reserve_invocation(_digest("two"), _digest("two-request"))
    assert second is not None
    observer.finish_invocation(second.operation_id, second.request_digest, "completed")
    with pytest.raises(ProducerBudgetSourceError, match="capacity_unavailable"):
        observer.admit_diagnostic_invocation_only()
    state.limits["run"] = BudgetLimit(key="run", max_usd=Decimal("1"))
    with pytest.raises(ProducerBudgetSourceError, match="run_limit_changed"):
        observer.admit_diagnostic_invocation_only()


def test_observer_rejects_in_place_run_limit_mutation(tmp_path):
    middleware, binding, state = _owner(tmp_path, cap="0")
    policy = BudgetInvocationQuotaPolicy(
        allocation_id="diagnostic-limit-drift", total_units=2, protected_units=2
    )
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        invocation_quota_profile=BudgetLedgerInvocationProfile.from_policy(binding, policy),
        invocation_purpose="diagnostic",
    )

    original_limit = state.limits["run"]
    assert set(BudgetLimit.model_fields) == {"key", "max_usd", "soft_limit_usd"}
    assert BudgetLimit.__private_attributes__ == {}
    assert type(original_limit.key) is str
    assert type(original_limit.max_usd) is Decimal
    original_limit.max_usd = Decimal("1")

    with pytest.raises(ProducerBudgetSourceError, match="run_limit_changed"):
        observer.admit_diagnostic_invocation_only()


@pytest.mark.parametrize("case", ["standard", "positive_cap", "standard_pool", "zero_quota"])
def test_invocation_only_diagnostic_refuses_inapplicable_profiles(tmp_path, case):
    middleware, binding, state = _owner(tmp_path, cap="1" if case == "positive_cap" else "0")
    policy = BudgetInvocationQuotaPolicy(
        allocation_id="wrong-diagnostic",
        total_units=0 if case == "zero_quota" else 2,
        protected_units=0 if case == "zero_quota" else 1 if case == "standard_pool" else 2,
    )
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        invocation_quota_profile=BudgetLedgerInvocationProfile.from_policy(binding, policy),
        invocation_purpose="standard" if case == "standard" else "diagnostic",
    )
    with pytest.raises(ProducerBudgetSourceError, match="invocation_only_not_established"):
        observer.admit_diagnostic_invocation_only()
    if case == "positive_cap":
        with pytest.raises(ProducerBudgetSourceError, match="producer_events_not_established"):
            observer.admit()


def test_invocation_only_diagnostic_rejects_changed_ledger_owner(tmp_path):
    middleware, binding, state = _owner(tmp_path, cap="0")
    policy = BudgetInvocationQuotaPolicy(allocation_id="owner", total_units=1, protected_units=1)
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        invocation_quota_profile=BudgetLedgerInvocationProfile.from_policy(binding, policy),
        invocation_purpose="diagnostic",
    )
    observer._owner = ("foreign-ledger", "foreign-contract", "foreign-mode")
    with pytest.raises(ProducerBudgetSourceError, match="capacity_unavailable"):
        observer.admit_diagnostic_invocation_only()


def test_diagnostic_observation_reads_shared_protected_units_without_writing(tmp_path):
    path = tmp_path / "diagnostic-ledger.json"
    _ledger, _middleware, _binding, _policy, observer = _diagnostic_owner(
        tmp_path, total=4, protected=3
    )
    _finish_invocation(observer, _policy, "standard", "standard", "failed")
    _finish_invocation(observer, _policy, "diagnostic", "diagnostic")
    _finish_invocation(observer, _policy, "counterevidence", "counterevidence", "failed")
    before = path.read_bytes()

    observation = _diagnostic_capacity(observer)

    assert path.read_bytes() == before
    assert type(observation) is N5DiagnosticCapacityObservation
    assert observation.status == "available"
    assert observation.protected_limit_units == 3
    assert observation.protected_remaining_units == 1
    assert observation.not_a_permit is True
    assert observation.reason_code is None
    assert observation.predicate_basis == "independently_reconciled"


def test_diagnostic_observation_allows_zero_standard_partition_and_reports_exhaustion(tmp_path):
    path = tmp_path / "diagnostic-ledger.json"
    _ledger, _middleware, _binding, _policy, observer = _diagnostic_owner(
        tmp_path, total=2, protected=2
    )
    _finish_invocation(observer, _policy, "diagnostic-a", "diagnostic")
    _finish_invocation(observer, _policy, "counterevidence-b", "counterevidence", "failed")
    before = path.read_bytes()

    observation = _diagnostic_capacity(observer)

    assert path.read_bytes() == before
    assert observation.status == "exhausted"
    assert observation.protected_limit_units == 2
    assert observation.protected_remaining_units == 0
    assert not hasattr(observation, "exhaustion_witness")


def test_zero_protected_pool_is_reconciled_as_exhausted_not_missing(tmp_path):
    _ledger, _middleware, _binding, _policy, observer = _diagnostic_owner(
        tmp_path, total=2, protected=0
    )
    observation = _diagnostic_capacity(observer)
    assert observation.status == "exhausted"
    assert observation.protected_limit_units == 0
    assert observation.protected_remaining_units == 0
    assert observation.predicate_basis == "independently_reconciled"


@pytest.mark.parametrize(
    ("purpose", "pending", "expected"),
    [
        ("standard", False, "diagnostic_purpose_not_selected"),
        ("diagnostic", True, "quota_profile_not_established"),
    ],
)
def test_diagnostic_capacity_requires_selected_purpose_and_complete_profile(
    tmp_path, purpose, pending, expected
):
    _ledger, _middleware, _binding, _policy, observer = _diagnostic_owner(
        tmp_path, purpose=purpose, pending=pending
    )
    if purpose == "standard":
        with observer.invocation_purpose_scope_from_selected_owner(_policy, purpose="diagnostic"):
            observation = _diagnostic_capacity(observer)
    else:
        observation = _diagnostic_capacity(observer)
    assert observation.status == "not_established"
    assert observation.reason_code == expected
    assert observation.protected_remaining_units is None


@pytest.mark.parametrize("pending", [False, True])
def test_diagnostic_capacity_without_profile_is_unknown(tmp_path, pending):
    _ledger, _middleware, _binding, _policy, observer = _diagnostic_owner(
        tmp_path,
        purpose="standard" if not pending else "diagnostic",
        pending=pending,
        missing=not pending,
    )
    observation = _diagnostic_capacity(observer)
    assert observation.status == "not_established"
    assert observation.reason_code == "quota_profile_not_established"


def test_unresolved_invocation_makes_diagnostic_capacity_unknown_without_writes(tmp_path):
    path = tmp_path / "diagnostic-ledger.json"
    _ledger, _middleware, _binding, _policy, observer = _diagnostic_owner(tmp_path)
    with observer.invocation_purpose_scope_from_selected_owner(_policy, purpose="diagnostic"):
        reservation = observer.reserve_invocation(_digest("pending"), _digest("pending-request"))
    assert reservation is not None
    before = path.read_bytes()
    observation = _diagnostic_capacity(observer)
    assert path.read_bytes() == before
    assert observation.status == "not_established"
    assert observation.reason_code == "quota_invocation_unresolved"


@pytest.mark.parametrize("target", ["owner", "middleware"])
def test_diagnostic_capacity_rejects_shadowed_or_changed_current_source(
    tmp_path, monkeypatch, target
):
    _ledger, middleware, _binding, _policy, observer = _diagnostic_owner(tmp_path)
    if target == "owner":
        monkeypatch.setattr(
            observer,
            "_capacity_owner_snapshot",
            lambda: (_ for _ in ()).throw(OSError()),
        )
    else:
        monkeypatch.setattr(
            middleware,
            "_continuation_state",
            lambda: (_ for _ in ()).throw(OSError()),
        )
    observation = _diagnostic_capacity(observer)
    assert observation.status == "not_established"
    assert observation.reason_code == "quota_source_not_established"


def test_diagnostic_capacity_rejects_a_replaced_current_profile(tmp_path, monkeypatch):
    ledger, middleware, binding, policy, observer = _diagnostic_owner(tmp_path)
    changed = BudgetInvocationQuotaPolicy(
        allocation_id=policy.allocation_id + "-replacement",
        total_units=policy.total_units,
        protected_units=policy.protected_units,
    )
    owner, resource, anchor, snapshot = middleware._continuation_state()
    changed_profile = BudgetLedgerInvocationProfile.from_policy(binding, changed)
    changed_snapshot = snapshot.model_copy(
        update={"invocation_profiles": {binding.run_id: changed_profile}}
    )

    def changed_profile_snapshot(_ledger):
        return owner, resource, anchor, changed_snapshot

    monkeypatch.setattr(FileBudgetLedger, "_continuation_state", changed_profile_snapshot)
    observation = _diagnostic_capacity(observer)
    assert observation.status == "not_established"
    assert observation.reason_code == "quota_owner_basis_not_established"
    assert (
        ledger.snapshot().invocation_profiles[binding.run_id] == observer.invocation_quota_profile
    )


def test_actual_snapshot_refresh_exhaustion_and_stable_source_identity(tmp_path):
    middleware, binding, state = _owner(tmp_path)
    _settle(middleware, binding, "first", "0.2")
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
    )
    first = observer.admit()
    assert first.producer_spent_usd == Decimal("0.2")
    assert first.currency == "USD" and first.remaining_usd == Decimal("0.8")
    assert observer.admit().source_basis_digest == first.source_basis_digest
    # A fresh reader of the same file sees the same canonical owner and event.
    snapshot = FileBudgetLedger(tmp_path / "ledger.json").snapshot()
    assert snapshot.producer_settlements["first"].payload_digest == first.producer_events[0][1]
    _settle(middleware, binding, "second", "0.8")
    with pytest.raises(BudgetExhaustedError):
        observer.admit()
    assert observer.last_checked.remaining_usd == Decimal("0")
    assert observer.last_checked.source_basis_digest != first.source_basis_digest
    assert state.spent["run"] == Decimal("1")
    assert "n5_usd_price_not_established" in first.limitations


@pytest.mark.parametrize("kind", ["pending", "unknown", "missing"])
def test_unavailable_producer_cost_never_becomes_free_budget(tmp_path, kind):
    middleware, binding, state = _owner(tmp_path)
    if kind == "pending":
        with middleware.producer_run_binding_scope(binding):
            middleware.begin_producer_event_safe(
                "pending",
                _digest("pending"),
                key=f"nl-run:{binding.run_id}",
                model="m",
                provider="p",
            )
    elif kind == "unknown":
        _settle(middleware, binding, "unknown", None, "unknown")
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
    )
    with pytest.raises(ProducerBudgetSourceError):
        observer.admit()
    assert observer.last_checked is None
    assert state.spent == {}


def test_zero_cap_has_independent_refusal_without_inventing_zero_spend(tmp_path):
    middleware, binding, state = _owner(tmp_path, cap="0")
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
    )
    with pytest.raises(BudgetExhaustedError):
        observer.admit()
    assert observer.last_checked is None and state.spent == {}


def test_foreign_owner_changed_cap_detached_view_and_snapshot_cannot_authorize(tmp_path):
    middleware, binding, state = _owner(tmp_path)
    _settle(middleware, binding, "first", "0.2")
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
    )
    first = observer.admit()
    detached = middleware.snapshot_safe()
    detached.producer_settlements.clear()
    assert observer.admit().source_basis_digest == first.source_basis_digest
    with pytest.raises(ProducerBudgetSourceError, match="state_binding_mismatch"):
        observer(state.model_copy(deep=True))
    state.limits["run"].max_usd = Decimal("2")
    with pytest.raises(ProducerBudgetSourceError, match="run_limit_changed"):
        observer.admit()


def test_same_key_foreign_tenant_event_is_not_silently_filtered(tmp_path):
    middleware, binding, state = _owner(tmp_path)
    _settle(middleware, binding, "own", "0.2")
    foreign = binding.model_copy(update={"tenant_id": "foreign-tenant"})
    _settle(middleware, foreign, "foreign", "0.1")
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
    )
    with pytest.raises(ProducerBudgetSourceError, match="binding_mismatch"):
        observer.admit()
    assert state.spent == {}


def test_unrelated_global_revision_does_not_renew_the_selected_source_basis(tmp_path):
    middleware, binding, state = _owner(tmp_path)
    _settle(middleware, binding, "own", "0.2")
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
    )
    first = observer.admit()
    unrelated = binding.model_copy(
        update={"run_id": "unrelated-run", "control_job_id": "unrelated-job"}
    )
    _settle(middleware, unrelated, "unrelated", "0.3")
    current = observer.admit()
    assert current.ledger_revision > first.ledger_revision
    assert current.source_basis_digest == first.source_basis_digest
    assert current.producer_events == first.producer_events


def test_fenced_raw_snapshot_uses_owner_validation_and_rejects_corruption(tmp_path):
    from polisyos.scientist.orchestration.engine import decode_budget_ledger_snapshot

    path = tmp_path / "ledger.json"
    ledger = FileBudgetLedger(path)
    ledger.load_or_bootstrap(BudgetState())
    snapshot, raw = ledger.snapshot_with_raw_bytes()
    assert raw == path.read_bytes()
    assert decode_budget_ledger_snapshot(raw) == snapshot
    with pytest.raises(ValueError):
        decode_budget_ledger_snapshot(b"{}")
    path.write_bytes(b"{}")
    with pytest.raises(ValueError):
        ledger.snapshot_with_raw_bytes()


def test_retained_snapshot_requires_existing_owner_and_lock(tmp_path, monkeypatch):
    from polisyos.scientist.orchestration.engine import read_retained_budget_snapshot

    ledger, middleware = _populated_file_ledger(tmp_path)
    path = tmp_path / "snapshot-ledger.json"
    before = path.read_bytes()
    owner, _resource, snapshot = read_retained_budget_snapshot(middleware)
    assert owner == ledger.settlement_owner_identity
    assert snapshot == ledger.snapshot()
    assert path.read_bytes() == before

    with monkeypatch.context() as patch:
        patch.setitem(
            vars(ledger), "_read_snapshot", lambda: pytest.fail("shadowed ledger reader called")
        )
        with pytest.raises(ValueError, match="invocation_capacity_source_shadowed"):
            read_retained_budget_snapshot(middleware)

    ledger._lock_path.unlink()
    with pytest.raises(FileNotFoundError):
        read_retained_budget_snapshot(middleware)
    assert not ledger._lock_path.exists()
    assert path.read_bytes() == before


def test_file_ledger_snapshot_safe_returns_fresh_graph_without_mutable_aliases(tmp_path):
    ledger, middleware = _populated_file_ledger(tmp_path)

    snapshot = middleware.snapshot_safe()
    assert snapshot.state.limits["run"].max_usd == Decimal("1")
    assert set(snapshot.producer_settlements) == {"snapshot-event"}

    snapshot.state.limits["run"].max_usd = Decimal("99")
    snapshot.producer_settlements.clear()

    assert middleware._budget.limits["run"].max_usd == Decimal("1")
    persisted = ledger.snapshot()
    assert persisted.state.limits["run"].max_usd == Decimal("1")
    assert set(persisted.producer_settlements) == {"snapshot-event"}

    fresh = middleware.snapshot_safe()
    assert fresh.state.limits["run"].max_usd == Decimal("1")
    assert set(fresh.producer_settlements) == {"snapshot-event"}
    assert fresh is not snapshot
    assert fresh.state is not snapshot.state
    assert fresh.producer_settlements is not snapshot.producer_settlements


def test_snapshot_safe_keeps_defensive_copy_for_cached_ledger_implementations(tmp_path):
    ledger, _middleware = _populated_file_ledger(tmp_path)
    cached_snapshot = ledger.snapshot()

    class CachedSnapshotLedger:
        def __init__(self, snapshot):
            self.cached_snapshot = snapshot

        def load_or_bootstrap(self, initial_state):
            return initial_state

        def snapshot(self):
            return self.cached_snapshot

    cached_ledger = CachedSnapshotLedger(cached_snapshot)
    middleware = BudgetMiddleware(BudgetState(), ledger=cached_ledger)
    view = middleware.snapshot_safe()

    assert view is not cached_snapshot
    assert view.state is not cached_snapshot.state
    assert view.producer_settlements is not cached_snapshot.producer_settlements
    view.state.limits["run"].max_usd = Decimal("99")
    view.producer_settlements.clear()

    assert cached_snapshot.state.limits["run"].max_usd == Decimal("1")
    assert set(cached_snapshot.producer_settlements) == {"snapshot-event"}
    assert middleware._budget.limits["run"].max_usd == Decimal("1")


def test_file_ledger_instance_snapshot_override_keeps_defensive_copy(tmp_path):
    ledger, _middleware = _populated_file_ledger(tmp_path)
    cached_snapshot = ledger.snapshot()
    ledger.snapshot = lambda: cached_snapshot
    middleware = BudgetMiddleware(BudgetState(), ledger=ledger)

    view = middleware.snapshot_safe()
    assert view is not cached_snapshot
    view.state.limits["run"].max_usd = Decimal("99")
    view.producer_settlements.clear()

    assert cached_snapshot.state.limits["run"].max_usd == Decimal("1")
    assert set(cached_snapshot.producer_settlements) == {"snapshot-event"}
