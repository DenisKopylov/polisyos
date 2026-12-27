"""Spatio-temporal world template."""

from __future__ import annotations

from typing import Any

import numpy as np

from polisyos.foundry.agent_sim.world.models import SyntheticWorldDGP
from polisyos.foundry.agent_sim.world.operators import (
    allocate_participant_responses,
    apply_entity_sampling,
    apply_measurement_error,
    apply_missingness,
    spatial_intervention_assignments,
    spatial_treatment_exposure_by_period,
)
from polisyos.foundry.agent_sim.world.targets import (
    register_distributional_targets,
    register_forecasting_targets,
    register_latent_state_targets,
    register_prior_targets,
    register_reference_posterior_targets,
    register_regression_targets,
    register_spatial_causal_targets,
    register_survey_targets,
)

from .common import MaterializedWorldPayload, default_splits


def _normalize_adjacency(n_regions: int) -> np.ndarray:
    adjacency = np.zeros((n_regions, n_regions), dtype=float)
    for region in range(n_regions):
        if region > 0:
            adjacency[region, region - 1] = 1.0
        if region < n_regions - 1:
            adjacency[region, region + 1] = 1.0
    degree = np.sum(adjacency, axis=1, keepdims=True)
    degree[degree == 0.0] = 1.0
    return adjacency / degree


