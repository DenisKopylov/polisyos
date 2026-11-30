from __future__ import annotations

from math import fsum
from typing import TYPE_CHECKING

import pytest

from polisyos.berl.adapters.protocol import AdapterUnavailableError, ExplanationContext
from polisyos.berl.adapters.shap_kernel import KernelSHAPAdapter
from tests._helpers.mirror_contracts import assert_source_stem_has_static_contract

if TYPE_CHECKING:
    from collections.abc import Mapping


def _context(
    *,
    feature_dependence_policy: str = "conditional_observational",
) -> ExplanationContext:
    return ExplanationContext(
        feature_names=("x1", "x2"),
        output_scale="logit",
        perturbation_distribution="conditional_empirical_local",
        feature_dependence_policy=feature_dependence_policy,
    )


def test_kernel_shap_exact_enumeration_matches_linear_model() -> None:
    assert_source_stem_has_static_contract("berl", "shap_kernel")
    adapter = KernelSHAPAdapter()
    context = ExplanationContext(
        feature_names=("x1", "x2"),
        output_scale="logit",
        perturbation_distribution="marginal_interventional",
        feature_dependence_policy="marginal_interventional",
        params={"background_rows": [{"x1": 0.0, "x2": 0.0}]},
    )

    explanation = adapter.explain(
        lambda features: (2.0 * features["x1"]) + (3.0 * features["x2"]),
        {"x1": 1.0, "x2": 2.0},
        context,
    )

    assert explanation.attributions == {"x1": pytest.approx(2.0), "x2": pytest.approx(6.0)}
    assert adapter.reconstruct_delta(explanation, {"x1": 0.5, "x2": 1.0}) == pytest.approx(4.0)


def test_kernel_shap_baseline_averages_model_scores_after_evaluation() -> None:
    background = (
        {"x1": 0.0, "x2": 0.0},
        {"x1": 2.0, "x2": 0.0},
        {"x1": 0.0, "x2": 1.0},
    )
    explained = {"x1": 1.0, "x2": 1.0}
    context = ExplanationContext(
        feature_names=("x1", "x2"),
        output_scale="score",
        perturbation_distribution="marginal_interventional",
        feature_dependence_policy="marginal_interventional",
        params={"background_rows": background},
    )

    def score(row: Mapping[str, float]) -> float:
        return 1.0 + row["x1"] ** 2 + 2.0 * row["x2"]

    scored_rows: list[dict[str, float]] = []

    def model(row: Mapping[str, float]) -> float:
        scored_rows.append(dict(row))
        return score(row)

    explanation = KernelSHAPAdapter().explain(model, explained, context)
    baseline = explanation.prediction_baseline
    assert baseline is not None
    independent_baseline = fsum(score(row) for row in background) / len(background)
    mean_row = {
        feature: fsum(row[feature] for row in background) / len(background)
        for feature in context.feature_names
    }
    assert baseline == independent_baseline == 3.0
    assert baseline != pytest.approx(score(mean_row))
    assert baseline + fsum(explanation.attributions.values()) == pytest.approx(score(explained))
    assert len(scored_rows) == len(background) * 2 ** len(context.feature_names)


def test_kernel_shap_preserves_zero_model_calls_without_features() -> None:
    context = ExplanationContext(
        feature_names=(),
        output_scale="score",
        perturbation_distribution="marginal_interventional",
        feature_dependence_policy="marginal_interventional",
        params={"background_rows": ({}, {})},
    )
    scored_rows: list[dict[str, float]] = []

    def score(row: Mapping[str, float]) -> float:
        scored_rows.append(dict(row))
        return 4.0

    explanation = KernelSHAPAdapter().explain(score, {}, context)
    assert scored_rows == []
    assert explanation.attributions == {}
    assert explanation.prediction_baseline is None


@pytest.mark.parametrize(
    ("method_id", "feature_dependence_policy"),
    [
        ("kernel_shap", "conditional_observational"),
        ("kernel_shap_conditional", "marginal_interventional"),
    ],
)
def test_kernel_shap_direct_call_refuses_unverified_conditional_route(
    method_id: str,
    feature_dependence_policy: str,
) -> None:
    model_calls: list[dict[str, float]] = []

    def model(features: dict[str, float]) -> float:
        model_calls.append(dict(features))
        return features["x1"]

    with pytest.raises(AdapterUnavailableError, match="verified conditional law"):
        KernelSHAPAdapter(method_id=method_id).explain(
            model,
            {"x1": 1.0, "x2": 1.0},
            _context(feature_dependence_policy=feature_dependence_policy),
        )

    assert model_calls == []
