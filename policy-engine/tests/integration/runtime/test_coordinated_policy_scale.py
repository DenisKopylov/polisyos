"""Native package paging under candidate capacity and a late lost source.

This controlled model has three groups in one district. It is not a multi-
district acceptance, independently verified capacity, or source rights.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

import polisyos.runtime.quality.native_package_partial as native_partial
import polisyos.runtime.quality.native_package_sweep as native_sweep
import polisyos.runtime.quality.policy_package as package_owner
import tests._helpers.policy_package as package_fixture
from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import SimulationResultRef, resolve_limit
from polisyos.foundry.execute import admit_execution_source
from polisyos.ir.governance import PolicySpec
from polisyos.ir.loading import MAX_PORTFOLIO_POLICIES, PolicyPortfolio
from polisyos.runtime.quality import design_search_portfolio as search_owner
from polisyos.runtime.quality.design_axes.composition_capacity import (
    NATIVE_COMPOSITION_OPERATION,
    NATIVE_COMPOSITION_UNIT,
)
from polisyos.runtime.quality.native_package_sweep import (
    NativePackageSweepCursor,
    NativePackageSweepRead,
    NativePackageSweepSelection,
    NativePolicyRouteRead,
    NativePolicyRouteRequest,
    execute_native_policy_route,
    persist_native_package_sweep,
    produce_native_package_sweep_page,
    read_native_package_sweep,
    read_native_policy_route,
)
from polisyos.runtime.quality.policy_package import (
    PackageArmReading,
    PackageLegalReading,
    PolicyPackageChoiceRequest,
    execute_policy_package,
    read_policy_package,
    read_restricted_policy_package_choice,
)
from polisyos.scientist import (
    PortfolioCombination,
    PortfolioEvaluationResult,
    read_portfolio_sweep_page,
    save_portfolio_sweep_page,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.quality.policy_package import PolicyPackageRead, PolicyPackageTrust
    from polisyos.scientist.methods.search.portfolio import PortfolioSweepReport

pytestmark = pytest.mark.integration
_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=128 * 1024, max_depth=64, max_elements=20_000, max_manifest_bytes=128 * 1024
)


def test_scenario_accounting_preserves_status_and_exact_integer() -> None:
    """Blocked/limited values cannot win or round an admissible integer count."""
    summary = native_sweep._ScenarioSummary()
    exact = 2**53 + 1
    for status, value in (
        ("limited", exact + 50),
        ("admissible", exact),
        ("blocked", exact + 100),
        ("contested", exact + 200),
    ):
        summary.include(
            PortfolioEvaluationResult(
                combination=PortfolioCombination(active_policy_ids=frozenset({status})),
                objective_value=float(value),
                metrics={"scenario_status": status, "service_slots_used": value},
            )
        )
    summary.include(
        PortfolioEvaluationResult(
            combination=PortfolioCombination(active_policy_ids=frozenset()),
            objective_value=0,
            metrics={"scenario_status": "admissible", "service_slots_used": 0},
        )
    )
    assert (summary.admissible, summary.limited, summary.contested, summary.blocked) == (2, 1, 1, 1)
    assert (summary.baseline_status, summary.baseline_observed) == ("admissible", 0)
    assert summary.admissible_nonempty == 1 and summary.admissible_nonempty_best == exact
    with pytest.raises(ValueError, match="native_package_sweep_unknown_scenario_status"):
        summary.include(
            PortfolioEvaluationResult(
                combination=PortfolioCombination(active_policy_ids=frozenset({"unknown"})),
                objective_value=0,
                metrics={"scenario_status": "unknown", "service_slots_used": 0},
            )
        )


def test_measure_can_have_multiple_native_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The selected intervention roster is distinct from the invocation roster."""
    native_ref = SimpleNamespace(model_dump=lambda **_: {"selected": "native"})
    legal = SimpleNamespace(model_dump=lambda **_: {"status": "admissible"})
    arm = SimpleNamespace(
        status="limited",
        modeled_status="admissible",
        service_slots_used=4,
        composition_ref=native_ref,
        active_plan_nodes=("first", "second"),
        composition_evidence=None,
        reasons=("native_selected_rows_consumer_asserted",),
    )
    prepared = SimpleNamespace(
        arms={frozenset({"a"}): arm},
        legal={"a": legal},
        scenario_capacity=5,
        composition_limit=None,
        composition_direct_read_limits=None,
    )
    observed = SimpleNamespace(
        participants=(SimpleNamespace(node_id="first"), SimpleNamespace(node_id="second"))
    )
    monkeypatch.setattr(native_sweep, "read_executed_composition", lambda *args, **kwargs: observed)
    combination = PortfolioCombination(active_policy_ids=frozenset({"a"}))
    result = native_sweep._expected(None, prepared, combination)
    assert result.metrics["scenario_status"] == "limited"
    assert result.metrics["package_modeled_status"] == "admissible"
    assert result.metrics["service_slots_used"] == 4
    assert result.metrics["package_reasons"] == ["native_selected_rows_consumer_asserted"]
    arm.active_plan_nodes = ("first", "different")
    with pytest.raises(ValueError, match="native_package_sweep_native_composition_nodes_changed"):
        native_sweep._expected(None, prepared, combination)


