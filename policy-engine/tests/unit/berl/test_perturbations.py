from __future__ import annotations

from collections.abc import Mapping
from typing import cast

import pytest

from polisyos.berl.adapters.protocol import RawExplanation
from polisyos.berl.adapters.shap_kernel import KernelSHAPAdapter
from polisyos.berl.metrics.infidelity import model_output_delta
from polisyos.berl.perturbations import (
    FeatureConstraint,
    PerturbedPoint,
    build_heldout_records,
    perturbation_support_rates,
    sample_coordinatewise_uniform_perturbations,
)


@pytest.mark.parametrize(
    ("lower", "upper"),
    [
        pytest.param(float("nan"), 1.0, id="nan-lower-bound"),
        pytest.param(0.0, float("inf"), id="infinite-upper-bound"),
        pytest.param(2.0, 1.0, id="reversed-bounds"),
        pytest.param("not-numeric", 1.0, id="non-numeric-bound"),
    ],
)
def test_feature_constraint_rejects_invalid_bounds(lower: object, upper: object) -> None:
    with pytest.raises(ValueError, match=r"finite|lower must not exceed upper"):
        FeatureConstraint(lower=cast("float", lower), upper=cast("float", upper))


def test_feature_constraint_keeps_closed_finite_interval_and_rejects_non_finite_values() -> None:
    constraint = FeatureConstraint(lower=0.0, upper=1.0)

    assert constraint.contains(0.0)
    assert constraint.contains(1.0)
    assert not constraint.contains(-0.1)
    assert not constraint.contains(1.1)
    assert not constraint.contains(float("nan"))
    assert not constraint.contains(float("inf"))
    assert not constraint.contains(float("-inf"))


def test_constraint_refusals_reach_heldout_support_summary() -> None:
    points = sample_coordinatewise_uniform_perturbations(
        x={"x": 0.0},
        feature_names=("x",),
        n=4,
        radius=0.5,
        random_seed=7,
        constraints={"x": FeatureConstraint(lower=2.0, upper=3.0)},
    )

    assert all(point.constraint_violation for point in points)
    assert perturbation_support_rates(points) == (1.0, 1.0)


def test_heldout_records_share_finite_output_delta_and_preserve_evaluation_count() -> None:
    calls: list[dict[str, float]] = []

    def model(features: Mapping[str, float]) -> float:
        calls.append(dict(features))
        return features["x"]

    records = build_heldout_records(
        model=model,
        x={"x": 2.0},
        explanation=RawExplanation(method_id="kernel_shap", attributions={"x": 0.5}),
        adapter=KernelSHAPAdapter(),
        perturbations=(
            PerturbedPoint(
                features={"x": 1.25},
                deltas={"x": -0.75},
                weight=0.5,
            ),
        ),
    )

    assert calls == [{"x": 2.0}, {"x": 1.25}]
    assert records[0].actual_delta == model_output_delta(
        original_output=2.0,
        perturbed_output=1.25,
    )
    assert records[0].actual_delta == pytest.approx(0.75)
    assert records[0].reconstructed_delta == pytest.approx(-0.375)
    assert records[0].weight == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("bad_at", "bad_value"),
    [
        pytest.param("original", float("nan"), id="nan-original-output"),
        pytest.param("original", float("inf"), id="infinite-original-output"),
        pytest.param("original", float("-inf"), id="negative-infinite-original-output"),
        pytest.param("perturbed", float("nan"), id="nan-perturbed-output"),
        pytest.param("perturbed", float("inf"), id="infinite-perturbed-output"),
        pytest.param("perturbed", float("-inf"), id="negative-infinite-perturbed-output"),
    ],
)
def test_heldout_records_reject_non_finite_outputs_with_shared_delta_error(
    bad_at: str,
    bad_value: float,
) -> None:
    original_value = bad_value if bad_at == "original" else 2.0
    perturbed_value = bad_value if bad_at == "perturbed" else 1.25

    def model(features: Mapping[str, float]) -> float:
        if bad_at == "original" and features["x"] == 2.0:
            return bad_value
        if bad_at == "perturbed" and features["x"] == 1.25:
            return bad_value
        return features["x"]

    with pytest.raises(ValueError) as direct_error:
        model_output_delta(
            original_output=original_value,
            perturbed_output=perturbed_value,
        )

    with pytest.raises(ValueError) as heldout_error:
        build_heldout_records(
            model=model,
            x={"x": 2.0},
            explanation=RawExplanation(method_id="kernel_shap", attributions={"x": 0.5}),
            adapter=KernelSHAPAdapter(),
            perturbations=(
                PerturbedPoint(
                    features={"x": 1.25},
                    deltas={"x": -0.75},
                ),
            ),
        )

    assert str(heldout_error.value) == str(direct_error.value)
