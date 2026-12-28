"""Preserve contested and blocking signals in the real mandate composer."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Literal

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions
from polisyos.runtime.quality.legal_action_applicability import LegalActionScope
from polisyos.runtime.quality.policy_package import (
    PackageArmReading,
    PolicyPackageMandate,
    PolicyPackageRead,
    PolicyPackageRequest,
    _interaction,
    _mandate_review,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("single_status", "pair_status", "pair_resource", "missing_prefix", "expected", "contested"),
    [
        ("limited", "contested", "within_limit", False, "limited", True),
        ("contested", "contested", "within_limit", False, "limited", True),
        ("blocked", "contested", "unavailable", False, "limited", True),
        ("blocked", "contested", "within_limit", True, "limited", True),
        ("blocked", "blocked", "within_limit", False, "blocked", False),
        ("admissible", "admissible", "within_limit", False, "admissible", False),
    ],
)
def test_mandates_preserve_mixed_native_outcomes(
    tmp_path: Path,
    single_status: Literal["admissible", "limited", "contested", "blocked"],
    pair_status: Literal["admissible", "limited", "contested", "blocked"],
    pair_resource: Literal["within_limit", "unavailable"],
    missing_prefix: bool,
    expected: str,
    contested: bool,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")

    def source(name: str):
        return store.put_json(
            {"source": name},
            PutOptions(kind=f"test.{name}", media_type="application/json"),
            return_selected_profile=True,
        )

    package_ref, policy_ref, grant_a, grant_b = (
        source(name) for name in ("package", "policy", "a", "b")
    )
    scope = LegalActionScope(
        jurisdiction="test",
        territory="test",
        population="resident",
        purpose="review",
        recipient="office",
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    request = PolicyPackageRequest(
        search_ref=source("search"),
        candidate_id="candidate",
        model_id="model",
        legal_refs={},
        legal_scope=scope,
        capacity_ref=source("capacity"),
        channel="counter",
        resource_metric_id="access",
        as_of=now.date(),
        known_at=now,
    )

    def arm(
        measures: tuple[str, ...],
        status: Literal["admissible", "limited", "contested", "blocked"],
        resource: Literal["within_limit", "unavailable"] = "within_limit",
    ) -> PackageArmReading:
        return PackageArmReading(
            measures=measures,
            status=status,
            modeled_status=status,
            service_slots_used=len(measures) if resource == "within_limit" else None,
            resource_state=resource,
            hard_bounds=(),
            unresolved_prerequisites={},
            reasons=(),
            active_plan_nodes=measures,
        )

    baseline, a, b, pair = (
        arm((), "admissible"),
        arm(("a",), single_status, "unavailable" if missing_prefix else "within_limit"),
        arm(("b",), single_status),
        arm(("a", "b"), pair_status, pair_resource),
    )
    package = PolicyPackageRead(
        result_ref=package_ref,
        rule_version="local_selected_package.v2",
        request=request,
        case_id="case",
        district="district",
        model_population_scope="resident",
        model_valid_time_scope="selected",
        model_transaction_time="selected",
        policy_ref=policy_ref,
        capacity_evaluation="slots_and_operator_minutes.v2",
        capacity_limit=100,
        capacity_limitation=None,
        legal=(),
        baseline=baseline,
        singletons=(a, b),
        pairs=(pair,),
        full=pair,
        residual=pair,
        held_measures=(),
        pairwise_interactions=(),
        triple_interaction=None,
        lost_interactions=(),
        lost_service_slots=None,
        gained_service_slots=None,
        recalculation_required=False,
    )

    def grant(party: str) -> PolicyPackageMandate:
        return PolicyPackageMandate(
            record_type="grant",
            mandate_id=f"grant-{party}",
            party_id=party,
            package_ref=package_ref,
            policy_ref=policy_ref,
            scope=scope,
            measures=(party,),
            valid_from=now.date(),
            valid_until=date(2026, 1, 2),
            max_service_slots=1 if missing_prefix and party == "b" else 100,
            issued_at=now,
            effective_from=now.date(),
        )

    selected = [(grant_a, grant("a")), (grant_b, grant("b"))]
    orders = {arm.measures: arm.measures for arm in (baseline, a, b, pair)}
    result = _mandate_review(
        package,
        selected,
        selected,
        result_ref=package_ref,
        evaluated_at=now,
        measure_orders=orders,
    )
    assert result.joint_status == expected
    assert ("native_arm_contested_review_required" in result.reasons) is contested
    assert result.joint_stage == (("a", "b") if expected == "admissible" else ())


def test_known_prefix_exceedance_blocks_when_later_prefix_is_missing(tmp_path: Path) -> None:
    """A later unknown prefix cannot erase a known over-cap allocation."""
    store = FileSystemCAS(tmp_path / "cas")

    def source(name: str):
        return store.put_json(
            {"source": name},
            PutOptions(kind=f"test.{name}", media_type="application/json"),
            return_selected_profile=True,
        )

    package_ref, policy_ref, grant_a, grant_b, grant_c = (
        source(name) for name in ("package", "policy", "a", "b", "c")
    )
    scope = LegalActionScope(
        jurisdiction="test",
        territory="test",
        population="resident",
        purpose="review",
        recipient="office",
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    request = PolicyPackageRequest(
        search_ref=source("search"),
        candidate_id="candidate",
        model_id="model",
        legal_refs={},
        legal_scope=scope,
        capacity_ref=source("capacity"),
        channel="counter",
        resource_metric_id="access",
        as_of=now.date(),
        known_at=now,
    )

    def arm(
        measures: tuple[str, ...],
        used: int | None,
        *,
        status: Literal["admissible", "limited", "blocked"] = "admissible",
        resource: Literal["within_limit", "unavailable"] = "within_limit",
    ) -> PackageArmReading:
        return PackageArmReading(
            measures=measures,
            status=status,
            modeled_status="admissible",
            service_slots_used=used,
            resource_state=resource,
            hard_bounds=(),
            unresolved_prerequisites={},
            reasons=(),
            active_plan_nodes=measures,
        )

    baseline = arm((), 0)
    a = arm(("a",), 101)
    b, c = arm(("b",), 1, status="blocked"), arm(("c",), 1, status="blocked")
    ab = arm(("a", "b"), None, resource="unavailable")
    ac, bc = (
        arm(("a", "c"), 102, status="blocked"),
        arm(("b", "c"), 2, status="blocked"),
    )
    full = arm(("a", "b", "c"), 120, status="limited")
    package = PolicyPackageRead(
        result_ref=package_ref,
        rule_version="local_selected_package.v2",
        request=request,
        case_id="case",
        district="district",
        model_population_scope="resident",
        model_valid_time_scope="selected",
        model_transaction_time="selected",
        policy_ref=policy_ref,
        capacity_evaluation="slots_and_operator_minutes.v2",
        capacity_limit=200,
        capacity_limitation=None,
        legal=(),
        baseline=baseline,
        singletons=(a, b, c),
        pairs=(ab, ac, bc),
        full=full,
        residual=full,
        held_measures=(),
        pairwise_interactions=(),
        triple_interaction=None,
        lost_interactions=(),
        lost_service_slots=None,
        gained_service_slots=None,
        recalculation_required=False,
    )

    def grant(party: str) -> PolicyPackageMandate:
        return PolicyPackageMandate(
            record_type="grant",
            mandate_id=f"grant-{party}",
            party_id=party,
            package_ref=package_ref,
            policy_ref=policy_ref,
            scope=scope,
            measures=(party,),
            valid_from=now.date(),
            valid_until=date(2026, 1, 2),
            max_service_slots=100 if party == "a" else 50 if party == "c" else 200,
            issued_at=now,
            effective_from=now.date(),
        )

    selected = [
        (grant_a, grant("a")),
        (grant_b, grant("b")),
        (grant_c, grant("c")),
    ]
    orders = {arm.measures: arm.measures for arm in (baseline, a, b, c, ab, ac, bc, full)}
    result = _mandate_review(
        package,
        selected,
        selected,
        result_ref=package_ref,
        evaluated_at=now,
        measure_orders=orders,
    )
    assert result.joint_status == "blocked"
    assert result.joint_stage == ()
    assert result.separately_executable == ()

    unknown_a = arm(("a",), 90, status="blocked")
    unknown_full = arm(("a", "b", "c"), 150, status="limited")
    unknown_package = package.model_copy(
        update={
            "singletons": (unknown_a, b, c),
            "full": unknown_full,
            "residual": unknown_full,
        }
    )
    unknown_result = _mandate_review(
        unknown_package,
        selected,
        selected,
        result_ref=package_ref,
        evaluated_at=now,
        measure_orders=orders,
    )
    assert unknown_result.joint_status == "limited"
    assert unknown_result.joint_stage == ()
    assert unknown_result.joint_service_slots is None


def test_missing_native_arm_keeps_interaction_balance_unknown() -> None:
    """A partial inclusion-exclusion sum is not a measured interaction."""

    def arm(measures: tuple[str, ...], used: int | None) -> PackageArmReading:
        return PackageArmReading(
            measures=measures,
            status="limited" if used is None else "admissible",
            modeled_status="admissible",
            service_slots_used=used,
            resource_state="unavailable" if used is None else "within_limit",
            hard_bounds=(),
            unresolved_prerequisites={},
            reasons=(),
            active_plan_nodes=measures,
        )

    readings = {
        (): arm((), 0),
        ("a",): arm(("a",), 4),
        ("b",): arm(("b",), None),
        ("a", "b"): arm(("a", "b"), 9),
    }
    assert _interaction(readings, ("a", "b")).additional_service_slots is None


def test_unbound_native_node_order_keeps_party_capacity_unknown(tmp_path: Path) -> None:
    """Observed nodes cannot stand in for a measure-to-node ownership mapping."""
    store = FileSystemCAS(tmp_path / "cas")

    def source(name: str):
        return store.put_json(
            {"source": name},
            PutOptions(kind=f"test.{name}", media_type="application/json"),
            return_selected_profile=True,
        )

    package_ref, policy_ref, grant_a, grant_b = (
        source(name) for name in ("package", "policy", "a", "b")
    )
    scope = LegalActionScope(
        jurisdiction="test",
        territory="test",
        population="resident",
        purpose="review",
        recipient="office",
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    request = PolicyPackageRequest(
        search_ref=source("search"),
        candidate_id="candidate",
        model_id="model",
        legal_refs={},
        legal_scope=scope,
        capacity_ref=source("capacity"),
        channel="counter",
        resource_metric_id="access",
        as_of=now.date(),
        known_at=now,
    )

    def arm(measures: tuple[str, ...], nodes: tuple[str, ...]) -> PackageArmReading:
        return PackageArmReading(
            measures=measures,
            status="admissible",
            modeled_status="admissible",
            service_slots_used=len(measures),
            resource_state="within_limit",
            hard_bounds=(),
            unresolved_prerequisites={},
            reasons=(),
            active_plan_nodes=nodes,
        )

    baseline = arm((), ())
    a = arm(("a",), ("apply-node-a",))
    b = arm(("b",), ("apply-node-b",))
    pair = arm(("a", "b"), ("apply-node-a", "apply-node-b"))
    package = PolicyPackageRead(
        result_ref=package_ref,
        rule_version="local_selected_package.v3",
        request=request,
        case_id="case",
        district="district",
        model_population_scope="resident",
        model_valid_time_scope="selected",
        model_transaction_time="selected",
        policy_ref=policy_ref,
        capacity_evaluation="slots_and_operator_minutes.v2",
        capacity_limit=100,
        capacity_limitation=None,
        legal=(),
        baseline=baseline,
        singletons=(a, b),
        pairs=(pair,),
        full=pair,
        residual=pair,
        held_measures=(),
        pairwise_interactions=(),
        triple_interaction=None,
        lost_interactions=(),
        lost_service_slots=None,
        gained_service_slots=None,
        recalculation_required=False,
    )

    def grant(party: str) -> PolicyPackageMandate:
        return PolicyPackageMandate(
            record_type="grant",
            mandate_id=f"grant-{party}",
            party_id=party,
            package_ref=package_ref,
            policy_ref=policy_ref,
            scope=scope,
            measures=(party,),
            valid_from=now.date(),
            valid_until=date(2026, 1, 2),
            max_service_slots=100,
            issued_at=now,
            effective_from=now.date(),
        )

    selected = [(grant_a, grant("a")), (grant_b, grant("b"))]
    result = _mandate_review(
        package,
        selected,
        selected,
        result_ref=package_ref,
        evaluated_at=now,
        allow_partial_prefix_limit=True,
        measure_orders={
            (): (),
            ("a",): ("a",),
            ("b",): ("b",),
            ("a", "b"): None,
        },
    )
    assert result.joint_status == "limited"
    assert result.joint_stage == ()
    assert result.joint_service_slots is None
    assert "native_arm_party_capacity_prefix_not_established" in result.reasons
