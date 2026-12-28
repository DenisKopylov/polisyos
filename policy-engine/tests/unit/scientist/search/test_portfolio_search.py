from __future__ import annotations

import gc
import itertools
import json
import subprocess
import sys
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import PolicyPortfolio
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveValue,
    OptimizationDirection,
)
from polisyos.scientist.methods.search.portfolio import (
    DEFAULT_PORTFOLIO_SEARCH_PROFILE,
    PortfolioCombination,
    PortfolioEvaluationResult,
    PortfolioSearchMode,
    PortfolioSearchProfile,
    PortfolioSearchSpace,
    PortfolioSearchUnsupportedError,
    PortfolioSweep,
    PortfolioSweepConfig,
    PortfolioSweepReport,
    _PortfolioEnumerationLimitExceeded,
    _StoredPortfolioPage,
)
from polisyos.scientist.methods.search.stopping import MaxIterations


class _NoopObjective:
    @property
    def name(self) -> str:
        return "noop"

    @property
    def direction(self) -> OptimizationDirection:
        return OptimizationDirection.MINIMIZE

    def evaluate(self, results: dict[str, Any]) -> ObjectiveValue:
        return ObjectiveValue(
            name="noop",
            raw_value=float(results.get("v", 0.0)),
            direction=self.direction,
        )


class _NoopGenerator:
    def generate(self, history, current_best, context):
        del history, current_best, context
        return {"semantic": {"interventions": []}}


class _FakePortfolioMetrics:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def record_portfolio_search(
        self,
        *,
        portfolio_id: str,
        combinations_evaluated: int,
        best_objective: float | None,
    ) -> None:
        self.calls.append(
            {
                "portfolio_id": portfolio_id,
                "combinations_evaluated": combinations_evaluated,
                "best_objective": best_objective,
            }
        )


def _portfolio_read_limits() -> CoreJsonReadLimits:
    return CoreJsonReadLimits(
        max_bytes=128 * 1024, max_depth=64, max_elements=20_000, max_manifest_bytes=128 * 1024
    )


def _portfolio() -> PolicyPortfolio:
    return PolicyPortfolio(
        portfolio_id="portfolio_a",
        policies=[
            PolicySpec(policy_id="a"),
            PolicySpec(policy_id="b"),
            PolicySpec(policy_id="c"),
        ],
        required_policies=["a"],
        excluded_pairs=[("b", "c")],
        max_active_policies=2,
    )


def test_portfolio_search_space_filters_constraints() -> None:
    space = PortfolioSearchSpace(_portfolio(), enumeration_limit=20)
    combos = space.enumerate_combinations()
    keys = {combo.combination_key for combo in combos}
    assert "a" in keys
    assert "a|b" in keys
    assert "a|c" in keys
    assert "a|b|c" not in keys


def test_portfolio_page_random_access_preserves_size_major_combination_order() -> None:
    names = [f"p{i}" for i in range(5)]
    space = PortfolioSearchSpace(
        PolicyPortfolio(
            portfolio_id="ordered_pages",
            policies=[PolicySpec(policy_id=name) for name in names],
        )
    )
    actual: list[frozenset[str]] = []
    start_index = 0
    while True:
        page = space.enumerate_page(
            start_index=start_index, max_combinations=32, inspection_limit=7
        )
        actual.extend(row.active_policy_ids for row in page.combinations)
        assert page.start_index == start_index
        assert page.total_subsets == 32
        if page.next_index is None:
            break
        assert page.next_index == start_index + page.inspected
        start_index = page.next_index

    expected = [
        frozenset(subset)
        for size in range(len(names) + 1)
        for subset in itertools.combinations(names, size)
    ]
    assert actual == expected


def test_portfolio_bounded_page_handles_thousands_without_a_cardinality_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from polisyos.scientist.methods.search import portfolio as portfolio_module

    names = [f"p{i}" for i in range(1_000)]
    portfolio = PolicyPortfolio.model_construct(
        portfolio_id="large_resolved_roster",
        policies=[PolicySpec(policy_id=name) for name in names],
    )
    space = PortfolioSearchSpace.__new__(PortfolioSearchSpace)
    space.portfolio = portfolio
    space.enumeration_limit = 10
    space._portfolio_state = portfolio.model_dump(mode="python")
    space._all_ids = names
    space._required = set()
    space._excluded = set()
    space._optional = names
    monkeypatch.setattr(space, "_is_valid", lambda _active: True)
    monkeypatch.setattr(
        portfolio_module,
        "math",
        SimpleNamespace(comb=lambda *_args, **_kwargs: pytest.fail("cardinality table built")),
    )

    page = space.enumerate_page(max_combinations=1, inspection_limit=1)

    assert page.total_subsets == 1 << 1_000
    assert page.inspected == 1 and page.next_index == 1
    assert page.combinations[0].active_policy_ids == frozenset()


@pytest.mark.parametrize(
    ("profile_limit", "requested_limit", "expected_limit", "expected_coverage"),
    [
        (2, None, 2, "open_selected_space"),
        (4, None, 4, "complete_selected_space"),
        (4, 2, 2, "open_selected_space"),
        (2, 4, 4, "complete_selected_space"),
    ],
)
def test_owner_profile_and_override_match_public_and_direct_search(
    profile_limit: int,
    requested_limit: int | None,
    expected_limit: int,
    expected_coverage: str,
) -> None:
    profile = PortfolioSearchProfile(
        profile_id="selected", version="2", enumeration_limit=profile_limit
    )
    portfolio = _portfolio()
    direct = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio, search_profile=profile, enumeration_limit=requested_limit
        )
    ).run(_sweep_evaluator)
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1), objective=CompositeObjective([_NoopObjective()])
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda *_: (0.0, True),
        stage_b_evaluator=lambda *_: {"simulation_results": {"v": 0.0}},
    )
    public = controller.run_portfolio_search(
        portfolio=portfolio,
        evaluator=lambda combo, _context: _sweep_evaluator(combo),
        search_profile=profile,
        enumeration_limit=requested_limit,
    ).report
    assert (
        PortfolioSearchSpace(portfolio, search_profile=profile).enumeration_limit == profile_limit
    )
    assert public.applied_enumeration_limit == direct.applied_enumeration_limit == expected_limit
    assert public.search_profile_id == direct.search_profile_id == "selected"
    assert public.search_profile_version == direct.search_profile_version == "2"
    assert public.total_subsets == direct.total_subsets == 3
    assert public.inspected_subsets == direct.inspected_subsets == min(expected_limit, 3)
    assert public.coverage == direct.coverage == expected_coverage
    assert public.coverage_reasons == direct.coverage_reasons
    assert [row.combination.combination_key for row in public.all_results] == [
        row.combination.combination_key for row in direct.all_results
    ]
    assert public.evaluation_authority == "not_established"
    assert public.joint_effect_coverage == "not_established"
    assert PortfolioSweepConfig(portfolio=portfolio).applied_enumeration_limit == (
        DEFAULT_PORTFOLIO_SEARCH_PROFILE.enumeration_limit
    )
    config = PortfolioSweepConfig(portfolio=portfolio, search_profile=profile)
    replacement = replace(profile, enumeration_limit=profile_limit + 1)
    assert (
        replace(config, search_profile=replacement).applied_enumeration_limit == profile_limit + 1
    )
    explicit = replace(config, enumeration_limit=1)
    assert replace(explicit, search_profile=replacement).applied_enumeration_limit == 1


