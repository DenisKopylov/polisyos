"""Replay a selected native search through the candidate portfolio bridge."""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import CoreJsonReadLimits, PutOptions, load_core_json_artifact
from polisyos.core.canon import CanonSpec
from polisyos.ir.loading.portfolio import (
    PolicyPortfolio,
    PortfolioResourceCapacity,
    PortfolioResourceDemand,
    PortfolioResourceDimension,
    PortfolioResourcePlan,
    PortfolioResourcePool,
)
from polisyos.runtime.quality.candidate_mechanism_registry import read_candidate_mechanism_registry
from polisyos.runtime.quality.design_search_portfolio import (
    JointPortfolioComparisonRead,
    JointPortfolioComparisonRequest,
    JointSubsetSelection,
    _joint_candidate_status,
    execute_design_search_portfolio,
    execute_joint_portfolio_comparison,
    persist_candidate_policy_portfolio,
    read_joint_portfolio_comparison,
)
from tests._helpers.design_search_portfolio import ACCESS, build_design_search_case

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def test_joint_status_retains_excluded_open_and_caps_all_other_candidates() -> None:
    assert _joint_candidate_status("excluded") == "excluded"
    assert _joint_candidate_status("open") == "open"
    assert _joint_candidate_status("infeasible") == "limited"
    assert _joint_candidate_status("feasible") == "limited"
    assert _joint_candidate_status("limited") == "limited"