def test_partial_paging_keeps_unresolved_values_and_owner_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise real paging and CAS; the native observations here are synthetic."""
    store = FileSystemCAS(tmp_path / "partial-cas")
    source = store.put_json(
        {"purpose": "synthetic-unit-test"},
        PutOptions(
            kind="runtime.quality.test_partial_source",
            media_type="application/json",
            schema=SchemaInfo(name="policyos.test.PartialSource", version="1.0"),
            producer=ProducerInfo(component=__name__, version="1.0"),
        ),
        return_selected_profile=True,
    )
    source_policy = next(
        item for item in package_fixture._policies() if item.policy_id == "capacity_clash"
    )
    actions = {item.intervention_id: item for item in source_policy.interventions}
    portfolio = PolicyPortfolio(
        portfolio_id="partial_unit",
        policies=[PolicySpec(policy_id=key, interventions=[actions[key]]) for key in ("a", "b")],
    )
    legal = {
        key: PackageLegalReading(
            measure_id=key, requirement_id=None, source_ref=None, status="admissible", reason="test"
        )
        for key in ("a", "b")
    }

    def arm(measures: tuple[str, ...], slots: int | None) -> PackageArmReading:
        return PackageArmReading(
            measures=measures,
            status="limited" if slots is not None else "blocked",
            service_slots_used=slots,
            resource_state="within_limit" if slots is not None else "unavailable",
            hard_bounds=(),
            objective_values={"synthetic_score": float(slots)} if slots is not None else {},
            unresolved_prerequisites={},
            reasons=("synthetic",),
            composition_ref=source if slots is not None else None,
        )

    prepared = SimpleNamespace(
        arms={
            frozenset(): arm((), 0),
            frozenset({"a"}): arm(("a",), 4),
            frozenset({"b"}): arm(("b",), None),
        },
        legal=legal,
        config=SimpleNamespace(portfolio=portfolio),
        case_id="synthetic",
        district="synthetic",
        capacity_limit=10,
        scenario_capacity=10,
        composition_limit=None,
        composition_direct_read_limits=None,
        attempts=0,
        work_units=0,
        work_limit=10,
        charge=None,
    )
    trust = SimpleNamespace(model_dump=lambda **_: {"identity": "synthetic"})
    measured: list[frozenset[str]] = []

    def synthetic_observation(_store: object, _prepared: object, combination: PortfolioCombination):
        measured.append(combination.active_policy_ids)
        row = prepared.arms[combination.active_policy_ids]
        return PortfolioEvaluationResult(
            combination=combination,
            objective_value=float(row.service_slots_used),
            metrics={"scenario_status": row.status, "scenario_resource_state": "within_limit"},
        )

    monkeypatch.setattr(native_partial, "_expected", synthetic_observation)
    monkeypatch.setattr(native_partial, "_prepare", lambda *args, **kwargs: prepared)
    monkeypatch.setattr(native_partial, "_require_same_scope", lambda *args, **kwargs: None)
    selection = NativePackageSweepSelection(
        package_ref=source, selected_measures=("a", "b"), scenario_capacity=10
    )
    excessive = NativePackageSweepSelection(
        package_ref=source,
        selected_measures=tuple(
            f"measure_{index:04d}" for index in range(MAX_PORTFOLIO_POLICIES + 1)
        ),
        scenario_capacity=10,
    )
    with monkeypatch.context() as before_source:
        before_source.setattr(
            native_sweep,
            "_read_policy_package_with_search_work",
            lambda *args, **kwargs: pytest.fail("oversized inline roster opened package"),
        )
        with pytest.raises(
            ValueError, match="native_package_sweep_inline_roster_exceeds_portfolio_capacity"
        ):
            native_sweep.produce_native_package_sweep_page(
                store, excessive, trust=trust, page_size=1, inspection_limit=1
            )
    profile = resolve_limit(
        operation=native_partial.PARTIAL_PAGE_OPERATION,
        unit=native_partial.PARTIAL_PAGE_UNIT,
        constraints={"executor": 2},
        profile_version="unit.partial.v1",
    )
    inspection_profile = resolve_limit(
        operation=native_partial.PARTIAL_INSPECTION_OPERATION,
        unit=native_partial.PARTIAL_INSPECTION_UNIT,
        constraints={"executor": 2},
        profile_version="unit.partial.v1",
    )
    replay_profile = resolve_limit(
        operation=native_partial.PARTIAL_REPLAY_OPERATION,
        unit=native_partial.PARTIAL_REPLAY_UNIT,
        constraints={"executor": 4},
        profile_version="unit.partial.v1",
    )
    too_small_replay = resolve_limit(
        operation=native_partial.PARTIAL_REPLAY_OPERATION,
        unit=native_partial.PARTIAL_REPLAY_UNIT,
        constraints={"executor": 3},
        profile_version="unit.partial.v1",
    )
    with pytest.raises(ValueError, match="native_package_partial_executor_work_limit_exceeded"):
        native_partial.require_partial_work_limits(
            profile, inspection_profile, page_size=3, inspection_count=2
        )
    first_ref = native_partial.produce_prepared_native_package_partial_page(
        store,
        selection,
        prepared=prepared,
        trust=trust,
        page_size=2,
        inspection_limit=2,
        continuation=None,
        page_limit=profile,
        inspection_work_limit=inspection_profile,
    )
    first = native_partial.read_native_package_partial_page_raw(
        store, first_ref, limits=_READ_LIMITS
    )
    assert [item["service_slots_used"] for item in first["results"]] == [0, 4]
    assert first["results"][0]["package_arm"]["objective_values"] == {"synthetic_score": 0.0}
    assert first["results"][1]["package_arm"]["objective_values"] == {"synthetic_score": 4.0}
    cursor = NativePackageSweepCursor.model_validate(first["next_cursor"])
    changed_profile = resolve_limit(
        operation=native_partial.PARTIAL_PAGE_OPERATION,
        unit=native_partial.PARTIAL_PAGE_UNIT,
        constraints={"executor": 3},
        profile_version="unit.partial.v1",
    )
    with pytest.raises(ValueError, match="native_package_partial_continuation_basis_mismatch"):
        native_partial.produce_prepared_native_package_partial_page(
            store,
            selection,
            prepared=prepared,
            trust=trust,
            page_size=2,
            inspection_limit=2,
            continuation=cursor,
            page_limit=changed_profile,
            inspection_work_limit=inspection_profile,
        )
    measured.clear()
    second_ref = native_partial.produce_prepared_native_package_partial_page(
        store,
        selection,
        prepared=prepared,
        trust=trust,
        page_size=2,
        inspection_limit=2,
        continuation=cursor,
        page_limit=profile,
        inspection_work_limit=inspection_profile,
    )
    second = native_partial.read_native_package_partial_page_raw(
        store, second_ref, limits=_READ_LIMITS
    )
    assert measured == []
    assert all(row["observation"] == "unresolved" for row in second["results"])
    assert all(row["service_slots_used"] is None for row in second["results"])
    with pytest.raises(ValueError, match="native_package_partial_executor_work_limit_exceeded"):
        native_partial.persist_native_package_partial_sweep(
            store,
            selection,
            (first_ref, second_ref),
            trust=trust,
            limits=_READ_LIMITS,
            page_limit=profile,
            inspection_work_limit=inspection_profile,
            replay_work_limit=too_small_replay,
        )
    receipt = native_partial.persist_native_package_partial_sweep(
        store,
        selection,
        (first_ref, second_ref),
        trust=trust,
        limits=_READ_LIMITS,
        page_limit=profile,
        inspection_work_limit=inspection_profile,
        replay_work_limit=replay_profile,
    )
    result = native_partial.read_native_package_partial_sweep(
        FileSystemCAS(store.root),
        receipt,
        trust=trust,
        limits=_READ_LIMITS,
        page_limit=profile,
        inspection_work_limit=inspection_profile,
        replay_work_limit=replay_profile,
    )
    assert (result.measured_candidate_rows, result.unresolved_candidate_rows) == (2, 2)
    assert result.enumeration_coverage == "complete_selected_space"
    assert result.coverage == "open_selected_space" and result.ranking is None
    forged_projection = result.model_dump(mode="python")
    forged_projection["next_cursor"] = NativePackageSweepCursor(
        space_fingerprint="forged-fingerprint",
        evaluation_basis="forged-basis",
        next_index=result.inspected_subsets,
    )
    with pytest.raises(ValueError, match="native_package_partial_coverage_mismatch"):
        native_partial.NativePackagePartialRead.model_validate(forged_projection)
    with pytest.raises(ValueError, match="resource profile or capacity decision mismatch"):
        native_partial.read_native_package_partial_sweep(
            store,
            receipt,
            trust=trust,
            limits=_READ_LIMITS,
            page_limit=changed_profile,
            inspection_work_limit=inspection_profile,
            replay_work_limit=replay_profile,
        )


def _cli(
    store: FileSystemCAS,
    trust_path: Path | None,
    limits_path: Path,
    command: str,
    selector: str,
    input_path: Path,
    *,
    error: str | None = None,
    partial_page_limit_path: Path | None = None,
    partial_inspection_limit_path: Path | None = None,
    partial_replay_limit_path: Path | None = None,
) -> dict:
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            command,
            "--cas-root",
            str(store.root),
            *(["--trust", str(trust_path)] if trust_path is not None else []),
            *(
                ["--partial-page-limit", str(partial_page_limit_path)]
                if partial_page_limit_path is not None
                else []
            ),
            *(
                ["--partial-inspection-limit", str(partial_inspection_limit_path)]
                if partial_inspection_limit_path is not None
                else []
            ),
            *(
                ["--partial-replay-limit", str(partial_replay_limit_path)]
                if partial_replay_limit_path is not None
                else []
            ),
            "--read-limits",
            str(limits_path),
            selector,
            str(input_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    if error is not None:
        assert result.returncode != 0 and error in result.stderr, result.stderr
        return {}
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _page(
    store: FileSystemCAS,
    selection: NativePackageSweepSelection,
    trust: PolicyPackageTrust,
    *,
    size: int,
    cursor: NativePackageSweepCursor | None = None,
) -> tuple[ArtifactRef, PortfolioSweepReport]:
    ref = produce_native_package_sweep_page(
        store,
        selection,
        trust=trust,
        page_size=size,
        inspection_limit=20,
        continuation=cursor,
    )
    report = read_portfolio_sweep_page(FileSystemCAS(store.root), ref, limits=_READ_LIMITS)
    assert report.best_result is None and report.verified_evaluation_count == 0
    return ref, report


def _cursor(page: PortfolioSweepReport) -> NativePackageSweepCursor:
    assert page.next_cursor is not None
    return NativePackageSweepCursor(
        space_fingerprint=page.next_cursor.space_fingerprint,
        evaluation_basis=page.next_cursor.evaluation_basis,
        next_index=page.next_cursor.next_index,
    )


def _notice_for_b(
    store: FileSystemCAS, package: PolicyPackageRead, refs: tuple[ArtifactRef, ...]
) -> ArtifactRef:
    for ref in refs:
        target = load_core_json_artifact(store, ref)["target"]
        if (
            target["step_id"] == "b"
            and ArtifactRef.model_validate(target["policy_ref"]) == package.policy_ref
        ):
            return ref
    raise AssertionError("fixture lacks source notice for measure b")


def test_native_page_and_choice_reopen_capacity_after_scoped_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Share a verified search within one choice and reopen sources on new reads."""
    full = next(item for item in package_fixture._policies() if item.policy_id == "capacity_clash")
    pair = package_fixture._policy(full.policy_id, *full.interventions[:2])
    with monkeypatch.context() as grammar:
        grammar.setattr(package_fixture, "_policies", lambda: (pair,))
        grammar.setattr(package_fixture, "MAJORITY", ("a", "b"))
        fixture = package_fixture.build_policy_package_case(tmp_path)
    store, trust = fixture.store, fixture.trust
    request = fixture.requests[pair.policy_id].model_copy(update={"removed_measures": ("a", "b")})
    package_ref = execute_policy_package(store, request, trust=trust)
    selection = NativePackageSweepSelection(
        package_ref=package_ref, selected_measures=("a",), scenario_capacity=100
    )
    prepare = Mock(wraps=search_owner._prepare)
    observe = Mock(wraps=package_owner._observation)
    monkeypatch.setattr(search_owner, "_prepare", prepare)
    monkeypatch.setattr(package_owner, "_observation", observe)

    choice_request = PolicyPackageChoiceRequest(
        search_ref=request.search_ref, package_refs=(package_ref,)
    )
    available = read_restricted_policy_package_choice(store, choice_request, trust=trust)
    assert available.status == "pareto_frontier"
    assert available.frontier_option_ids == ("baseline", f"candidate:{request.candidate_id}")
    assert len(available.candidates) == 1
    assert available.candidates[0].status == "admissible"
    assert available.candidates[0].residual_measures == ()
    assert all(row.status == "admissible" for row in available.baseline_by_model.values())
    assert prepare.call_count == 1
    assert Counter(call.args[3].measures for call in observe.call_args_list) == {
        (): 1,
        ("a",): 1,
        ("b",): 1,
        ("a", "b"): 1,
    }

    # A validly persisted receipt for a different selected input must not
    # pass by reusing the verified portfolio of this choice.
    receipt = package_owner._read_package_receipt(store, package_ref)
    mismatched = receipt.model_copy(
        update={
            "request": request.model_copy(update={"search_ref": request.capacity_ref}),
        }
    )
    manifest = store.get_manifest(package_ref)
    substituted = store.put_json(
        mismatched.model_dump(mode="json"),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=package_owner._inputs(mismatched),
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="package_choice_search_ref_mismatch"):
        read_restricted_policy_package_choice(
            store, choice_request.model_copy(update={"package_refs": (substituted,)}), trust=trust
        )

    prepare.reset_mock()
    observe.reset_mock()
    page_ref, page = _page(store, selection, trust, size=2)
    assert prepare.call_count == 2  # initial package read and independent currentness read
    assert Counter(call.args[3].measures for call in observe.call_args_list) == {
        (): 2,
        ("a",): 2,
        ("b",): 2,
        ("a", "b"): 2,
    }
    assert page.next_cursor is None
    assert {row.combination.active_policy_ids for row in page.all_results} == {
        frozenset(),
        frozenset({"a"}),
    }
    assert page.verified_evaluation_count == 0
    assert page.total_subsets == 2

    prepare.reset_mock()
    # Change capacity during reconciliation after it reads the search and
    # package. The second package read must block publication of the receipt.
    capacity_path, _ = store._paths(request.capacity_ref.artifact_id)
    parked = capacity_path.with_name(capacity_path.name + ".parked")
    read_page = native_sweep.read_portfolio_sweep_page

    def remove_after_open(*args: object, **kwargs: object) -> PortfolioSweepReport:
        page = read_page(*args, **kwargs)
        if capacity_path.is_file():
            capacity_path.rename(parked)
        return page

    try:
        with monkeypatch.context() as mutation:
            mutation.setattr(native_sweep, "read_portfolio_sweep_page", remove_after_open)
            with pytest.raises(
                ValueError, match="native_package_sweep_basis_changed_during_replay"
            ):
                persist_native_package_sweep(
                    FileSystemCAS(store.root),
                    selection,
                    (page_ref,),
                    trust=trust,
                    limits=_READ_LIMITS,
                )
        assert parked.is_file()
        assert prepare.call_count == 2
        prepare.reset_mock()
        without_capacity = read_restricted_policy_package_choice(
            FileSystemCAS(store.root), choice_request, trust=trust
        )
        assert prepare.call_count == 1
        assert without_capacity.status == "abstain_research"
        assert without_capacity.selected_candidate_id is None
        assert not without_capacity.frontier_option_ids
        assert "candidate_residual_evidence_is_limited_or_contested" in without_capacity.reasons
        assert (
            without_capacity.candidates[0].model_readings[0].capacity_limitation
            == "selected_capacity_unavailable"
        )
    finally:
        if parked.exists():
            parked.rename(capacity_path)


