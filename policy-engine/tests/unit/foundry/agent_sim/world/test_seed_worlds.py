from __future__ import annotations

import sys
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.foundry.agent_sim.world import (
    InterventionSpec,
    SyntheticWorld,
    SyntheticWorldDGP,
    SyntheticWorldSample,
    WorldFamily,
    phase0_seed_world_specs,
)
from polisyos.foundry.agent_sim.world.templates.panel_dynamic import (
    materialize_panel_dynamic_world,
)
from polisyos.foundry.agent_sim.world.templates.spatio_temporal import (
    materialize_spatio_temporal_world,
)
from polisyos.foundry.agent_sim.world.world import _load_persisted_synthetic_sample
from polisyos.ir.model_layer.canon import CanonSpec, content_hash, to_canonical_bytes


def _required_targets(family: WorldFamily) -> set[str]:
    if family is WorldFamily.CROSS_SECTIONAL:
        return {
            "causal.ate",
            "bayesian.exact_posterior",
            "bayesian.prior_params",
            "bayesian.latent_states_true",
            "survey.base_weights",
            "survey.design_variance",
            "distributional.quantile.p90",
            "ml.classification.probability",
        }
    if family is WorldFamily.SURVEY_REPEATED_CROSS_SECTION:
        return {
            "survey.design_effect",
            "survey.design_variance",
            "survey.response_probabilities",
            "survey.calibrated_weights",
            "econometrics.wave_effects",
            "forecast.h1.mean",
            "bayesian.reference_posterior",
            "bayesian.posterior_predictive_reference",
        }
    if family is WorldFamily.PANEL_DYNAMIC:
        return {
            "causal.dynamic_ate",
            "causal.dynamic_regime_value",
            "econometrics.panel_fe",
            "econometrics.iv_late",
            "econometrics.irf",
            "forecast.h3.mean",
            "distributional.quantile.p90",
            "bayesian.reference_posterior",
            "bayesian.posterior_predictive_reference",
        }
    return {
        "causal.spatial_ate",
        "forecast.h3.mean",
        "distributional.pdf",
        "distributional.quantile.p90",
        "regime.labels",
        "bayesian.reference_posterior",
        "bayesian.latent_states_true",
    }


def test_phase0_seed_worlds_cover_all_phase0_families_and_publish_truth_manifests() -> None:
    specs = phase0_seed_world_specs()
    assert {spec.family for spec in specs} == {
        WorldFamily.CROSS_SECTIONAL,
        WorldFamily.SURVEY_REPEATED_CROSS_SECTION,
        WorldFamily.PANEL_DYNAMIC,
        WorldFamily.SPATIO_TEMPORAL,
    }

    for spec in specs:
        world = SyntheticWorld.from_spec(spec)
        sample = world.sample(split="train")
        truth = world.truth()
        assert sample.row_count > 0
        assert _required_targets(spec.family).issubset(set(truth.available_targets))
        assert truth.config_hash == spec.config_hash()
        assert set(truth.target_families) >= {
            "bayesian",
            "distributional",
            "survey",
        }


