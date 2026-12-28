"""Verify the CLI consumer of selected package and portfolio evidence."""

from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

import polisyos.runtime.quality.policy_package as package_module
from polisyos.core.artifacts import ArtifactRef, load_core_json_artifact
from polisyos.core.contracts import resolve_limit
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
    JointPortfolioComparisonRequest,
    JointSubsetSelection,
    execute_joint_portfolio_comparison,
    persist_candidate_policy_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.policy_package import (
    PolicyPackageWithPortfolioRead,
    execute_policy_package,
    read_policy_package_with_portfolio,
)
from polisyos.runtime.quality.policy_package_work import PACKAGE_WORK_OPERATION, PACKAGE_WORK_UNIT
from tests._helpers.design_search_portfolio import BURDEN
from tests._helpers.policy_package import ORDERS, build_policy_package_case

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def test_package_cli_reads_matching_portfolio_and_preserves_blocked_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = build_policy_package_case(tmp_path)
    store, trust = fixture.store, fixture.trust
    selection = fixture.requests["capacity_clash"]
    too_small = resolve_limit(
        operation=PACKAGE_WORK_OPERATION,
        unit=PACKAGE_WORK_UNIT,
        constraints={"executor": 1},
        profile_version="small-package-budget.v1",
    )
    calls: list[object] = []
    with monkeypatch.context() as guard:
        guard.setattr(
            package_module,
            "execute_composed_program",
            lambda *args, **kwargs: calls.append((args, kwargs)),
        )
        with pytest.raises(ValueError, match="package_extended_work_budget_exceeded"):
            execute_policy_package(
                store, selection, trust=trust.model_copy(update={"package_work": too_small})
            )
    assert not calls
    package_ref = execute_policy_package(store, selection, trust=trust)
    search = read_design_search_portfolio(store, selection.search_ref, trust=trust.search_trust)
    forward = fixture.requests[ORDERS[0]].candidate_id
    reverse = fixture.requests[ORDERS[1]].candidate_id
    assert search.measurement_counts[forward][selection.model_id][selection.resource_metric_id] == (
        1,
        121,
    )
    assert search.measurement_counts[reverse][selection.model_id][selection.resource_metric_id] == (
        0,
        121,
    )
    registry = read_candidate_mechanism_registry(
        store, search.request.registry_ref, trust=trust.search_trust
    )

    def make_comparison(candidate_id: str, *, metric_id: str = selection.resource_metric_id):
        candidate = next(row for row in registry.candidates if row.candidate_id == candidate_id)
        policy_id = candidate.policy.policy_id
        dimension = PortfolioResourceDimension(kind="quantity", unit="places")
        plan = PortfolioResourcePlan(
            covered_policy_ids=[policy_id],
            pools=[
                PortfolioResourcePool(
                    resource_ref="counter",
                    owner_ref="district",
                    resource_kind="renewable",
                    dimension=dimension,
                    period_unit="month",
                    period_origin_ref="2026-07",
                    capacities=[PortfolioResourceCapacity(period_index=0, amount="100")],
                )
            ],
            demands=[
                PortfolioResourceDemand(
                    demand_id="declared-demand",
                    policy_id=policy_id,
                    resource_ref="counter",
                    owner_ref="district",
                    dimension=dimension,
                    period_unit="month",
                    period_origin_ref="2026-07",
                    period_start=0,
                    period_count=1,
                    amount_per_period="120",
                )
            ],
        )
        portfolio = PolicyPortfolio(
            portfolio_id="program", policies=[candidate.policy], resource_plan=plan
        )
        portfolio_ref = persist_candidate_policy_portfolio(store, portfolio)
        request = JointPortfolioComparisonRequest(
            portfolio_ref=portfolio_ref,
            search_ref=selection.search_ref,
            ordered_policy_ids=(policy_id,),
            joint_candidate_id=candidate_id,
            subset_candidates=(
                JointSubsetSelection(policy_ids=(policy_id,), candidate_id=candidate_id),
            ),
            metric_id=metric_id,
        )
        return execute_joint_portfolio_comparison(store, request, trust=trust.search_trust)

    comparison_ref = make_comparison(selection.candidate_id)
    direct = read_policy_package_with_portfolio(store, package_ref, comparison_ref, trust=trust)
    assert direct.comparison.resource_status == "exceeded"
    assert direct.comparison.resource_basis == "consumer_asserted"
    assert direct.comparison.candidate_status == "limited"
    assert direct.package.full.status == direct.status == "blocked"
    assert direct.comparison.model_comparisons[selection.model_id].joint_value is not None
    assert direct.currentness == "rechecked_before_return_not_an_atomic_snapshot"

    package_path = tmp_path / "package-ref.json"
    comparison_path = tmp_path / "comparison-ref.json"
    trust_path = tmp_path / "package-trust.json"
    package_path.write_text(package_ref.model_dump_json(), encoding="utf-8")
    comparison_path.write_text(comparison_ref.model_dump_json(), encoding="utf-8")
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")
    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.ops_runners.runtime_cli",
        "scientist",
        "review-policy-package",
        "--cas-root",
        str(store.root),
        "--trust",
        str(trust_path),
        "--read",
        str(package_path),
        "--portfolio-comparison",
        str(comparison_path),
    ]
    response = subprocess.run(command, capture_output=True, text=True, check=False, timeout=240)
    assert response.returncode == 0, response.stderr
    assert PolicyPackageWithPortfolioRead.model_validate_json(response.stdout) == direct

    other_ref = make_comparison(fixture.requests["capacity_dependency"].candidate_id)
    with pytest.raises(ValueError, match="package_joint_portfolio_scope_mismatch"):
        read_policy_package_with_portfolio(store, package_ref, other_ref, trust=trust)

    other_metric_ref = make_comparison(selection.candidate_id, metric_id=BURDEN)
    with pytest.raises(ValueError, match="package_joint_portfolio_scope_mismatch"):
        read_policy_package_with_portfolio(store, package_ref, other_metric_ref, trust=trust)

    notice = next(
        ref
        for ref in fixture.legal.docket.notice_refs
        if (
            (target := load_core_json_artifact(store, ref)["target"])["step_id"] == "b"
            and ArtifactRef.model_validate(target["policy_ref"]) == direct.package.policy_ref
        )
    )
    notice_path, _ = store._paths(notice.artifact_id)
    held_notice = tmp_path / "portfolio-notice-held"
    read_comparison = package_module.read_joint_portfolio_comparison
    removed: list[bool] = []

    def remove_notice_during_replay(*args, **kwargs):
        replay = read_comparison(*args, **kwargs)
        notice_path.rename(held_notice)
        removed.append(True)
        return replay

    try:
        with monkeypatch.context() as changed:
            changed.setattr(
                package_module, "read_joint_portfolio_comparison", remove_notice_during_replay
            )
            with pytest.raises(
                ValueError, match="package_joint_portfolio_basis_changed_during_read"
            ):
                read_policy_package_with_portfolio(store, package_ref, comparison_ref, trust=trust)
        assert removed == [True]
    finally:
        if held_notice.exists():
            held_notice.rename(notice_path)

    # A public combined view cannot be substituted for the signed party view.
    refused = subprocess.run(
        [*command, "--reader-request", str(package_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert refused.returncode != 0
    assert "package_portfolio_comparison_reader_scope_unsupported" in refused.stderr
