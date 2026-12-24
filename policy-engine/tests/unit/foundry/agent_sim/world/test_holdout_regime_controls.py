from __future__ import annotations

from pathlib import Path

import numpy as np

from polisyos.core.artifacts import FileSystemCAS
from polisyos.foundry.agent_sim.world import SyntheticWorld, SyntheticWorldDGP, WorldFamily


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


def _interval_prediction(values: np.ndarray, *, radius: float) -> dict[str, list[float]]:
    return {
        "lower": (values - radius).tolist(),
        "upper": (values + radius).tolist(),
    }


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
