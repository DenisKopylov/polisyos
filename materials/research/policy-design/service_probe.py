"""Probe financing-date versus delivery-schedule behavior on the real local route.

Run from policy-engine with:
    .venv/bin/python materials/research/policy-design/service_probe.py

The CAS and all generated artifacts live in a temporary directory. Financing and
collection dates are declared scenario inputs, not verified external evidence.
"""

from __future__ import annotations

import sys
import types
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

PRODUCT_ROOT = Path(__file__).resolve().parents[3] / "policy-engine"
sys.path.insert(0, str(PRODUCT_ROOT))

# The checkout's tests tree is a namespace package. Pin this import name to the
# checkout so an unrelated installed package named "tests" cannot take priority.
local_tests = types.ModuleType("tests")
local_tests.__path__ = [str(PRODUCT_ROOT / "tests")]
local_tests.__package__ = "tests"
sys.modules["tests"] = local_tests

from tests._helpers.candidate_mechanism_registry import _produce_baseline
from tests.integration.runtime_quality.test_policy_delivery_incidence import (
    _DELAYED,
    _LATER,
    _START,
    _buckets,
    _compile_grant,
    _groups,
    _route,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCashFlow,
    DeliveryOption,
    PolicyDeliveryCapacity,
    PolicyDeliveryRequest,
    execute_policy_delivery_incidence,
    persist_policy_delivery_capacity,
    read_policy_delivery_incidence,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline


def main() -> None:
    """Persist and read a small comparison, then assert date sensitivity."""
    with TemporaryDirectory(prefix="policy-delivery-probe-") as temp:
        store, baseline_ref, trust = _produce_baseline(
            Path(temp), (2.0, 4.0), "counter"
        )
        baseline = read_temporal_policy_baseline(store, baseline_ref, trust=trust)
        native_request = _compile_grant(store, baseline)
        groups = _groups(store)
        routes = {group.group_id: _route("counter", 0) for group in groups}

        def make_capacity(revision: str, seats: tuple[int, int, int]):
            return persist_policy_delivery_capacity(
                store,
                PolicyDeliveryCapacity(
                    case_id=baseline.case_id,
                    district=baseline.request.scope.district,
                    revision=revision,
                    buckets=_buckets("counter", seats, minutes=20),
                ),
            )

        normal_capacity = make_capacity("one-slot-daily", (1, 1, 1))
        delayed_capacity = make_capacity("no-slot-on-start-day", (0, 1, 1))

        def make_option(
            option_id: str,
            capacity_ref,
            funding_on,
            collection_not_before=_START,
        ) -> DeliveryOption:
            flows = (
                ()
                if funding_on is None
                else (
                    DeliveryCashFlow(
                        paid_on=funding_on,
                        kind="funding",
                        amount=Decimal("10"),
                    ),
                )
            )
            return DeliveryOption(
                option_id=option_id,
                capacity_ref=capacity_ref,
                routes=routes,
                payment_not_before=collection_not_before,
                cash_flows=flows,
            )

        request = PolicyDeliveryRequest(
            baseline_ref=baseline_ref,
            native_request=native_request,
            currency=baseline.currency_unit,
            opening_cash={
                "funding_owner": Decimal("20"),
                "delivery_agency": Decimal("2"),
                "outside_supplier": Decimal("0"),
            },
            groups=groups,
            options=(
                make_option("early_funding", normal_capacity, _START),
                make_option("late_funding", normal_capacity, _DELAYED),
                make_option("no_funding_flow", normal_capacity, None),
                make_option("late_collection", normal_capacity, _START, _LATER),
                make_option("capacity_control", delayed_capacity, _START),
            ),
        )

        receipt_ref = execute_policy_delivery_incidence(store, request, trust=trust)
        report = read_policy_delivery_incidence(store, receipt_ref, trust=trust)
        results = {item.option_id: item for item in report.options}

        def service_dates(item) -> dict[str, object]:
            return {
                group: row.start_on
                for row in item.schedule
                for group, count in row.delivered_by_group.items()
                if count
            }

        def posting_dates(item, kind: str) -> list[object]:
            return [row.paid_on for row in item.cash_postings if row.kind == kind]

        base = results["early_funding"]
        expected = {"access": _START, "no_access": _LATER}
        assert service_dates(base) == expected
        for name in ("late_funding", "no_funding_flow", "late_collection"):
            assert results[name].schedule == base.schedule
            assert service_dates(results[name]) == expected

        assert posting_dates(base, "funding") == [_START]
        assert posting_dates(results["late_funding"], "funding") == [_DELAYED]
        assert posting_dates(results["no_funding_flow"], "funding") == []
        assert posting_dates(base, "native_transfer") != posting_dates(
            results["late_collection"], "native_transfer"
        )
        assert service_dates(results["capacity_control"]) == {
            "access": _LATER,
            "no_access": _DELAYED,
        }

        print("Persisted receipt readback:", report.report_ref)
        for name, item in results.items():
            print(
                name,
                "service_dates=", service_dates(item),
                "funding_dates=", posting_dates(item, "funding"),
                "collection_dates=", posting_dates(item, "native_transfer"),
                "peak_agency_gap=", item.peak_agency_funding_gap,
            )


if __name__ == "__main__":
    main()
