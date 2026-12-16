"""BERL perturbation types and package-level function exports."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


@dataclass(frozen=True, slots=True)
class FeatureConstraint:
    """Closed numeric support interval for a feature."""

    lower: float | None = None
    upper: float | None = None

    def __post_init__(self) -> None:
        """Reject malformed numeric support intervals at their source."""

        for name, bound in (("lower", self.lower), ("upper", self.upper)):
            if bound is None:
                continue
            try:
                finite = math.isfinite(bound)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(f"{name} must be finite") from exc
            if not finite:
                raise ValueError(f"{name} must be finite")
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError("lower must not exceed upper")

    def contains(self, value: float) -> bool:
        """Return whether a finite value is inside the declared support."""

        try:
            if not math.isfinite(value):
                return False
        except (OverflowError, TypeError, ValueError):
            return False
        if self.lower is not None and value < self.lower:
            return False
        return not (self.upper is not None and value > self.upper)


@dataclass(frozen=True, slots=True)
class PerturbedPoint:
    """One local perturbation plus its explanation representation."""

    features: Mapping[str, float]
    deltas: Mapping[str, float]
    weight: float = 1.0
    ood: bool = False
    constraint_violation: bool = False


from polisyos.berl.perturbations.heldout import (  # noqa: E402
    build_heldout_records as build_heldout_records,
)
from polisyos.berl.perturbations.heldout import (  # noqa: E402
    perturbation_support_rates as perturbation_support_rates,
)
from polisyos.berl.perturbations.sampling import (  # noqa: E402
    sample_coordinatewise_uniform_perturbations as sample_coordinatewise_uniform_perturbations,
)
