"""Process-restart controls for paid portfolio calls and their selected results."""

from __future__ import annotations

import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, read_core_json_artifact_bounded
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.lifecycle import _SearchLifecycleOwner
from polisyos.scientist.methods.search.objective import CompositeObjective
from polisyos.scientist.methods.search.portfolio import (
    PortfolioCombination,
    PortfolioSweep,
    PortfolioSweepConfig,
    read_portfolio_sweep_page,
)
from polisyos.scientist.methods.search.portfolio_paid import (
    PortfolioPaidEvaluationOwner,
    PortfolioPaidOutcomeUnknownError,
    create_portfolio_paid_owner_binding,
)
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

from .test_portfolio_search import (
    _FakePortfolioMetrics,
    _NoopGenerator,
    _NoopObjective,
    _portfolio,
    _portfolio_read_limits,
    _sweep_evaluator,
)


def _controller(metrics: Any = None) -> SearchController:
    return SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1), objective=CompositeObjective([_NoopObjective()])
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda *_: (0.0, True),
        stage_b_evaluator=lambda *_: {"simulation_results": {"v": 0.0}},
        metrics=metrics,
    )


def _setup(tmp_path: Path) -> tuple[FileSystemCAS, Path, SelectedArtifactRef]:
    store = FileSystemCAS(tmp_path / "cas")
    path = tmp_path / "ledger.json"
    ledger = FileBudgetLedger(path)
    run = BudgetLedgerProducerRunBinding(
        run_id="portfolio-test",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )
    key = f"nl-run:{run.run_id}"
    ledger.load_or_bootstrap(BudgetState(limits={key: BudgetLimit(key=key, max_usd=Decimal("1"))}))
    selected = create_portfolio_paid_owner_binding(
        store=store, ledger=ledger, run_binding=run, fixed_charge_usd=Decimal("0.10")
    )
    return store, path, selected


def _owner(
    store: FileSystemCAS, path: Path, ref: SelectedArtifactRef
) -> PortfolioPaidEvaluationOwner:
    return PortfolioPaidEvaluationOwner(
        store=store, ledger=FileBudgetLedger(path), binding_ref=ref, limits=_portfolio_read_limits()
    )