def materialize_spatio_temporal_world(spec: SyntheticWorldDGP) -> MaterializedWorldPayload:
    """Materialize a spatio-temporal world with local forecasts and regime truth."""
    rng = np.random.default_rng(spec.seed)
    n_regions = int(spec.n_regions)
    n_periods = int(spec.n_periods)
    adjacency = _normalize_adjacency(n_regions)
    region_feature = np.linspace(-1.0, 1.0, n_regions, dtype=float)
    state = np.zeros((n_regions, n_periods), dtype=float)
    intervention = np.zeros((n_regions, n_periods), dtype=int)
    outcome = np.zeros((n_regions, n_periods), dtype=float)
    regime_labels = np.array(
        ["baseline" if period < max(1, n_periods // 2) else "shock" for period in range(n_periods)],
        dtype=object,
    )
    region_effect = spec.treatment_effect + spec.heterogeneity_scale * region_feature
    treatment_start = spec.intervention.treatment_start_period
    if treatment_start is None:
        treatment_start = max(1, n_periods // 2)
    cancellation_time = spec.intervention.treatment_cancellation_time
    period_exposure = spatial_treatment_exposure_by_period(
        n_periods=n_periods,
        treatment_start_period=treatment_start,
        cancellation_time=cancellation_time,
    )
    treatment_exposure_fraction = np.zeros((n_regions, n_periods), dtype=float)
    participant_spec = spec.intervention.participant_response
    if participant_spec is not None:
        participant_offers = np.full((n_regions, n_periods), np.nan, dtype=float)
        participant_available = np.zeros((n_regions, n_periods), dtype=bool)
        participant_responses = np.full((n_regions, n_periods), "not_offered", dtype="<U24")
        participant_service = np.full((n_regions, n_periods), "not_applicable", dtype="<U24")

    for period in range(n_periods):
        previous = state[:, period - 1] if period > 0 else np.zeros(n_regions, dtype=float)
        spillover = adjacency @ previous
        shock = 0.45 if regime_labels[period] == "shock" else 0.0
        state[:, period] = (
            spec.autoregressive_scale * previous
            + spec.spatial_scale * spillover
            + 0.3 * region_feature
            + shock
            + rng.normal(scale=spec.noise_scale, size=n_regions)
        )
        if participant_spec is None:
            assigned_treatment = spatial_intervention_assignments(
                n_regions=n_regions,
                period=period,
                treatment_start_period=treatment_start,
            )
            intervention[:, period] = assigned_treatment * int(period_exposure[period] > 0.0)
            treatment_exposure_fraction[:, period] = assigned_treatment * period_exposure[period]
        else:
            active_offers = (
                participant_spec.offer_by_region
                if period_exposure[period] > 0.0
                else (None,) * n_regions
            )
            allocation = allocate_participant_responses(
                offer_by_region=active_offers,
                available_by_region=participant_spec.available_by_region,
                minimum_support_by_region=participant_spec.minimum_support_by_region,
                group_by_region=participant_spec.group_by_region,
                capacity=participant_spec.capacity,
                priority_by_region=participant_spec.priority_by_region,
            )
            if allocation.status != "resolved" or allocation.service_status_by_region is None:
                raise ValueError(
                    allocation.limitation_code or "participant_allocation_not_established"
                )
            participant_offers[:, period] = [
                np.nan if offer is None else offer for offer in active_offers
            ]
            participant_available[:, period] = participant_spec.available_by_region
            participant_responses[:, period] = allocation.response_status_by_region
            participant_service[:, period] = allocation.service_status_by_region
            assigned_treatment = np.asarray(
                [status == "served" for status in allocation.service_status_by_region], dtype=int
            )
            intervention[:, period] = assigned_treatment
            treatment_exposure_fraction[:, period] = assigned_treatment * period_exposure[period]
        outcome[:, period] = (
            state[:, period]
            + region_effect * treatment_exposure_fraction[:, period]
            + rng.normal(scale=spec.noise_scale, size=n_regions)
        )

    holdout = spec.evaluation.spatial_holdout
    sampling_history = state if holdout is None else state[:, : holdout.validation_start]
    sampling = apply_entity_sampling(
        entity_signal=np.mean(np.abs(sampling_history), axis=1),
        design_kind=spec.sampling.kind,
        inclusion_rate=spec.sampling.inclusion_rate,
        rng=rng,
    )
    sampled_regions = np.flatnonzero(sampling.sample_mask)
    repeated_regions = np.repeat(sampled_regions, n_periods)
    repeated_time = np.tile(np.arange(n_periods, dtype=int), sampled_regions.shape[0])

    latent_table: dict[str, np.ndarray] = {
        "region_id": repeated_regions,
        "time": repeated_time,
        "latent_state": state[sampled_regions].reshape(-1),
        "treatment": intervention[sampled_regions].reshape(-1),
        "treatment_exposure_fraction": treatment_exposure_fraction[sampled_regions].reshape(-1),
        "outcome": outcome[sampled_regions].reshape(-1),
        "feature_0": np.repeat(region_feature[sampled_regions], n_periods),
        "treatment_effect": np.repeat(region_effect[sampled_regions], n_periods),
        "inclusion_probability": np.repeat(
            sampling.inclusion_probability[sampled_regions], n_periods
        ),
        "base_weight": np.repeat(sampling.base_weight[sampled_regions], n_periods),
    }
    if participant_spec is not None:
        latent_table.update(
            {
                "participant_offer": participant_offers[sampled_regions].reshape(-1),
                "participant_available": participant_available[sampled_regions].reshape(-1),
                "participant_response_status": participant_responses[sampled_regions].reshape(-1),
                "participant_service_status": participant_service[sampled_regions].reshape(-1),
                "participant_group": np.repeat(
                    np.asarray(participant_spec.group_by_region, dtype=str)[sampled_regions],
                    n_periods,
                ),
            }
        )
    observed_table = {
        name: values
        for name, values in latent_table.items()
        if name not in {"latent_state", "treatment_effect"}
    }
    observed_table, measurement_meta = apply_measurement_error(
        observed_table,
        kind=spec.measurement.kind,
        scale=spec.measurement.scale,
        misclassification_probability=spec.measurement.misclassification_probability,
        heaping_base=spec.measurement.heaping_base,
        top_code_quantile=spec.measurement.top_code_quantile,
        targets=spec.measurement.targets or ("outcome",),
        rng=rng,
    )
    observed_table, missingness_meta = apply_missingness(
        observed_table,
        clean_reference=latent_table,
        mechanism=spec.missingness.mechanism,
        rate=spec.missingness.rate,
        strength=spec.missingness.strength,
        targets=spec.missingness.targets or ("outcome",),
        rng=rng,
    )

    sampled_adjacency = adjacency[np.ix_(sampled_regions, sampled_regions)]
    last_state = state[sampled_regions, -1].astype(float)
    forecast_means: dict[int, np.ndarray] = {}
    forecast_intervals: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for horizon in (1, 3):
        mean = last_state.copy()
        for _ in range(horizon):
            mean = (
                spec.autoregressive_scale * mean
                + spec.spatial_scale * (sampled_adjacency @ mean)
                + 0.3 * region_feature[sampled_regions]
            )
        radius = 1.645 * spec.noise_scale * np.sqrt(float(horizon))
        forecast_means[horizon] = mean
        forecast_intervals[horizon] = (mean - radius, mean + radius)

    truth_registry: dict[str, dict[str, Any]] = {}
    truth_registry.update(
        register_spatial_causal_targets(
            treatment_effect=region_effect[sampled_regions],
            region_ids=sampled_regions,
        )
    )
    truth_registry.update(
        register_forecasting_targets(
            forecast_means=forecast_means,
            forecast_intervals=forecast_intervals,
            entity_ids=sampled_regions,
            coord_name="region_id",
        )
    )
    truth_registry.update(
        register_regression_targets(
            conditional_mean=outcome[sampled_regions, -1],
            conditional_variance=np.full(
                sampled_regions.shape[0], spec.noise_scale**2, dtype=float
            ),
            unit_ids=sampled_regions,
        )
    )
    distributional_groups = (
        np.asarray(participant_spec.group_by_region, dtype=str)[sampled_regions]
        if participant_spec is not None
        else (intervention[sampled_regions, -1] > 0).astype(int)
    )
    truth_registry.update(
        register_distributional_targets(
            sample=outcome[sampled_regions, -1],
            subgroup_ids=distributional_groups,
            subgroup_name=(
                "participant_group" if participant_spec is not None else "treated_region"
            ),
        )
    )
    truth_registry.update(
        register_survey_targets(
            sampling=sampling,
            outcome=outcome[:, -1],
            entity_ids=np.arange(n_regions, dtype=int),
            coord_name="region_id",
            domain_codes=(region_feature > 0).astype(int),
            domain_name="region_half",
            design_variance=float(
                np.var(sampling.base_weight * outcome[:, -1]) / max(n_regions, 1)
            ),
        )
    )
    truth_registry.update(
        register_prior_targets(
            parameter_names=["rho", "spatial_scale", "treatment_effect"],
            prior_mean=np.zeros(3, dtype=float),
            prior_covariance=np.diag(np.array([0.25, 0.25, 1.0], dtype=float)),
            predictive_mean=np.zeros(sampled_regions.shape[0], dtype=float),
            predictive_std=np.full(
                sampled_regions.shape[0], np.sqrt(1.0 + spec.noise_scale**2), dtype=float
            ),
            coord_name="region_id",
            entity_ids=sampled_regions,
        )
    )
    truth_registry.update(
        register_reference_posterior_targets(
            parameter_names=["rho", "spatial_scale", "treatment_effect"],
            point_estimates=np.array(
                [
                    spec.autoregressive_scale,
                    spec.spatial_scale,
                    float(np.mean(region_effect[sampled_regions])),
                ],
                dtype=float,
            ),
            covariance=np.diag(np.array([0.03, 0.03, 0.04], dtype=float)),
            predictive_mean=forecast_means[1],
            predictive_std=(forecast_intervals[1][1] - forecast_intervals[1][0]) / (2.0 * 1.645),
            coord_name="region_id",
            entity_ids=sampled_regions,
            log_evidence=float(
                -0.5 * sampled_regions.shape[0] * np.log(2.0 * np.pi * spec.noise_scale**2)
            ),
        )
    )
    truth_registry.update(
        register_latent_state_targets(
            state_values=state[sampled_regions].reshape(-1),
            coord_name="spatial_row",
            entity_ids=np.arange(repeated_regions.shape[0], dtype=int),
            extras={
                "region_id": repeated_regions.tolist(),
                "time": repeated_time.tolist(),
            },
        )
    )
    truth_registry["regime.labels"] = {
        "values": regime_labels.tolist(),
        "coords": {"time": list(np.arange(n_periods, dtype=int))},
    }
    truth_registry["spatial.adjacency"] = {
        "values": adjacency.tolist(),
        "coords": {
            "row_region_id": list(np.arange(n_regions, dtype=int)),
            "col_region_id": list(np.arange(n_regions, dtype=int)),
        },
    }

    metadata: dict[str, Any] = {
        "measurement": measurement_meta,
        "missingness": missingness_meta,
        "sampled_entities": int(sampled_regions.shape[0]),
        "population_size": n_regions,
        "temporal_schedule": {
            "time_unit": "period",
            "period_bounds": [
                {"period_id": period, "start": period, "end": period + 1}
                for period in range(n_periods)
            ],
            "time_grid": sorted(
                {
                    *(float(period) for period in range(n_periods + 1)),
                    float(treatment_start),
                    *((float(cancellation_time),) if cancellation_time is not None else ()),
                }
            ),
            "events": [
                {"event": "intervention_start", "time": float(treatment_start)},
                *(
                    [{"event": "intervention_cancel", "time": float(cancellation_time)}]
                    if cancellation_time is not None
                    else []
                ),
            ],
            "event_order": [
                "read_previous_state",
                "update_state_from_spatial_lag",
                "apply_active_intervention_interval",
                "generate_outcome",
                "record_period_observation",
            ],
            "intervention_start_period": int(treatment_start),
            "intervention_cancellation_time": cancellation_time,
            "event_resolution": "event_augmented_period_grid",
            "cancellation_semantics": "half_open_time_interval",
            "mid_period_cancellation": (
                "not_scheduled"
                if cancellation_time is None
                else ("period_boundary" if float(cancellation_time).is_integer() else "applied")
            ),
        },
    }
    splits = default_splits(repeated_regions.shape[0])
    if holdout is not None:
        # Keep each complete region out of the other partition. Rows outside the
        # declared windows remain available only in the explicit "all" view.
        if not set(holdout.test_regions).issubset(sampled_regions.tolist()):
            raise ValueError("spatial_holdout_declared_region_missing")
        test_region = np.isin(repeated_regions, holdout.test_regions)
        if test_region.all():
            raise ValueError("spatial_holdout_training_regions_missing")
        splits["train"] = np.flatnonzero(~test_region & (repeated_time < holdout.validation_start))
        splits["validation"] = np.flatnonzero(
            ~test_region
            & (repeated_time >= holdout.validation_start)
            & (repeated_time < holdout.test_start)
        )
        splits["test"] = np.flatnonzero(test_region & (repeated_time >= holdout.test_start))

    return MaterializedWorldPayload(
        latent_table=latent_table,
        observed_table=observed_table,
        truth_registry=truth_registry,
        metadata=metadata,
        splits=splits,
    )


__all__ = ["materialize_spatio_temporal_world"]