def test_portfolio_profile_public_facade_and_refusal_report() -> None:
    from polisyos.scientist.methods.search import (
        DEFAULT_PORTFOLIO_SEARCH_PROFILE as FACADE_DEFAULT,
    )
    from polisyos.scientist.methods.search import PortfolioSearchProfile as FacadeProfile

    assert FacadeProfile is PortfolioSearchProfile
    assert FACADE_DEFAULT is DEFAULT_PORTFOLIO_SEARCH_PROFILE
    profile = FacadeProfile(profile_id="small", version="2", enumeration_limit=3)
    portfolio = PolicyPortfolio(portfolio_id="unresolved", policy_refs=["sha256:" + "a" * 64])
    report = PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio, search_profile=profile)).run(
        lambda _combo: pytest.fail("unresolved portfolio must not be evaluated")
    )
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_policy_references_unresolved",)
    assert (report.search_profile_id, report.search_profile_version) == ("small", "2")
    assert report.applied_enumeration_limit == 3


def test_portfolio_profile_survives_bounded_checkpoint_read_and_legacy_remains_readable(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS, ProducerInfo, PutOptions, SchemaInfo
    from polisyos.core.canon import CanonSpec
    from polisyos.scientist.methods.search.portfolio import (
        read_portfolio_sweep_page,
        save_portfolio_sweep_page,
    )

    profile = PortfolioSearchProfile(profile_id="custom", version="2", enumeration_limit=4)
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            search_profile=profile,
            enumeration_limit=1,
            evaluation_basis="fixture-evaluator",
            evaluation_execution="caller_asserted_pure",
        )
    ).run(_sweep_evaluator)
    store = FileSystemCAS(tmp_path / "cas")
    ref = save_portfolio_sweep_page(store, report)
    reopened = read_portfolio_sweep_page(store, ref, limits=_portfolio_read_limits())
    assert (reopened.search_profile_id, reopened.search_profile_version) == ("custom", "2")
    assert reopened.search_profile_default_limit == 4
    assert reopened.applied_enumeration_limit == 1
    assert reopened.search_profile_provenance == "consumer_asserted"
    assert reopened.coverage == "open_selected_space" and reopened.best_result is None
    forged = json.loads(store.get_bytes(ref))
    forged["search_profile"]["profile_id"] = "  "
    forged_ref = store.put_json(
        forged,
        PutOptions(
            kind="search.portfolio.evaluation_page",
            media_type="application/json",
            schema=SchemaInfo(name="search.portfolio.evaluation_page", version="1.1.0"),
            producer=ProducerInfo(
                component="polisyos.scientist.methods.search.portfolio", version="1.1.0"
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="profile identity is invalid"):
        read_portfolio_sweep_page(store, forged_ref, limits=_portfolio_read_limits())
    with pytest.raises(ValueError, match="profile is incomplete"):
        save_portfolio_sweep_page(store, replace(report, search_profile_id=None))

    legacy = replace(
        report,
        search_profile_id=None,
        search_profile_version=None,
        search_profile_default_limit=None,
        applied_enumeration_limit=None,
        search_profile_provenance="not_established",
    )
    old_ref = save_portfolio_sweep_page(store, legacy)
    old_page = read_portfolio_sweep_page(store, old_ref, limits=_portfolio_read_limits())
    assert old_page.search_profile_id is None
    assert old_page.search_profile_provenance == "not_established"


def test_resolved_wide_portfolio_page_roundtrips_exact_counts_and_rejects_mutations(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS, ProducerInfo, PutOptions, SchemaInfo
    from polisyos.core.canon import CanonSpec
    from polisyos.scientist.methods.search.portfolio import (
        read_portfolio_sweep_page,
        save_portfolio_sweep_page,
    )
    from polisyos.scientist.methods.search.portfolio_resolution import resolve_policy_portfolio

    store = FileSystemCAS(tmp_path / "cas")
    refs = tuple(
        store.put_json(
            PolicySpec(policy_id=f"p{i:03}").model_dump(mode="json"),
            PutOptions(kind="ir.policy_spec", media_type="application/json"),
            return_selected_profile=True,
        )
        for i in range(54)
    )
    source = PolicyPortfolio(
        portfolio_id="wide_resolved_portfolio",
        policy_refs=[str(ref.artifact_id) for ref in refs],
    )
    resolved = resolve_policy_portfolio(
        store, source, selected_refs=refs, limits=_portfolio_read_limits()
    )
    sweep = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=resolved,
            max_combinations=1,
            enumeration_limit=1,
            evaluation_basis="wide-policy-roster-v1",
            evaluation_execution="caller_asserted_pure",
        )
    )
    first_report = sweep.run(_sweep_evaluator)
    assert first_report.total_subsets == 1 << 54
    assert first_report.start_index == 0 and first_report.next_cursor is not None
    assert first_report.next_cursor.next_index == 1
    first_ref = save_portfolio_sweep_page(store, first_report)
    payload = json.loads(store.get_bytes(first_ref))
    assert payload["schema_version"] == "1.3.0"
    assert payload["total_subsets"] == hex(1 << 54)
    first_restored = read_portfolio_sweep_page(store, first_ref, limits=_portfolio_read_limits())
    assert first_restored.total_subsets == 1 << 54
    assert first_restored.start_index == 0
    assert first_restored.next_cursor is not None and first_restored.next_cursor.next_index == 1

    high_cursor = replace(first_report.next_cursor, next_index=1 << 53)
    high_report = sweep.run(_sweep_evaluator, continuation=high_cursor)
    assert high_report.start_index == 1 << 53
    assert (
        high_report.next_cursor is not None and high_report.next_cursor.next_index == (1 << 53) + 1
    )
    high_ref = save_portfolio_sweep_page(store, high_report)
    high_payload = json.loads(store.get_bytes(high_ref))
    assert high_payload["start_index"] == hex(1 << 53)
    assert high_payload["next_index"] == hex((1 << 53) + 1)
    high_restored = read_portfolio_sweep_page(store, high_ref, limits=_portfolio_read_limits())
    assert high_restored.start_index == 1 << 53
    assert high_restored.next_cursor is not None
    assert high_restored.next_cursor.next_index == (1 << 53) + 1

    def put_wide_page(value: dict[str, object]):
        return store.put_json(
            value,
            PutOptions(
                kind="search.portfolio.evaluation_page",
                media_type="application/json",
                schema=SchemaInfo(name="search.portfolio.evaluation_page", version="1.3.0"),
                producer=ProducerInfo(
                    component="polisyos.scientist.methods.search.portfolio", version="1.3.0"
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    wide_inspection = dict(payload)
    wide_inspection["inspected_subsets"] = hex(1 << 53)
    wide_inspection["next_index"] = hex(1 << 53)
    # This wire-only control exercises the count decoder without claiming that
    # this one-result test fixture actually inspected that many combinations.
    inspected_page = read_portfolio_sweep_page(
        store, put_wide_page(wide_inspection), limits=_portfolio_read_limits()
    )
    assert inspected_page.inspected_subsets == 1 << 53
    assert inspected_page.next_cursor is not None
    assert inspected_page.next_cursor.next_index == 1 << 53

    aliased_count = dict(payload)
    aliased_count["total_subsets"] = f"0x0{(1 << 54):x}"
    with pytest.raises(ValueError, match="wide page count is not canonical"):
        read_portfolio_sweep_page(
            store, put_wide_page(aliased_count), limits=_portfolio_read_limits()
        )

    downgraded = dict(payload)
    downgraded["schema_version"] = "1.2.0"
    downgraded["results"] = []
    with pytest.raises(ValueError, match="historical portfolio page counts"):
        _StoredPortfolioPage.model_validate(downgraded)

    # A durable page cannot lose the profile that binds its execution budget.
    paid_without_profile = {
        **payload,
        "evaluation_execution": "durable_paid_owner",
        "paid_owner_ref": refs[0].model_dump(mode="json"),
        "results": [],
    }
    paid_without_profile.pop("search_profile")
    with pytest.raises(ValueError, match="wide page execution schema relation mismatch"):
        _StoredPortfolioPage.model_validate(paid_without_profile)

    changed_total = dict(payload)
    changed_total["total_subsets"] = hex((1 << 54) - 1)
    changed_total_report = read_portfolio_sweep_page(
        store, put_wide_page(changed_total), limits=_portfolio_read_limits()
    )
    with pytest.raises(ValueError, match="subset coverage mismatch"):
        sweep.reconcile_pages([changed_total_report])

    changed_offset = dict(payload)
    changed_offset["start_index"] = 1
    changed_offset["next_index"] = 2
    changed_offset_report = read_portfolio_sweep_page(
        store, put_wide_page(changed_offset), limits=_portfolio_read_limits()
    )
    with pytest.raises(ValueError, match="basis or sequence mismatch"):
        sweep.reconcile_pages([changed_offset_report])


@pytest.mark.parametrize("mutation", ["policy_roster", "required_policies", "excluded_pairs"])
def test_search_space_refuses_in_place_portfolio_changes(mutation: str) -> None:
    portfolio = _portfolio()
    space = PortfolioSearchSpace(portfolio, enumeration_limit=20)
    assert space.unsupported_reasons == ()

    if mutation == "policy_roster":
        portfolio.policies.append(PolicySpec(policy_id="d"))
    elif mutation == "required_policies":
        portfolio.required_policies[:] = ["b"]
    else:
        portfolio.excluded_pairs.append(("a", "b"))

    assert space.unsupported_reasons == ("portfolio_definition_changed",)
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        space.enumerate_combinations()
    assert exc_info.value.reasons == ("portfolio_definition_changed",)


def test_search_distinguishes_an_unestablished_roster_from_empty_selection() -> None:
    absent_roster = PolicyPortfolio(portfolio_id="absent_roster")
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        PortfolioSearchSpace(absent_roster).enumerate_combinations()
    assert exc_info.value.reasons == ("portfolio_roster_not_established",)

    resolved_roster = PolicyPortfolio(
        portfolio_id="resolved_roster",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )
    combinations = PortfolioSearchSpace(resolved_roster).enumerate_combinations()
    assert frozenset() in {combo.active_policy_ids for combo in combinations}


def test_portfolio_greedy_search_starts_from_the_empty_mandatory_set() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="greedy_baseline",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    assert portfolio.total_benefit({"a": 2.0, "b": 5.0}, active_policy_ids=set()) == 0.0
    combinations = PortfolioSearchSpace(portfolio).greedy_combinations(
        base_benefits={"a": 2.0, "b": 5.0},
        max_combinations=2,
    )

    assert combinations[0].active_policy_ids == frozenset()
    assert combinations[1].active_policy_ids == frozenset({"b"})


def test_portfolio_greedy_search_refuses_an_infeasible_initial_required_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = PortfolioSearchSpace(_portfolio())
    monkeypatch.setattr(space, "_is_valid", lambda _active: False)

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        space.greedy_combinations(base_benefits={"a": 1.0, "b": 2.0, "c": 3.0}, max_combinations=3)
    assert exc_info.value.reasons == ("portfolio_required_set_not_feasible",)


@pytest.mark.parametrize(
    ("base_benefits", "reason"),
    [
        ({"a": 1.0, "b": 2.0}, "portfolio_benefit_basis_incomplete"),
        (
            {"a": 1.0, "b": 2.0, "c": 3.0, "foreign": 4.0},
            "portfolio_benefit_basis_foreign",
        ),
    ],
)
def test_portfolio_greedy_search_requires_a_complete_local_benefit_basis(
    base_benefits: dict[str, float], reason: str
) -> None:
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        PortfolioSearchSpace(_portfolio()).greedy_combinations(
            base_benefits=base_benefits,
            max_combinations=3,
        )

    assert exc_info.value.reasons == (reason,)


@pytest.mark.parametrize(
    "benefit",
    [
        pytest.param(True, id="boolean"),
        pytest.param("1.0", id="numeric-string"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param(10**1000, id="unrepresentable-integer"),
    ],
)
def test_portfolio_greedy_search_refuses_invalid_benefit_values(benefit: object) -> None:
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        PortfolioSearchSpace(_portfolio()).greedy_combinations(
            base_benefits={"a": benefit, "b": 2.0, "c": 3.0},
            max_combinations=3,
        )

    assert exc_info.value.reasons == ("portfolio_benefit_values_invalid",)


def test_removing_a_foreign_benefit_restores_greedy_search() -> None:
    base_benefits = {"a": 1.0, "b": 2.0, "c": 3.0, "foreign": 4.0}
    search_space = PortfolioSearchSpace(_portfolio())

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        search_space.greedy_combinations(base_benefits=base_benefits, max_combinations=2)
    assert exc_info.value.reasons == ("portfolio_benefit_basis_foreign",)

    del base_benefits["foreign"]
    assert search_space.greedy_combinations(base_benefits=base_benefits, max_combinations=2)


def test_combination_key_binds_parameter_overrides_without_becoming_an_evaluation_key() -> None:
    first = PortfolioCombination(
        active_policy_ids=frozenset({"a", "b"}),
        parameter_overrides={"b": {"rate": "0.2"}, "a": {"amount": 3}},
    )
    same = PortfolioCombination(
        active_policy_ids=frozenset({"b", "a"}),
        parameter_overrides={"a": {"amount": 3}, "b": {"rate": "0.2"}},
    )
    changed = PortfolioCombination(
        active_policy_ids=frozenset({"a", "b"}),
        parameter_overrides={"a": {"amount": 3}, "b": {"rate": "0.3"}},
    )

    assert first.combination_key == same.combination_key
    assert first.combination_key != changed.combination_key
    assert first.combination_key.startswith("a|b#sha256:")


def test_portfolio_search_space_enumeration_limit() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="large",
        policies=[PolicySpec(policy_id=f"p{i}") for i in range(5)],
    )
    space = PortfolioSearchSpace(portfolio, enumeration_limit=10)
    with pytest.raises(_PortfolioEnumerationLimitExceeded, match="exceeded enumeration limit"):
        _ = space.enumerate_combinations()


def test_sampling_propagates_unrelated_enumeration_worded_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = PortfolioSearchSpace(_portfolio(), enumeration_limit=20)

    def fail(_active: set[str]) -> bool:
        raise ValueError("unrelated input exceeded enumeration limit wording")

    monkeypatch.setattr(space, "_is_valid", fail)
    with pytest.raises(ValueError, match="unrelated input"):
        space.sample_combinations(1)


def test_search_controller_portfolio_mode() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )

    portfolio = _portfolio()

    def evaluator(combination: PortfolioCombination, context: dict[str, Any]) -> dict[str, Any]:
        del context
        # Prefer larger valid combinations for this synthetic test.
        return {
            "objective_value": float(len(combination.active_policy_ids)),
            "n_active": len(combination.active_policy_ids),
        }

    results = controller.run_portfolio_search(
        portfolio=portfolio,
        evaluator=evaluator,
        mode=PortfolioSearchMode.ENUMERATE.value,
        max_evaluations=10,
    )

    assert results
    assert results[0].objective_value >= results[-1].objective_value
    assert len(results[0].combination.active_policy_ids) == 2


@pytest.mark.parametrize(
    ("portfolio_kwargs", "reason"),
    [
        ({"total_budget_constraint": 0.0}, "portfolio_cost_evidence_missing"),
        (
            {"policy_refs": ["sha256:" + "a" * 64]},
            "portfolio_policy_references_unresolved",
        ),
    ],
)
def test_legacy_controller_refuses_unsupported_portfolios(
    portfolio_kwargs: dict[str, object], reason: str
) -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )
    portfolio = PolicyPortfolio(
        portfolio_id="legacy_unsupported_portfolio",
        policies=[PolicySpec(policy_id="a")],
        **portfolio_kwargs,
    )
    calls: list[PortfolioCombination] = []

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        controller.run_portfolio_search(
            portfolio=portfolio,
            evaluator=lambda combination, context: calls.append(combination),
            mode=PortfolioSearchMode.ENUMERATE.value,
        )

    assert exc_info.value.reasons == (reason,)
    assert calls == []


def test_search_controller_portfolio_falls_back_to_sampling_on_cap() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )
    large_portfolio = PolicyPortfolio(
        portfolio_id="large_portfolio",
        policies=[PolicySpec(policy_id=f"p{i}") for i in range(16)],
    )

    results = controller.run_portfolio_search(
        portfolio=large_portfolio,
        evaluator=lambda combo, context: float(len(combo.active_policy_ids)),
        mode=PortfolioSearchMode.ENUMERATE.value,
        max_evaluations=25,
    )

    assert results
    assert len(results) <= 25


def test_search_controller_portfolio_search_accepts_injected_metrics(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "polisyos.scientist.methods.search.controller._default_metrics",
        lambda: (_ for _ in ()).throw(AssertionError("global metrics should not be used")),
    )
    metrics = _FakePortfolioMetrics()
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
        metrics=metrics,
    )

    controller.run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=lambda combo, context: float(len(combo.active_policy_ids)),
        mode=PortfolioSearchMode.ENUMERATE.value,
        max_evaluations=10,
    )

    assert metrics.calls == [
        {
            "portfolio_id": "portfolio_a",
            "combinations_evaluated": 3,
            "best_objective": 2.0,
        }
    ]


