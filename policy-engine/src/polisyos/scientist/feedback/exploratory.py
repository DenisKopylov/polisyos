"""Exploratory paired outcome comparison under one predeclared finite family."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from polisyos.ddm import allocate_conservative_budget, paired_binary_shift

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True)
class ExploratoryFamilyReading:
    """An exploratory paired comparison with a family-wise adjusted p-value."""

    hypothesis_id: str
    pairs: int
    increased: int
    decreased: int
    p_value: Fraction
    adjusted_q: Fraction
    candidate: bool


def evaluate_exploratory_family(
    *,
    pairs: Mapping[str, tuple[Sequence[int], Sequence[int]]],
    alpha_basis_points: int,
    look_number: int,
    planned_looks: int,
) -> tuple[ExploratoryFamilyReading, ...]:
    """Compare every supplied hypothesis within its preregistered risk family.

    The caller binds every hypothesis ID and pair to the signed plan. The
    Bonferroni union bound controls family-wise error across hypotheses and
    scheduled looks, which also bounds the false discovery rate by the same
    family alpha. A candidate remains an exploratory result.
    """
    if not 1 <= look_number <= planned_looks:
        raise ValueError("exploratory look outside its finite risk family")
    alpha = Fraction(alpha_basis_points, 10_000)
    allocation = allocate_conservative_budget(
        system_alpha=float(alpha),
        test_ids=[f"{i}:{h}" for i in range(1, planned_looks + 1) for h in pairs],
    )
    readings = []
    for hypothesis, (before, after) in sorted(pairs.items()):
        effect = paired_binary_shift(before, after)
        q = min(Fraction(1), len(allocation.allocations) * effect.p_value)
        readings.append(
            ExploratoryFamilyReading(
                hypothesis_id=hypothesis,
                pairs=effect.pairs,
                increased=effect.increased,
                decreased=effect.decreased,
                p_value=effect.p_value,
                adjusted_q=q,
                candidate=q <= alpha and f"{look_number}:{hypothesis}" in allocation.allocations,
            )
        )
    return tuple(readings)
