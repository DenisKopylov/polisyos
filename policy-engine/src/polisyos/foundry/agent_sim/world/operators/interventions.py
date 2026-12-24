"""Intervention assignment helpers."""

from __future__ import annotations

import numpy as np


def _sigmoid(value: np.ndarray | float) -> np.ndarray:
    array = np.asarray(value, dtype=float)
    return 1.0 / (1.0 + np.exp(-np.clip(array, -30.0, 30.0)))


def static_treatment_assignments(
    *,
    features: np.ndarray,
    latent_driver: np.ndarray,
    confounding_strength: float,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray]:
    """Assign cross-sectional treatments and return `(treatment, propensity)`."""
    logits = (
        0.2
        + features[:, 0]
        - 0.35 * features[:, min(1, features.shape[1] - 1)]
        + confounding_strength * latent_driver
    )
    propensity = _sigmoid(logits)
    treatment = rng.binomial(1, propensity, size=features.shape[0]).astype(int)
    return treatment, propensity


def dynamic_treatment_assignments(
    *,
    lagged_state: np.ndarray,
    features: np.ndarray,
    latent_driver: np.ndarray,
    confounding_strength: float,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray]:
    """Assign dynamic treatments at one time step and return `(treatment, propensity)`."""
    logits = (
        -0.1 + 0.45 * lagged_state + 0.25 * features[:, 0] + confounding_strength * latent_driver
    )
    propensity = _sigmoid(logits)
    treatment = rng.binomial(1, propensity).astype(int)
    return treatment, propensity


def spatial_intervention_assignments(
    *,
    n_regions: int,
    period: int,
    treatment_start_period: int,
) -> np.ndarray:
    """Assign spatial interventions after a shared regime start."""
    treated = np.arange(n_regions) >= n_regions // 2
    return (treated & (period >= treatment_start_period)).astype(int)


def survey_wave_treatment_assignments(
    *,
    wave_index: np.ndarray,
    treatment_share: float,
) -> np.ndarray:
    """Assign a rounded, evenly-spaced share of waves for wave-level designs.

    Unit-level coverage belongs to :func:`survey_unit_treatment_assignments`.
    The half-up rounding rule is applied to the number of distinct wave IDs,
    so zero and full coverage remain exact for every horizon.
    """
    waves = np.asarray(wave_index)
    if waves.ndim != 1 or not np.issubdtype(waves.dtype, np.integer):
        raise ValueError("survey_wave_index_must_be_one_dimensional_integer_ids")
    share = _validated_treatment_share(treatment_share)
    if waves.size == 0:
        return np.zeros(waves.shape, dtype=int)

    unique_waves = np.unique(waves)
    treated_count = _rounded_coverage_count(share, unique_waves.size)
    if treated_count == 0:
        return np.zeros(waves.shape, dtype=int)
    if treated_count == unique_waves.size:
        return np.ones(waves.shape, dtype=int)

    selected_positions = np.floor(
        (np.arange(treated_count, dtype=float) + 0.5) * unique_waves.size / treated_count
    ).astype(int)
    selected_waves = unique_waves[selected_positions]
    return np.isin(waves, selected_waves).astype(int)


def survey_unit_treatment_assignments(
    *,
    unit_ids: np.ndarray,
    treatment_share: float,
    seed: int = 0,
) -> np.ndarray:
    """Assign a reproducible unit-level treatment cohort for repeated surveys.

    The target count uses nearest-integer, half-up rounding. Selection is
    performed over sorted, unique unit IDs with a dedicated random stream, so
    reordering rows does not change an ID's assignment and other world draws
    keep their existing random sequence.
    """
    ids = np.asarray(unit_ids)
    if ids.ndim != 1 or not np.issubdtype(ids.dtype, np.integer):
        raise ValueError("survey_unit_ids_must_be_one_dimensional_integer_ids")
    if np.unique(ids).size != ids.size:
        raise ValueError("survey_unit_ids_must_be_unique")
    if isinstance(seed, bool) or not isinstance(seed, (int, np.integer)) or seed < 0:
        raise ValueError("survey_treatment_seed_must_be_non_negative_integer")

    share = _validated_treatment_share(treatment_share)
    unit_count = ids.size
    treated_count = _rounded_coverage_count(share, unit_count)
    assignment = np.zeros(unit_count, dtype=int)
    if treated_count == 0:
        return assignment
    if treated_count == unit_count:
        assignment.fill(1)
        return assignment

    ordered_ids = np.sort(ids)
    random_stream = np.random.default_rng(np.random.SeedSequence([int(seed), 0x504F4C49]))
    selected_ids = ordered_ids[random_stream.permutation(unit_count)[:treated_count]]
    return np.isin(ids, selected_ids).astype(int)


def _validated_treatment_share(value: float) -> float:
    share = float(value)
    if not np.isfinite(share) or not 0.0 <= share <= 1.0:
        raise ValueError("treatment_share_must_be_finite_between_zero_and_one")
    return share


def _rounded_coverage_count(share: float, population_size: int) -> int:
    return int(np.floor(share * population_size + 0.5))


__all__ = [
    "dynamic_treatment_assignments",
    "spatial_intervention_assignments",
    "static_treatment_assignments",
    "survey_wave_treatment_assignments",
    "survey_unit_treatment_assignments",
]