def test_portfolio_search_does_not_infer_missing_or_malformed_score_as_zero() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )

    zero_results = controller.run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=lambda combination, context: {"objective_value": 0.0},
        mode=PortfolioSearchMode.ENUMERATE.value,
    )
    assert zero_results
    assert all(result.objective_value == 0.0 for result in zero_results)

    with pytest.raises(ValueError, match="omitted objective_value"):
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=lambda combination, context: {"metrics_only": 1.0},
            mode=PortfolioSearchMode.ENUMERATE.value,
        )

    for malformed in (True, None, "not-a-number", float("inf")):
        with pytest.raises(ValueError, match="finite number"):
            controller.run_portfolio_search(
                portfolio=_portfolio(),
                evaluator=lambda combination, context, value=malformed: {"objective_value": value},
                mode=PortfolioSearchMode.ENUMERATE.value,
            )

    for malformed in (True, None, float("nan")):
        with pytest.raises(ValueError, match="finite number"):
            controller.run_portfolio_search(
                portfolio=_portfolio(),
                evaluator=lambda combination, context, value=malformed: value,
            )

    with pytest.raises(ValueError, match="combination mismatch"):
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=lambda combination, context: PortfolioEvaluationResult(
                combination=PortfolioCombination(frozenset({"outside"})), objective_value=99.0
            ),
        )

    with pytest.raises(ValueError, match="positive integer"):
        controller.run_portfolio_search(
            portfolio=_portfolio(), evaluator=lambda combination, context: 1.0, max_evaluations=0
        )