def test_native_package_pages_reopen_and_reject_changed_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopen native pages, vary capacity, and expose late source removal."""
    # The single and pair are separately authored native policies, not an
    # empty or duplicated multi-measure package. All share one world and search.
    originals = package_fixture._policies()
    full = next(item for item in originals if item.policy_id == "capacity_clash")
    single_policy = package_fixture._policy("genuine_single", full.interventions[0])
    pair_policy = package_fixture._policy("genuine_pair", *full.interventions[:2])
    with monkeypatch.context() as grammar:
        grammar.setattr(
            package_fixture, "_policies", lambda: (*originals, single_policy, pair_policy)
        )
        store, search_ref, search_trust, ids, case_id = package_fixture._programs(tmp_path)
    existing = {policy.policy_id: ids[policy.policy_id] for policy in originals}
    fixture = package_fixture.bind_policy_package_case(
        tmp_path, store, search_ref, search_trust, existing, case_id
    )
    trust = fixture.trust
    trust_path = tmp_path / "route-trust.json"
    limits_path = tmp_path / "route-read-limits.json"
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")
    limits_path.write_text(json.dumps(asdict(_READ_LIMITS)), encoding="utf-8")
    single_route_request = NativePolicyRouteRequest(
        search_ref=search_ref, candidate_id=ids["genuine_single"], model_id="controlled"
    )
    single_request_path = tmp_path / "single-route-request.json"
    single_request_path.write_text(single_route_request.model_dump_json(), encoding="utf-8")
    single_route = NativePolicyRouteRead.model_validate(
        _cli(
            store, trust_path, limits_path, "route-native-policy", "--request", single_request_path
        )
    )
    single_route_ref = single_route.result_ref
    single_ref_path = tmp_path / "single-route-ref.json"
    single_ref_path.write_text(single_route_ref.model_dump_json(), encoding="utf-8")
    assert (
        NativePolicyRouteRead.model_validate(
            _cli(store, trust_path, limits_path, "route-native-policy", "--read", single_ref_path)
        )
        == single_route
    )
    assert single_route.branch == "single_native" and single_route.measure_ids == ("a",)
    assert single_route.package_ref is None and single_route.package_full_status is None
    assert single_route.composition_limit is None
    metric = fixture.requests["capacity_clash"].resource_metric_id
    assert single_route.measurement_counts[metric] == (40, 121)
    assert "legal_admissibility_of_single_native_trial" in single_route.may_not_use_for

    # Two distinct native measures take the package branch. Its absent legal
    # inputs remain an actual limitation even though native simulation ran.
    pair_package_request = fixture.requests["capacity_clash"].model_copy(
        update={"candidate_id": ids["genuine_pair"], "legal_refs": {}, "removed_measures": ()}
    )
    pair_request = NativePolicyRouteRequest(
        search_ref=search_ref,
        candidate_id=ids["genuine_pair"],
        model_id="controlled",
        package_request=pair_package_request,
    )
    pair_request_path = tmp_path / "pair-route-request.json"
    pair_request_path.write_text(pair_request.model_dump_json(), encoding="utf-8")
    pair_route = NativePolicyRouteRead.model_validate(
        _cli(store, trust_path, limits_path, "route-native-policy", "--request", pair_request_path)
    )
    pair_route_ref = pair_route.result_ref
    assert pair_route.branch == "package" and pair_route.measure_ids == ("a", "b")
    assert pair_route.package_ref is not None and pair_route.package_full_status == "limited"
    assert pair_route.native_trial_status == "feasible"
    assert pair_route.measurement_counts[metric] == (80, 121)

    full_request = NativePolicyRouteRequest(
        search_ref=search_ref,
        candidate_id=ids["capacity_clash"],
        model_id="controlled",
        package_request=fixture.requests["capacity_clash"],
    )
    full_route_ref = execute_native_policy_route(store, full_request, trust=trust)
    full_route = read_native_policy_route(
        FileSystemCAS(store.root), full_route_ref, trust=trust, limits=_READ_LIMITS
    )
    assert full_route.branch == "package" and full_route.measure_ids == ("a", "b", "c")
    assert full_route.package_ref is not None and full_route.package_full_status == "blocked"
    assert full_route.native_trial_status == "feasible"
    assert full_route.currentness_observation == "recomputed_not_atomic"
    assert full_route.measurement_counts[metric] == (120, 121)
    assert (
        len(
            {
                str(item.native_result_ref.artifact_id)
                for item in (single_route, pair_route, full_route)
            }
        )
        == 3
    )
    # An attacker cannot attach another candidate's package to this route
    # while preserving a well-formed producer manifest and original request.
    forged_route_data = load_core_json_artifact(store, pair_route_ref)
    forged_route_data["package_ref"] = full_route.package_ref.model_dump(mode="json")
    forged_route = native_sweep._PolicyRouteReceipt.model_validate(forged_route_data)
    original_route_manifest = store.get_manifest(pair_route_ref)
    forged_route_ref = store.put_json(
        forged_route.model_dump(mode="json"),
        PutOptions(
            kind=original_route_manifest.kind,
            media_type=original_route_manifest.media_type,
            schema=original_route_manifest.artifact_schema,
            producer=original_route_manifest.producer,
            inputs=native_sweep._route_inputs(forged_route),
        ),
        return_selected_profile=True,
    )
    forged_route_path = tmp_path / "forged-route-ref.json"
    forged_route_path.write_text(forged_route_ref.model_dump_json(), encoding="utf-8")
    _cli(
        store,
        trust_path,
        limits_path,
        "route-native-policy",
        "--read",
        forged_route_path,
        error="native_policy_route_package_source_mismatch",
    )

    snapshot_views = set()
    for item in (single_route, pair_route, full_route):
        result_ref = SimulationResultRef.model_validate(item.native_result_ref.model_dump())
        basis = admit_execution_source(store, result_ref).basis
        assert basis is not None
        snapshot_views.add(
            (
                str(basis.data_snapshot_ref.artifact_id),
                basis.data_snapshot_ref.manifest_profile_sha256,
            )
        )
    assert len(snapshot_views) == 1

    with pytest.raises(ValueError, match="native_policy_route_package_request_required"):
        execute_native_policy_route(
            store,
            NativePolicyRouteRequest(
                search_ref=search_ref, candidate_id=ids["genuine_pair"], model_id="controlled"
            ),
            trust=trust,
        )
    single_package_request = pair_package_request.model_copy(
        update={"candidate_id": ids["genuine_single"]}
    )
    with pytest.raises(ValueError, match="native_policy_route_single_must_not_use_package"):
        execute_native_policy_route(
            store,
            single_route_request.model_copy(update={"package_request": single_package_request}),
            trust=trust,
        )
    package_ref = full_route.package_ref
    package = read_policy_package(FileSystemCAS(store.root), package_ref, trust=trust)
    assert package.district == "north" and package.capacity_limit == 100
    assert tuple(arm.service_slots_used for arm in package.singletons) == (40, 40, 40)
    assert (package.full.status, package.full.service_slots_used) == ("blocked", 120)
    assert (package.residual.status, package.residual.service_slots_used) == ("limited", 80)
    metric = package.request.resource_metric_id
    assert package.baseline.measurement_counts[metric] == (0, 121)
    assert tuple(arm.measurement_counts[metric] for arm in package.singletons) == ((40, 121),) * 3
    assert package.full.measurement_counts[metric] == (120, 121)

    single = NativePackageSweepSelection(
        package_ref=package_ref, selected_measures=("a",), scenario_capacity=100
    )
    _, single_page = _page(store, single, trust, size=8)
    assert {r.combination.active_policy_ids for r in single_page.all_results} == {
        frozenset(),
        frozenset({"a"}),
    }
    assert single_page.next_cursor is None

    selected = NativePackageSweepSelection(
        package_ref=package_ref, selected_measures=("a", "b", "c"), scenario_capacity=100
    )
    page_request_path = tmp_path / "first-page-request.json"
    page_request_path.write_text(
        json.dumps(
            {"selection": selected.model_dump(mode="json"), "page_size": 2, "inspection_limit": 20}
        ),
        encoding="utf-8",
    )
    page_view = _cli(
        store, trust_path, limits_path, "native-package-sweep-page", "--request", page_request_path
    )
    assert page_view["purpose"] == "candidate_page_only"
    assert page_view["verified_evaluation_count"] == 0
    assert page_view["trust_provenance"] == "not_applied_to_page_read"
    first_ref = ArtifactRef.model_validate(page_view["page_ref"])
    first_ref_path = tmp_path / "first-page-ref.json"
    first_ref_path.write_text(first_ref.model_dump_json(), encoding="utf-8")
    assert (
        _cli(store, None, limits_path, "native-package-sweep-page", "--read", first_ref_path)
        == page_view
    )
    first = read_portfolio_sweep_page(FileSystemCAS(store.root), first_ref, limits=_READ_LIMITS)
    assert len(first.all_results) == 2
    cursor = _cursor(first)  # obtained from a fresh CAS reader after interruption
    selected_profile = resolve_limit(
        operation=NATIVE_COMPOSITION_OPERATION,
        unit=NATIVE_COMPOSITION_UNIT,
        constraints={"executor": 40},
        profile_version="d84-observed-capacity.v1",
    )
    profiled_trust = trust.model_copy(update={"composition_limit": selected_profile})
    profiled_single = read_native_policy_route(
        FileSystemCAS(store.root), single_route_ref, trust=profiled_trust, limits=_READ_LIMITS
    )
    assert profiled_single.composition_limit == selected_profile
    with pytest.raises(ValueError, match="basis mismatch"):
        _page(store, selected, profiled_trust, size=8, cursor=cursor)
    bounded_trust = trust.model_copy(update={"composition_direct_read_limits": _READ_LIMITS})
    with pytest.raises(ValueError, match="basis mismatch"):
        _page(store, selected, bounded_trust, size=8, cursor=cursor)
    smaller = selected.model_copy(update={"scenario_capacity": 70})
    with pytest.raises(ValueError, match="basis mismatch"):
        _page(store, smaller, trust, size=8, cursor=cursor)
    _, reduced = _page(store, smaller, trust, size=8)
    assert len(reduced.all_results) == 8
    assert all(
        row.metrics["scenario_status"]
        == ("blocked" if row.objective_value > 70 else row.metrics["package_status"])
        for row in reduced.all_results
    )
    assert sum(row.metrics["scenario_status"] == "blocked" for row in reduced.all_results) == 4
    singleton_a = next(
        row for row in reduced.all_results if row.combination.active_policy_ids == frozenset({"a"})
    )
    assert "native_selected_rows_consumer_asserted" in singleton_a.metrics["package_reasons"]
    assert (
        singleton_a.metrics["composition_evidence"]["selected_rows_status"] == "consumer_asserted"
    )
    assert reduced.next_cursor is None

    resumed_ref, resumed = _page(store, selected, trust, size=8, cursor=cursor)
    _, reference = _page(store, selected, trust, size=8)
    assert resumed.next_cursor is reference.next_cursor is None
    expected = {
        frozenset(),
        *(frozenset({name}) for name in ("a", "b", "c")),
        frozenset({"a", "b"}),
        frozenset({"a", "c"}),
        frozenset({"b", "c"}),
        frozenset({"a", "b", "c"}),
    }
    assert {
        r.combination.active_policy_ids for r in (*first.all_results, *resumed.all_results)
    } == expected
    assert {r.combination.active_policy_ids for r in reference.all_results} == expected
    reconcile_path = tmp_path / "reconcile-request.json"
    reconcile_path.write_text(
        json.dumps(
            {
                "selection": selected.model_dump(mode="json"),
                "page_refs": [
                    first_ref.model_dump(mode="json"),
                    resumed_ref.model_dump(mode="json"),
                ],
            }
        ),
        encoding="utf-8",
    )
    replay = NativePackageSweepRead.model_validate(
        _cli(
            store,
            trust_path,
            limits_path,
            "reconcile-native-package-sweep",
            "--request",
            reconcile_path,
        )
    )
    receipt = replay.result_ref
    assert replay.checked_candidate_rows == 8
    assert replay.admissible_candidate_rows == 1
    assert replay.admissible_nonempty_candidate_rows == 0
    assert replay.limited_candidate_rows == 6
    assert replay.contested_candidate_rows == 0
    assert replay.blocked_candidate_rows == 1
    assert replay.inspected_subsets == replay.total_subsets == 8
    assert replay.enumeration_coverage == "complete_selected_space"
    assert replay.baseline_candidate_status == "admissible"
    assert replay.baseline_observed_service_slots == 0
    assert replay.highest_admissible_nonempty_observed_service_slots is None
    assert replay.coverage == "open_selected_space" and replay.verified_evaluation_count == 0
    assert replay.currentness_observation == "two_nonatomic_reads"
    assert "continuous_currentness_or_atomic_snapshot" in replay.may_not_use_for
    assert replay.native_search_work_units <= replay.native_search_work_limit
    assert replay.native_search_charge is None and replay.next_cursor is None
    assert replay.composition_limit is None
    assert replay.composition_direct_read_limits is None

    row = first.all_results[0]
    forged = replace(row, objective_value=row.objective_value + 1)
    forged_page = replace(first, all_results=(forged, *first.all_results[1:]))
    forged_ref = save_portfolio_sweep_page(store, forged_page)
    with pytest.raises(ValueError, match="native_package_sweep_saved_result_mismatch"):
        persist_native_package_sweep(
            store, selected, (forged_ref,), trust=trust, limits=_READ_LIMITS
        )
    substituted_native = dict(row.metrics["native_composition"])
    substituted_native["manifest_profile_sha256"] = "sha256:" + "0" * 64
    substituted = replace(row, metrics={**row.metrics, "native_composition": substituted_native})
    substituted_ref = save_portfolio_sweep_page(
        store, replace(first, all_results=(substituted, *first.all_results[1:]))
    )
    with pytest.raises(ValueError, match="native_package_sweep_saved_result_mismatch"):
        persist_native_package_sweep(
            store, selected, (substituted_ref,), trust=trust, limits=_READ_LIMITS
        )
    with pytest.raises(ValueError, match="basis or sequence mismatch"):
        persist_native_package_sweep(
            store, selected, (resumed_ref,), trust=trust, limits=_READ_LIMITS
        )

    # A matching legal status does not excuse a substituted source identity.
    # This adversarial owner-return control complements the real notice removal below.
    original_package_reader = native_sweep.read_policy_package
    original_package_reader_with_work = native_sweep._read_policy_package_with_search_work
    package_reads = []

    def record_initial_read(*args: object, **kwargs: object):
        package_reads.append(True)
        return original_package_reader_with_work(*args, **kwargs)

    def replace_legal_source(*args: object, **kwargs: object) -> PolicyPackageRead:
        value = original_package_reader(*args, **kwargs)
        package_reads.append(True)
        if len(package_reads) == 2:
            selected_legal = next(row for row in value.legal if row.measure_id == "a")
            assert selected_legal.source_ref != value.policy_ref
            mutated = selected_legal.model_copy(update={"source_ref": value.policy_ref})
            assert mutated.status == selected_legal.status
            value = value.model_copy(
                update={
                    "legal": tuple(mutated if row.measure_id == "a" else row for row in value.legal)
                }
            )
        return value

    with monkeypatch.context() as substituted_source:
        substituted_source.setattr(
            native_sweep, "_read_policy_package_with_search_work", record_initial_read
        )
        substituted_source.setattr(native_sweep, "read_policy_package", replace_legal_source)
        with pytest.raises(ValueError, match="native_package_sweep_basis_changed_during_replay"):
            _page(store, single, trust, size=8)
    assert len(package_reads) == 2

    # A removed notice is source loss, not a signed source-rights withdrawal.
    notice = _notice_for_b(store, package, fixture.legal.docket.notice_refs)
    source_path, _ = store._paths(notice.artifact_id)
    parked = tmp_path / "notice-b-temporarily-unavailable"
    original_route_package_reader = native_sweep.read_policy_package
    route_changed = []

    def remove_after_route_read(*args: object, **kwargs: object) -> PolicyPackageRead:
        result = original_route_package_reader(*args, **kwargs)
        if not route_changed:
            source_path.rename(parked)
            route_changed.append(True)
        return result

    try:
        with monkeypatch.context() as during_route:
            during_route.setattr(native_sweep, "read_policy_package", remove_after_route_read)
            with pytest.raises(
                ValueError, match="native_policy_route_package_changed_during_replay"
            ):
                read_native_policy_route(
                    FileSystemCAS(store.root), full_route_ref, trust=trust, limits=_READ_LIMITS
                )
        assert route_changed == [True]
    finally:
        if parked.exists():
            parked.rename(source_path)

    original_expected = native_sweep._expected
    original_save = native_sweep.save_portfolio_sweep_page
    changed: list[bool] = []
    published: list[bool] = []

    def remove_after_native_read(*args: object, **kwargs: object):
        result = original_expected(*args, **kwargs)
        if not changed:
            source_path.rename(parked)
            changed.append(True)
        return result

    def record_save(*args: object, **kwargs: object):
        published.append(True)
        return original_save(*args, **kwargs)

    try:
        with monkeypatch.context() as during_production:
            during_production.setattr(native_sweep, "_expected", remove_after_native_read)
            during_production.setattr(native_sweep, "save_portfolio_sweep_page", record_save)
            with pytest.raises(
                ValueError, match="native_package_sweep_basis_changed_during_replay"
            ):
                _page(store, selected, trust, size=1)
        assert changed == [True] and not published
    finally:
        if parked.exists():
            parked.rename(source_path)

    original_page_reader = native_sweep.read_portfolio_sweep_page
    changed.clear()

    def remove_during_read(*args: object, **kwargs: object) -> PortfolioSweepReport:
        page = original_page_reader(*args, **kwargs)
        if not changed:
            source_path.rename(parked)
            changed.append(True)
        return page

    try:
        with monkeypatch.context() as during_read:
            during_read.setattr(native_sweep, "read_portfolio_sweep_page", remove_during_read)
            with pytest.raises(
                ValueError, match="native_package_sweep_basis_changed_during_replay"
            ):
                read_native_package_sweep(
                    FileSystemCAS(store.root), receipt, trust=trust, limits=_READ_LIMITS
                )
        assert changed == [True]
    finally:
        if parked.exists():
            parked.rename(source_path)

    source_path.rename(parked)
    try:
        late = read_policy_package(FileSystemCAS(store.root), package_ref, trust=trust)
        before = {row.measure_id: row for row in package.legal}
        after = {row.measure_id: row for row in late.legal}
        assert after["a"] == before["a"] and after["c"] == before["c"]
        assert after["b"].status in ("conditional", "unavailable")
        assert "b" in late.held_measures
        with pytest.raises(ValueError, match="native_package_sweep_saved_result_mismatch"):
            read_native_package_sweep(
                FileSystemCAS(store.root), receipt, trust=trust, limits=_READ_LIMITS
            )
        _, unaffected = _page(store, single, trust, size=8)
        assert unaffected.all_results == single_page.all_results
    finally:
        parked.rename(source_path)

    # The CLI read command runs in a fresh interpreter after recovery.
    sweep_ref_path = tmp_path / "native-sweep-ref.json"
    sweep_ref_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    assert (
        NativePackageSweepRead.model_validate(
            _cli(
                store,
                trust_path,
                limits_path,
                "reconcile-native-package-sweep",
                "--read",
                sweep_ref_path,
            )
        )
        == replay
    )

    # Non-additive joint observations are retained, not replaced by singleton sums.
    nonadditive_ref = execute_policy_package(store, fixture.requests["latent_forward"], trust=trust)
    nonadditive = NativePackageSweepSelection(
        package_ref=nonadditive_ref, selected_measures=("a", "b", "c"), scenario_capacity=100
    )
    _, joint_page = _page(store, nonadditive, trust, size=8)
    joint = {row.combination.active_policy_ids: row for row in joint_page.all_results}
    assert len(joint) == 8
    assert all(joint[frozenset({name})].objective_value == 0 for name in ("a", "b", "c"))
    assert all(
        joint[frozenset(pair)].objective_value == 0 for pair in (("a", "b"), ("a", "c"), ("b", "c"))
    )
    assert joint[frozenset({"a", "b", "c"})].objective_value == 1
    assert joint[frozenset({"a", "b", "c"})].metrics["scenario_status"] == "limited"

    # A missing prerequisite leaves an explicit unknown, not a fictitious zero.
    dependency_ref = execute_policy_package(
        store, fixture.requests["capacity_dependency"], trust=trust
    )
    dependency = NativePackageSweepSelection(
        package_ref=dependency_ref, selected_measures=("a", "b", "c"), scenario_capacity=100
    )
    partial_page_limit = resolve_limit(
        operation=native_partial.PARTIAL_PAGE_OPERATION,
        unit=native_partial.PARTIAL_PAGE_UNIT,
        constraints={"executor": 8},
        profile_version="d84.partial-subsets.v1",
    )
    partial_inspection_limit = resolve_limit(
        operation=native_partial.PARTIAL_INSPECTION_OPERATION,
        unit=native_partial.PARTIAL_INSPECTION_UNIT,
        constraints={"executor": 20},
        profile_version="d84.partial-subsets.v1",
    )
    partial_replay_limit = resolve_limit(
        operation=native_partial.PARTIAL_REPLAY_OPERATION,
        unit=native_partial.PARTIAL_REPLAY_UNIT,
        constraints={"executor": 8},
        profile_version="d84.partial-subsets.v1",
    )
    partial_page_limit_path = tmp_path / "partial-page-limit.json"
    partial_page_limit_path.write_text(partial_page_limit.model_dump_json(), encoding="utf-8")
    partial_inspection_limit_path = tmp_path / "partial-inspection-limit.json"
    partial_inspection_limit_path.write_text(
        partial_inspection_limit.model_dump_json(), encoding="utf-8"
    )
    partial_replay_limit_path = tmp_path / "partial-replay-limit.json"
    partial_replay_limit_path.write_text(partial_replay_limit.model_dump_json(), encoding="utf-8")
    too_small = resolve_limit(
        operation=native_partial.PARTIAL_PAGE_OPERATION,
        unit=native_partial.PARTIAL_PAGE_UNIT,
        constraints={"executor": 1},
        profile_version="d84.partial-subsets.v1",
    )
    with monkeypatch.context() as before_open:
        before_open.setattr(
            native_sweep,
            "_read_policy_package_with_search_work",
            lambda *args, **kwargs: pytest.fail("over-budget work opened package"),
        )
        with pytest.raises(ValueError, match="native_package_partial_executor_work_limit_exceeded"):
            produce_native_package_sweep_page(
                store,
                dependency,
                trust=trust,
                page_size=2,
                inspection_limit=20,
                partial_page_limit=too_small,
                partial_inspection_limit=partial_inspection_limit,
            )
    partial_request_path = tmp_path / "partial-page-request.json"
    partial_request_path.write_text(
        json.dumps(
            {
                "selection": dependency.model_dump(mode="json"),
                "page_size": 2,
                "inspection_limit": 20,
            }
        ),
        encoding="utf-8",
    )
    first_partial_view = _cli(
        store,
        trust_path,
        limits_path,
        "native-package-sweep-page",
        "--request",
        partial_request_path,
        partial_page_limit_path=partial_page_limit_path,
        partial_inspection_limit_path=partial_inspection_limit_path,
    )
    first_partial_ref = ArtifactRef.model_validate(first_partial_view["page_ref"])
    assert first_partial_ref.kind == native_partial.NATIVE_PARTIAL_PAGE_KIND
    first_partial = native_partial.read_native_package_partial_page_raw(
        FileSystemCAS(store.root), first_partial_ref, limits=_READ_LIMITS
    )
    assert first_partial == first_partial_view
    assert [row["measures"] for row in first_partial["results"]] == [[], ["a"]]
    partial_cursor = NativePackageSweepCursor.model_validate(first_partial["next_cursor"])
    recorded: list[frozenset[str]] = []
    partial_expected = native_partial._expected

    def record_new_only(*args: object, **kwargs: object):
        combination = args[2]
        recorded.append(combination.active_policy_ids)
        return partial_expected(*args, **kwargs)

    with monkeypatch.context() as continuation_run:
        continuation_run.setattr(native_partial, "_expected", record_new_only)
        resumed_partial_ref = produce_native_package_sweep_page(
            store,
            dependency,
            trust=trust,
            page_size=8,
            inspection_limit=20,
            continuation=partial_cursor,
            partial_page_limit=partial_page_limit,
            partial_inspection_limit=partial_inspection_limit,
        )
    assert frozenset() not in recorded and frozenset({"a"}) not in recorded
    resumed_partial = native_partial.read_native_package_partial_page_raw(
        FileSystemCAS(store.root), resumed_partial_ref, limits=_READ_LIMITS
    )
    missing = [row for row in resumed_partial["results"] if row["observation"] == "unresolved"]
    assert any(row["measures"] == ["b"] for row in missing)
    assert all(row["service_slots_used"] is None for row in missing)
    assert all(row["scenario_resource_state"] == "not_established" for row in missing)
    partial_receipt = persist_native_package_sweep(
        store,
        dependency,
        (first_partial_ref, resumed_partial_ref),
        trust=trust,
        limits=_READ_LIMITS,
        partial_page_limit=partial_page_limit,
        partial_inspection_limit=partial_inspection_limit,
        partial_replay_limit=partial_replay_limit,
    )
    partial_read = read_native_package_sweep(
        FileSystemCAS(store.root),
        partial_receipt,
        trust=trust,
        limits=_READ_LIMITS,
        partial_page_limit=partial_page_limit,
        partial_inspection_limit=partial_inspection_limit,
        partial_replay_limit=partial_replay_limit,
    )
    assert isinstance(partial_read, native_partial.NativePackagePartialRead)
    assert partial_read.inspected_subsets == partial_read.total_subsets == 8
    assert partial_read.enumeration_coverage == "complete_selected_space"
    assert partial_read.measured_candidate_rows + partial_read.unresolved_candidate_rows == 8
    assert partial_read.unresolved_candidate_rows >= 1
    assert partial_read.coverage == "open_selected_space"
    assert partial_read.ranking is None and partial_read.ranking_status == "not_established"
    assert partial_read.verified_evaluation_count == 0
    assert partial_read.native_search_work_units <= partial_read.native_search_work_limit
    assert partial_read.accounting_scope == "native_design_search_only"
    assert partial_read.partial_page_limit == partial_page_limit
    assert partial_read.partial_inspection_limit == partial_inspection_limit
    assert partial_read.partial_replay_limit == partial_replay_limit
    with pytest.raises(ValueError, match="native_package_partial_executor_work_limit_required"):
        read_native_package_sweep(
            FileSystemCAS(store.root), partial_receipt, trust=trust, limits=_READ_LIMITS
        )
    other_profile = resolve_limit(
        operation=native_partial.PARTIAL_PAGE_OPERATION,
        unit=native_partial.PARTIAL_PAGE_UNIT,
        constraints={"executor": 9},
        profile_version="d84.partial-subsets.v1",
    )
    with pytest.raises(ValueError, match="resource profile or capacity decision mismatch"):
        read_native_package_sweep(
            FileSystemCAS(store.root),
            partial_receipt,
            trust=trust,
            limits=_READ_LIMITS,
            partial_page_limit=other_profile,
            partial_inspection_limit=partial_inspection_limit,
            partial_replay_limit=partial_replay_limit,
        )
    partial_receipt_path = tmp_path / "partial-sweep-ref.json"
    partial_receipt_path.write_text(partial_receipt.model_dump_json(), encoding="utf-8")
    assert _cli(
        store,
        trust_path,
        limits_path,
        "reconcile-native-package-sweep",
        "--read",
        partial_receipt_path,
        partial_page_limit_path=partial_page_limit_path,
        partial_inspection_limit_path=partial_inspection_limit_path,
        partial_replay_limit_path=partial_replay_limit_path,
    ) == partial_read.model_dump(mode="json")
    assert (
        native_partial.read_native_package_partial_page_raw(
            FileSystemCAS(store.root), first_partial_ref, limits=_READ_LIMITS
        )
        == first_partial
    )

    # A correctly framed saved artifact still cannot turn an unknown into zero.
    forged_partial = load_core_json_artifact(store, resumed_partial_ref)
    missing_row = next(
        row for row in forged_partial["outcomes"] if row["observation"] == "unresolved"
    )
    missing_row["service_slots_used"] = 0
    original_manifest = store.get_manifest(resumed_partial_ref)
    forged_partial_ref = store.put_json(
        forged_partial,
        PutOptions(
            kind=original_manifest.kind,
            media_type=original_manifest.media_type,
            schema=original_manifest.artifact_schema,
            producer=original_manifest.producer,
            inputs=original_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="native_package_partial_unknown_value_invalid"):
        persist_native_package_sweep(
            store,
            dependency,
            (first_partial_ref, forged_partial_ref),
            trust=trust,
            limits=_READ_LIMITS,
            partial_page_limit=partial_page_limit,
            partial_inspection_limit=partial_inspection_limit,
            partial_replay_limit=partial_replay_limit,
        )

    promoted_partial = load_core_json_artifact(store, resumed_partial_ref)
    promoted_row = next(
        row for row in promoted_partial["outcomes"] if row["observation"] == "unresolved"
    )
    assert promoted_row["package_arm"] is not None
    source_page = load_core_json_artifact(store, first_partial_ref)
    promoted_row["observation"] = "measured"
    promoted_row["service_slots_used"] = 0
    promoted_row["scenario_resource_state"] = "within_limit"
    promoted_row["scenario_status"] = promoted_row["package_arm"]["status"]
    promoted_row["reason"] = None
    promoted_row["package_arm"]["service_slots_used"] = 0
    promoted_row["package_arm"]["composition_ref"] = source_page["outcomes"][1]["package_arm"][
        "composition_ref"
    ]
    promoted_page = native_partial._PartialPage.model_validate_json(json.dumps(promoted_partial))
    promoted_ref = store.put_json(
        promoted_page.model_dump(mode="json"),
        PutOptions(
            kind=original_manifest.kind,
            media_type=original_manifest.media_type,
            schema=original_manifest.artifact_schema,
            producer=original_manifest.producer,
            inputs=native_partial._page_inputs(promoted_page),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="native_package_partial_saved_outcome_mismatch"):
        persist_native_package_sweep(
            store,
            dependency,
            (first_partial_ref, promoted_ref),
            trust=trust,
            limits=_READ_LIMITS,
            partial_page_limit=partial_page_limit,
            partial_inspection_limit=partial_inspection_limit,
            partial_replay_limit=partial_replay_limit,
        )

    substituted_partial = load_core_json_artifact(store, first_partial_ref)
    substituted_partial["outcomes"][0]["package_arm"]["composition_ref"] = substituted_partial[
        "outcomes"
    ][1]["package_arm"]["composition_ref"]
    substituted_page = native_partial._PartialPage.model_validate_json(
        json.dumps(substituted_partial)
    )
    first_manifest = store.get_manifest(first_partial_ref)
    substituted_partial_ref = store.put_json(
        substituted_page.model_dump(mode="json"),
        PutOptions(
            kind=first_manifest.kind,
            media_type=first_manifest.media_type,
            schema=first_manifest.artifact_schema,
            producer=first_manifest.producer,
            inputs=native_partial._page_inputs(substituted_page),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="native_package_partial_saved_outcome_mismatch"):
        persist_native_package_sweep(
            store,
            dependency,
            (substituted_partial_ref, resumed_partial_ref),
            trust=trust,
            limits=_READ_LIMITS,
            partial_page_limit=partial_page_limit,
            partial_inspection_limit=partial_inspection_limit,
            partial_replay_limit=partial_replay_limit,
        )