def test_cross_sectional_world_supports_yaml_loading_and_replay() -> None:
    fixture = (
        Path(__file__).resolve().parents[5]
        / "src"
        / "polisyos"
        / "foundry"
        / "agent_sim"
        / "world"
        / "configs"
        / "examples"
        / "phase0_cross_sectional.yaml"
    )
    spec = SyntheticWorldDGP.from_path(fixture)
    world_a = SyntheticWorld.from_spec(spec)
    world_b = SyntheticWorld.from_yaml(fixture)

    sample_a = world_a.sample(split="train")
    sample_b = world_b.sample(split="train")
    truth_a = world_a.truth()
    truth_b = world_b.truth()

    assert sample_a.model_dump(mode="json") == sample_b.model_dump(mode="json")
    assert truth_a.model_dump(mode="json") == truth_b.model_dump(mode="json")
    assert "bayesian.exact_posterior" in truth_a.targets

    expected = world_a.sample(split="train", n=16)
    records = world_a.sample(split="train", n=16, format="records")
    pandas_frame = world_a.sample(split="train", n=16, format="pandas")
    parquet_sample = world_a.sample(split="train", n=16, format="parquet")
    assert isinstance(expected, SyntheticWorldSample)
    assert isinstance(records, list)
    assert isinstance(pandas_frame, pd.DataFrame)
    assert isinstance(parquet_sample, SyntheticWorldSample)
    assert expected.row_count == len(records) == len(pandas_frame) == parquet_sample.row_count
    assert expected.metadata["requested_format"] == "python"
    assert parquet_sample.format == "parquet"
    assert parquet_sample.metadata["requested_format"] == "parquet"

    expected_frame = pd.DataFrame(dict(expected.columns))
    pd.testing.assert_frame_equal(pandas_frame, expected_frame)
    records_frame = pd.DataFrame.from_records(records, columns=list(expected.columns))
    pd.testing.assert_frame_equal(records_frame, expected_frame, check_dtype=False)

    pyarrow_parquet = pytest.importorskip("pyarrow.parquet")
    parquet_bytes = parquet_sample.columns["parquet_bytes"]
    assert isinstance(parquet_bytes, bytes)
    round_tripped = pyarrow_parquet.read_table(BytesIO(parquet_bytes)).to_pandas()
    pd.testing.assert_frame_equal(round_tripped, expected_frame, check_dtype=False)


def test_parquet_sample_refuses_when_pyarrow_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = SyntheticWorld.from_spec(phase0_seed_world_specs()[0])
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", None)

    with pytest.raises(ModuleNotFoundError, match="pyarrow"):
        world.sample(split="train", format="parquet")

    assert world.sample(split="train", format="records")


def test_evaluate_supports_scalar_and_vector_truth_targets() -> None:
    spec = phase0_seed_world_specs()[0]
    world = SyntheticWorld.from_spec(spec)
    truth = world.truth(targets=["causal.ate", "causal.cate"])

    result = world.evaluate(
        predictions={
            "causal.ate": truth.targets["causal.ate"]["value"],
            "causal.cate": {"values": truth.targets["causal.cate"]["values"]},
        },
        hooks=("coverage", "calibration"),
    )

    assert result.metrics["causal.ate.abs_error"] == 0.0
    assert result.metrics["causal.cate.rmse"] == 0.0
    assert result.hooks == ("coverage", "calibration")


def test_survey_repeated_cross_section_supports_prefix_queries_and_plots() -> None:
    spec = next(
        item
        for item in phase0_seed_world_specs()
        if item.family is WorldFamily.SURVEY_REPEATED_CROSS_SECTION
    )
    world = SyntheticWorld.from_spec(spec)
    truth = world.truth(prefixes=["survey.", "forecast."])

    assert "survey.design_effect" in truth.targets
    assert "forecast.h1.mean" in truth.targets

    classification_truth = world.truth(targets=["ml.classification.probability"])
    prediction = {
        "ml.classification.probability": {
            "values": classification_truth.targets["ml.classification.probability"]["values"],
            "labels": world.truth(targets=["ml.classification.label"]).targets[
                "ml.classification.label"
            ]["values"],
        }
    }
    evaluation = world.evaluate(predictions=prediction, hooks=("calibration",))
    assert "ml.classification.probability.brier" in evaluation.metrics
    assert "ml.classification.probability" in evaluation.plots