def test_paid_checkpoint_reopens_exact_result_without_a_second_call(tmp_path: Path) -> None:
    store, path, ref = _setup(tmp_path)
    calls: list[str] = []

    def evaluate(combo: PortfolioCombination, _context: dict[str, Any]) -> float:
        calls.append(combo.combination_key)
        return float(len(combo.active_policy_ids))

    first = _controller().run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=evaluate,
        max_evaluations=1,
        evaluation_basis="model-v1",
        paid_owner=_owner(store, path, ref),
        checkpoint_store=store,
    )
    assert calls == ["a"] and first.report.total_evaluations == 1
    assert first.checkpoint_ref is not None
    page = read_portfolio_sweep_page(store, first.checkpoint_ref, limits=_portfolio_read_limits())
    assert page.paid_owner_ref == ref and page.evaluation_execution == "durable_paid_owner"
    assert page.coverage == "open_selected_space" and page.best_result is None

    replay_metrics = _FakePortfolioMetrics()
    replay = _controller(replay_metrics).run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=evaluate,
        max_evaluations=1,
        evaluation_basis="model-v1",
        paid_owner=_owner(store, path, ref),
    )
    assert calls == ["a"]
    assert replay.report.total_evaluations == 0 and replay.report.replayed_evaluation_count == 1
    assert replay_metrics.calls[-1]["combinations_evaluated"] == 0
    assert replay[0].objective_value == first[0].objective_value
    assert replay.report.verified_evaluation_count == 0

    continuation = _controller().run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=evaluate,
        max_evaluations=1,
        evaluation_basis="model-v1",
        paid_owner=_owner(store, path, ref),
        checkpoint_store=store,
        continuation_ref=first.checkpoint_ref,
        checkpoint_read_limits=_portfolio_read_limits(),
    )
    assert calls == ["a", "a|b"] and continuation.report.total_evaluations == 1

    alternative = create_portfolio_paid_owner_binding(
        store=store,
        ledger=FileBudgetLedger(path),
        run_binding=BudgetLedgerProducerRunBinding(
            run_id="portfolio-test",
            tenant_id="tenant",
            cell_id="cell",
            profile_id="profile",
            control_job_id="job",
        ),
        fixed_charge_usd=Decimal("0.20"),
    )
    with pytest.raises(ValueError, match="basis mismatch"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=evaluate,
            max_evaluations=1,
            evaluation_basis="model-v1",
            paid_owner=_owner(store, path, alternative),
            checkpoint_store=store,
            continuation_ref=first.checkpoint_ref,
            checkpoint_read_limits=_portfolio_read_limits(),
        )
    assert calls == ["a", "a|b"]

    with pytest.raises(ValueError, match="compute_reservation_event_conflict"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=evaluate,
            max_evaluations=1,
            evaluation_basis="model-v2",
            paid_owner=_owner(store, path, ref),
        )
    assert calls == ["a", "a|b"]

    changed_attempt = create_portfolio_paid_owner_binding(
        store=store,
        ledger=FileBudgetLedger(path),
        run_binding=BudgetLedgerProducerRunBinding(
            run_id="portfolio-test",
            tenant_id="tenant",
            cell_id="cell",
            profile_id="profile",
            control_job_id="another-job",
        ),
        fixed_charge_usd=Decimal("0.10"),
    )
    with pytest.raises(ValueError, match="compute_reservation_event_conflict"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=evaluate,
            max_evaluations=1,
            evaluation_basis="model-v1",
            paid_owner=_owner(store, path, changed_attempt),
        )
    assert calls == ["a", "a|b"]

    records = FileBudgetLedger(path).snapshot().compute_reservations
    first_record = next(
        record
        for record in records.values()
        if record.selected_receipt_ref is not None
        and read_core_json_artifact_bounded(
            store,
            ArtifactRef.model_validate(record.selected_receipt_ref.model_dump(mode="python")),
            limits=_portfolio_read_limits(),
        ).value["active_policy_ids"]
        == ["a"]
    )
    receipt_ref = first_record.selected_receipt_ref
    assert receipt_ref is not None
    receipt = read_core_json_artifact_bounded(
        store,
        ArtifactRef.model_validate(receipt_ref.model_dump(mode="python")),
        limits=_portfolio_read_limits(),
    )
    assert receipt.value["charge_basis"] == "fixed_local_accounting_not_provider_bill"
    digest = str(receipt_ref.artifact_id).removeprefix("sha256:")
    blob = store.root / "artifacts" / "sha256" / digest[:2] / digest[2:4] / f"{digest}.blob"
    blob.unlink()
    with pytest.raises(PortfolioPaidOutcomeUnknownError, match="selected result unavailable"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=evaluate,
            max_evaluations=1,
            evaluation_basis="model-v1",
            paid_owner=_owner(store, path, ref),
        )
    assert calls == ["a", "a|b"]


def test_paid_owner_rejects_inactive_run_budget_before_any_evaluation(tmp_path: Path) -> None:
    store, path, _ref = _setup(tmp_path)
    unselected_run = BudgetLedgerProducerRunBinding(
        run_id="other-run",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )
    inactive_ref = create_portfolio_paid_owner_binding(
        store=store,
        ledger=FileBudgetLedger(path),
        run_binding=unselected_run,
        fixed_charge_usd=Decimal("0.10"),
    )
    calls: list[str] = []
    with pytest.raises(ValueError, match="run budget is not active"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=lambda combo, _context: calls.append(combo.combination_key),
            max_evaluations=1,
            evaluation_basis="model-v1",
            paid_owner=_owner(store, path, inactive_ref),
        )
    assert calls == []


