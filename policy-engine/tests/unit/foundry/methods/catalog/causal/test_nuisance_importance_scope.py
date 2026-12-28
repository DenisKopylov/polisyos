"""Check configured sampling and failure propagation in the two tau estimators."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from polisyos.foundry.methods.catalog.causal import advanced_designs, nuisance_layer


class _Regressor:
    def fit(self, x: np.ndarray, y: np.ndarray, **kwargs: Any) -> None:
        return None

    def predict(self, x: np.ndarray) -> np.ndarray:
        return 0.3 + x[:, 0]


@pytest.mark.parametrize(
    "estimator", [advanced_designs.DRLearnerEstimator, advanced_designs.RLearnerEstimator]
)
def test_configured_nuisance_scope_reaches_real_estimator_result(
    monkeypatch: pytest.MonkeyPatch, estimator: Any
) -> None:
    n = 24
    x = np.linspace(-1.0, 1.0, n)[:, None]
    treatment = np.arange(n) % 2
    outcome = 1 + x[:, 0] + 0.4 * treatment
    nuisance = SimpleNamespace(
        propensity=np.full(n, 0.5),
        mu1=np.zeros(n),
        mu0=np.zeros(n),
        trim_mask=np.ones(n, dtype=bool),
        diagnostics=lambda: {"fixture": "controlled"},
        aipw_scores=lambda y, t: np.asarray(y) + 0.1 * np.asarray(t),
    )
    monkeypatch.setattr(advanced_designs, "_resolve_nuisance_outputs", lambda *a, **k: nuisance)
    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: [_Regressor()])
    result = estimator.pure_step(
        {"X": x, "treatment": treatment, "outcome": outcome},
        {
            "feature_importance_rows": 7,
            "feature_importance_repeats": 2,
            "random_seed": 8,
            "n_repeats": 1,
            "bootstrap_draws": 40,
        },
    )["result"]
    assert {
        parameter.name
        for parameter in estimator.signature.parameters
        if parameter.is_static
        and parameter.name in {"feature_importance_rows", "feature_importance_repeats"}
    } == {"feature_importance_rows", "feature_importance_repeats"}
    assert not result.get("failed", False)
    scope = result["feature_importance_evaluation"]
    assert scope["coverage"] == "recorded"
    assert scope["method"] == "permutation"
    assert scope["rankings_available"] == bool(result["feature_importances"])
    assert len(scope["model_runs"]) == 1
    assert scope["model_runs"][0]["input_rows"] == n
    assert scope["model_runs"][0]["population_rows"] == n
    assert scope["model_runs"][0]["eligible_rows"] == n
    assert scope["model_runs"][0]["eligibility"] == (
        "positive_weight" if estimator is advanced_designs.RLearnerEstimator else "all_rows"
    )
    assert scope["model_runs"][0]["selected_rows"] == 7
    assert scope["model_runs"][0]["evaluated_rows"] == 7
    assert scope["model_runs"][0]["limitation"] == "sample_may_omit_rare_subgroups"
    assert scope["model_runs"][0]["completed_repeats_per_feature"] == [2]
    assert result["nuisance_config"]["feature_importance_rows"] == 7


def test_failed_permutation_does_not_switch_to_model_coefficients() -> None:
    class FailAfterBaseline:
        feature_importances_ = np.array([1.0])
        calls = 0

        def predict(self, x: np.ndarray) -> np.ndarray:
            self.calls += 1
            if self.calls > 1:
                raise ValueError("permutations unavailable")
            return x[:, 0]

    x = np.arange(12.0)[:, None]
    result, scope = nuisance_layer._extract_feature_importances(
        FailAfterBaseline(), 1, X=x, y=x[:, 0], mode="permutation", max_rows=5
    )
    assert result is None
    assert scope["status"] == "incomplete"
    assert scope["completed_repeats_per_feature"] == [0]


def test_missing_model_predictions_cannot_become_a_zero_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken:
        def fit(self, x: np.ndarray, y: np.ndarray, **kwargs: Any) -> None:
            raise ValueError("backend failed")

    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: [Broken()])
    config = nuisance_layer.build_nuisance_config({"n_repeats": 1})
    with pytest.raises(ValueError, match="tau_model_repeat_has_no_valid_predictions"):
        nuisance_layer.fit_dr_tau_model(np.ones((8, 1)), np.ones(8), config)


@pytest.mark.parametrize(
    "estimator", [advanced_designs.DRLearnerEstimator, advanced_designs.RLearnerEstimator]
)
def test_failed_tau_models_reach_their_real_consumer_as_refusal(
    monkeypatch: pytest.MonkeyPatch, estimator: Any
) -> None:
    class Broken:
        def fit(self, x: np.ndarray, y: np.ndarray, **kwargs: Any) -> None:
            raise ValueError("model unavailable")

    n = 24
    nuisance = SimpleNamespace(
        propensity=np.full(n, 0.5),
        mu1=np.zeros(n),
        mu0=np.zeros(n),
        trim_mask=np.ones(n, dtype=bool),
        diagnostics=lambda: {},
        aipw_scores=lambda y, t: np.asarray(y) + 0.1 * np.asarray(t),
    )
    monkeypatch.setattr(advanced_designs, "_resolve_nuisance_outputs", lambda *a, **k: nuisance)
    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: [Broken()])
    state = {
        "X": np.linspace(-1.0, 1.0, n)[:, None],
        "treatment": np.arange(n) % 2,
        "outcome": np.linspace(1.0, 2.0, n),
    }
    if estimator is advanced_designs.DRLearnerEstimator:
        result = estimator.pure_step(state, {"n_repeats": 1})["result"]
        assert result["failed"] is True
        assert "tau_model_repeat_has_no_valid_predictions" in result["fail_reason"]
    else:
        with pytest.raises(ValueError, match="tau_model_repeat_has_no_valid_predictions"):
            estimator.pure_step(state, {"n_repeats": 1})


def test_zero_signal_model_contributes_zero_to_the_ensemble_mean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RankedRegressor(_Regressor):
        def __init__(self, rank: list[float] | None) -> None:
            self.rank = rank

    models = iter(
        [
            [RankedRegressor([1.0, 0.0]), RankedRegressor(None)],
            [RankedRegressor([0.0, 1.0]), RankedRegressor([0.0, 1.0])],
        ]
    )
    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: next(models))

    def importance(model: RankedRegressor, *args: Any, **kwargs: Any) -> tuple[Any, dict[str, str]]:
        if model.rank is None:
            return None, {"status": "no_signal"}
        return np.asarray(model.rank), {"status": "complete"}

    monkeypatch.setattr(nuisance_layer, "_extract_feature_importances", importance)
    config = nuisance_layer.build_nuisance_config({"n_repeats": 2})
    result = nuisance_layer.fit_dr_tau_model(np.ones((8, 2)), np.ones(8), config)
    np.testing.assert_allclose(result.feature_importances, [1 / 3, 2 / 3])


def test_zero_sample_weights_do_not_silently_become_unweighted() -> None:
    x = np.arange(12.0)[:, None]
    result, scope = nuisance_layer._permutation_feature_importances(
        _Regressor(), x, x[:, 0], sample_weight=np.zeros(12), seed=0, max_rows=5
    )
    assert result is None
    assert scope["status"] == "invalid_sample_weights"


def test_weighted_sampling_selects_before_copying_and_preserves_prior_estimate() -> None:
    class RecordingRegressor(_Regressor):
        def __init__(self) -> None:
            self.inputs: list[np.ndarray] = []

        def predict(self, x: np.ndarray) -> np.ndarray:
            self.inputs.append(x.copy())
            return super().predict(x)

    x = np.arange(120.0).reshape(40, 3)
    target = x[:, 0] + 0.5
    weights = (np.arange(40) % 3 != 0).astype(float)
    eligible = weights > 0
    original = RecordingRegressor()
    selected = RecordingRegressor()
    reference, reference_scope = nuisance_layer._permutation_feature_importances(
        original,
        x[eligible],
        target[eligible],
        sample_weight=weights[eligible],
        seed=23,
        max_rows=5,
        repeats=2,
    )
    result, scope = nuisance_layer._permutation_feature_importances(
        selected,
        x,
        target,
        sample_weight=weights,
        eligibility_mask=eligible,
        seed=23,
        max_rows=5,
        repeats=2,
    )
    np.testing.assert_allclose(selected.inputs[0], original.inputs[0])
    np.testing.assert_allclose(result, reference)
    assert scope["input_rows"] == int(eligible.sum())
    assert scope["selected_rows"] == reference_scope["selected_rows"] == 5
    assert (
        scope["completed_repeats_per_feature"] == reference_scope["completed_repeats_per_feature"]
    )


def test_weighted_estimator_passes_original_population_to_importance_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, Any] = {}
    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: [_Regressor()])

    def capture(model: Any, *args: Any, **kwargs: Any) -> tuple[None, dict[str, str]]:
        observed.update(kwargs)
        return None, {"status": "no_signal"}

    monkeypatch.setattr(nuisance_layer, "_extract_feature_importances", capture)
    x = np.arange(80.0).reshape(40, 2)
    residual = np.where(np.arange(40) % 3, 0.5, 0.0)
    config = nuisance_layer.build_nuisance_config(
        {"n_repeats": 1, "feature_importance_mode": "permutation", "feature_importance_rows": 5}
    )
    result = nuisance_layer.fit_r_tau_model(x, np.ones(40), residual, config)
    assert np.shares_memory(observed["X"], x)
    np.testing.assert_array_equal(observed["eligibility_mask"], residual != 0)
    assert result.feature_importance_evaluations[0]["eligible_rows"] == int((residual != 0).sum())


def test_nuisance_sample_can_omit_rare_signal_without_claiming_full_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    n = 30
    # DR derives this sampling seed from random_seed + 101 for its first model.
    selected = np.random.default_rng(101).choice(n, size=4, replace=False)
    rare = next(index for index in range(n) if index not in selected)
    x = np.zeros((n, 1))
    x[rare, 0] = 10.0
    target = x[:, 0].copy()
    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: [_Regressor()])
    sampled_config = nuisance_layer.build_nuisance_config(
        {
            "n_repeats": 1,
            "random_seed": 0,
            "feature_importance_mode": "permutation",
            "feature_importance_rows": 4,
            "feature_importance_repeats": 3,
        }
    )
    full_config = nuisance_layer.build_nuisance_config(
        {
            "n_repeats": 1,
            "random_seed": 0,
            "feature_importance_mode": "permutation",
            "feature_importance_rows": None,
            "feature_importance_repeats": 3,
        }
    )
    sampled = nuisance_layer.fit_dr_tau_model(x, target, sampled_config)
    full = nuisance_layer.fit_dr_tau_model(x, target, full_config)
    assert sampled.feature_importances is None
    assert sampled.feature_importance_evaluations[0]["status"] == "no_signal"
    assert (
        sampled.feature_importance_evaluations[0]["limitation"] == "sample_may_omit_rare_subgroups"
    )
    np.testing.assert_allclose(full.feature_importances, [1.0])
    assert full.feature_importance_evaluations[0]["sampling"] == "all_rows"


def test_r_learner_with_no_positive_residual_weight_refuses_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nuisance_layer, "make_tau_backends", lambda *a, **k: [_Regressor()])
    config = nuisance_layer.build_nuisance_config({"n_repeats": 1})
    with pytest.raises(ValueError, match="tau_model_no_positive_weights"):
        nuisance_layer.fit_r_tau_model(np.ones((8, 1)), np.ones(8), np.zeros(8), config)


def test_nuisance_importance_limit_is_validated_and_can_be_unbounded() -> None:
    with pytest.raises(ValueError, match="feature_importance_rows"):
        nuisance_layer.build_nuisance_config({"feature_importance_rows": 0})
    config = nuisance_layer.build_nuisance_config({"feature_importance_rows": None})
    assert config.feature_importance_rows is None
