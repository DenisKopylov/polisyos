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
        prediction_coordinates={"unit_id": heldout.columns["unit_id"]},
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
    coordinate_binding = run.evaluation_policy["prediction_coordinate_binding"]
    assert coordinate_binding["status"] == "consumer_asserted_row_identity"
    assert coordinate_binding["coordinate_columns"] == ["unit_id"]
    assert coordinate_binding["row_count"] == heldout.row_count
    assert coordinate_binding["coordinate_match"] == "recomputed"
    assert coordinate_binding["prediction_association"] == "consumer_asserted"
    assert run.diagnostics["outcome"]["denominator"] == heldout.row_count
    assert (
        sum(group["row_count"] for group in run.diagnostics["outcome"]["group_metrics"])
        == heldout.row_count
    )

    evaluation_ref = SyntheticWorld.persist_evaluation(store, run)
    manifest = store.get_manifest(evaluation_ref)
    assert {edge.role for edge in manifest.inputs} == {"training_sample", "heldout_sample"}
    positional_v2 = run.model_copy(
        update={
            "evaluation_policy": {
                key: value
                for key, value in run.evaluation_policy.items()
                if key != "prediction_coordinate_binding"
            }
        }
    )
    positional_v2_ref = SyntheticWorld.persist_evaluation(store, positional_v2)
    legacy_diagnostics = {
        **positional_v2.diagnostics,
        "outcome": {
            **positional_v2.diagnostics["outcome"],
            "group_metrics": [
                {
                    **group,
                    "metrics": {
                        name: value for name, value in group["metrics"].items() if name != "mae"
                    },
                }
                for group in positional_v2.diagnostics["outcome"]["group_metrics"]
            ],
        },
    }
    legacy_run = positional_v2.model_copy(
        update={
            "metric_set": "synthetic_holdout_diagnostic",
            "metrics": {
                name: value
                for name, value in positional_v2.metrics.items()
                if not name.endswith(".mae")
            },
            "diagnostics": legacy_diagnostics,
        }
    )
    legacy_ref = SyntheticWorld.persist_evaluation(store, legacy_run)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    assert SyntheticWorld.read_evaluation(fresh, evaluation_ref) == run
    assert SyntheticWorld.read_evaluation(fresh, positional_v2_ref) == positional_v2
    assert SyntheticWorld.read_evaluation(fresh, legacy_ref) == legacy_run
    requested_groups = tuple(sorted({int(value) for value in heldout.columns["treatment"]}))
    screen = SyntheticWorld.screen_holdout_group(
        fresh,
        evaluation_ref,
        group_column="treatment",
        group_values=requested_groups,
        interval_target="forecast.outcome_interval",
        max_overall_mae=10_000.0,
        max_group_mae=10_000.0,
        min_group_coverage=0.0,
    )
    assert screen.group_row_count == heldout.row_count
    assert screen.distinct_group_count == len(requested_groups)
    with pytest.raises(ValueError, match="synthetic_holdout_screen_incomplete_group"):
        SyntheticWorld.screen_holdout_group(
            fresh,
            evaluation_ref,
            group_column="treatment",
            group_values=(max(requested_groups) + 1,),
            interval_target="forecast.outcome_interval",
            max_overall_mae=10_000.0,
            max_group_mae=10_000.0,
            min_group_coverage=0.0,
        )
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
    missing_coordinate_hash = run.model_copy(
        update={
            "evaluation_policy": {
                **run.evaluation_policy,
                "prediction_coordinate_binding": {
                    key: value
                    for key, value in coordinate_binding.items()
                    if key != "sample_coordinate_hash"
                },
            }
        }
    )
    with pytest.raises(
        ValueError, match="synthetic_holdout_prediction_coordinates_binding_mismatch"
    ):
        SyntheticWorld.persist_evaluation(store, missing_coordinate_hash)
    forged_coordinates = run.model_copy(
        update={
            "evaluation_policy": {
                **run.evaluation_policy,
                "prediction_coordinate_binding": {
                    **coordinate_binding,
                    "sample_coordinate_hash": "sha256:" + "0" * 64,
                },
            }
        }
    )
    with pytest.raises(
        ValueError, match="synthetic_holdout_prediction_coordinates_binding_mismatch"
    ):
        SyntheticWorld.persist_evaluation(store, forged_coordinates)


@pytest.mark.parametrize(
    ("coordinate_case", "reason"),
    [
        ("missing_row", "synthetic_holdout_prediction_coordinates_denominator_mismatch"),
        ("same_count_missing_row", "synthetic_holdout_prediction_coordinates_mismatch"),
        ("swapped_rows", "synthetic_holdout_prediction_coordinates_mismatch"),
        ("different_split", "synthetic_holdout_prediction_coordinates_mismatch"),
        ("group_only", "synthetic_holdout_prediction_coordinates_not_row_identity"),
    ],
)
def test_synthetic_holdout_rejects_unmatched_prediction_row_coordinates(
    tmp_path: Path, coordinate_case: str, reason: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    world = _world("synthetic.coordinate-binding", seed=813)
    training_ref = world.persist_sample(store, split="train")
    heldout_ref = world.persist_sample(store, split="test")
    training = world.sample(split="train")
    heldout = world.sample(split="test")
    heldout_ids = list(heldout.columns["unit_id"])
    assert heldout.row_count > 1
    assert training.row_count >= heldout.row_count
    assert set(training.columns["unit_id"]).isdisjoint(set(heldout_ids))

    if coordinate_case == "missing_row":
        coordinates = {"unit_id": heldout_ids[:-1]}
    elif coordinate_case == "same_count_missing_row":
        coordinates = {"unit_id": [training.columns["unit_id"][0], *heldout_ids[1:]]}
    elif coordinate_case == "swapped_rows":
        swapped = heldout_ids.copy()
        swapped[0], swapped[1] = swapped[1], swapped[0]
        coordinates = {"unit_id": swapped}
    elif coordinate_case == "different_split":
        coordinates = {"unit_id": training.columns["unit_id"][: heldout.row_count]}
    else:
        coordinates = {"treatment": heldout.columns["treatment"]}

    with pytest.raises(ValueError, match=reason):
        world.evaluate_holdout(
            store,
            training_sample_ref=training_ref,
            heldout_sample_ref=heldout_ref,
            predictions={"outcome": [0.0] * heldout.row_count},
            actual_columns={"outcome": "outcome"},
            group_by=("treatment",),
            prediction_coordinates=coordinates,
        )


def test_synthetic_holdout_keeps_positional_diagnostic_explicit_and_readable(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    world = _world("synthetic.positional-holdout", seed=814)
    training_ref = world.persist_sample(store, split="train")
    heldout_ref = world.persist_sample(store, split="test")
    heldout = world.sample(split="test")
    run = world.evaluate_holdout(
        store,
        training_sample_ref=training_ref,
        heldout_sample_ref=heldout_ref,
        predictions={"outcome": [0.0] * heldout.row_count},
        actual_columns={"outcome": "outcome"},
    )

    assert run.evaluation_policy["prediction_coordinate_binding"] == {
        "status": "positional_consumer_asserted"
    }
    ref = SyntheticWorld.persist_evaluation(store, run)
    fresh = FileSystemCAS.open_existing_read_only(store.root)
    assert SyntheticWorld.read_evaluation(fresh, ref) == run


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