def test_paid_process_crash_keeps_settled_result_and_refuses_unknown_retry(tmp_path: Path) -> None:
    store, path, ref = _setup(tmp_path)
    marker = tmp_path / "paid.txt"
    script = r"""
import os, sys
from pathlib import Path
from polisyos.core.artifacts import FileSystemCAS, CoreJsonReadLimits
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import PolicyPortfolio
from polisyos.scientist.methods.search.portfolio import PortfolioEvaluationResult, PortfolioSweep, PortfolioSweepConfig
from polisyos.scientist.methods.search.portfolio_paid import PortfolioPaidEvaluationOwner
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
root, ledger_path, ref_json, marker = sys.argv[1:]
store = FileSystemCAS(Path(root))
ref = SelectedArtifactRef.model_validate_json(ref_json)
limits = CoreJsonReadLimits(max_bytes=131072, max_depth=64, max_elements=20000, max_manifest_bytes=131072)
owner = PortfolioPaidEvaluationOwner(store=store, ledger=FileBudgetLedger(Path(ledger_path)), binding_ref=ref, limits=limits)
portfolio = PolicyPortfolio(portfolio_id="portfolio_a", policies=[PolicySpec(policy_id=k) for k in ("a", "b", "c")], required_policies=["a"], excluded_pairs=[("b", "c")], max_active_policies=2)
def paid(combo):
    with Path(marker).open("a") as output:
        output.write(combo.combination_key + "\n")
        output.flush()
        os.fsync(output.fileno())
    if combo.combination_key == "a|b":
        os._exit(79)
    return PortfolioEvaluationResult(combination=combo, objective_value=float(len(combo.active_policy_ids)))
config = PortfolioSweepConfig(portfolio=portfolio, max_combinations=3, evaluation_basis="model-v1", evaluation_execution="durable_paid_owner", paid_owner_ref=ref)
PortfolioSweep(config).run(paid, paid_owner=owner)
"""
    child = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            script,
            str(store.root),
            str(path),
            ref.model_dump_json(),
            str(marker),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert child.returncode == 79, child.stderr
    assert marker.read_text().splitlines() == ["a", "a|b"]
    before = FileBudgetLedger(path).snapshot().compute_reservations
    assert sorted(item.status for item in before.values()) == ["reserved", "settled"]
    calls: list[str] = []

    def replay_callback(combo: PortfolioCombination, _context: dict[str, Any]) -> float:
        calls.append(combo.combination_key)
        return 99.0

    with pytest.raises(PortfolioPaidOutcomeUnknownError, match="outcome unknown"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=replay_callback,
            max_evaluations=3,
            evaluation_basis="model-v1",
            paid_owner=_owner(store, path, ref),
        )
    assert calls == [] and marker.read_text().splitlines() == ["a", "a|b"]
    after = FileBudgetLedger(path).snapshot().compute_reservations
    assert sorted(item.status for item in after.values()) == ["settled", "unknown"]
    recovered = _controller().run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=replay_callback,
        max_evaluations=1,
        evaluation_basis="model-v1",
        paid_owner=_owner(store, path, ref),
    )
    assert (
        recovered.report.total_evaluations == 0 and recovered.report.replayed_evaluation_count == 1
    )
    assert recovered[0].objective_value == 1.0 and calls == []


def test_paid_owner_refuses_forged_mode_and_changed_context(tmp_path: Path) -> None:
    store, path, ref = _setup(tmp_path)
    with pytest.raises(ValueError, match="selected durable owner"):
        PortfolioSweep(
            PortfolioSweepConfig(
                portfolio=_portfolio(),
                evaluation_basis="model-v1",
                evaluation_execution="durable_paid_owner",
                paid_owner_ref=ref,
            )
        ).run(lambda _: pytest.fail("unowned call"))

    def mutate(_combo: PortfolioCombination, context: dict[str, Any]) -> float:
        context["budget"]["limit"] = 2
        return 1.0

    with pytest.raises(ValueError, match="basis changed"):
        _controller().run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=mutate,
            max_evaluations=1,
            evaluation_basis="model-v1",
            initial_context={"budget": {"limit": 1}},
            paid_owner=_owner(store, path, ref),
        )
    assert {
        item.status for item in FileBudgetLedger(path).snapshot().compute_reservations.values()
    } == {"unknown"}