def test_truth_spec_filters_families_but_preserves_explicit_extra_targets() -> None:
    base_spec = next(
        item
        for item in phase0_seed_world_specs()
        if item.family is WorldFamily.SURVEY_REPEATED_CROSS_SECTION
    )
    spec = base_spec.model_copy(
        update={
            "truth": base_spec.truth.model_copy(
                update={
                    "include_survey": False,
                    "include_forecasting": False,
                    "extra_targets": ("survey.design_effect",),
                }
            )
        }
    )
    world = SyntheticWorld.from_spec(spec)
    truth = world.truth()

    assert "survey.design_effect" in truth.available_targets
    assert "survey.base_weights" not in truth.available_targets
    assert "forecast.h1.mean" not in truth.available_targets


def test_artifact_manifest_carries_versions_and_replay_refs() -> None:
    world = SyntheticWorld.from_spec(phase0_seed_world_specs()[0])
    artifact = world.artifact()

    assert artifact.world_spec_version == "1.0.0"
    assert artifact.truth_schema_version == "1.0.0"
    assert artifact.artifact_schema_version == "1.0.0"
    assert artifact.replay_key
    assert artifact.latent_artifact_ref and artifact.latent_artifact_ref.startswith(
        "synthetic-world://latent/"
    )
    assert artifact.observed_artifact_ref and artifact.observed_artifact_ref.startswith(
        "synthetic-world://observed/"
    )
    assert artifact.truth_artifact_ref and artifact.truth_artifact_ref.startswith(
        "synthetic-world://truth/"
    )


def test_truth_subset_filters_interval_payloads() -> None:
    spec = next(
        item for item in phase0_seed_world_specs() if item.family is WorldFamily.PANEL_DYNAMIC
    )
    world = SyntheticWorld.from_spec(spec)
    full_truth = world.truth(targets=["forecast.h1.interval_90"])
    unit_id = full_truth.targets["forecast.h1.interval_90"]["coords"]["unit_id"][0]

    subset_truth = world.truth(targets=["forecast.h1.interval_90"], subset={"unit_id": unit_id})
    payload = subset_truth.targets["forecast.h1.interval_90"]
    assert payload["coords"]["unit_id"] == [unit_id]
    assert len(payload["lower"]) == 1
    assert len(payload["upper"]) == 1


def test_spatio_temporal_world_has_bounded_axes_and_matches_exact_small_oracle() -> None:
    spec = SyntheticWorldDGP(
        world_id="spatio-temporal-exact-small-world",
        family=WorldFamily.SPATIO_TEMPORAL,
        seed=19,
        n_regions=8,
        n_periods=3,
        noise_scale=0.2,
        treatment_effect=0.7,
        heterogeneity_scale=0.0,
        autoregressive_scale=0.0,
        spatial_scale=0.0,
        intervention=InterventionSpec(treatment_start_period=1),
    )
    payload = materialize_spatio_temporal_world(spec)

    region_ids = np.asarray(payload.latent_table["region_id"], dtype=int).reshape(8, 3)
    periods = np.asarray(payload.latent_table["time"], dtype=int).reshape(8, 3)
    actual_state = np.asarray(payload.latent_table["latent_state"], dtype=float).reshape(8, 3)
    actual_treatment = np.asarray(payload.latent_table["treatment"], dtype=int).reshape(8, 3)
    actual_outcome = np.asarray(payload.latent_table["outcome"], dtype=float).reshape(8, 3)
    np.testing.assert_array_equal(region_ids, np.repeat(np.arange(8)[:, None], 3, axis=1))
    np.testing.assert_array_equal(periods, np.repeat(np.arange(3)[None, :], 8, axis=0))

    # Independent calculation over fixed exogenous draws. The oracle uses no
    # production adjacency, intervention, or noise helper.
    feature = np.linspace(-1.0, 1.0, 8, dtype=float)
    oracle_rng = np.random.default_rng(spec.seed)
    expected_state = np.zeros((8, 3), dtype=float)
    outcome_noise = np.zeros((8, 3), dtype=float)
    for period in range(3):
        state_noise = oracle_rng.normal(scale=spec.noise_scale, size=8)
        shock = 0.45 if period >= 1 else 0.0
        expected_state[:, period] = 0.3 * feature + shock + state_noise
        outcome_noise[:, period] = oracle_rng.normal(scale=spec.noise_scale, size=8)
    np.testing.assert_allclose(actual_state, expected_state)

    post_start = np.array([0.0, 1.0, 1.0], dtype=float)
    enumerated_outcomes = []
    for assignment_code in range(1 << 8):
        assignment = np.array(
            [(assignment_code >> region_id) & 1 for region_id in range(8)], dtype=float
        )
        enumerated_outcomes.append(
            expected_state
            + outcome_noise
            + spec.treatment_effect * assignment[:, None] * post_start[None, :]
        )
    assert np.unique(np.stack(enumerated_outcomes), axis=0).shape[0] == 1 << 8

    default_assignment = (np.arange(8) >= 4).astype(int)
    np.testing.assert_array_equal(
        actual_treatment, (default_assignment[:, None] * post_start).astype(int)
    )
    default_oracle_index = sum(
        int(value) << region_id for region_id, value in enumerate(default_assignment)
    )
    np.testing.assert_allclose(actual_outcome, enumerated_outcomes[default_oracle_index])

    schedule = payload.metadata["temporal_schedule"]
    assert schedule["period_bounds"] == [
        {"period_id": 0, "start": 0, "end": 1},
        {"period_id": 1, "start": 1, "end": 2},
        {"period_id": 2, "start": 2, "end": 3},
    ]
    assert schedule["intervention_start_period"] == 1
    assert schedule["time_grid"] == [0.0, 1.0, 2.0, 3.0]
    assert schedule["event_resolution"] == "event_augmented_period_grid"
    assert schedule["mid_period_cancellation"] == "not_scheduled"