def test_sweep_cannot_rank_another_policy_or_relabel_a_grid_cell() -> None:
    grid = {"a.rate": [1, 2]}
    sweep = PortfolioSweep(PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid=grid))

    def mutate(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        params = combination.parameter_overrides["a"]
        assert isinstance(params, dict)
        params["rate"] = True  # Compares equal to 1 under ordinary mapping equality.
        return _sweep_evaluator(combination)

    with pytest.raises(ValueError, match="combination mismatch"):
        sweep.run(mutate)
    with pytest.raises(ValueError, match="combination mismatch"):
        sweep.run(lambda _: _sweep_evaluator(PortfolioCombination(frozenset({"foreign"}))))
    assert grid == {"a.rate": [1, 2]}
    report = sweep.run(_sweep_evaluator)
    assert report.coverage == "complete_selected_space"
    assert len({row.combination.combination_key for row in report.all_results}) == 6


@pytest.mark.parametrize("name", ["a", "a.", ".rate", "z.rate"])
def test_sweep_does_not_count_dropped_parameter_axes_as_complete(name: str) -> None:
    config = PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={name: [0, 1]})
    with pytest.raises(ValueError, match="parameter grid"):
        PortfolioSweep(config).run(_sweep_evaluator)


def _sweep_evaluator(combination: PortfolioCombination) -> PortfolioEvaluationResult:
    return PortfolioEvaluationResult(
        combination=combination,
        objective_value=float(len(combination.active_policy_ids)),
    )