def test_candidate_portfolio_reopens_native_simulation_and_rejects_substitution(
    tmp_path: Path,
) -> None:
    case = build_design_search_case(tmp_path)
    search_ref = execute_design_search_portfolio(case.store, case.request, trust=case.trust)
    registry = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    candidate_id = case.ids["small_subsidy"]
    candidate = next(item for item in registry.candidates if item.candidate_id == candidate_id)
    unit = PortfolioResourceDimension(kind="quantity", unit="places")
    plan = PortfolioResourcePlan(
        covered_policy_ids=["small_subsidy"],
        pools=[
            PortfolioResourcePool(
                resource_ref="counter",
                owner_ref="district",
                resource_kind="renewable",
                dimension=unit,
                period_unit="month",
                period_origin_ref="2026-02",
                capacities=[PortfolioResourceCapacity(period_index=0, amount="50")],
            )
        ],
        demands=[
            PortfolioResourceDemand(
                demand_id="demand-1",
                policy_id="small_subsidy",
                resource_ref="counter",
                owner_ref="district",
                dimension=unit,
                period_unit="month",
                period_origin_ref="2026-02",
                period_start=0,
                period_count=1,
                amount_per_period="60",
            )
        ],
    )
    portfolio = PolicyPortfolio(
        portfolio_id="candidate", policies=[candidate.policy], resource_plan=plan
    )
    portfolio_ref = persist_candidate_policy_portfolio(case.store, portfolio)
    request = JointPortfolioComparisonRequest(
        portfolio_ref=portfolio_ref,
        search_ref=search_ref,
        ordered_policy_ids=("small_subsidy",),
        joint_candidate_id=candidate_id,
        subset_candidates=(
            JointSubsetSelection(policy_ids=("small_subsidy",), candidate_id=candidate_id),
        ),
        metric_id=ACCESS,
    )
    result_ref = execute_joint_portfolio_comparison(case.store, request, trust=case.trust)
    result = read_joint_portfolio_comparison(case.store, result_ref, trust=case.trust)
    assert result.native_trial_status == "feasible"
    assert result.candidate_status == "limited"
    assert result.combination_status == "invalid"
    assert result.resource_basis == "consumer_asserted"
    assert result.resource_status == "exceeded"
    assert result.resource_shortage == Decimal("10")
    assert "independently_verified_resource_capacity" in result.may_not_use_for
    assert result.model_comparisons["controlled"].status == "compared"
    assert result.model_comparisons["controlled"].joint_residual == 0

    # Reopen the same comparison through 1 selected policy ref. This exercises
    # the new referenced-roster route through persistence, producer, resource
    # calculation, and exact readback while preserving the inline route above.
    policy_ref = case.store.put_json(
        candidate.policy.model_dump(mode="json"),
        PutOptions(kind="ir.policy_spec", media_type="application/json"),
        return_selected_profile=True,
    )
    referenced = PolicyPortfolio(
        portfolio_id="referenced_candidate",
        policy_refs=[str(policy_ref.artifact_id)],
        resource_plan=plan,
    )
    referenced_ref = persist_candidate_policy_portfolio(case.store, referenced)
    referenced_request = request.model_copy(
        update={"portfolio_ref": referenced_ref, "selected_policy_refs": (policy_ref,)}
    )
    read_limits = CoreJsonReadLimits(
        max_bytes=64_000, max_depth=32, max_elements=10_000, max_manifest_bytes=64_000
    )
    with pytest.raises(ValueError, match="joint_portfolio_policy_read_limits_required"):
        execute_joint_portfolio_comparison(case.store, referenced_request, trust=case.trust)
    referenced_result_ref = execute_joint_portfolio_comparison(
        case.store, referenced_request, trust=case.trust, direct_read_limits=read_limits
    )
    referenced_result = read_joint_portfolio_comparison(
        case.store, referenced_result_ref, trust=case.trust, direct_read_limits=read_limits
    )
    assert referenced_result.resource_status == "exceeded"
    assert referenced_result.resource_shortage == Decimal("10")
    assert referenced_result.model_comparisons["controlled"].status == "compared"
    assert len(case.store.get_manifest(referenced_result_ref).inputs) == 3
    with pytest.raises(ValueError, match="portfolio_selected_reference_denominator_mismatch"):
        execute_joint_portfolio_comparison(
            case.store,
            referenced_request.model_copy(update={"selected_policy_refs": ()}),
            trust=case.trust,
            direct_read_limits=read_limits,
        )

    unknown = PolicyPortfolio(portfolio_id="unknown", policies=[candidate.policy])
    unknown_ref = persist_candidate_policy_portfolio(case.store, unknown)
    unknown_request = request.model_copy(update={"portfolio_ref": unknown_ref})
    unknown_result_ref = execute_joint_portfolio_comparison(
        case.store, unknown_request, trust=case.trust
    )
    unknown_result = read_joint_portfolio_comparison(
        case.store, unknown_result_ref, trust=case.trust
    )
    assert unknown_result.native_trial_status == "feasible"
    assert unknown_result.candidate_status == "limited"
    assert unknown_result.resource_status == "not_established"
    assert unknown_result.resource_basis == "not_established"

    higher_pool = plan.pools[0].model_copy(
        update={"capacities": [PortfolioResourceCapacity(period_index=0, amount="150")]}
    )
    higher_plan = plan.model_copy(update={"pools": [higher_pool]})
    higher_portfolio = portfolio.model_copy(update={"resource_plan": higher_plan})
    higher_ref = persist_candidate_policy_portfolio(case.store, higher_portfolio)
    higher_request = request.model_copy(update={"portfolio_ref": higher_ref})
    higher_result_ref = execute_joint_portfolio_comparison(
        case.store, higher_request, trust=case.trust
    )
    higher_result = read_joint_portfolio_comparison(case.store, higher_result_ref, trust=case.trust)
    assert higher_result.native_trial_status == "feasible"
    assert higher_result.candidate_status == "limited"
    assert higher_result.combination_status == "valid"
    assert higher_result.resource_basis == "consumer_asserted"
    assert higher_result.resource_status == "fit"

    infeasible_candidate = next(
        item for item in registry.candidates if item.candidate_id == case.ids["tax_only"]
    )
    infeasible_policy = infeasible_candidate.policy
    infeasible_ref = persist_candidate_policy_portfolio(
        case.store, PolicyPortfolio(portfolio_id="infeasible", policies=[infeasible_policy])
    )
    infeasible_request = request.model_copy(
        update={
            "portfolio_ref": infeasible_ref,
            "ordered_policy_ids": (infeasible_policy.policy_id,),
            "joint_candidate_id": infeasible_candidate.candidate_id,
            "subset_candidates": (
                JointSubsetSelection(
                    policy_ids=(infeasible_policy.policy_id,),
                    candidate_id=infeasible_candidate.candidate_id,
                ),
            ),
        }
    )
    infeasible_result = read_joint_portfolio_comparison(
        case.store,
        execute_joint_portfolio_comparison(case.store, infeasible_request, trust=case.trust),
        trust=case.trust,
    )
    assert infeasible_result.native_trial_status == "infeasible"
    assert infeasible_result.candidate_status == "limited"
    assert infeasible_result.resource_status == "not_established"

    # The ordinary CLI can construct the source and read the exact result again.
    request_path = tmp_path / "joint-request.json"
    portfolio_path = tmp_path / "joint-portfolio.json"
    trust_path = tmp_path / "joint-trust.json"
    data = request.model_dump(mode="json")
    del data["portfolio_ref"]
    request_path.write_text(json.dumps(data), encoding="utf-8")
    portfolio_path.write_text(portfolio.model_dump_json(), encoding="utf-8")
    trust_path.write_text(case.trust.model_dump_json(), encoding="utf-8")
    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.ops_runners.runtime_cli",
        "scientist",
        "compare-joint-portfolio",
        "--cas-root",
        str(case.store.root),
        "--trust",
        str(trust_path),
    ]
    produced = subprocess.run(
        [*command, "--request", str(request_path), "--portfolio", str(portfolio_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert produced.returncode == 0, produced.stderr
    cli_result = JointPortfolioComparisonRead.model_validate_json(produced.stdout)
    assert cli_result.resource_shortage == Decimal("10")
    assert cli_result.candidate_status == "limited"
    cli_ref_path = tmp_path / "joint-ref.json"
    cli_ref_path.write_text(cli_result.comparison_ref.model_dump_json(), encoding="utf-8")
    reread = subprocess.run(
        [*command, "--read", str(cli_ref_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert reread.returncode == 0, reread.stderr
    assert JointPortfolioComparisonRead.model_validate_json(reread.stdout) == cli_result
    wrong_scope = subprocess.run(
        [*command, "--read", str(cli_ref_path), "--portfolio", str(portfolio_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert wrong_scope.returncode != 0
    assert "joint_portfolio_read_cannot_replace_portfolio" in wrong_scope.stderr

    wrong = request.model_copy(update={"joint_candidate_id": case.ids["tax_only"]})
    with pytest.raises(ValueError, match="native_composition_mismatch"):
        execute_joint_portfolio_comparison(case.store, wrong, trust=case.trust)

    # Reuse the valid lineage and producer while changing only the value.
    # A selected, well-formed receipt does not prove its recorded calculation.
    changed = load_core_json_artifact(case.store, result_ref)
    changed["comparison"]["model_comparisons"]["controlled"]["joint_value"] = 0.123
    manifest = case.store.get_manifest(result_ref)
    altered = case.store.put_json(
        changed,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="comparison_replay_mismatch"):
        read_joint_portfolio_comparison(case.store, altered, trust=case.trust)