def test_spatio_temporal_cancellation_cold_reads_old_and_corrected_time_grids(
    tmp_path: Path,
) -> None:
    """Keep both versions readable and distinguish exposure in the next two periods."""
    store = FileSystemCAS(tmp_path / "cancellation-replay-cas")

    def build_spec(cancellation_time: float | None) -> SyntheticWorldDGP:
        return SyntheticWorldDGP(
            world_id="spatio-temporal-cancellation-correction",
            family=WorldFamily.SPATIO_TEMPORAL,
            seed=29,
            n_regions=8,
            n_periods=3,
            noise_scale=0.2,
            treatment_effect=0.7,
            heterogeneity_scale=0.0,
            autoregressive_scale=0.0,
            spatial_scale=0.0,
            intervention=InterventionSpec(
                treatment_start_period=1,
                treatment_cancellation_time=cancellation_time,
            ),
        )

    base_spec = build_spec(None)
    legacy_payload = base_spec.model_dump(mode="python", exclude={"seed"})
    legacy_payload["intervention"].pop("treatment_cancellation_time", None)
    legacy_hash = content_hash(
        to_canonical_bytes(legacy_payload, spec=CanonSpec(forbid_floats=False)), prefix=True
    )
    assert base_spec.config_hash() == legacy_hash
    with pytest.raises(ValueError, match="treatment_cancellation_requires_spatio_temporal_world"):
        SyntheticWorldDGP(
            world_id="panel-cancellation-refused",
            family=WorldFamily.PANEL_DYNAMIC,
            intervention=InterventionSpec(treatment_cancellation_time=1.5),
        )

    old_world = SyntheticWorld.from_spec(build_spec(2.5))
    corrected_world = SyntheticWorld.from_spec(build_spec(1.5))
    old_ref = old_world.persist_sample(store, split="all")
    corrected_ref = corrected_world.persist_sample(store, split="all")
    assert old_ref.artifact_id != corrected_ref.artifact_id
    assert old_world.spec.config_hash() != corrected_world.spec.config_hash()

    fresh_store = FileSystemCAS.open_existing_read_only(store.root)
    old_sample, old_spec = _load_persisted_synthetic_sample(fresh_store, old_ref)
    corrected_sample, corrected_spec = _load_persisted_synthetic_sample(fresh_store, corrected_ref)
    old_schedule = old_sample.metadata["temporal_schedule"]
    corrected_schedule = corrected_sample.metadata["temporal_schedule"]
    assert old_spec.intervention.treatment_cancellation_time == 2.5
    assert corrected_spec.intervention.treatment_cancellation_time == 1.5
    assert old_schedule["time_grid"] == [0.0, 1.0, 2.0, 2.5, 3.0]
    assert corrected_schedule["time_grid"] == [0.0, 1.0, 1.5, 2.0, 3.0]
    assert old_schedule["events"][-1] == {"event": "intervention_cancel", "time": 2.5}
    assert corrected_schedule["events"][-1] == {"event": "intervention_cancel", "time": 1.5}
    assert old_schedule["mid_period_cancellation"] == "applied"
    assert corrected_schedule["mid_period_cancellation"] == "applied"
    assert (
        old_schedule["event_order"]
        == corrected_schedule["event_order"]
        == [
            "read_previous_state",
            "update_state_from_spatial_lag",
            "apply_active_intervention_interval",
            "generate_outcome",
            "record_period_observation",
        ]
    )

    old_exposure = np.asarray(old_sample.columns["treatment_exposure_fraction"]).reshape(8, 3)
    corrected_exposure = np.asarray(
        corrected_sample.columns["treatment_exposure_fraction"]
    ).reshape(8, 3)
    np.testing.assert_array_equal(old_exposure[4], [0.0, 1.0, 0.5])
    np.testing.assert_array_equal(corrected_exposure[4], [0.0, 0.5, 0.0])
    np.testing.assert_array_equal(old_exposure[:4], np.zeros((4, 3)))
    np.testing.assert_array_equal(corrected_exposure[:4], np.zeros((4, 3)))

    old_outcome = np.asarray(old_sample.columns["outcome"]).reshape(8, 3)
    corrected_outcome = np.asarray(corrected_sample.columns["outcome"]).reshape(8, 3)
    expected_delta = np.zeros((8, 3), dtype=float)
    expected_delta[4:, 1:] = 0.35
    np.testing.assert_allclose(old_outcome - corrected_outcome, expected_delta)