def test_sweep_retains_independent_grid_cells_after_caller_mutation() -> None:
    parameter = {"level": [1]}
    config = PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={"a.rate": [parameter]})
    report = PortfolioSweep(config).run(_sweep_evaluator)
    first, second, _ = report.all_results
    original_key = first.combination.combination_key
    parameter["level"][0] = 3
    assert first.combination.combination_key == original_key
    assert first.combination.parameter_overrides["a"]["rate"] == {"level": [1]}
    second.combination.parameter_overrides["a"]["rate"]["level"][0] = 7
    assert first.combination.combination_key == original_key


def test_sweep_rejects_repeated_cells_and_scopes_optional_parameters() -> None:
    duplicate_calls: list[PortfolioCombination] = []
    with pytest.raises(ValueError, match="repeats a selected cell"):
        PortfolioSweep(
            PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={"a.rate": [1, 1]})
        ).run(lambda combination: duplicate_calls.append(combination))
    assert duplicate_calls == []

    observed = []

    def observe(cell: PortfolioCombination) -> PortfolioEvaluationResult:
        assert set(cell.parameter_overrides) <= cell.active_policy_ids
        observed.append(cell)
        return _sweep_evaluator(cell)

    report = PortfolioSweep(
        PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={"b.rate": [1, 2]})
    ).run(observe)
    assert report.coverage == "complete_selected_space"
    assert report.parameter_variants_per_combination is None
    assert dict(report.parameter_variant_counts) == {"a": 1, "a|b": 2, "a|c": 1}
    assert report.total_evaluations == len(observed) == 4


def test_portfolio_sweep_reports_complete_selected_space() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=20,
            enumeration_limit=20,
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "complete_selected_space"
    assert report.coverage_reasons == ()
    assert report.searched_combinations == 3
    assert report.parameter_variants_per_combination == 1
    assert report.total_evaluations == 3


def test_portfolio_sweep_marks_combination_cap_as_open() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=2,
            enumeration_limit=20,
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("combination_limit_exceeded",)
    assert report.searched_combinations == 2
    assert report.total_evaluations == 2


def test_portfolio_sweep_marks_enumeration_fallback_as_open() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="bounded_large",
        policies=[PolicySpec(policy_id=f"p{index}") for index in range(5)],
    )
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            max_combinations=4,
            enumeration_limit=4,
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("enumeration_limit_exceeded",)
    assert report.searched_combinations == 4
    assert report.total_evaluations == 4


def test_portfolio_sweep_caps_parameter_grid_and_marks_coverage_open() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=20,
            enumeration_limit=4,
            parameter_grid={
                "a.rate": ["0.1", "0.2", "0.3"],
                "b.rate": ["0.1", "0.2"],
            },
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("parameter_grid_limit_exceeded",)
    assert report.searched_combinations == 3
    # The capped b axis only belongs to a|b. Repeating a and a|c with
    # inactive b settings would hide the third value of a.rate.
    assert report.parameter_variants_per_combination is None
    assert dict(report.parameter_variant_counts) == {"a": 3, "a|b": 4, "a|c": 3}
    assert report.total_evaluations == 10
    assert len({row.combination.combination_key for row in report.all_results}) == 10
    for row in report.all_results:
        cell = row.combination
        assert set(cell.parameter_overrides) <= cell.active_policy_ids
    assert {
        row.combination.parameter_overrides["a"]["rate"]
        for row in report.all_results
        if row.combination.active_policy_ids == {"a"}
    } == {"0.1", "0.2", "0.3"}


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        (PortfolioSearchMode.SAMPLE, "sampling_requested"),
        (PortfolioSearchMode.GREEDY, "greedy_requested"),
    ],
)
def test_non_exhaustive_modes_keep_open_coverage(mode: PortfolioSearchMode, reason: str) -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=mode,
            max_combinations=2,
            enumeration_limit=20,
            base_benefits=(
                {"a": 1.0, "b": 2.0, "c": 3.0} if mode is PortfolioSearchMode.GREEDY else None
            ),
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == (reason,)
    assert report.searched_combinations == 2
    assert report.total_evaluations == 2


def test_greedy_sweep_without_a_benefit_basis_stays_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []

    def evaluator(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        calls.append(combination)
        return _sweep_evaluator(combination)

    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=PortfolioSearchMode.GREEDY,
        )
    ).run(evaluator)

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_benefit_basis_incomplete",)
    assert report.searched_combinations == 0
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_sweep_marks_absent_policy_roster_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []
    report = PortfolioSweep(
        PortfolioSweepConfig(portfolio=PolicyPortfolio(portfolio_id="absent_roster"))
    ).run(lambda combination: calls.append(combination))

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_roster_not_established",)
    assert report.searched_combinations == 0
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_greedy_sweep_invalid_basis_stays_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=PortfolioSearchMode.GREEDY,
            base_benefits={"a": True, "b": 2.0, "c": 3.0},
        )
    ).run(lambda combination: calls.append(combination))

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_benefit_values_invalid",)
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_greedy_refuses_overflow_even_if_only_the_required_set_fits() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="all_required",
        policies=[PolicySpec(policy_id=name) for name in ("a", "b")],
        required_policies=["a", "b"],
    )
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            combination_mode=PortfolioSearchMode.GREEDY,
            max_combinations=1,
            base_benefits={"a": 1e308, "b": 1e308},
        )
    ).run(lambda _: pytest.fail("nonfinite required baseline was evaluated"))
    assert report.coverage_reasons == ("portfolio_benefit_total_nonfinite",)
    assert report.best_result is None and report.total_evaluations == 0


