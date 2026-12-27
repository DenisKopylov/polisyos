from __future__ import annotations

from math import ceil
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.foundry.agent_sim.world import SyntheticWorld, SyntheticWorldDGP, WorldFamily
from polisyos.foundry.agent_sim.world.world import _score_holdout_target


def _cross_sectional_world(
    *,
    seed: int,
    treatment_effect: float,
    confounding_strength: float = 0.7,
    world_id: str = "heldout-regime-control",
) -> SyntheticWorld:
    return SyntheticWorld.from_spec(
        SyntheticWorldDGP(
            world_id=world_id,
            family=WorldFamily.CROSS_SECTIONAL,
            seed=seed,
            n_units=1000,
            n_features=2,
            noise_scale=0.8,
            treatment_effect=treatment_effect,
            heterogeneity_scale=0.2,
            confounding_strength=confounding_strength,
        )
    )


def _fit_linear_outcome(train, heldout) -> np.ndarray:
    train_design = np.column_stack(
        [
            np.ones(train.row_count),
            train.columns["feature_0"],
            train.columns["feature_1"],
            train.columns["treatment"],
        ]
    )
    heldout_design = np.column_stack(
        [
            np.ones(heldout.row_count),
            heldout.columns["feature_0"],
            heldout.columns["feature_1"],
            heldout.columns["treatment"],
        ]
    )
    coefficients = np.linalg.lstsq(
        train_design,
        np.asarray(train.columns["outcome"], dtype=float),
        rcond=None,
    )[0]
    return heldout_design @ coefficients


def _interval_prediction(
    values: np.ndarray, *, radius: float | np.ndarray
) -> dict[str, list[float]]:
    return {
        "lower": (values - radius).tolist(),
        "upper": (values + radius).tolist(),
    }


def _spatio_temporal_regime_world(
    *, world_id: str, treatment_effect: float, heterogeneity_scale: float = 0.0
) -> SyntheticWorld:
    return SyntheticWorld.from_spec(
        SyntheticWorldDGP(
            world_id=world_id,
            family=WorldFamily.SPATIO_TEMPORAL,
            seed=4101,
            n_regions=100,
            n_periods=10,
            noise_scale=0.01,
            treatment_effect=treatment_effect,
            heterogeneity_scale=heterogeneity_scale,
            autoregressive_scale=0.0,
            spatial_scale=0.0,
            intervention={"style": "spatial", "treatment_start_period": 8},
        )
    )