def test_panel_dynamic_world_records_its_period_event_order() -> None:
    payload = materialize_panel_dynamic_world(
        SyntheticWorldDGP(
            world_id="panel-event-order",
            family=WorldFamily.PANEL_DYNAMIC,
            seed=23,
            n_units=8,
            n_periods=3,
        )
    )

    schedule = payload.metadata["temporal_schedule"]
    assert [row["period_id"] for row in schedule["period_bounds"]] == [0, 1, 2]
    assert schedule["event_order"] == [
        "read_previous_state",
        "assign_instrument",
        "assign_treatment",
        "update_state",
        "generate_outcome",
        "record_period_observation",
    ]
    assert schedule["mid_period_cancellation"] == "unsupported"


def test_evaluate_metric_filters_accept_suffix_and_qualified_metric_names() -> None:
    spec = phase0_seed_world_specs()[0]
    world = SyntheticWorld.from_spec(spec)
    classification_truth = world.truth(targets=["ml.classification.probability"])
    labels = world.truth(targets=["ml.classification.label"]).targets["ml.classification.label"][
        "values"
    ]
    prediction = {
        "ml.classification.probability": {
            "values": classification_truth.targets["ml.classification.probability"]["values"],
            "labels": labels,
        }
    }

    suffix_run = world.evaluate(predictions=prediction, metrics=("brier",))
    qualified_run = world.evaluate(
        predictions=prediction, metrics=("ml.classification.probability.log_loss",)
    )

    assert set(suffix_run.metrics) == {"ml.classification.probability.brier"}
    assert set(qualified_run.metrics) == {"ml.classification.probability.log_loss"}