def test_greedy_sweep_nonfinite_total_stays_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=PortfolioSearchMode.GREEDY,
            base_benefits={"a": 1e308, "b": 1e308, "c": 3.0},
        )
    ).run(lambda combination: calls.append(combination))

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_benefit_total_nonfinite",)
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_sweep_refuses_portfolio_definition_mutated_by_evaluator() -> None:
    portfolio = _portfolio()
    sweep = PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio))
    changed = False

    def mutate(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        nonlocal changed
        if not changed:
            portfolio.excluded_pairs.append(("a", "b"))
            changed = True
        return _sweep_evaluator(combination)

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        sweep.run(mutate)
    assert exc_info.value.reasons == ("portfolio_definition_changed",)


def test_empty_parameter_grid_has_no_complete_coverage_claim() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=20,
            enumeration_limit=20,
            parameter_grid={"a.rate": []},
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("parameter_grid_empty",)
    assert report.searched_combinations == 3
    assert report.parameter_variants_per_combination == 0
    assert report.total_evaluations == 0


@pytest.mark.parametrize(
    ("portfolio_kwargs", "reason"),
    [
        ({"total_budget_constraint": 0.0}, "portfolio_cost_evidence_missing"),
        (
            {"policy_refs": ["sha256:" + "a" * 64]},
            "portfolio_policy_references_unresolved",
        ),
    ],
)
def test_portfolio_sweep_keeps_unverifiable_constraints_open_without_evaluation(
    portfolio_kwargs: dict[str, object], reason: str
) -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="unsupported_portfolio",
        policies=[PolicySpec(policy_id="a")],
        **portfolio_kwargs,
    )
    calls: list[PortfolioCombination] = []

    def evaluator(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        calls.append(combination)
        return PortfolioEvaluationResult(combination=combination, objective_value=1.0)

    report = PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio)).run(evaluator)

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == (reason,)
    assert report.searched_combinations == 0
    assert report.total_evaluations == 0
    assert report.best_result is None
    assert report.all_results == ()


@pytest.mark.parametrize(
    ("portfolio_kwargs", "reason"),
    [
        ({"total_budget_constraint": 0.0}, "portfolio_cost_evidence_missing"),
        (
            {"policy_refs": ["sha256:" + "a" * 64]},
            "portfolio_policy_references_unresolved",
        ),
    ],
)
@pytest.mark.parametrize(
    "method_name", ["enumerate_combinations", "sample_combinations", "greedy_combinations"]
)
def test_direct_portfolio_search_refuses_unresolved_budget_or_policy_references(
    portfolio_kwargs: dict[str, object], reason: str, method_name: str
) -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="unsupported_portfolio",
        policies=[PolicySpec(policy_id="a")],
        **portfolio_kwargs,
    )
    method = getattr(PortfolioSearchSpace(portfolio), method_name)
    args: tuple[object, ...] = ()
    kwargs: dict[str, object] = {}
    if method_name == "sample_combinations":
        args = (1,)
    elif method_name == "greedy_combinations":
        kwargs = {"base_benefits": {}, "max_combinations": 1}

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        method(*args, **kwargs)
    assert exc_info.value.reasons == (reason,)


def test_legacy_portfolio_report_construction_has_unknown_open_coverage() -> None:
    report = PortfolioSweepReport(total_evaluations=0, best_result=None, all_results=())

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("coverage_not_recorded",)


def test_incremental_controller_search_keeps_every_subset_and_does_not_repeat() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {},
    )
    names = tuple(f"p{index}" for index in range(6))
    portfolio = PolicyPortfolio(
        portfolio_id="six_policies", policies=[PolicySpec(policy_id=name) for name in names]
    )
    observed: set[frozenset[str]] = set()

    def evaluate(combo: PortfolioCombination, context: dict[str, Any]) -> float:
        del context
        assert combo.active_policy_ids not in observed
        observed.add(combo.active_policy_ids)
        return float(
            len(combo.active_policy_ids) + 100 * ({"p3", "p4", "p5"} <= combo.active_policy_ids)
        )

    cursor = None
    pages = []
    while True:
        result = controller.run_portfolio_search(
            portfolio=portfolio,
            evaluator=evaluate,
            max_evaluations=7,
            enumeration_limit=9,
            evaluation_basis="fixed-model-and-score-v1",
            evaluation_execution="caller_asserted_pure",
            continuation=cursor,
        )
        pages.append(result.report)
        assert result.report.evaluation_authority == "not_established"
        assert result.report.joint_effect_coverage == "not_established"
        cursor = result.report.next_cursor
        if cursor is None:
            break

    oracle = {
        frozenset(subset)
        for count in range(len(names) + 1)
        for subset in itertools.combinations(names, count)
    }
    assert observed == oracle and len(observed) == 64
    assert all(page.total_subsets == 64 for page in pages)
    assert all(page.coverage == "open_selected_space" for page in pages)
    assert pages[-1].coverage_reasons == ("prior_results_not_reconciled",)
    assert max(row.objective_value for page in pages for row in page.all_results) == 106
    merged = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            max_combinations=7,
            enumeration_limit=9,
            evaluation_basis="fixed-model-and-score-v1",
            evaluation_execution="caller_asserted_pure",
        )
    )
    full = merged.reconcile_pages(pages)
    assert full.coverage == "open_selected_space"
    assert full.coverage_reasons == ("evaluation_provenance_not_established",)
    assert full.enumeration_coverage == "complete_selected_space"
    assert full.best_result is None
    assert (
        full.candidate_best_result is not None and full.candidate_best_result.objective_value == 106
    )
    assert full.evaluation_authority == full.joint_effect_coverage == "not_established"
    assert len(observed) == 64  # Reconciliation did not call the evaluator again.
    with pytest.raises(ValueError, match="sequence mismatch"):
        merged.reconcile_pages([pages[0], *pages[2:]])
    altered = replace(pages[0], all_results=pages[0].all_results[1:])
    with pytest.raises(ValueError, match="sequence mismatch"):
        merged.reconcile_pages([altered, *pages[1:]])
    forged = [
        replace(
            page,
            all_results=tuple(replace(row, objective_value=1000.0) for row in page.all_results),
        )
        for page in pages
    ]
    unverified = merged.reconcile_pages(forged)
    assert unverified.enumeration_coverage == "complete_selected_space"
    assert unverified.coverage == "open_selected_space" and unverified.best_result is None
    assert unverified.total_evaluations == unverified.verified_evaluation_count == 0
    assert unverified.reported_evaluation_count == 64
    assert unverified.candidate_best_result is not None
    assert unverified.candidate_best_result.objective_value == 1000


def test_continuation_requires_the_same_portfolio_grid_and_evaluation_basis() -> None:
    portfolio = _portfolio()
    config = PortfolioSweepConfig(
        portfolio=portfolio,
        max_combinations=1,
        enumeration_limit=20,
        parameter_grid={"a.rate": [1, 2]},
        evaluation_basis="source-model-score-v1",
        evaluation_execution="caller_asserted_pure",
    )
    first = PortfolioSweep(config).run(_sweep_evaluator)
    assert first.next_cursor is not None

    for changed in (
        PortfolioSweepConfig(
            portfolio=portfolio,
            evaluation_basis="different",
            evaluation_execution="caller_asserted_pure",
        ),
        PortfolioSweepConfig(
            portfolio=portfolio,
            parameter_grid={"a.rate": [1, 3]},
            evaluation_basis="source-model-score-v1",
            evaluation_execution="caller_asserted_pure",
        ),
        PortfolioSweepConfig(portfolio=portfolio, evaluation_execution="caller_asserted_pure"),
    ):
        with pytest.raises(ValueError, match="continuation"):
            PortfolioSweep(changed).run(
                lambda _: pytest.fail("foreign continuation must fail before evaluation"),
                continuation=first.next_cursor,
            )

    portfolio.excluded_pairs.append(("a", "c"))
    with pytest.raises(ValueError, match="basis mismatch"):
        PortfolioSweep(config).run(
            lambda _: pytest.fail("changed policy must fail before evaluation"),
            continuation=first.next_cursor,
        )


