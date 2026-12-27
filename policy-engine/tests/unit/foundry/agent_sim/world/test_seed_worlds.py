from __future__ import annotations

import sys
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.foundry.agent_sim.world import (
    EvaluationSpec,
    InterventionSpec,
    ParticipantResponseSpec,
    SpatialHoldoutDesign,
    SpatialScreenRule,
    SyntheticWorld,
    SyntheticWorldDGP,
    SyntheticWorldSample,
    TruthQuery,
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


def test_version_1_serialized_sample_without_participant_option_cold_replays(
    tmp_path: Path,
) -> None:
    """Reopen a complete v1.0 spec/sample pair stored before the optional field existed."""
    from polisyos.core.artifacts import PutOptions, SchemaInfo, input_ref_from_artifact_ref
    from polisyos.core.canon import CanonSpec as CoreCanonSpec

    spec = phase0_seed_world_specs()[0]
    assert spec.world_spec_version == "1.0.0"
    legacy_spec_payload = spec.model_dump(mode="json")
    legacy_spec_payload["intervention"].pop("participant_response", None)

    legacy_config = spec.model_dump(mode="python", exclude={"seed"})
    legacy_config["intervention"].pop("participant_response", None)
    if legacy_config["intervention"].get("treatment_cancellation_time") is None:
        legacy_config["intervention"].pop("treatment_cancellation_time", None)
    legacy_config_hash = content_hash(
        to_canonical_bytes(legacy_config, spec=CanonSpec(forbid_floats=False)), prefix=True
    )
    assert spec.config_hash() == legacy_config_hash

    sample = SyntheticWorld.from_spec(spec).sample(split="all", observed=True, format="python")
    assert isinstance(sample, SyntheticWorldSample)
    legacy_sample_payload = sample.model_dump(mode="json")
    legacy_sample_payload["config_hash"] = legacy_config_hash

    store = FileSystemCAS(tmp_path / "v1-whole-artifact-replay-cas")
    spec_ref = store.put_json(
        legacy_spec_payload,
        PutOptions(
            kind="foundry.agent_sim.synthetic_world_spec",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.foundry.agent_sim.SyntheticWorldDGP",
                version="1.0.0",
            ),
        ),
        canon_spec=CoreCanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    sample_ref = store.put_json(
        legacy_sample_payload,
        PutOptions(
            kind="foundry.agent_sim.synthetic_world_sample",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.foundry.agent_sim.SyntheticWorldSample",
                version="1.0.0",
            ),
            inputs=[input_ref_from_artifact_ref(spec_ref, role="world_spec")],
        ),
        canon_spec=CoreCanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    cold_store = FileSystemCAS.open_existing_read_only(store.root)
    restored_sample, restored_spec = _load_persisted_synthetic_sample(cold_store, sample_ref)
    assert restored_spec.world_spec_version == "1.0.0"
    assert restored_spec.intervention.participant_response is None
    assert restored_sample.config_hash == legacy_config_hash
    assert restored_sample.model_dump(mode="json") == legacy_sample_payload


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


def _spatial_screen_world() -> SyntheticWorld:
    target = "forecast.h1.interval_90"
    return SyntheticWorld.from_spec(
        SyntheticWorldDGP(
            world_id="spatio-temporal-screen-resolution-world",
            family=WorldFamily.SPATIO_TEMPORAL,
            world_spec_version="1.2.0",
            seed=29,
            n_regions=8,
            n_periods=4,
            evaluation=EvaluationSpec(
                spatial_holdout=SpatialHoldoutDesign(
                    validation_start=1,
                    test_start=2,
                    test_regions=(1, 3),
                    screen=SpatialScreenRule(
                        regions=(1, 3),
                        interval_target=target,
                        max_overall_mae=1.0,
                        max_group_mae=2.0,
                        min_group_coverage=0.8,
                    ),
                )
            ),
        )
    )


def test_spatial_screen_query_preserves_required_groups_under_reordering() -> None:
    world = _spatial_screen_world()
    target = "forecast.h1.interval_90"
    full = world.truth(targets=(target,)).targets[target]

    reordered_requirement = world.truth(
        query=TruthQuery(
            targets=(target,),
            required_axis_values={"region_id": (3, 1)},
        )
    ).targets[target]
    assert reordered_requirement["coords"]["region_id"] == full["coords"]["region_id"]

    evaluation = world.evaluate(
        predictions={target: {"lower": full["lower"], "upper": full["upper"]}}
    )
    assert evaluation.queried_targets == (target,)
    assert evaluation.metrics[f"{target}.coverage"] == 1.0


@pytest.mark.parametrize(
    ("replacement", "reason"),
    [
        ("same_count_region_replaced", "truth_query_required_coordinate_missing"),
        ("region_axis_missing", "truth_query_required_axis_unavailable"),
    ],
)
def test_spatial_screen_query_rejects_missing_required_group_resolution(
    monkeypatch: pytest.MonkeyPatch, replacement: str, reason: str
) -> None:
    world = _spatial_screen_world()
    target = "forecast.h1.interval_90"
    full = world.truth(targets=(target,)).targets[target]
    original_region_ids = list(full["coords"]["region_id"])
    assert {1, 3}.issubset(original_region_ids)

    if replacement == "same_count_region_replaced":
        region_ids = original_region_ids.copy()
        region_ids[region_ids.index(3)] = 1
        assert len(region_ids) == len(original_region_ids)
        coarse = {**full, "coords": {"region_id": region_ids}}
    else:
        coarse = {
            **full,
            "coords": {"time": list(range(len(original_region_ids)))},
        }
    monkeypatch.setitem(world._materialized.truth_registry, target, coarse)

    with pytest.raises(ValueError, match=reason):
        world.evaluate(predictions={target: {"lower": full["lower"], "upper": full["upper"]}})


def test_spatial_screen_query_checks_returned_rows_and_leaves_other_targets_available() -> None:
    world = _spatial_screen_world()
    target = "forecast.h1.interval_90"
    with pytest.raises(ValueError, match="truth_query_required_coordinate_missing"):
        world.truth(
            query=TruthQuery(
                targets=(target,),
                subset={"region_id": 1},
                required_axis_values={"region_id": (1, 3)},
            )
        )
    with pytest.raises(ValueError, match="truth_query_required_target_unavailable"):
        world.truth(
            query=TruthQuery(prefixes=("absent.",), required_axis_values={"region_id": (1,)})
        )
    other = "forecast.h1.mean"
    reference = world.truth(targets=(other,)).targets[other]
    report = world.evaluate(predictions={other: {"values": reference["values"]}})
    assert report.queried_targets == (other,)
    assert not any(name.startswith(target) for name in report.metrics)


def _participant_world_spec(
    *,
    world_id: str,
    offers: tuple[float | None, ...],
    thresholds: tuple[float | None, ...],
    groups: tuple[str, ...],
    priority: tuple[int, ...],
    capacity: int,
    cancellation_time: float | None = None,
) -> SyntheticWorldDGP:
    """Build a versioned synthetic response scenario consumed by world transitions."""
    return SyntheticWorldDGP(
        world_id=world_id,
        family=WorldFamily.SPATIO_TEMPORAL,
        world_spec_version="1.1.0",
        seed=29,
        n_regions=len(offers),
        n_periods=3,
        noise_scale=0.1,
        treatment_effect=1.0,
        heterogeneity_scale=0.0,
        autoregressive_scale=0.0,
        spatial_scale=0.0,
        intervention=InterventionSpec(
            treatment_start_period=1,
            treatment_share=0.0,
            treatment_cancellation_time=cancellation_time,
            participant_response=ParticipantResponseSpec(
                offer_by_region=offers,
                available_by_region=(True,) * len(offers),
                minimum_support_by_region=thresholds,
                group_by_region=groups,
                priority_by_region=priority,
                capacity=capacity,
            ),
        ),
    )


def test_spatio_temporal_participant_responses_feed_state_and_group_outcomes() -> None:
    groups = ("north", "north", "north", "south", "south")
    priority = (0, 1, 2, 3, 4)
    thresholds = (1.0, 2.0, 4.0, 5.0, 7.0)
    specifications = {
        "three": _participant_world_spec(
            world_id="participant-offer-three",
            offers=(3.0,) * 5,
            thresholds=thresholds,
            groups=groups,
            priority=priority,
            capacity=3,
        ),
        "five_five": _participant_world_spec(
            world_id="participant-offer-five-five",
            offers=(5.5,) * 5,
            thresholds=thresholds,
            groups=groups,
            priority=priority,
            capacity=3,
        ),
        "raised_thresholds": _participant_world_spec(
            world_id="participant-offer-raised-thresholds",
            offers=(5.5,) * 5,
            thresholds=(2.0, 3.0, 5.0, 6.0, 8.0),
            groups=groups,
            priority=priority,
            capacity=3,
        ),
    }
    payloads = {
        name: materialize_spatio_temporal_world(spec) for name, spec in specifications.items()
    }

    def period_one(columns: Mapping[str, np.ndarray], name: str) -> np.ndarray:
        return np.asarray(columns[name]).reshape(5, 3)[:, 1]

    assert int(period_one(payloads["three"].latent_table, "treatment").sum()) == 2
    assert int(period_one(payloads["five_five"].latent_table, "treatment").sum()) == 3
    assert int(period_one(payloads["raised_thresholds"].latent_table, "treatment").sum()) == 3
    assert period_one(
        payloads["five_five"].latent_table, "participant_response_status"
    ).tolist() == [
        "accepted",
        "accepted",
        "accepted",
        "accepted",
        "declined",
    ]
    assert period_one(
        payloads["five_five"].latent_table, "participant_service_status"
    ).tolist() == [
        "served",
        "served",
        "served",
        "capacity_limited",
        "not_applicable",
    ]

    subgroup = payloads["five_five"].truth_registry["distributional.subgroup_means"]
    assert subgroup["coords"] == {"participant_group": ["north", "south"]}
    assert subgroup["values"][0] > subgroup["values"][1]


def test_shared_capacity_exposes_group_crowdout_slack_and_own_baseline_replay() -> None:
    groups = ("a",) * 10 + ("b",) * 10
    offers = (1.0,) * 20
    thresholds = (0.0,) * 20
    interleaved_priority = tuple(range(0, 20, 2)) + tuple(range(1, 20, 2))
    a_first_priority = tuple(range(20))

    def make(
        world_id: str,
        capacity: int,
        priority: tuple[int, ...],
        *,
        offer_by_region: tuple[float | None, ...] = offers,
        cancellation_time: float | None = 2.0,
    ) -> SyntheticWorldDGP:
        return _participant_world_spec(
            world_id=world_id,
            offers=offer_by_region,
            thresholds=thresholds,
            groups=groups,
            priority=priority,
            capacity=capacity,
            cancellation_time=cancellation_time,
        )

    fixed_before = materialize_spatio_temporal_world(
        make("fixed-pool-before", 10, interleaved_priority)
    )
    fixed_after = materialize_spatio_temporal_world(make("fixed-pool-after", 10, a_first_priority))
    before_served = np.asarray(fixed_before.latent_table["treatment"]).reshape(20, 3)[:, 1]
    after_served = np.asarray(fixed_after.latent_table["treatment"]).reshape(20, 3)[:, 1]
    assert int(before_served[:10].sum()) == 5
    assert int(before_served[10:].sum()) == 5
    assert int(after_served[:10].sum()) == 10
    assert int(after_served[10:].sum()) == 0
    assert int(after_served.sum()) == int(before_served.sum())

    before_outcome = np.asarray(fixed_before.latent_table["outcome"]).reshape(20, 3)[:, 1]
    after_outcome = np.asarray(fixed_after.latent_table["outcome"]).reshape(20, 3)[:, 1]
    assert np.mean(after_outcome[:10] - before_outcome[:10]) == pytest.approx(0.5)
    assert np.mean(after_outcome[10:] - before_outcome[10:]) == pytest.approx(-0.5)

    slack_before = materialize_spatio_temporal_world(
        make("slack-pool-before", 20, interleaved_priority)
    )
    slack_after = materialize_spatio_temporal_world(make("slack-pool-after", 20, a_first_priority))
    slack_before_served = np.asarray(slack_before.latent_table["treatment"]).reshape(20, 3)[:, 1]
    slack_after_served = np.asarray(slack_after.latent_table["treatment"]).reshape(20, 3)[:, 1]
    np.testing.assert_array_equal(slack_before_served, slack_after_served)
    np.testing.assert_allclose(
        slack_before.latent_table["outcome"], slack_after.latent_table["outcome"]
    )

    no_offer = materialize_spatio_temporal_world(
        make(
            "participant-measure-withdrawn",
            10,
            a_first_priority,
            offer_by_region=(None,) * 20,
        )
    )
    fixed_after_outcome = np.asarray(fixed_after.latent_table["outcome"]).reshape(20, 3)
    no_offer_outcome = np.asarray(no_offer.latent_table["outcome"]).reshape(20, 3)
    np.testing.assert_allclose(fixed_after_outcome[:, 0], no_offer_outcome[:, 0])
    np.testing.assert_allclose(fixed_after_outcome[:, 2], no_offer_outcome[:, 2])


def test_spatio_temporal_world_refuses_unknown_response_and_capacity_tie() -> None:
    common = {
        "offers": (5.5,) * 4,
        "groups": ("a", "a", "b", "b"),
        "capacity": 2,
    }
    unknown = _participant_world_spec(
        world_id="unknown-participant-response",
        thresholds=(1.0, None, 4.0, 5.0),
        priority=(0, 1, 2, 3),
        **common,
    )
    with pytest.raises(ValueError, match="participant_response_not_established"):
        materialize_spatio_temporal_world(unknown)

    tie = _participant_world_spec(
        world_id="participant-response-capacity-tie",
        thresholds=(1.0,) * 4,
        priority=(0, 0, 0, 0),
        **common,
    )
    with pytest.raises(ValueError, match="allocation_priority_tie_unresolved"):
        materialize_spatio_temporal_world(tie)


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
    legacy_payload["intervention"].pop("participant_response", None)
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
