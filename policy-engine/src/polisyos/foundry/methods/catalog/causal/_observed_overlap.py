"""Count both sides of each observed treatment comparison."""

from __future__ import annotations

from typing import Literal

import numpy as np

from polisyos.foundry.methods.base import ParameterEffectOnTarget, ParameterSpec
from polisyos.ir.analytics.observed_treatment_support import (
    ObservedTreatmentStratum,
    ObservedTreatmentSupport,
)

SUPPORT_STRATA_PARAMETER = ParameterSpec(
    name="support_strata_columns",
    default=None,
    effect_on_target=ParameterEffectOnTarget.EXECUTION_ONLY,
    description=(
        "Zero-based covariate columns defining joint comparison strata. "
        "When omitted, check the observed margins of 0/1 indicators and the pooled sample."
    ),
)


def normalize_support_strata_columns(value: object) -> tuple[int, ...] | None:
    """Normalize a declared comparison resolution to unique, zero-based column indices."""
    if value is None:
        return None
    if (
        not isinstance(value, (list, tuple))
        or not value
        or any(type(column) is not int or column < 0 for column in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError("support_strata_columns_must_name_distinct_covariate_columns")
    return tuple(value)


def measure_observed_treatment_support(
    covariates: np.ndarray,
    treatment: np.ndarray,
    strata_columns: object,
) -> ObservedTreatmentSupport:
    """Count assignment arms in the analysis sample without imposing a minimum cell size.

    Declared columns use their joint observed values, which can be category
    codes or bins supplied by the caller. Without a declaration, check observed
    binary indicators separately. The default says nothing about their
    intersections or about categories absent altogether from this sample.
    """
    if covariates.ndim == 1:
        covariates = covariates[:, None]
    if (
        covariates.ndim != 2
        or treatment.ndim != 1
        or covariates.shape[0] != treatment.size
        or treatment.size == 0
        or not np.isfinite(covariates).all()
        or not np.isin(treatment, (0.0, 1.0)).all()
    ):
        raise ValueError(
            "treatment_support_requires_aligned_finite_covariates_and_binary_assignment"
        )

    treated = treatment == 1.0
    treated_total = int(np.count_nonzero(treated))
    strata = []
    resolution: Literal["sample", "observed_binary_margins", "declared_joint"] = "sample"
    columns = normalize_support_strata_columns(strata_columns)
    if columns is not None:
        if max(columns) >= covariates.shape[1]:
            raise ValueError("support_strata_columns_must_name_distinct_covariate_columns")
        levels, inverse, totals = np.unique(
            covariates[:, columns], axis=0, return_inverse=True, return_counts=True
        )
        treated_counts = np.bincount(inverse.reshape(-1)[treated], minlength=len(levels))
        strata = [
            ObservedTreatmentStratum(
                columns=columns,
                level=tuple(map(float, level)),
                n_treated=int(n_treated),
                n_control=int(total - n_treated),
            )
            for level, total, n_treated in zip(levels, totals, treated_counts, strict=True)
        ]
        resolution = "declared_joint"
    else:
        for column, values in enumerate(covariates.T):
            members = values == 1.0
            if not members.any() or members.all() or np.any(~members & (values != 0.0)):
                continue
            ones = int(np.count_nonzero(members))
            treated_ones = int(np.count_nonzero(members & treated))
            strata.extend(
                (
                    ObservedTreatmentStratum(
                        columns=(column,),
                        level=(0.0,),
                        n_treated=treated_total - treated_ones,
                        n_control=treatment.size - ones - treated_total + treated_ones,
                    ),
                    ObservedTreatmentStratum(
                        columns=(column,),
                        level=(1.0,),
                        n_treated=treated_ones,
                        n_control=ones - treated_ones,
                    ),
                )
            )
        if strata:
            resolution = "observed_binary_margins"
    return ObservedTreatmentSupport(
        resolution=resolution,
        n_treated=treated_total,
        n_control=treatment.size - treated_total,
        strata=tuple(strata),
    )