def test_unknown_combination_is_not_an_exclusion_or_a_complete_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.ir.loading.portfolio import PortfolioCombinationAssessment

    original = PolicyPortfolio.assess_combination

    def assess(self: PolicyPortfolio, active: set[str]) -> PortfolioCombinationAssessment:
        if active == {"a", "b"}:
            return PortfolioCombinationAssessment("not_established", "shared_resource_unknown")
        return original(self, active)

    monkeypatch.setattr(PolicyPortfolio, "assess_combination", assess)
    report = PortfolioSweep(PortfolioSweepConfig(portfolio=_portfolio())).run(_sweep_evaluator)
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_combination_feasibility_unknown",)
    assert report.unresolved_combinations == (("a|b", "shared_resource_unknown"),)
    assert {row.combination.combination_key for row in report.all_results} == {"a", "a|c"}
    with pytest.raises(PortfolioSearchUnsupportedError):
        PortfolioSearchSpace(_portfolio()).enumerate_combinations()


def test_controller_rejects_changed_or_mutated_context_before_next_evaluation() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1), objective=CompositeObjective([_NoopObjective()])
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {},
    )
    calls: list[int] = []

    def evaluate(combo: PortfolioCombination, context: dict[str, Any]) -> float:
        calls.append(context["budget"]["limit"])
        return float(len(combo.active_policy_ids))

    first = controller.run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=evaluate,
        max_evaluations=1,
        evaluation_basis="same-caller-label",
        evaluation_execution="caller_asserted_pure",
        initial_context={"budget": {"limit": 10}},
    )
    assert first.report.next_cursor is not None and calls == [10]
    with pytest.raises(ValueError, match="basis mismatch"):
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=evaluate,
            max_evaluations=1,
            evaluation_basis="same-caller-label",
            evaluation_execution="caller_asserted_pure",
            initial_context={"budget": {"limit": 11}},
            continuation=first.report.next_cursor,
        )
    assert calls == [10]

    def mutate(combo: PortfolioCombination, context: dict[str, Any]) -> float:
        del combo
        calls.append(context["budget"]["limit"])
        context["budget"]["limit"] = 12
        return 0.0

    with pytest.raises(ValueError, match="basis changed"):
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=mutate,
            evaluation_basis="same-caller-label",
            evaluation_execution="caller_asserted_pure",
            initial_context={"budget": {"limit": 10}},
        )
    assert calls == [10, 10]


def test_grid_mutation_during_evaluation_refuses_partial_results() -> None:
    grid = {"a.rate": [1, 2]}
    sweep = PortfolioSweep(
        PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid=grid, evaluation_basis="v1")
    )

    def mutate(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        grid["a.rate"].append(3)
        return _sweep_evaluator(combination)

    with pytest.raises(ValueError, match="basis changed"):
        sweep.run(mutate)


def test_duplicate_mutated_roster_is_rejected_before_evaluation() -> None:
    portfolio = _portfolio()
    portfolio.policies.append(portfolio.policies[0])
    calls: list[PortfolioCombination] = []
    with pytest.raises(ValueError, match="definition is invalid"):
        PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio)).run(
            lambda combination: calls.append(combination)
        )
    assert calls == []


def test_unresolved_twenty_one_references_do_not_claim_an_empty_search() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="referenced",
        policy_refs=[f"sha256:{index:064x}" for index in range(21)],
    )
    report = PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio)).run(
        lambda _: pytest.fail("an unresolved reference cannot be evaluated")
    )
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_policy_references_unresolved",)
    assert report.best_result is None
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1), objective=CompositeObjective([_NoopObjective()])
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {},
    )
    calls: list[PortfolioCombination] = []
    with pytest.raises(PortfolioSearchUnsupportedError) as refusal:
        controller.run_portfolio_search(
            portfolio=portfolio,
            evaluator=lambda combination, context: calls.append(combination),
        )
    assert refusal.value.reasons == ("portfolio_policy_references_unresolved",)
    assert calls == []


