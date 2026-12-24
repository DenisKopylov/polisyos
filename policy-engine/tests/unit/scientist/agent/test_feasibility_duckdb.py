from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.scientist.agent.feasibility_duckdb import DuckDBFeasibilityProbe


def run(coro):
    return asyncio.run(coro)


class _UnavailableDB:
    @property
    def conn(self):
        raise RuntimeError("database snapshot unavailable")


def _selector() -> SelectorPredicate:
    return SelectorPredicate(
        field="income",
        operator=SelectorOperator.GREATER_EQUAL,
        value="1200",
    )


def test_duckdb_probe_reports_attribute_lookup_failure_as_unknown() -> None:
    probe = DuckDBFeasibilityProbe(_UnavailableDB())

    exists = run(
        probe.check_attribute_exists(
            attribute_name="income",
            data_snapshot_ref="snapshot://unavailable",
        )
    )

    assert exists is None


@pytest.mark.parametrize(
    ("amount_per_agent", "budget_limit"),
    [
        (
            MoneyValue(amount=Decimal("-1"), currency="USD", nominal_year=2026),
            MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026),
        ),
        (float("nan"), MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026)),
        (float("inf"), MoneyValue(amount=Decimal("250"), currency="USD", nominal_year=2026)),
        (
            MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            MoneyValue(amount=Decimal("-1"), currency="USD", nominal_year=2026),
        ),
        (
            MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            float("nan"),
        ),
        (
            MoneyValue(amount=Decimal("100"), currency="USD", nominal_year=2026),
            float("inf"),
        ),
    ],
)
def test_duckdb_probe_preserves_invalid_budget_inputs_as_unknown(
    amount_per_agent: object,
    budget_limit: object,
) -> None:
    probe = DuckDBFeasibilityProbe(_UnavailableDB())

    result = run(
        probe.estimate_budget_impact(
            selector_expr=_selector(),
            amount_per_agent=amount_per_agent,
            data_snapshot_ref="snapshot://unavailable",
            budget_limit=budget_limit,
        )
    )

    assert result.status == "unknown"
    assert result.feasible is None
    assert result.estimated_total_cost is None
