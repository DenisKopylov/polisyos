from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo, load_core_json_artifact
from polisyos.core.canon import CanonSpec
from polisyos.foundry.agent_sim.world import (
    SyntheticWorld,
    SyntheticWorldDGP,
    TruthQuery,
    WorldFamily,
)
from polisyos.foundry.agent_sim.world.core.truth_api import select_truth_targets
from polisyos.foundry.agent_sim.world.evaluators.metrics import evaluate_prediction


def _world(world_id: str, seed: int) -> SyntheticWorld:
    return SyntheticWorld.from_spec(
        SyntheticWorldDGP(
            world_id=world_id,
            family=WorldFamily.CROSS_SECTIONAL,
            seed=seed,
            n_units=50,
            n_features=2,
        )
    )


def test_truth_subset_refuses_unbound_or_misaligned_axes() -> None:
    available = {
        "forecast.h1.interval_90": {
            "coords": {"unit_id": ["u1", "u2"]},
            "lower": [1.0, 2.0],
            "upper": [3.0, 4.0],
        }
    }
    query = TruthQuery(targets=("forecast.h1.interval_90",), subset={"region": "UA-01"})
    with pytest.raises(ValueError, match="truth_query_subset_axis_unavailable"):
        select_truth_targets(available, query)

    malformed = {
        "forecast.h1.interval_90": {
            "coords": {"unit_id": ["u1", "u2"]},
            "lower": [1.0],
            "upper": [3.0, 4.0],
        }
    }
    query = TruthQuery(targets=("forecast.h1.interval_90",), subset={"unit_id": "u1"})
    with pytest.raises(ValueError, match="truth_query_subset_vector_denominator_mismatch"):
        select_truth_targets(malformed, query)


def test_truth_subset_filters_array_backed_vectors() -> None:
    payload = {
        "coords": {"unit_id": np.asarray(["u1", "u2", "u3"])},
        "values": np.asarray([1.0, 2.0, 3.0]),
    }
    selected = select_truth_targets(
        {"forecast.values": payload},
        TruthQuery(targets=("forecast.values",), subset={"unit_id": "u2"}),
    )
    assert selected["forecast.values"]["coords"]["unit_id"] == ["u2"]
    assert selected["forecast.values"]["values"] == [2.0]