def test_controller_persists_and_resumes_complete_pages_in_real_cas(tmp_path: Path) -> None:
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.scientist.methods.search.portfolio import (
        read_portfolio_sweep_page,
        save_portfolio_sweep_page,
    )

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {},
    )
    portfolio = PolicyPortfolio(
        portfolio_id="persisted_six",
        policies=[PolicySpec(policy_id=f"p{i}") for i in range(6)],
    )
    location = tmp_path / "cas"
    store = FileSystemCAS(location)
    seen: set[frozenset[str]] = set()

    def evaluate(combination: PortfolioCombination, context: dict[str, Any]) -> float:
        del context
        assert combination.active_policy_ids not in seen
        seen.add(combination.active_policy_ids)
        return float(len(combination.active_policy_ids))

    saved_pages = []
    ref = None
    while True:
        results = controller.run_portfolio_search(
            portfolio=portfolio,
            evaluator=evaluate,
            max_evaluations=7,
            enumeration_limit=9,
            evaluation_basis="persisted-model-and-score-v1",
            evaluation_execution="caller_asserted_pure",
            checkpoint_store=store,
            continuation_ref=ref,
            checkpoint_read_limits=_portfolio_read_limits(),
        )
        ref = results.checkpoint_ref
        assert ref is not None and ref.manifest_profile_sha256 is not None
        saved_pages.append(ref)
        if results.report.next_cursor is None:
            break

    reopened = FileSystemCAS(location)
    reports = [
        read_portfolio_sweep_page(reopened, page_ref, limits=_portfolio_read_limits())
        for page_ref in saved_pages
    ]
    assert all(report.coverage == "open_selected_space" for report in reports)
    assert all("coverage_not_recorded" in report.coverage_reasons for report in reports)
    merged = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            max_combinations=7,
            enumeration_limit=9,
            evaluation_basis="persisted-model-and-score-v1",
            evaluation_execution="caller_asserted_pure",
        )
    ).reconcile_pages(reports)
    assert len(seen) == merged.reported_evaluation_count == 64
    assert merged.total_evaluations == merged.verified_evaluation_count == 0
    assert merged.coverage == "open_selected_space"
    assert merged.enumeration_coverage == "complete_selected_space"
    assert merged.evaluation_authority == "not_established"
    assert merged.best_result is None
    assert merged.candidate_best_result is not None
    assert merged.candidate_best_result.objective_value == 6
    page_refs: list[weakref.ReferenceType[PortfolioSweepReport]] = []

    def stream_pages():
        for page_ref in saved_pages:
            page = read_portfolio_sweep_page(reopened, page_ref, limits=_portfolio_read_limits())
            page_refs.append(weakref.ref(page))
            yield page

    compact = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            max_combinations=7,
            enumeration_limit=9,
            evaluation_basis="persisted-model-and-score-v1",
            evaluation_execution="caller_asserted_pure",
        )
    ).reconcile_pages(stream_pages(), retain_results=False)
    gc.collect()
    assert all(page_ref() is None for page_ref in page_refs)
    assert compact.total_evaluations == compact.verified_evaluation_count == 0
    assert compact.reported_evaluation_count == 64 and not compact.details_retained
    assert compact.all_results == compact.parameter_variant_counts == ()
    assert compact.enumeration_coverage == "complete_selected_space"
    assert compact.candidate_best_result is not None
    assert compact.candidate_best_result.objective_value == 6
    with pytest.raises(ValueError, match="all page details"):
        save_portfolio_sweep_page(reopened, compact)
    with pytest.raises(ValueError, match="exact selected manifest"):
        read_portfolio_sweep_page(
            reopened,
            saved_pages[0].model_copy(update={"manifest_profile_sha256": None}),
            limits=_portfolio_read_limits(),
        )
    with pytest.raises(ValueError):
        read_portfolio_sweep_page(
            reopened,
            saved_pages[0],
            limits=CoreJsonReadLimits(
                max_bytes=16, max_depth=64, max_elements=20_000, max_manifest_bytes=128 * 1024
            ),
        )
    with pytest.raises(ValueError, match="basis or sequence mismatch"):
        PortfolioSweep(
            PortfolioSweepConfig(
                portfolio=portfolio,
                enumeration_limit=9,
                evaluation_basis="persisted-model-and-score-v1",
                evaluation_execution="caller_asserted_pure",
            )
        ).reconcile_pages([reports[0], *reports[2:]])
    truncated = replace(reports[0], all_results=reports[0].all_results[:-1])
    truncated_ref = save_portfolio_sweep_page(reopened, truncated)
    bad_page = read_portfolio_sweep_page(reopened, truncated_ref, limits=_portfolio_read_limits())
    with pytest.raises(ValueError, match="evaluation cells mismatch"):
        PortfolioSweep(
            PortfolioSweepConfig(
                portfolio=portfolio,
                enumeration_limit=9,
                evaluation_basis="persisted-model-and-score-v1",
                evaluation_execution="caller_asserted_pure",
            )
        ).reconcile_pages([bad_page, *reports[1:]])
    forged = replace(
        reports[0],
        coverage="complete_selected_space",
        coverage_reasons=(),
        inspected_subsets=0,
        all_results=(),
        next_cursor=None,
    )
    forged_ref = save_portfolio_sweep_page(reopened, forged)
    forged_read = read_portfolio_sweep_page(reopened, forged_ref, limits=_portfolio_read_limits())
    assert forged_read.coverage == "open_selected_space"
    assert "coverage_not_recorded" in forged_read.coverage_reasons
    blob, _ = reopened._paths(saved_pages[0].artifact_id)
    original = blob.read_bytes()
    blob.write_bytes(original + b" ")
    with pytest.raises(ValueError):
        read_portfolio_sweep_page(reopened, saved_pages[0], limits=_portfolio_read_limits())


def test_checkpoint_failure_preserves_result_and_never_auto_retries() -> None:
    from polisyos.scientist.methods.search.portfolio import PortfolioCheckpointWriteError

    class BrokenStore:
        def put_json(self, *args: object, **kwargs: object) -> None:
            raise OSError("unavailable")

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {},
    )
    calls: list[PortfolioCombination] = []

    def evaluate(combination: PortfolioCombination, context: dict[str, Any]) -> float:
        del context
        calls.append(combination)
        return 7.0

    with pytest.raises(PortfolioCheckpointWriteError) as failure:
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=evaluate,
            max_evaluations=1,
            evaluation_basis="model-v1",
            evaluation_execution="caller_asserted_pure",
            checkpoint_store=BrokenStore(),  # type: ignore[arg-type]
        )
    assert len(calls) == 1
    assert failure.value.report.total_evaluations == 1
    assert failure.value.report.best_result is not None
    assert failure.value.report.best_result.objective_value == 7.0


def test_crash_before_page_commit_refuses_unclassified_retry(tmp_path: Path) -> None:
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.scientist.methods.search.portfolio import (
        read_portfolio_sweep_page,
        save_portfolio_sweep_page,
    )

    store = FileSystemCAS(tmp_path / "cas")
    config = PortfolioSweepConfig(
        portfolio=_portfolio(),
        max_combinations=1,
        enumeration_limit=20,
        evaluation_basis="basis-v1",
        evaluation_execution="caller_asserted_pure",
    )
    first = PortfolioSweep(config).run(_sweep_evaluator)
    ref = save_portfolio_sweep_page(store, first)
    assert first.next_cursor is not None
    marker = tmp_path / "attempts"
    script = """
import os, sys
from pathlib import Path
from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import PolicyPortfolio
from polisyos.scientist.methods.search.portfolio import PortfolioSweep, PortfolioSweepConfig, read_portfolio_sweep_page
store = FileSystemCAS(Path(sys.argv[1]))
ref = ArtifactRef.model_validate_json(sys.argv[2])
limits = CoreJsonReadLimits(max_bytes=131072, max_depth=64, max_elements=20000, max_manifest_bytes=131072)
prior = read_portfolio_sweep_page(store, ref, limits=limits)
portfolio = PolicyPortfolio(portfolio_id="portfolio_a", policies=[PolicySpec(policy_id=k) for k in ("a", "b", "c")], required_policies=["a"], excluded_pairs=[("b", "c")], max_active_policies=2)
config = PortfolioSweepConfig(portfolio=portfolio, max_combinations=1, enumeration_limit=20, evaluation_basis="basis-v1", evaluation_execution="caller_asserted_pure")
def crash(combination):
    with Path(sys.argv[3]).open("a") as output:
        output.write(combination.combination_key + "\\n")
        output.flush()
        os.fsync(output.fileno())
    os._exit(42)
PortfolioSweep(config).run(crash, continuation=prior.next_cursor)
"""
    child = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            script,
            str(tmp_path / "cas"),
            ref.model_dump_json(),
            str(marker),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert child.returncode == 42, child.stderr
    assert marker.read_text().splitlines() == ["a|b"]
    prior = read_portfolio_sweep_page(
        FileSystemCAS(tmp_path / "cas"), ref, limits=_portfolio_read_limits()
    )
    retry_calls: list[PortfolioCombination] = []
    unknown = PortfolioSweepConfig(
        portfolio=_portfolio(), max_combinations=1, evaluation_basis="basis-v1"
    )
    with pytest.raises(ValueError, match="caller-asserted pure"):
        PortfolioSweep(unknown).run(
            lambda combination: retry_calls.append(combination), continuation=prior.next_cursor
        )
    assert retry_calls == []
    assert marker.read_text().splitlines() == ["a|b"]
