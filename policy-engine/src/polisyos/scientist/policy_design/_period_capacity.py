"""Reconcile a candidate's declared monetary load with its period capacities."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, localcontext
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from polisyos.scientist.policy_design.schema import BudgetPeriodCapacity, PolicyCandidateSchema


MAX_BUDGET_AMOUNT_DIGITS = 64
MAX_BUDGET_AMOUNT_EXPONENT = 64
MAX_BUDGET_AMOUNT_ADJUSTED_EXPONENT = 127
MAX_BUDGET_ARITHMETIC_DIGITS = 256
_BUDGET_DIVISION_PRECISION = MAX_BUDGET_ARITHMETIC_DIGITS


def validate_budget_amount(value: Decimal) -> Decimal:
    """Reject non-finite or pathological monetary operands before arithmetic."""
    if not value.is_finite():
        raise ValueError("budget_amount_not_finite")
    if (
        len(value.as_tuple().digits) > MAX_BUDGET_AMOUNT_DIGITS
        or abs(value.as_tuple().exponent) > MAX_BUDGET_AMOUNT_EXPONENT
        or (not value.is_zero() and abs(value.adjusted()) > MAX_BUDGET_AMOUNT_ADJUSTED_EXPONENT)
    ):
        raise ValueError("budget_amount_out_of_supported_bounds")
    return value


def exact_decimal_add(left: Decimal, right: Decimal) -> Decimal:
    """Add bounded Decimal operands exactly under a size-derived context."""
    precision = _addition_precision(left, right)
    with localcontext(_arithmetic_context(precision, trap_inexact=True)):
        return left + right


def exact_decimal_sum(values: Iterable[Decimal]) -> Decimal:
    """Sum a finite allocation stream exactly without ambient-context rounding."""
    total = Decimal(0)
    for value in values:
        total = exact_decimal_add(total, value)
    return total


def exact_decimal_subtract(left: Decimal, right: Decimal) -> Decimal:
    """Subtract bounded Decimal operands without context rounding."""
    return exact_decimal_add(left, right.copy_negate())


def exact_budget_period_total(amount: Decimal, period_count: int) -> Decimal:
    """Multiply one validated period amount by its declared count exactly."""
    validate_budget_amount(amount)
    if type(period_count) is not int or period_count < 1:
        raise ValueError("budget_period_count_out_of_supported_bounds")
    multiplier = Decimal(period_count)
    precision = len(amount.as_tuple().digits) + len(multiplier.as_tuple().digits)
    with localcontext(_arithmetic_context(precision, trap_inexact=True)):
        return amount * multiplier


def exact_decimal_divide(numerator: Decimal, denominator: Decimal) -> Decimal:
    """Divide under a stable precision for a deliberately approximate ratio channel."""
    with localcontext(_arithmetic_context(_BUDGET_DIVISION_PRECISION, trap_inexact=False)):
        return numerator / denominator


def _addition_precision(left: Decimal, right: Decimal) -> int:
    """Compute the aligned coefficient size required for an exact sum."""
    if not left.is_finite() or not right.is_finite():
        raise ValueError("budget_arithmetic_operand_not_finite")
    left_tuple = left.as_tuple()
    right_tuple = right.as_tuple()
    common_exponent = min(left_tuple.exponent, right_tuple.exponent)
    left_digits = len(left_tuple.digits) + left_tuple.exponent - common_exponent
    right_digits = len(right_tuple.digits) + right_tuple.exponent - common_exponent
    precision = max(left_digits, right_digits) + 1
    if precision > MAX_BUDGET_ARITHMETIC_DIGITS:
        raise ValueError("budget_arithmetic_precision_out_of_supported_bounds")
    return precision


def _arithmetic_context(precision: int, *, trap_inexact: bool) -> Context:
    """Create an isolated Decimal context with an explicit precision ceiling."""
    if not 1 <= precision <= MAX_BUDGET_ARITHMETIC_DIGITS:
        raise ValueError("budget_arithmetic_result_out_of_supported_bounds")
    context = Context(prec=precision, rounding=ROUND_HALF_EVEN)
    context.traps[Inexact] = trap_inexact
    return context


@dataclass(frozen=True, slots=True)
class PeriodCapacityAssessment:
    """Peak scheduled resource load against explicitly declared period capacity."""

    ratio: float | None
    status: Literal["established", "not_applicable", "not_established"]
    reason: str | None = None
    period_unit: str | None = None
    peak_period: int | None = None
    peak_load: str | None = None
    peak_capacity: str | None = None
    capacity_kind: str | None = None
    party_ref: str | None = None
    exceeds_capacity: bool = False

    @property
    def refusal_code(self) -> str | None:
        """Return the shared reason for withholding executable handoff."""
        if self.status == "not_established":
            return "program_period_capacity_not_established"
        if self.exceeds_capacity:
            return "program_period_capacity_exceeded"
        return None


def assess_period_capacity(
    candidate: PolicyCandidateSchema | None,
) -> PeriodCapacityAssessment:
    """Reconcile periodized costs with explicit resource or fiscal capacity."""
    if candidate is None:
        return PeriodCapacityAssessment(None, "not_established", "candidate_missing")
    capacities = candidate.period_capacity_schedule
    if not capacities:
        if any(entry.period_unit is not None for entry in candidate.budget_allocation):
            return PeriodCapacityAssessment(None, "not_established", "period_capacity_missing")
        return PeriodCapacityAssessment(None, "not_applicable")
    if not candidate.budget_allocation:
        return PeriodCapacityAssessment(None, "not_established", "budget_allocations_missing")

    capacity_kinds = {item.capacity_kind for item in capacities}
    group_key = tuple[str, str | None, str]
    capacity_groups: dict[group_key, dict[int, BudgetPeriodCapacity]] = {}
    for capacity in capacities:
        group = (capacity.capacity_kind, capacity.party_ref, capacity.period_unit)
        capacity_groups.setdefault(group, {})[capacity.period_index] = capacity
    group_dimensions: dict[group_key, tuple[str, int | None]] = {}
    for group, entries in capacity_groups.items():
        dimensions = {
            (entry.amount.currency, entry.amount.nominal_year) for entry in entries.values()
        }
        if len(dimensions) != 1:
            return PeriodCapacityAssessment(
                None, "not_established", "period_capacity_dimensions_mixed", group[2]
            )
        if any(currency == "XXX" or nominal_year is None for currency, nominal_year in dimensions):
            return PeriodCapacityAssessment(
                None, "not_established", "period_capacity_dimension_not_established", group[2]
            )
        group_dimensions[group] = next(iter(dimensions))

    events: dict[group_key, dict[int, Decimal]] = {}
    for allocation in candidate.budget_allocation:
        applicable_kinds = []
        if allocation.cost_class == "resource_cost" and "resource_cost" in capacity_kinds:
            applicable_kinds.append("resource_cost")
        if "fiscal_spend" in capacity_kinds:
            applicable_kinds.append("fiscal_spend")
        for capacity_kind in applicable_kinds:
            if (
                allocation.period_unit is None
                or allocation.period_start is None
                or allocation.period_count is None
            ):
                return PeriodCapacityAssessment(
                    None, "not_established", "periodized_allocation_missing"
                )
            group = (capacity_kind, allocation.party_ref, allocation.period_unit)
            capacity_by_period = capacity_groups.get(group)
            if capacity_by_period is None:
                unit_mismatch = any(
                    party == allocation.party_ref
                    and kind == capacity_kind
                    and unit != allocation.period_unit
                    for kind, party, unit in capacity_groups
                )
                return PeriodCapacityAssessment(
                    None,
                    "not_established",
                    "period_capacity_unit_mismatch" if unit_mismatch else "period_capacity_missing",
                    allocation.period_unit,
                    allocation.period_start,
                )
            capacity_dimensions = group_dimensions[group]
            if allocation.amount.currency == "XXX" or allocation.amount.nominal_year is None:
                return PeriodCapacityAssessment(
                    None,
                    "not_established",
                    "period_capacity_dimension_not_established",
                    allocation.period_unit,
                    allocation.period_start,
                )
            if (
                allocation.amount.currency != capacity_dimensions[0]
                or allocation.amount.nominal_year != capacity_dimensions[1]
            ):
                return PeriodCapacityAssessment(
                    None,
                    "not_established",
                    "period_capacity_dimension_mismatch",
                    allocation.period_unit,
                    allocation.period_start,
                )
            period_indexes = sorted(capacity_by_period)
            if allocation.period_count > len(period_indexes):
                return PeriodCapacityAssessment(
                    None,
                    "not_established",
                    "period_span_exceeds_named_capacity_denominator",
                    allocation.period_unit,
                    allocation.period_start,
                )
            position = bisect_left(period_indexes, allocation.period_start)
            span_end = allocation.period_start + allocation.period_count - 1
            if (
                position + allocation.period_count > len(period_indexes)
                or period_indexes[position] != allocation.period_start
                or period_indexes[position + allocation.period_count - 1] != span_end
            ):
                return PeriodCapacityAssessment(
                    None,
                    "not_established",
                    "period_capacity_missing",
                    allocation.period_unit,
                    allocation.period_start,
                )
            changes = events.setdefault(group, {})
            changes[allocation.period_start] = exact_decimal_add(
                changes.get(allocation.period_start, Decimal(0)), allocation.amount.amount
            )
            after_end = span_end + 1
            changes[after_end] = exact_decimal_subtract(
                changes.get(after_end, Decimal(0)), allocation.amount.amount
            )

    if not events:
        return PeriodCapacityAssessment(None, "not_applicable", "no_matching_capacity_kind")

    peak: tuple[Decimal, group_key, int, Decimal, Decimal] | None = None
    for group, changes in events.items():
        capacity_by_period = capacity_groups[group]
        periods = sorted(capacity_by_period)
        change_periods = sorted(changes)
        change_index = 0
        load = Decimal(0)
        for period in periods:
            while change_index < len(change_periods) and change_periods[change_index] <= period:
                load = exact_decimal_add(load, changes[change_periods[change_index]])
                change_index += 1
            capacity = capacity_by_period[period].amount.amount
            ratio = exact_decimal_divide(load, capacity)
            current = (ratio, group, period, load, capacity)
            # An overload remains decisive if ratio rounding creates a tie.
            if peak is None or (load > capacity, ratio) > (peak[3] > peak[4], peak[0]):
                peak = current
    if peak is None:
        return PeriodCapacityAssessment(None, "not_established", "period_capacity_missing")
    ratio, group, period, load, capacity = peak
    try:
        ratio_value = float(ratio)
    except (OverflowError, ValueError):
        return PeriodCapacityAssessment(None, "not_established", "period_capacity_ratio_not_finite")
    if not math.isfinite(ratio_value):
        return PeriodCapacityAssessment(None, "not_established", "period_capacity_ratio_not_finite")
    if load > capacity and ratio_value <= 1.0:
        ratio_value = math.nextafter(1.0, math.inf)
    return PeriodCapacityAssessment(
        ratio_value,
        "established",
        period_unit=group[2],
        peak_period=period,
        peak_load=str(load),
        peak_capacity=str(capacity),
        capacity_kind=group[0],
        party_ref=group[1],
        exceeds_capacity=load > capacity,
    )