def test_paid_callback_does_not_establish_number_or_price_of_external_effects(
    tmp_path: Path,
) -> None:
    store, path, ref = _setup(tmp_path)
    external_effects: list[str] = []

    def evaluator(_combo: PortfolioCombination, _context: dict[str, Any]) -> float:
        external_effects.extend(["external-1", "external-2"])
        return 1.0

    first = _controller().run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=evaluator,
        max_evaluations=1,
        evaluation_basis="model-v1",
        paid_owner=_owner(store, path, ref),
    )
    assert external_effects == ["external-1", "external-2"]
    assert first.report.paid_charge_authority == "not_established"
    assert first.report.effect_safety == "not_established"
    replay = _controller().run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=evaluator,
        max_evaluations=1,
        evaluation_basis="model-v1",
        paid_owner=_owner(store, path, ref),
    )
    assert external_effects == ["external-1", "external-2"]
    assert replay.report.replayed_evaluation_count == 1
    assert replay.report.paid_charge_authority == "not_established"
    assert replay.report.effect_safety == "not_established"


def test_standalone_candidate_replay_never_claims_effect_safety() -> None:
    sweep = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=1,
            evaluation_basis="candidate-v1",
            evaluation_execution="caller_asserted_pure",
        )
    )
    first = sweep.run(_sweep_evaluator)
    assert first.next_cursor is not None
    second = sweep.run(_sweep_evaluator, continuation=first.next_cursor)
    assert first.effect_safety == second.effect_safety == "not_established"
    assert second.coverage == "open_selected_space"


def test_paid_parameter_cells_preserve_boolean_and_integer_identity(tmp_path: Path) -> None:
    store, path, ref = _setup(tmp_path)
    config = PortfolioSweepConfig(
        portfolio=_portfolio(),
        max_combinations=1,
        parameter_grid={"a.rate": [True, 1]},
        evaluation_basis="model-v1",
        evaluation_execution="durable_paid_owner",
        paid_owner_ref=ref,
    )
    calls: list[type[Any]] = []

    def evaluate(combo: PortfolioCombination) -> Any:
        calls.append(type(combo.parameter_overrides["a"]["rate"]))
        return _sweep_evaluator(combo)

    first = PortfolioSweep(config).run(evaluate, paid_owner=_owner(store, path, ref))
    assert calls == [bool, int]
    assert len({row.combination.combination_key for row in first.all_results}) == 2
    replay = PortfolioSweep(config).run(evaluate, paid_owner=_owner(store, path, ref))
    assert calls == [bool, int]
    assert replay.replayed_evaluation_count == 2 and replay.total_evaluations == 0


@pytest.mark.parametrize("with_paid_owner", [True, False])
def test_protected_search_refuses_paid_owner_without_live_bridge(
    tmp_path: Path, with_paid_owner: bool
) -> None:
    store, path, ref = _setup(tmp_path)
    ledger = FileBudgetLedger(path)
    budget_owner = BudgetMiddleware(ledger.load(), ledger=ledger)
    binding = BudgetLedgerProducerRunBinding(
        run_id="portfolio-test",
        tenant_id="tenant",
        cell_id="cell",
        profile_id="profile",
        control_job_id="job",
    )
    config = SearchConfig(
        stopping=MaxIterations(1),
        objective=CompositeObjective([_NoopObjective()]),
        producer_settlement_store=budget_owner,
        producer_run_binding=binding,
    )
    lifecycle = _SearchLifecycleOwner(
        config=config,
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda *_: (0.0, True),
        stage_b_evaluator=lambda *_: {"simulation_results": {"v": 0.0}},
        bound_owner_validator=lambda *_: None,
    )
    calls: list[str] = []
    with budget_owner.producer_run_binding_scope(binding, control_job_attempt=1):
        with pytest.raises(ValueError, match="live producer ownership bridge"):
            lifecycle.run_portfolio_search(
                portfolio=_portfolio(),
                evaluator=lambda combo, _ctx: calls.append(combo.combination_key),
                evaluation_basis="model-v1",
                paid_owner=_owner(store, path, ref) if with_paid_owner else None,
                evaluation_execution="not_established"
                if with_paid_owner
                else "caller_asserted_pure",
            )
    assert calls == [] and FileBudgetLedger(path).snapshot().compute_reservations == {}
