"""Resolve more than twenty selected policy sources into the search consumer."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits, PutOptions
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import (
    PolicyPortfolio,
    PortfolioResourceCapacity,
    PortfolioResourceDemand,
    PortfolioResourceDimension,
    PortfolioResourcePlan,
    PortfolioResourcePool,
)
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanism,
    _compose_policy_sequence,
)
from polisyos.runtime.quality.design_search_portfolio import (
    JointPortfolioComparisonRequest,
    JointSubsetSelection,
    _joint_inputs,
    _joint_subsets,
)
from polisyos.scientist.methods.search import portfolio_resolution
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.objective import CompositeObjective
from polisyos.scientist.methods.search.portfolio import PortfolioSearchSpace
from polisyos.scientist.methods.search.portfolio_resolution import (
    ResolvedPortfolioView,
)
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.policy_design import (
    FiniteProgramBudget,
    FiniteProgramCandidate,
    finite_program_schedule,
    resolve_policy_portfolio,
)
from tests._helpers.candidate_mechanism_registry import (
    district_funding_action,
    district_funding_policy,
)
from tests.unit.scientist.search.test_portfolio_search import _NoopGenerator, _NoopObjective

if TYPE_CHECKING:
    from pathlib import Path

LIMITS = CoreJsonReadLimits(
    max_bytes=64_000, max_depth=32, max_elements=10_000, max_manifest_bytes=64_000
)


def _controller() -> SearchController:
    return SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1), objective=CompositeObjective([_NoopObjective()])
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=lambda _candidate, _context: {},
    )


def _policy(policy_id: str) -> PolicySpec:
    return district_funding_policy(policy_id, district_funding_action(f"action_{policy_id}"))


def _selected(store: FileSystemCAS, policy_id: str) -> ArtifactRef:
    policy = _policy(policy_id)
    return store.put_json(
        policy.model_dump(mode="json"),
        PutOptions(kind="ir.policy_spec", media_type="application/json"),
        return_selected_profile=True,
    )


def _source(store: FileSystemCAS) -> tuple[PolicyPortfolio, tuple[ArtifactRef, ...]]:
    ids = [f"p{i:02}" for i in range(21)]
    refs = tuple(_selected(store, item) for item in ids)
    dim = PortfolioResourceDimension(kind="quantity", unit="places")
    pool = PortfolioResourcePool(
        resource_ref="shared",
        owner_ref="office",
        resource_kind="renewable",
        dimension=dim,
        period_unit="month",
        period_origin_ref="2026-01",
        capacities=[PortfolioResourceCapacity(period_index=0, amount="21")],
    )
    demands = [
        PortfolioResourceDemand(
            demand_id=f"d{i}",
            policy_id=item,
            resource_ref="shared",
            owner_ref="office",
            dimension=dim,
            period_unit="month",
            period_origin_ref="2026-01",
            period_start=0,
            period_count=1,
            amount_per_period="1",
        )
        for i, item in enumerate(ids)
    ]
    source = PolicyPortfolio(
        portfolio_id="linked",
        policy_refs=[str(ref.artifact_id) for ref in refs],
        required_policies=ids,
        resource_plan=PortfolioResourcePlan(covered_policy_ids=ids, pools=[pool], demands=demands),
    )
    return source, refs


def test_policy_design_facade_exports_the_canonical_portfolio_resolver() -> None:
    from polisyos.scientist import policy_design

    assert "resolve_policy_portfolio" in policy_design.__all__
    assert resolve_policy_portfolio is portfolio_resolution.resolve_policy_portfolio


def test_resolved_21_policy_refs_reach_real_search_and_shared_calculation(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    source, refs = _source(store)
    assert source.assess_combination(set()).reason == "policy_references_unresolved"
    with pytest.raises(ValueError, match="policy_references_unresolved"):
        source.total_benefit({})
    with pytest.raises(ValueError, match="policy_references_unresolved"):
        source.joint_effect_coverage(set())
    with pytest.raises(ValueError, match="policy_references_unresolved"):
        source.normalize_benefit_basis({})
    view = resolve_policy_portfolio(store, source, selected_refs=refs, limits=LIMITS)
    assert view.verify_current()
    ids = set(view.policy_ids)
    assert len(ids) == 21
    assessment = view.assess_combination(ids)
    assert assessment.status == "valid" and assessment.resources.status == "fit"
    assert view.total_benefit(dict.fromkeys(ids, 1.0)) == 21.0
    assert view.joint_effect_coverage(ids) == "not_established"

    # The comparison bridge sees the same complete selected roster. Build the
    # actual native source surface: 21 singletons, all 210 pairs, and the one
    # 21-policy joint candidate. No simulation loop is needed to verify the
    # binding and whole-roster resource semantics.
    native: list[CandidateMechanism] = []
    singles: dict[str, CandidateMechanism] = {}
    for policy, ref in zip(view.policies, refs, strict=True):
        candidate = CandidateMechanism(
            candidate_id=f"single-{policy.policy_id}",
            mechanism_key=f"mechanism-{policy.policy_id}",
            policy=policy,
            actions=(),
            source_ref=ref,
            origin="grammar",
            derivation="authored",
            goal_metrics=(),
        )
        singles[policy.policy_id] = candidate
        native.append(candidate)

    from itertools import combinations

    pair_candidates: list[CandidateMechanism] = []
    pair_selections: list[JointSubsetSelection] = []
    for left, right in combinations(ids, 2):
        policy = _compose_policy_sequence((singles[left], singles[right]))
        candidate = CandidateMechanism(
            candidate_id=f"pair-{left}-{right}",
            mechanism_key=f"pair-key-{left}-{right}",
            policy=policy,
            actions=(),
            source_ref=refs[0],
            source_refs=(refs[0], refs[1]),
            source_policy_ids=(left, right),
            origin="grammar",
            derivation="authored",
            goal_metrics=(),
        )
        pair_candidates.append(candidate)
        pair_selections.append(
            JointSubsetSelection(policy_ids=(left, right), candidate_id=candidate.candidate_id)
        )
    native.extend(pair_candidates)
    joint_policy = _compose_policy_sequence(tuple(singles[item] for item in ids))
    joint = CandidateMechanism(
        candidate_id="joint-21",
        mechanism_key="joint-key-21",
        policy=joint_policy,
        actions=(),
        source_ref=refs[0],
        source_refs=refs,
        source_policy_ids=tuple(ids),
        origin="grammar",
        derivation="authored",
        goal_metrics=(),
    )
    native.append(joint)
    request = JointPortfolioComparisonRequest(
        portfolio_ref=store.put_json(
            {"selected": True},
            PutOptions(kind="test.candidate_portfolio", media_type="application/json"),
            return_selected_profile=True,
        ),
        search_ref=store.put_json(
            {"selected": True},
            PutOptions(kind="test.native_search", media_type="application/json"),
            return_selected_profile=True,
        ),
        selected_policy_refs=refs,
        ordered_policy_ids=tuple(ids),
        joint_candidate_id=joint.candidate_id,
        subset_candidates=(
            *(
                JointSubsetSelection(policy_ids=(item,), candidate_id=singles[item].candidate_id)
                for item in ids
            ),
            *pair_selections,
        ),
        metric_id="metric",
    )
    candidates, subsets = _joint_subsets(source, view.policies, tuple(native), request)
    assert len(candidates) == 232
    assert len(subsets) == 231
    assert len(native) == 232
    assert view.assess_combination(ids).resources.status == "fit"
    constrained_data = source.model_dump(mode="python")
    constrained_data["resource_plan"]["pools"][0]["capacities"][0]["amount"] = Decimal("20")
    constrained_source = PolicyPortfolio.model_validate(constrained_data)
    constrained_view = resolve_policy_portfolio(
        store, constrained_source, selected_refs=refs, limits=LIMITS
    )
    constrained = constrained_view.assess_combination(ids)
    assert constrained.status == "invalid"
    assert constrained.resources.status == "exceeded"
    assert constrained.resources.shortage == Decimal("1")

    # One omitted pair leaves 231 of the required 232 candidate surface
    # entries (joint + all singleton/pair trials), so the comparison cannot
    # claim a complete pairwise prediction.
    missing_pair_request = request.model_copy(
        update={"subset_candidates": request.subset_candidates[:-1]}
    )
    _, incomplete_subsets = _joint_subsets(
        source, view.policies, tuple(native), missing_pair_request
    )
    assert len(native) == 232 and len(native) - 1 == 231
    assert len(incomplete_subsets) == 230
    assert sum(len(policy_ids) == 2 for policy_ids in incomplete_subsets) == 209
    assert len(ids) * (len(ids) - 1) // 2 == 210
    missing_pair_id = pair_candidates[-1].candidate_id
    scheduled = tuple(
        FiniteProgramCandidate(
            candidate_id=item.candidate_id,
            mechanism_id=item.mechanism_key,
            cheap_score=None if item.candidate_id == missing_pair_id else 1.0,
            effort_limit=1,
        )
        for item in native
    )
    full_schedule = finite_program_schedule(
        scheduled,
        FiniteProgramBudget(joint_trials=232, work_units=232),
        "coverage_reserved",
    )[1]
    reduced_schedule = finite_program_schedule(
        scheduled,
        FiniteProgramBudget(joint_trials=231, work_units=231),
        "coverage_reserved",
    )[1]
    assert len(full_schedule) == 232
    assert len(reduced_schedule) == 231
    assert set(full_schedule) - set(reduced_schedule) == {missing_pair_id}

    lineage = _joint_inputs(request)
    assert len(lineage) == 23
    assert [item.role for item in lineage[2:]] == [
        f"candidate_policy_source_{index}" for index in range(21)
    ]
    with pytest.raises(ValueError, match="portfolio_selected_reference_denominator_mismatch"):
        resolve_policy_portfolio(store, source, selected_refs=tuple(reversed(refs)), limits=LIMITS)
    with pytest.raises(ValueError, match="portfolio_selected_reference_denominator_mismatch"):
        resolve_policy_portfolio(store, source, selected_refs=refs[:-1], limits=LIMITS)
    substituted = (*refs[:-1], _selected(store, "outside"))
    with pytest.raises(ValueError, match="portfolio_selected_reference_denominator_mismatch"):
        resolve_policy_portfolio(store, source, selected_refs=substituted, limits=LIMITS)

    search = PortfolioSearchSpace(view)
    candidates = search.enumerate_combinations()
    assert len(candidates) == 1 and candidates[0].active_policy_ids == frozenset(ids)
    assert view.model_dump(mode="json")["selected_refs"][-1]["manifest_profile_sha256"]
    results = _controller().run_portfolio_search(
        portfolio=view,
        evaluator=lambda combination, _context: float(len(combination.active_policy_ids)),
        max_evaluations=1,
    )
    assert len(results) == 1
    assert results[0].objective_value == 21.0
    assert results[0].combination.active_policy_ids == frozenset(ids)

    # The same 21-policy basis also works as one inline policy and 20 selected
    # refs, without widening the historical inline DTO ceiling.
    alternate_data = source.model_dump(mode="python")
    alternate_data["policies"] = [_policy("p00").model_dump(mode="python")]
    alternate_data["policy_refs"] = [str(ref.artifact_id) for ref in refs[1:]]
    alternate_source = PolicyPortfolio.model_validate(alternate_data)
    alternate = resolve_policy_portfolio(
        store, alternate_source, selected_refs=refs[1:], limits=LIMITS
    )
    assert alternate.policy_ids == view.policy_ids
    assert alternate.assess_combination(ids) == assessment
    assert alternate.total_benefit(dict.fromkeys(ids, 1.0)) == 21.0
    assert PortfolioSearchSpace(alternate).enumerate_combinations() == candidates
    alternate_results = _controller().run_portfolio_search(
        portfolio=alternate,
        evaluator=lambda combination, _context: float(len(combination.active_policy_ids)),
        max_evaluations=1,
    )
    assert len(alternate_results) == 1
    assert alternate_results[0].combination == results[0].combination
    assert alternate_results[0].objective_value == results[0].objective_value

    # Remove a middle source, rather than a suffix, and reject both views
    # before the evaluator sees an incomplete 21-policy set.
    middle, _ = store._paths(refs[10].artifact_id)
    held = middle.with_name(middle.name + ".held")
    middle.rename(held)
    try:
        for selected_view in (view, alternate):
            calls: list[object] = []
            with pytest.raises(ValueError, match="definition_changed"):
                _controller().run_portfolio_search(
                    portfolio=selected_view,
                    evaluator=lambda combination, _context, target=calls: target.append(
                        combination
                    ),
                    max_evaluations=1,
                )
            assert not calls
    finally:
        held.rename(middle)
    assert view.verify_current() and alternate.verify_current()


def test_resolution_refuses_incomplete_foreign_duplicate_and_changed_sources(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    source, refs = _source(store)
    with pytest.raises(ValueError, match="denominator_mismatch"):
        resolve_policy_portfolio(store, source, selected_refs=refs[:-1], limits=LIMITS)
    with pytest.raises(ValueError, match="denominator_mismatch"):
        resolve_policy_portfolio(store, source, selected_refs=(*refs[:-1], refs[0]), limits=LIMITS)
    wrong_kind = refs[0].model_copy(update={"kind": "ir.model_spec"})
    with pytest.raises(ValueError, match="kind_mismatch"):
        resolve_policy_portfolio(
            store, source, selected_refs=(wrong_kind, *refs[1:]), limits=LIMITS
        )
    no_profile = refs[0].model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(ValueError, match="profile_missing"):
        resolve_policy_portfolio(
            store, source, selected_refs=(no_profile, *refs[1:]), limits=LIMITS
        )
    last_profile_changed = refs[-1].model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    with pytest.raises(ValueError):
        resolve_policy_portfolio(
            store, source, selected_refs=(*refs[:-1], last_profile_changed), limits=LIMITS
        )
    tiny = CoreJsonReadLimits(max_bytes=1, max_depth=1, max_elements=1, max_manifest_bytes=64_000)
    with pytest.raises(ValueError):
        resolve_policy_portfolio(store, source, selected_refs=refs, limits=tiny)

    view = resolve_policy_portfolio(store, source, selected_refs=refs, limits=LIMITS)
    with pytest.raises(ValueError, match="source_mismatch"):
        ResolvedPortfolioView(
            store=store,
            source=source,
            refs=refs,
            policies=[PolicySpec(policy_id="p00")],
            limits=LIMITS,
        )

    path, _ = store._paths(refs[-1].artifact_id)
    original = path.read_bytes()
    path.write_bytes(b"{}")
    try:
        assert not view.verify_current()
        assert view.assess_combination({"p20"}).status == "not_established"
        with pytest.raises(ValueError, match="definition_changed"):
            view.total_benefit({"p20": 1.0}, active_policy_ids={"p20"})
        calls: list[object] = []
        with pytest.raises(ValueError, match="definition_changed"):
            _controller().run_portfolio_search(
                portfolio=view,
                evaluator=lambda combination, _context: calls.append(combination),
                max_evaluations=1,
            )
        assert not calls
    finally:
        path.write_bytes(original)
    assert view.verify_current()


def test_multiple_combinations_recheck_selected_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    source, refs = _source(store)
    source = PolicyPortfolio.model_validate(
        {**source.model_dump(mode="python"), "required_policies": source.required_policies[:-2]}
    )
    view = resolve_policy_portfolio(store, source, selected_refs=refs, limits=LIMITS)
    actual_selected_policy = portfolio_resolution._selected_policy
    reads: list[str] = []

    def counted_selected_policy(store, ref, *, limits):
        reads.append(str(ref.artifact_id))
        return actual_selected_policy(store, ref, limits=limits)

    monkeypatch.setattr(portfolio_resolution, "_selected_policy", counted_selected_policy)
    combinations = PortfolioSearchSpace(view).enumerate_combinations()
    assert len(combinations) == 4
    assert len(reads) >= len(refs)
    assert set(reads) == {str(ref.artifact_id) for ref in refs}

    middle, _ = store._paths(refs[10].artifact_id)
    held = middle.with_name(middle.name + ".held")
    calls: list[object] = []

    def revoke_during_evaluation(combination, _context):
        calls.append(combination)
        middle.rename(held)
        return 1.0

    try:
        with pytest.raises(ValueError, match="definition_changed"):
            _controller().run_portfolio_search(
                portfolio=view, evaluator=revoke_during_evaluation, max_evaluations=4
            )
        assert len(calls) == 1
    finally:
        if held.exists():
            held.rename(middle)
    assert view.verify_current()


def test_mixed_inline_and_selected_sources_do_not_infer_resource_identity(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = _selected(store, "remote")
    dim = PortfolioResourceDimension(kind="money", unit="funds", currency="EUR", nominal_year=2026)
    source = PolicyPortfolio(
        portfolio_id="mixed",
        policies=[PolicySpec(policy_id="inline")],
        policy_refs=[str(ref.artifact_id)],
        resource_plan=PortfolioResourcePlan(
            covered_policy_ids=["inline", "remote"],
            pools=[
                PortfolioResourcePool(
                    resource_ref="pool",
                    owner_ref="office",
                    resource_kind="stock",
                    dimension=dim,
                    period_unit="month",
                    period_origin_ref="2026-01",
                    capacities=[PortfolioResourceCapacity(amount=Decimal("100"))],
                )
            ],
            demands=[
                PortfolioResourceDemand(
                    demand_id="d",
                    policy_id="remote",
                    resource_ref="pool",
                    owner_ref="alias",
                    dimension=dim,
                    period_unit="month",
                    period_origin_ref="2026-01",
                    period_start=0,
                    period_count=1,
                    amount_per_period=Decimal("60"),
                )
            ],
        ),
    )
    view = resolve_policy_portfolio(store, source, selected_refs=[ref], limits=LIMITS)
    assert view.policy_ids == ["inline", "remote"]
    assert view.assess_combination({"remote"}).reason == "resource_owner_unmatched"
