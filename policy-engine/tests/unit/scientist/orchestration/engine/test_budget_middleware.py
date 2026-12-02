"""Tests for BudgetMiddleware and BudgetState enhancements."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.scientist.orchestration.engine.budget import (
    BudgetExhaustedError,
    BudgetLimit,
    BudgetState,
)
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware


def _budget(max_usd: str = "100", spent: str = "0") -> BudgetState:
    return BudgetState(
        limits={"run": BudgetLimit(key="run", max_usd=Decimal(max_usd))},
        spent={"run": Decimal(spent)},
    )


# ── BudgetState new features ─────────────────────────────────────────


class TestBudgetStateProviderSpent:
    def test_record_with_provider(self) -> None:
        bs = _budget()
        bs.record_spend("run", Decimal("10"), provider="openai")
        bs.record_spend("run", Decimal("5"), provider="anthropic")
        bs.record_spend("run", Decimal("3"), provider="openai")
        assert bs.provider_spent["openai"] == Decimal("13")
        assert bs.provider_spent["anthropic"] == Decimal("5")
        assert bs.spent["run"] == Decimal("18")

    def test_record_without_provider(self) -> None:
        bs = _budget()
        bs.record_spend("run", Decimal("10"))
        assert bs.provider_spent == {}
        assert bs.spent["run"] == Decimal("10")


class TestBudgetStateReservation:
    def test_reserve_reduces_remaining(self) -> None:
        bs = _budget(max_usd="100")
        assert bs.remaining("run") == Decimal("100")
        assert bs.reserve("run", Decimal("30")) is True
        assert bs.remaining("run") == Decimal("70")

    def test_reserve_fails_when_insufficient(self) -> None:
        bs = _budget(max_usd="10")
        assert bs.reserve("run", Decimal("20")) is False
        assert bs.remaining("run") == Decimal("10")

    def test_release_restores_remaining(self) -> None:
        bs = _budget(max_usd="100")
        bs.reserve("run", Decimal("40"))
        released = bs.release("run", Decimal("40"))
        assert released == Decimal("40")
        assert bs.remaining("run") == Decimal("100")

    def test_release_clamps_to_zero(self) -> None:
        bs = _budget(max_usd="100")
        released = bs.release("run", Decimal("50"))  # nothing reserved
        assert released == Decimal("0")
        assert bs.reserved["run"] == Decimal("0")

    def test_commit_converts_to_spend(self) -> None:
        bs = _budget(max_usd="100")
        bs.reserve("run", Decimal("20"))
        committed = bs.commit_reservation("run", Decimal("20"))
        assert committed == Decimal("20")
        assert bs.reserved.get("run", Decimal(0)) == Decimal("0")
        assert bs.spent["run"] == Decimal("20")
        assert bs.remaining("run") == Decimal("80")

    def test_remaining_accounts_for_reserved(self) -> None:
        bs = _budget(max_usd="100", spent="30")
        bs.reserve("run", Decimal("20"))
        assert bs.remaining("run") == Decimal("50")

    def test_would_exceed_accounts_for_reserved(self) -> None:
        bs = _budget(max_usd="100")
        bs.reserve("run", Decimal("90"))
        assert bs.would_exceed("run", Decimal("15")) is True
        assert bs.would_exceed("run", Decimal("10")) is False

    def test_reserve_no_limit(self) -> None:
        bs = BudgetState()
        assert bs.reserve("run", Decimal("1000")) is True


class TestBudgetStateThresholdAlerts:
    def test_alert_at_80(self) -> None:
        bs = _budget(max_usd="100", spent="80")
        assert bs.threshold_alerts("run") == [80]

    def test_alert_at_90(self) -> None:
        bs = _budget(max_usd="100", spent="90")
        assert bs.threshold_alerts("run") == [90]

    def test_no_alert_below_80(self) -> None:
        bs = _budget(max_usd="100", spent="79")
        assert bs.threshold_alerts("run") == []

    def test_no_limit_no_alert(self) -> None:
        bs = BudgetState()
        assert bs.threshold_alerts("run") == []


class TestBudgetStateRoundtrip:
    def test_serialization_with_new_fields(self) -> None:
        bs = _budget(max_usd="100", spent="30")
        bs.record_spend("run", Decimal("10"), provider="openai")
        bs.reserve("run", Decimal("5"))

        data = bs.model_dump()
        bs2 = BudgetState.model_validate(data)
        assert bs2.provider_spent == bs.provider_spent
        assert bs2.reserved == bs.reserved


# ── BudgetMiddleware ──────────────────────────────────────────────────


class TestBudgetMiddleware:
    def test_pre_check_passes(self) -> None:
        mw = BudgetMiddleware(_budget(max_usd="100", spent="50"))
        mw.pre_check("node_a")  # should not raise

    def test_pre_check_blocks_exhausted(self) -> None:
        mw = BudgetMiddleware(_budget(max_usd="100", spent="100"))
        with pytest.raises(BudgetExhaustedError):
            mw.pre_check("node_a")

    def test_threshold_deduplication(self) -> None:
        mw = BudgetMiddleware(_budget(max_usd="100", spent="85"))
        first = mw.check_thresholds("run")
        second = mw.check_thresholds("run")
        assert first == [80]
        assert second == []  # already alerted

    def test_record_spend_safe(self) -> None:
        bs = _budget(max_usd="100")
        mw = BudgetMiddleware(bs)
        mw.record_spend_safe("run", Decimal("10"), provider="openai")
        assert bs.spent["run"] == Decimal("10")
        assert bs.provider_spent["openai"] == Decimal("10")

    def test_reserve_safe(self) -> None:
        bs = _budget(max_usd="100")
        mw = BudgetMiddleware(bs)
        assert mw.reserve_safe("run", Decimal("80")) is True
        assert mw.reserve_safe("run", Decimal("30")) is False

    def test_commit_safe(self) -> None:
        bs = _budget(max_usd="100")
        mw = BudgetMiddleware(bs)
        mw.reserve_safe("run", Decimal("20"))
        assert mw.commit_safe("run", Decimal("20")) == Decimal("20")
        assert bs.spent["run"] == Decimal("20")

    def test_release_safe_returns_actual_released_amount(self) -> None:
        bs = _budget(max_usd="100")
        mw = BudgetMiddleware(bs)
        mw.reserve_safe("run", Decimal("15"))
        assert mw.release_safe("run", Decimal("25")) == Decimal("15")
        assert bs.reserved["run"] == Decimal("0")


def test_live_producer_binding_requires_the_current_call_scope(tmp_path: Path) -> None:
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    owner = BudgetMiddleware(_budget(), ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="run",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )
    with pytest.raises(ValueError, match="producer_run_binding_not_live"):
        owner.require_live_producer_run_binding(binding)
    with pytest.raises(ValueError, match="producer_run_binding_not_live"):
        owner.current_control_job_attempt_for(binding)

    with owner.producer_run_binding_scope(binding):
        owner.require_live_producer_run_binding(binding)
        assert owner.current_control_job_attempt_for(binding) is None
        foreign = binding.model_copy(update={"control_job_id": "foreign"})
        with pytest.raises(ValueError, match="producer_run_binding_not_live"):
            owner.require_live_producer_run_binding(foreign)
        with pytest.raises(ValueError, match="producer_run_binding_not_live"):
            owner.current_control_job_attempt_for(foreign)
        with ThreadPoolExecutor(max_workers=1) as worker:
            unrelated_call = worker.submit(owner.require_live_producer_run_binding, binding)
            with pytest.raises(ValueError, match="producer_run_binding_not_live"):
                unrelated_call.result()

    with pytest.raises(ValueError, match="producer_run_binding_not_live"):
        owner.require_live_producer_run_binding(binding)


def test_current_control_attempt_is_read_only_and_scope_bound(tmp_path: Path) -> None:
    owner = BudgetMiddleware(_budget(), ledger=FileBudgetLedger(tmp_path / "budget.json"))
    binding = BudgetLedgerProducerRunBinding(
        run_id="run",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )
    with owner.producer_run_binding_scope(binding, control_job_attempt=3):
        assert owner.current_control_job_attempt_for(binding) == 3
    with owner.producer_run_binding_scope(binding, pre_admission_attempt_id="a" * 32):
        assert owner.current_control_job_attempt_for(binding) is None
    assert owner.snapshot_safe().compute_reservations == {}


@pytest.mark.parametrize("replacement_attempt", [1, 2])
def test_copied_producer_scope_expires_even_with_a_live_matching_binding(
    tmp_path: Path, replacement_attempt: int
) -> None:
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    owner = BudgetMiddleware(_budget(), ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="run",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )

    def issue() -> None:
        owner.begin_producer_event_safe(
            "expired-attempt",
            "a" * 64,
            key="nl-run:run",
            model="model",
            provider="provider",
        )

    with ThreadPoolExecutor(max_workers=1) as worker:
        with (
            owner.producer_run_binding_scope(binding, control_job_attempt=1),
            owner._scoped_producer_admission(required=True),
        ):
            captured = copy_context()
            worker.submit(captured.run, owner.require_live_producer_run_binding, binding).result()

        with owner.producer_run_binding_scope(binding, control_job_attempt=replacement_attempt):
            owner.require_live_producer_run_binding(binding)
            with pytest.raises(ValueError, match="producer_run_binding_not_live"):
                worker.submit(
                    captured.run, owner.require_live_producer_run_binding, binding
                ).result()
            with pytest.raises(LLMSettlementOwnershipError, match="producer_job_scope_closed"):
                worker.submit(captured.run, issue).result()
            owner.require_live_producer_run_binding(binding)

    assert ledger.snapshot().producer_settlements == {}


def test_producer_binding_scope_restores_only_the_live_outer_scope(tmp_path: Path) -> None:
    ledger = FileBudgetLedger(tmp_path / "budget.json")
    owner = BudgetMiddleware(_budget(), ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="run",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )

    with owner.producer_run_binding_scope(binding, control_job_attempt=1):
        with owner.producer_run_binding_scope(binding):
            owner.require_live_producer_run_binding(binding)
            child = copy_context()
            nested = owner.begin_producer_event_safe(
                "nested", "b" * 64, key="nl-run:run", model="model", provider="provider"
            )
            assert nested.control_job_attempt == 1

        with pytest.raises(ValueError, match="producer_run_binding_not_live"):
            child.run(owner.require_live_producer_run_binding, binding)
        owner.require_live_producer_run_binding(binding)

    def open_fresh_scope() -> None:
        with owner.producer_run_binding_scope(binding):
            owner.require_live_producer_run_binding(binding)
            fresh = owner.begin_producer_event_safe(
                "fresh", "c" * 64, key="nl-run:run", model="model", provider="provider"
            )
            assert fresh.control_job_attempt is None

    child.run(open_fresh_scope)
    with pytest.raises(ValueError, match="producer_run_binding_not_live"):
        child.run(owner.require_live_producer_run_binding, binding)


class TestBudgetMiddlewareThreadSafety:
    def test_concurrent_record_spend(self) -> None:
        bs = _budget(max_usd="10000")
        mw = BudgetMiddleware(bs)
        barrier = threading.Barrier(10)

        def spend_loop() -> None:
            barrier.wait()
            for _ in range(100):
                mw.record_spend_safe("run", Decimal("1"))

        threads = [threading.Thread(target=spend_loop) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert bs.spent["run"] == Decimal("1000")


class TestFileBudgetLedger:
    def test_ledger_persists_state_across_middleware_instances(self, tmp_path: Path) -> None:
        ledger = FileBudgetLedger(tmp_path / "budget_ledger.json")
        mw_a = BudgetMiddleware(_budget(max_usd="100"), ledger=ledger)
        mw_b = BudgetMiddleware(_budget(max_usd="100"), ledger=ledger)

        assert mw_a.reserve_safe("run", Decimal("30")) is True
        assert mw_b.commit_safe("run", Decimal("20"), provider="openai") == Decimal("20")
        assert mw_a.release_safe("run", Decimal("50")) == Decimal("10")
        assert mw_b.budget_state.spent["run"] == Decimal("20")
        assert mw_b.budget_state.provider_spent["openai"] == Decimal("20")
        assert mw_b.budget_state.reserved["run"] == Decimal("0")

    def test_ledger_mutation_uses_copy_on_write_budget_state(self, tmp_path: Path) -> None:
        ledger = FileBudgetLedger(tmp_path / "budget_ledger.json")
        initial = _budget(max_usd="100")

        loaded = ledger.load_or_bootstrap(initial)
        result = ledger.record_spend("run", Decimal("10"), provider="openai")

        assert initial.spent == {"run": Decimal("0")}
        assert loaded.spent == {"run": Decimal("0")}
        assert result.state.spent["run"] == Decimal("10")
        assert result.state.provider_spent["openai"] == Decimal("10")
        assert result.state.limits is not loaded.limits
        assert result.state.limits["run"] == loaded.limits["run"]
        result.state.spent["run"] = Decimal("25")
        assert loaded.spent == {"run": Decimal("0")}

    def test_ledger_snapshot_exposes_canonical_multi_host_contract(self, tmp_path: Path) -> None:
        ledger = FileBudgetLedger(
            tmp_path / "budget_ledger.json",
            ledger_id="ledger://scientist-phase4",
            host_id="host-a",
            writer_id="host-a:worker-1",
        )

        ledger.load_or_bootstrap(_budget(max_usd="100"))
        snapshot = ledger.snapshot()

        assert snapshot.canonical_contract == "scientist.multi_host_budget_ledger.v1"
        assert snapshot.coordination_mode == "shared_posix_file_lock"
        assert snapshot.ledger_id == "ledger://scientist-phase4"
        assert snapshot.last_writer is not None
        assert snapshot.last_writer.host_id == "host-a"
        assert snapshot.last_writer.writer_id == "host-a:worker-1"
        assert [item.operation for item in snapshot.recent_mutations] == ["bootstrap"]

    def test_ledger_journal_tracks_cross_host_mutation_provenance(self, tmp_path: Path) -> None:
        path = tmp_path / "budget_ledger.json"
        ledger_a = FileBudgetLedger(
            path,
            ledger_id="ledger://scientist-phase4",
            host_id="host-a",
            writer_id="host-a:worker-1",
        )
        ledger_b = FileBudgetLedger(
            path,
            ledger_id="ledger://scientist-phase4",
            host_id="host-b",
            writer_id="host-b:worker-9",
        )

        ledger_a.load_or_bootstrap(_budget(max_usd="100"))
        assert ledger_a.reserve("run", Decimal("30")).reserved is True
        committed = ledger_b.commit_reservation("run", Decimal("10"), provider="openai")
        snapshot = ledger_b.snapshot()

        assert committed.revision == 2
        assert committed.state.spent["run"] == Decimal("10")
        assert committed.state.reserved["run"] == Decimal("20")
        assert snapshot.revision == 2
        assert snapshot.last_writer is not None
        assert snapshot.last_writer.host_id == "host-b"
        assert snapshot.last_writer.writer_id == "host-b:worker-9"
        assert [item.writer.host_id for item in snapshot.recent_mutations] == [
            "host-a",
            "host-a",
            "host-b",
        ]
        assert [item.operation for item in snapshot.recent_mutations] == [
            "bootstrap",
            "reserve",
            "commit_reservation",
        ]
        assert snapshot.recent_mutations[-1].provider == "openai"

    def test_ledger_journal_retention_stays_bounded(self, tmp_path: Path) -> None:
        ledger = FileBudgetLedger(
            tmp_path / "budget_ledger.json",
            host_id="host-a",
            writer_id="host-a:worker-1",
            mutation_history_limit=2,
        )

        ledger.load_or_bootstrap(_budget(max_usd="100"))
        ledger.record_spend("run", Decimal("1"))
        ledger.record_spend("run", Decimal("2"))
        ledger.record_spend("run", Decimal("3"))
        snapshot = ledger.snapshot()

        assert len(snapshot.recent_mutations) == 2
        assert [item.revision for item in snapshot.recent_mutations] == [2, 3]
        assert [item.applied_amount for item in snapshot.recent_mutations] == [
            Decimal("2"),
            Decimal("3"),
        ]

    def test_ledger_reader_never_observes_blank_snapshot_during_writer_pause(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = tmp_path / "budget_ledger.json"
        ledger = FileBudgetLedger(path)
        ledger.load_or_bootstrap(_budget(max_usd="100", spent="10"))

        original_persist = ledger._persist_snapshot
        publication_ready = threading.Event()
        resume = threading.Event()
        reader_started = threading.Event()
        allow_reader = threading.Event()
        writer_errors: list[BaseException] = []
        reader_errors: list[BaseException] = []
        reader_states: list[BudgetState] = []

        def pause_before_publication(snapshot: object) -> object:
            publication_ready.set()
            if not resume.wait(timeout=10):
                raise AssertionError("writer was not released")
            return original_persist(snapshot)

        original_read_text = Path.read_text

        def gate_reader(self: Path, *args: object, **kwargs: object) -> str:
            if self == path and threading.current_thread().name == "budget-ledger-reader":
                reader_started.set()
                if not allow_reader.wait(timeout=2):
                    raise AssertionError("reader was not released")
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(ledger, "_persist_snapshot", pause_before_publication)
        monkeypatch.setattr(Path, "read_text", gate_reader)

        def write_once() -> None:
            try:
                ledger.record_spend("run", Decimal("5"))
            except BaseException as exc:  # pragma: no cover - reported below
                writer_errors.append(exc)

        writer = threading.Thread(target=write_once)
        writer.start()
        assert publication_ready.wait(timeout=2)

        def read_once() -> None:
            try:
                reader_states.append(ledger.load())
            except BaseException as exc:  # pragma: no cover - reported below
                reader_errors.append(exc)

        reader = threading.Thread(target=read_once, name="budget-ledger-reader")
        reader.start()
        reader_saw_publication_window = reader_started.wait(timeout=2)
        if reader_saw_publication_window:
            allow_reader.set()

        try:
            resume.set()
            allow_reader.set()
            writer.join(timeout=2)
            reader.join(timeout=2)
        finally:
            resume.set()
            allow_reader.set()

        assert not writer.is_alive()
        assert not reader.is_alive()
        assert writer_errors == []
        assert reader_errors == []
        assert len(reader_states) == 1

        observed = reader_states[0]
        assert observed.limits["run"].max_usd == Decimal("100")
        assert observed.spent["run"] in {Decimal("10"), Decimal("15")}

    def test_ledger_failed_atomic_replace_preserves_last_valid_snapshot(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = tmp_path / "budget_ledger.json"
        ledger = FileBudgetLedger(path)
        ledger.load_or_bootstrap(_budget(max_usd="100", spent="10"))
        before = ledger.snapshot()
        replace_attempts: list[tuple[object, object]] = []
        original_replace = os.replace

        def fail_data_replace(source: object, destination: object) -> None:
            if Path(destination) == path:
                replace_attempts.append((source, destination))
                raise OSError("simulated crash before ledger publication")
            original_replace(source, destination)

        monkeypatch.setattr(os, "replace", fail_data_replace)
        try:
            ledger.record_spend("run", Decimal("5"))
        except OSError:
            pass

        assert replace_attempts, "writer did not exercise atomic publication"
        after = ledger.snapshot()
        assert after.revision == before.revision
        assert after.state.limits["run"].max_usd == Decimal("100")
        assert after.state.spent["run"] == Decimal("10")

    def test_ledger_corrupt_existing_snapshot_never_becomes_unlimited(
        self,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "budget_ledger.json"
        ledger = FileBudgetLedger(path)
        ledger.load_or_bootstrap(_budget(max_usd="100", spent="10"))
        path.write_text('{"schema_version":', encoding="utf-8")

        try:
            state = ledger.load()
        except ValueError:
            return

        assert state.limits["run"].max_usd == Decimal("100")
        assert state.spent["run"] == Decimal("10")

    def test_ledger_reads_are_observations_without_spending_or_revision(
        self,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "budget_ledger.json"
        ledger = FileBudgetLedger(path)
        ledger.load_or_bootstrap(_budget(max_usd="100", spent="10"))
        middleware = BudgetMiddleware(_budget(max_usd="100"), ledger=ledger)
        before = ledger.snapshot()

        for _ in range(3):
            observed = middleware.budget_state
            assert observed.limits["run"].max_usd == Decimal("100")
            assert observed.spent["run"] == Decimal("10")

        after = ledger.snapshot()
        assert after.revision == before.revision
        assert after.state.spent["run"] == Decimal("10")
        assert [item.operation for item in after.recent_mutations] == ["bootstrap"]