def test_holdout_detects_alternate_sign_regime_shift_from_cas_sources(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    positive_world = _cross_sectional_world(seed=120, treatment_effect=4.0)
    negative_world = _cross_sectional_world(seed=121, treatment_effect=-4.0)

    positive_training_ref = positive_world.persist_sample(store, split="train")
    negative_training_ref = negative_world.persist_sample(store, split="train")
    heldout_ref = negative_world.persist_sample(store, split="test")
    positive_training = positive_world.sample(split="train")
    negative_training = negative_world.sample(split="train")
    heldout = negative_world.sample(split="test")

    positive_ate = positive_world.truth(targets=("causal.ate",)).targets["causal.ate"]["value"]
    negative_ate = negative_world.truth(targets=("causal.ate",)).targets["causal.ate"]["value"]
    assert positive_ate > 0.0
    assert negative_ate < 0.0
    assert positive_world.spec.config_hash() != negative_world.spec.config_hash()

    positive_predictions = _fit_linear_outcome(positive_training, heldout)
    negative_predictions = _fit_linear_outcome(negative_training, heldout)
    interval_radius = 1.645 * negative_world.spec.noise_scale
    positive_run = negative_world.evaluate_holdout(
        store,
        training_sample_ref=positive_training_ref,
        heldout_sample_ref=heldout_ref,
        predictions={
            "outcome": positive_predictions.tolist(),
            "forecast.outcome_interval": _interval_prediction(
                positive_predictions, radius=interval_radius
            ),
        },
        actual_columns={
            "outcome": "outcome",
            "forecast.outcome_interval": "outcome",
        },
        group_by=("treatment",),
    )
    negative_run = negative_world.evaluate_holdout(
        store,
        training_sample_ref=negative_training_ref,
        heldout_sample_ref=heldout_ref,
        predictions={
            "outcome": negative_predictions.tolist(),
            "forecast.outcome_interval": _interval_prediction(
                negative_predictions, radius=interval_radius
            ),
        },
        actual_columns={
            "outcome": "outcome",
            "forecast.outcome_interval": "outcome",
        },
        group_by=("treatment",),
    )

    assert positive_run.evaluation_policy["authority_purpose"] == "synthetic_diagnostic_only"
    assert positive_run.metrics["outcome.rmse"] > negative_run.metrics["outcome.rmse"] * 3.0
    assert (
        positive_run.metrics["forecast.outcome_interval.coverage"]
        < negative_run.metrics["forecast.outcome_interval.coverage"]
    )
    assert positive_run.diagnostics["outcome"]["denominator"] == heldout.row_count
    assert {
        group["group"]["treatment"]
        for group in positive_run.diagnostics["outcome"]["group_metrics"]
    } == {0, 1}


def test_holdout_detects_changed_joint_relation_with_equal_marginals(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_world = _cross_sectional_world(
        seed=55,
        treatment_effect=1.0,
        confounding_strength=0.0,
        world_id="equal-marginal-joint-shift",
    )
    shifted_world = _cross_sectional_world(
        seed=55,
        treatment_effect=1.0,
        confounding_strength=8.0,
        world_id="equal-marginal-joint-shift",
    )

    training_ref = baseline_world.persist_sample(store, split="train")
    baseline_test_ref = baseline_world.persist_sample(store, split="test")
    shifted_test_ref = shifted_world.persist_sample(store, split="test")
    training = baseline_world.sample(split="train")
    baseline_test = baseline_world.sample(split="test")
    shifted_test = shifted_world.sample(split="test")

    baseline_treatment = np.asarray(baseline_test.columns["treatment"], dtype=int)
    shifted_treatment = np.asarray(shifted_test.columns["treatment"], dtype=int)
    baseline_label = np.asarray(baseline_test.columns["label"], dtype=int)
    shifted_label = np.asarray(shifted_test.columns["label"], dtype=int)
    baseline_marginals = (
        baseline_test.row_count,
        int(baseline_treatment.sum()),
        int(baseline_label.sum()),
    )
    shifted_marginals = (
        shifted_test.row_count,
        int(shifted_treatment.sum()),
        int(shifted_label.sum()),
    )
    baseline_joint = int(np.sum(baseline_treatment * baseline_label))
    shifted_joint = int(np.sum(shifted_treatment * shifted_label))
    assert baseline_marginals == shifted_marginals
    assert baseline_joint != shifted_joint
    assert baseline_world.spec.config_hash() != shifted_world.spec.config_hash()

    train_treatment = np.asarray(training.columns["treatment"], dtype=int)
    train_label = np.asarray(training.columns["label"], dtype=int)
    treatment_rates = {
        group: float(np.mean(train_label[train_treatment == group])) for group in (0, 1)
    }

    def score(world: SyntheticWorld, sample_ref, sample) -> object:
        probabilities = [treatment_rates[int(value)] for value in sample.columns["treatment"]]
        return world.evaluate_holdout(
            store,
            training_sample_ref=training_ref,
            heldout_sample_ref=sample_ref,
            predictions={"ml.classification.probability": {"values": probabilities}},
            actual_columns={"ml.classification.probability": "label"},
            group_by=("treatment",),
        )

    baseline_run = score(baseline_world, baseline_test_ref, baseline_test)
    shifted_run = score(shifted_world, shifted_test_ref, shifted_test)

    assert (
        baseline_run.evaluation_policy["metric_denominators"]["ml.classification.probability"]
        == baseline_test.row_count
    )
    assert (
        baseline_run.metrics["ml.classification.probability.brier"]
        != shifted_run.metrics["ml.classification.probability.brier"]
    )
    assert (
        baseline_run.diagnostics["ml.classification.probability"]["group_metrics"]
        != (shifted_run.diagnostics["ml.classification.probability"]["group_metrics"])
    )


def test_future_regime_shift_is_visible_to_fresh_holdout_consumer(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_world = _spatio_temporal_regime_world(
        world_id="pre-intervention-history",
        treatment_effect=0.0,
    )
    shifted_world = _spatio_temporal_regime_world(
        world_id="post-intervention-minority-shift",
        treatment_effect=0.0,
        heterogeneity_scale=10.0,
    )
    training_ref = baseline_world.persist_sample(store, split="train")
    baseline_test_ref = baseline_world.persist_sample(store, split="test")
    shifted_test_ref = shifted_world.persist_sample(store, split="test")
    training = baseline_world.sample(split="train")
    shifted_training = shifted_world.sample(split="train")
    baseline_test = baseline_world.sample(split="test")
    shifted_test = shifted_world.sample(split="test")

    assert set(training.columns) == set(shifted_training.columns)
    assert all(
        np.array_equal(training.columns[name], shifted_training.columns[name])
        for name in training.columns
    )
    assert set(training.columns["time"]) == set(range(6))
    assert set(baseline_test.columns["time"]) == {8, 9}
    for name in ("region_id", "feature_0", "time", "treatment"):
        assert np.array_equal(baseline_test.columns[name], shifted_test.columns[name])

    def design(sample) -> np.ndarray:
        time = np.asarray(sample.columns["time"], dtype=float)
        return np.column_stack(
            [
                np.ones(sample.row_count),
                np.asarray(sample.columns["feature_0"], dtype=float),
                time,
                (time >= 5.0).astype(float),
            ]
        )

    coefficients = np.linalg.lstsq(
        design(training), np.asarray(training.columns["outcome"], dtype=float), rcond=None
    )[0]
    shifted_coefficients = np.linalg.lstsq(
        design(shifted_training),
        np.asarray(shifted_training.columns["outcome"], dtype=float),
        rcond=None,
    )[0]
    baseline_predictions = design(baseline_test) @ coefficients
    shifted_predictions = design(shifted_test) @ shifted_coefficients
    assert np.allclose(coefficients, shifted_coefficients)
    assert np.allclose(baseline_predictions, shifted_predictions)
    # Calibrate before intervention, independently of both fitting and scoring.
    # This is an empirical check on future periods, not an exchangeability claim.
    calibration = baseline_world.sample(split="validation")
    shifted_calibration = shifted_world.sample(split="validation")
    assert set(calibration.columns["time"]) == {6, 7}
    assert all(
        np.array_equal(calibration.columns[name], shifted_calibration.columns[name])
        for name in calibration.columns
    )
    calibration_errors = np.abs(
        np.asarray(calibration.columns["outcome"], dtype=float) - design(calibration) @ coefficients
    )

    def calibrated_radius(errors: np.ndarray) -> float:
        rank = ceil((len(errors) + 1) * 0.95)
        assert rank <= len(errors)
        return float(np.sort(errors)[rank - 1])

    pooled_radius = calibrated_radius(calibration_errors)
    pooled_interval = _interval_prediction(baseline_predictions, radius=pooled_radius)
    # Use the same rule for all ten strata, including the unchanged majority.
    # Region identifiers and stratum boundaries are known before any outcomes.
    calibration_strata = np.asarray(calibration.columns["region_id"], dtype=int) // 10
    forecast_strata = np.asarray(baseline_test.columns["region_id"], dtype=int) // 10
    assert set(calibration_strata) == set(forecast_strata) == set(range(10))
    radii = np.asarray(
        [calibrated_radius(calibration_errors[calibration_strata == k]) for k in range(10)]
    )
    interval_radius = radii[forecast_strata]
    baseline_interval = _interval_prediction(baseline_predictions, radius=interval_radius)
    shifted_interval = _interval_prediction(shifted_predictions, radius=interval_radius)
    assert baseline_interval == shifted_interval

    baseline_run = baseline_world.evaluate_holdout(
        store,
        training_sample_ref=training_ref,
        heldout_sample_ref=baseline_test_ref,
        predictions={
            "outcome": baseline_predictions.tolist(),
            "forecast.outcome_interval": baseline_interval,
            "forecast.pooled_interval": pooled_interval,
        },
        actual_columns={
            "outcome": "outcome",
            "forecast.outcome_interval": "outcome",
            "forecast.pooled_interval": "outcome",
        },
        group_by=("region_id",),
    )
    shifted_run = shifted_world.evaluate_holdout(
        store,
        training_sample_ref=training_ref,
        heldout_sample_ref=shifted_test_ref,
        predictions={
            "outcome": shifted_predictions.tolist(),
            "forecast.outcome_interval": shifted_interval,
            "forecast.pooled_interval": pooled_interval,
        },
        actual_columns={
            "outcome": "outcome",
            "forecast.outcome_interval": "outcome",
            "forecast.pooled_interval": "outcome",
        },
        group_by=("region_id",),
    )
    baseline_ref = SyntheticWorld.persist_evaluation(store, baseline_run)
    shifted_ref = SyntheticWorld.persist_evaluation(store, shifted_run)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    baseline_consumed = SyntheticWorld.read_evaluation(fresh, baseline_ref)
    shifted_consumed = SyntheticWorld.read_evaluation(fresh, shifted_ref)

    def mean_group_metric(run, *, first_region: int, metric: str) -> float:
        target = "forecast.outcome_interval" if metric == "coverage" else "outcome"
        rows = run.diagnostics[target]["group_metrics"]
        selected = [
            row["metrics"][metric] for row in rows if int(row["group"]["region_id"]) >= first_region
        ]
        assert len(selected) == 10
        return float(np.mean(selected))

    assert baseline_consumed.evaluation_policy["authority_purpose"] == "synthetic_diagnostic_only"
    baseline_group_rows = baseline_consumed.diagnostics["outcome"]["group_metrics"]
    assert len(baseline_group_rows) == 100
    assert (
        sum(row["row_count"] for row in baseline_group_rows if row["group"]["region_id"] >= 90)
        == 20
    )
    assert baseline_consumed.metrics["outcome.mae"] < 1.0
    assert shifted_consumed.metrics["outcome.mae"] < 3.0
    assert mean_group_metric(baseline_consumed, first_region=90, metric="mae") < 1.0
    assert mean_group_metric(shifted_consumed, first_region=90, metric="mae") > 5.0
    for sample, run in [(baseline_test, baseline_consumed), (shifted_test, shifted_consumed)]:
        minority = np.asarray(sample.columns["region_id"]) >= 90
        errors = np.abs(np.asarray(sample.columns["outcome"]) - baseline_predictions)
        observed = np.count_nonzero(errors[minority] <= interval_radius[minority])
        assert minority.sum() == 20
        assert mean_group_metric(run, first_region=90, metric="coverage") == observed / 20
        assert np.isclose(
            mean_group_metric(run, first_region=90, metric="mae"), errors[minority].mean()
        )
    pooled_rows = baseline_consumed.diagnostics["forecast.pooled_interval"]["group_metrics"]
    pooled_hits = sum(
        row["row_count"] * row["metrics"]["coverage"]
        for row in pooled_rows
        if row["group"]["region_id"] >= 90
    )
    assert pooled_hits == 17 < 0.9 * 20
    # The small baseline fails both predeclared screens even before the shift.
    for target, hits in [("forecast.pooled_interval", 17), ("forecast.outcome_interval", 15)]:
        screen = SyntheticWorld.screen_holdout_group(
            fresh,
            baseline_ref,
            group_column="region_id",
            group_values=tuple(range(90, 100)),
            interval_target=target,
            max_overall_mae=3,
            max_group_mae=5,
            min_group_coverage=0.9,
        )
        assert screen.limits_source == "consumer_asserted"
        assert screen.distinct_group_count == 10
        assert screen.group_row_count == 20
        assert screen.covered_row_count == hits
        assert screen.group_coverage == hits / 20 < screen.min_group_coverage
        assert screen.requires_reassessment
        assert screen.failed_limits == ("group_coverage",)
    with pytest.raises(ValueError, match="incomplete_group"):
        SyntheticWorld.screen_holdout_group(
            fresh,
            baseline_ref,
            group_column="region_id",
            group_values=(99, 100),
            interval_target="forecast.outcome_interval",
            max_overall_mae=3,
            max_group_mae=5,
            min_group_coverage=0.9,
        )
    assert mean_group_metric(shifted_consumed, first_region=90, metric="coverage") < 0.1


def test_aggregate_mae_can_hide_a_ten_percent_group_losing_twenty_units() -> None:
    def mae(actual: np.ndarray) -> float:
        return _score_holdout_target(
            target="outcome",
            actual=actual,
            prediction=np.zeros_like(actual),
            include_outcome_mae=True,
        )["mae"]

    stable = np.ones(100)
    shifted = np.repeat([0.0, 20.0], [90, 10])
    assert mae(stable) == mae(stable[90:]) == 1.0
    assert mae(shifted) == 2.0 < 3.0
    assert mae(shifted[90:]) == 20.0 > 5.0


def test_reserved_regions_and_future_periods_distinguish_a_minor_group_failure(
    tmp_path: Path,
) -> None:
    """Exercise the second open design without tuning on either future outcome."""
    from polisyos.foundry.agent_sim.world import (
        EvaluationSpec,
        SpatialHoldoutDesign,
        SpatialScreenRule,
    )

    reserved = tuple(range(1, 500, 2))
    minority = tuple(region for region in reserved if region >= 450)
    rule = SpatialScreenRule(
        regions=minority,
        interval_target="forecast.outcome_interval",
        max_overall_mae=3,
        max_group_mae=5,
        min_group_coverage=0.9,
    )
    design = SpatialHoldoutDesign(
        validation_start=12, test_start=16, test_regions=reserved, screen=rule
    )
    with pytest.raises(ValueError, match="group_outside_reserved_regions"):
        SpatialHoldoutDesign(validation_start=12, test_start=16, test_regions=(1, 3), screen=rule)
    with pytest.raises(ValueError, match="distinct_and_sorted"):
        SpatialHoldoutDesign(validation_start=12, test_start=16, test_regions=(1, 1))

    def make_world(world_id: str, scale: float) -> SyntheticWorld:
        return SyntheticWorld.from_spec(
            SyntheticWorldDGP(
                world_id=world_id,
                world_spec_version="1.2.0",
                family=WorldFamily.SPATIO_TEMPORAL,
                seed=4217,
                n_regions=500,
                n_periods=20,
                noise_scale=0.01,
                treatment_effect=0.0,
                heterogeneity_scale=scale,
                autoregressive_scale=0.0,
                spatial_scale=0.0,
                intervention={"style": "spatial", "treatment_start_period": 16},
                evaluation=EvaluationSpec(spatial_holdout=design),
            )
        )

    store = FileSystemCAS(tmp_path / "cas")
    baseline = make_world("reserved-baseline", 0.0)
    shifted = make_world("reserved-shift", 10.0)
    training_ref = baseline.persist_sample(store, split="train")
    training = baseline.sample(split="train")
    calibration = baseline.sample(split="validation")
    for split, sample, periods in [
        ("train", training, set(range(12))),
        ("validation", calibration, set(range(12, 16))),
    ]:
        assert set(sample.columns["time"]) == periods
        assert set(sample.columns["region_id"]) == set(range(0, 500, 2))
        other = shifted.sample(split=split)
        assert all(
            np.array_equal(values, other.columns[key]) for key, values in sample.columns.items()
        )

    def features(sample) -> np.ndarray:
        time = np.asarray(sample.columns["time"], dtype=float)
        return np.column_stack(
            [
                np.ones(sample.row_count),
                sample.columns["feature_0"],
                time,
                (time >= 10).astype(float),
            ]
        )

    beta = np.linalg.lstsq(features(training), training.columns["outcome"], rcond=None)[0]
    residuals = np.abs(calibration.columns["outcome"] - features(calibration) @ beta)
    radius = float(np.sort(residuals)[ceil((calibration.row_count + 1) * 0.95) - 1])
    forecasts, refs, hit_counts = [], [], []
    for world in (baseline, shifted):
        test = world.sample(split="test")
        assert set(test.columns["time"]) == set(range(16, 20))
        assert set(test.columns["region_id"]) == set(reserved)
        predictions = features(test) @ beta
        forecasts.append(predictions)
        selected = np.isin(test.columns["region_id"], minority)
        errors = np.abs(test.columns["outcome"] - predictions)
        hit_counts.append(int(np.count_nonzero(errors[selected] <= radius)))
        interval = _interval_prediction(predictions, radius=radius)
        run = world.evaluate_holdout(
            store,
            training_sample_ref=training_ref,
            heldout_sample_ref=world.persist_sample(store, split="test"),
            predictions={"outcome": predictions.tolist(), "forecast.outcome_interval": interval},
            actual_columns={"outcome": "outcome", "forecast.outcome_interval": "outcome"},
            group_by=("region_id",),
        )
        refs.append(SyntheticWorld.persist_evaluation(store, run))
    np.testing.assert_array_equal(*forecasts)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    stable, changed = [
        SyntheticWorld.screen_holdout_group(
            fresh,
            ref,
            group_column="region_id",
            group_values=minority,
            interval_target="forecast.outcome_interval",
            max_overall_mae=3,
            max_group_mae=5,
            min_group_coverage=0.9,
        )
        for ref in refs
    ]
    assert stable.limits_source == changed.limits_source == "world_design"
    with pytest.raises(ValueError, match="screen_rule_mismatch"):
        SyntheticWorld.screen_holdout_group(
            fresh,
            refs[1],
            group_column="region_id",
            group_values=minority,
            interval_target=rule.interval_target,
            max_overall_mae=3,
            max_group_mae=20,
            min_group_coverage=0.0,
        )
    assert stable.distinct_group_count == changed.distinct_group_count == len(minority)
    assert stable.group_row_count == changed.group_row_count == 100
    assert [stable.covered_row_count, changed.covered_row_count] == hit_counts
    assert [stable.group_coverage, changed.group_coverage] == [hits / 100 for hits in hit_counts]
    assert stable.row_count == changed.row_count == 1000
    assert not stable.requires_reassessment
    assert stable.group_coverage >= 0.9
    assert stable.overall_mae < 3 and stable.group_mae < 5
    assert changed.overall_mae < 3 and changed.group_mae > 5
    assert changed.failed_limits == ("group_mae", "group_coverage")