@pytest.mark.parametrize(
    ("target", "truth", "prediction", "reason"),
    [
        ("outcome", {"values": []}, [], "evaluation_metric_truth_empty"),
        (
            "outcome",
            {"values": [1.0, 2.0]},
            [1.0, float("nan")],
            "evaluation_metric_prediction_non_finite",
        ),
        (
            "ml.classification.probability",
            {},
            {"values": [0.5], "labels": [2]},
            "evaluation_metric_classification_label_not_binary",
        ),
        (
            "ml.classification.probability",
            {},
            {"values": [1.2], "labels": [1]},
            "evaluation_metric_classification_probability_out_of_range",
        ),
    ],
)
def test_metrics_reject_empty_non_finite_or_invalid_holdout_inputs(
    target: str, truth: dict[str, object], prediction: object, reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        evaluate_prediction(target_name=target, truth_payload=truth, prediction=prediction)


def test_synthetic_holdout_persists_exact_sources_and_recomputes_on_readback(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    training_world = _world("synthetic.train", seed=712)
    heldout_world = _world("synthetic.test", seed=713)
    training_ref = training_world.persist_sample(store, split="train")
    heldout_ref = heldout_world.persist_sample(store, split="test")
    training = training_world.sample(split="train")
    heldout = heldout_world.sample(split="test")
    assert training.row_count > 0
    assert heldout.row_count > 0

    training_mean = float(np.mean(training.columns["outcome"]))
    quantile_mean = float(np.quantile(training.columns["outcome"], 0.9))
    run = heldout_world.evaluate_holdout(
        store,
        training_sample_ref=training_ref,
        heldout_sample_ref=heldout_ref,
        predictions={
            "outcome": [training_mean] * heldout.row_count,
            "distributional.quantile.p90": {"values": [quantile_mean] * heldout.row_count},
            "forecast.outcome_interval": {
                "lower": [training_mean - 1.0] * heldout.row_count,
                "upper": [training_mean + 1.0] * heldout.row_count,
            },
        },
        actual_columns={
            "outcome": "outcome",
            "distributional.quantile.p90": "outcome",
            "forecast.outcome_interval": "outcome",
        },
        group_by=("treatment",),
    )

    assert run.metric_set == "synthetic_holdout_diagnostic.v2"
    assert run.queried_targets == tuple(sorted(run.queried_targets))
    assert "distributional.quantile.p90.pinball_loss" in run.metrics
    assert "forecast.outcome_interval.coverage" in run.metrics
    assert run.evaluation_policy["authority_purpose"] == "synthetic_diagnostic_only"
    assert run.evaluation_policy["training_usage_status"] == "consumer_asserted"
    assert run.evaluation_policy["metric_denominators"] == {
        "outcome": heldout.row_count,
        "distributional.quantile.p90": heldout.row_count,
        "forecast.outcome_interval": heldout.row_count,
    }
    assert run.diagnostics["outcome"]["denominator"] == heldout.row_count
    assert (
        sum(group["row_count"] for group in run.diagnostics["outcome"]["group_metrics"])
        == heldout.row_count
    )

    evaluation_ref = SyntheticWorld.persist_evaluation(store, run)
    manifest = store.get_manifest(evaluation_ref)
    assert {edge.role for edge in manifest.inputs} == {"training_sample", "heldout_sample"}
    legacy_diagnostics = {
        **run.diagnostics,
        "outcome": {
            **run.diagnostics["outcome"],
            "group_metrics": [
                {
                    **group,
                    "metrics": {
                        name: value for name, value in group["metrics"].items() if name != "mae"
                    },
                }
                for group in run.diagnostics["outcome"]["group_metrics"]
            ],
        },
    }
    legacy_run = run.model_copy(
        update={
            "metric_set": "synthetic_holdout_diagnostic",
            "metrics": {
                name: value for name, value in run.metrics.items() if not name.endswith(".mae")
            },
            "diagnostics": legacy_diagnostics,
        }
    )
    legacy_ref = SyntheticWorld.persist_evaluation(store, legacy_run)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    assert SyntheticWorld.read_evaluation(fresh, evaluation_ref) == run
    assert SyntheticWorld.read_evaluation(fresh, legacy_ref) == legacy_run
    unselected_ref = evaluation_ref.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(ValueError, match="synthetic_holdout_evaluation_ref_unselected"):
        SyntheticWorld.read_evaluation(fresh, unselected_ref)

    forged = run.model_copy(
        update={"metrics": {**run.metrics, "outcome.rmse": run.metrics["outcome.rmse"] + 1.0}}
    )
    with pytest.raises(ValueError, match="synthetic_holdout_evaluation_replay_mismatch"):
        SyntheticWorld.persist_evaluation(store, forged)
    forged_policy = run.model_copy(
        update={"evaluation_policy": {**run.evaluation_policy, "heldout_split": "validation"}}
    )
    with pytest.raises(ValueError, match="synthetic_holdout_evaluation_replay_mismatch"):
        SyntheticWorld.persist_evaluation(store, forged_policy)


def test_fitted_holdout_replays_training_model_and_binds_disjoint_test_readback(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    world = _world("synthetic.fitted-holdout", seed=331)
    training_ref = world.persist_sample(store, split="train")
    heldout_ref = world.persist_sample(store, split="test")
    training = world.sample(split="train")
    heldout = world.sample(split="test")
    assert set(training.columns["unit_id"]).isdisjoint(set(heldout.columns["unit_id"]))

    fitted_ref = world.fit_holdout_linear_model(
        store,
        training_sample_ref=training_ref,
        target_column="outcome",
        feature_columns=("feature_0", "feature_1", "treatment"),
    )
    model_manifest = store.get_manifest(fitted_ref)
    assert len(model_manifest.inputs) == 1
    assert model_manifest.inputs[0].role == "training_sample"
    run = world.evaluate_fitted_holdout(
        store,
        fitted_model_ref=fitted_ref,
        heldout_sample_ref=heldout_ref,
        group_by=("treatment",),
    )
    assert run.holdout_binding is not None
    assert run.holdout_binding.training_sample_ref == training_ref
    assert run.holdout_binding.fitted_model_ref == fitted_ref
    assert run.evaluation_policy["training_usage_status"] == "owner_recomputed_linear_fit"

    evaluation_ref = SyntheticWorld.persist_evaluation(store, run)
    evaluation_manifest = store.get_manifest(evaluation_ref)
    assert {edge.role for edge in evaluation_manifest.inputs} == {
        "training_sample",
        "heldout_sample",
        "fitted_model",
    }
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    assert SyntheticWorld.read_evaluation(fresh, evaluation_ref) == run

    with pytest.raises(ValueError, match="synthetic_holdout_fitted_model_test_source_mismatch"):
        world.evaluate_fitted_holdout(
            store,
            fitted_model_ref=fitted_ref,
            heldout_sample_ref=training_ref,
        )

    model_payload = load_core_json_artifact(store, fitted_ref)
    model_payload["coefficients"][0] += 1.0
    tampered_ref = store.put_json(
        model_payload,
        PutOptions(
            kind="foundry.agent_sim.synthetic_holdout_linear_model",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.foundry.agent_sim.SyntheticHoldoutLinearModel",
                version="1.0.0",
            ),
            inputs=model_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="synthetic_holdout_linear_model_replay_mismatch"):
        world.evaluate_fitted_holdout(
            store,
            fitted_model_ref=tampered_ref,
            heldout_sample_ref=heldout_ref,
        )


def test_synthetic_holdout_refuses_validation_split_as_final_test(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    world = _world("synthetic.split-boundary", seed=921)
    training_ref = world.persist_sample(store, split="train")
    validation_ref = world.persist_sample(store, split="validation")
    validation = world.sample(split="validation")
    with pytest.raises(ValueError, match="synthetic_holdout_scored_split_not_test"):
        world.evaluate_holdout(
            store,
            training_sample_ref=training_ref,
            heldout_sample_ref=validation_ref,
            predictions={"outcome": [0.0] * validation.row_count},
            actual_columns={"outcome": "outcome"},
        )


def test_synthetic_holdout_rejects_changed_sample_bytes_with_same_spec(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    world = _world("synthetic.changed-sample", seed=114)
    training_ref = world.persist_sample(store, split="train")
    heldout_ref = world.persist_sample(store, split="test")
    manifest = store.get_manifest(heldout_ref)
    payload = load_core_json_artifact(store, heldout_ref)
    payload["columns"]["outcome"][0] += 100.0
    changed_ref = store.put_json(
        payload,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=list(manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    with pytest.raises(ValueError, match="synthetic_world_sample_replay_mismatch"):
        world.evaluate_holdout(
            store,
            training_sample_ref=training_ref,
            heldout_sample_ref=changed_ref,
            predictions={"outcome": [0.0] * world.sample(split="test").row_count},
            actual_columns={"outcome": "outcome"},
        )
