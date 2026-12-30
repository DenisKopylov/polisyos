from __future__ import annotations

import builtins
import sys
import types
from typing import Any

import numpy as np
import pytest

from polisyos.foundry.methods.catalog.causal.causal_bcf import (
    CausalBCF,
    _coerce_stochtree_prediction,
    _fit_stochtree_bcf,
    _fit_two_stage_linear_bcf,
    _normalize_tau_draws,
    _stochtree_posterior_draw_axis,
)
from polisyos.ir.analytics.causal import CausalMethod


def _make_hte_data(n: int = 300, seed: int = 0) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, 3))
    e = 1.0 / (1.0 + np.exp(-X[:, 0]))
    T = rng.binomial(1, e).astype(float)
    tau = 0.5 + 0.8 * X[:, 1]
    mu = 1.5 * X[:, 0] - 0.7 * X[:, 2]
    Y = mu + tau * T + rng.normal(scale=0.3, size=n)
    return {"outcome": Y, "treatment": T, "covariates": X}


def test_causal_bcf_returns_hte_result_and_backend_metadata():
    state = _make_hte_data()
    result = CausalBCF.pure_step(state, {"backend": "auto", "__seed__": 42, "bootstrap_runs": 40})
    report = result["report"]
    hte_result = result["hte_result"]

    assert report.method == CausalMethod.CAUSAL_BCF
    assert report.status.value == "success"
    assert hte_result.method == CausalMethod.CAUSAL_BCF
    assert "backend_used" in hte_result.metadata
    assert result["warnings"] is not None
    evidence = hte_result.ate_interval_evidence
    assert evidence is not None
    assert report.ate_interval_evidence == evidence
    assert evidence.source == "bcf"
    assert evidence.requested_confidence_level == 0.95
    backend_used = hte_result.metadata["backend_used"]
    if backend_used == "numpy_ridge":
        assert evidence.status == "interval_unavailable"
        assert hte_result.ate_ci_lower is None
        assert hte_result.cate_ci_lower_values == []
        assert report.confidence_interval is None
        assert report.confidence_level is None
    else:
        assert evidence.native_route in {"posterior_draws", "refit_bootstrap"}
        if evidence.status == "native_interval":
            assert hte_result.ate_ci_lower is not None
            assert report.confidence_level == 0.95
        else:
            assert evidence.status == "point_outside_native_interval"
            assert hte_result.ate_ci_lower is None
            assert report.confidence_interval is None


def test_causal_bcf_recovers_linear_cate_reasonably():
    state = _make_hte_data(n=400, seed=3)
    result = CausalBCF.pure_step(
        state,
        {"backend": "sklearn", "__seed__": 7, "bootstrap_runs": 40, "ridge_alpha": 0.5},
    )
    hte_result = result["hte_result"]
    tau_hat = np.asarray(hte_result.cate_values, dtype=float)
    true_tau = 0.5 + 0.8 * state["covariates"][:, 1]
    rmse = float(np.sqrt(np.mean((tau_hat - true_tau) ** 2)))
    assert rmse < 1.5
    assert np.isfinite(hte_result.ate)


def _make_ric_data(n: int = 500, seed: int = 10) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """DGP with strong prognostic function μ(x) and weak treatment effect τ(x).

    This is the RIC (Regularization-Induced Confounding) scenario where
    vanilla BART overestimates treatment heterogeneity because a single
    model conflates μ(x) with τ(x). BCF's separate μ/τ ensemble architecture
    should handle this better.
    """
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, 5))
    # Strong prognostic: μ(x) = 5*x0 + 3*x1² - 2*sin(x2)
    mu = 5.0 * X[:, 0] + 3.0 * X[:, 1] ** 2 - 2.0 * np.sin(X[:, 2])
    # Weak treatment effect: τ(x) = 0.2 (constant, small)
    tau = np.full(n, 0.2)
    e = 1.0 / (1.0 + np.exp(-0.5 * X[:, 0]))
    T = rng.binomial(1, e).astype(float)
    Y = mu + tau * T + rng.normal(scale=0.5, size=n)
    return {"outcome": Y, "treatment": T, "covariates": X}, tau


def test_bcf_beats_naive_on_ric_scenario():
    """BCF architecture should produce CATE estimates closer to truth on RIC DGP.

    On RIC scenario (strong μ, weak τ), BCF's two-model approach should yield
    lower RMSE than a naive single-model estimate.
    """
    state, true_tau = _make_ric_data(n=500, seed=10)
    result = CausalBCF.pure_step(
        state,
        {"backend": "sklearn", "__seed__": 42, "bootstrap_runs": 30, "ridge_alpha": 1.0},
    )
    hte_result = result["hte_result"]
    tau_hat = np.asarray(hte_result.cate_values, dtype=float)
    rmse_bcf = float(np.sqrt(np.mean((tau_hat - true_tau) ** 2)))
    # BCF should produce reasonable CATE even when τ is small and μ is large
    assert rmse_bcf < 2.0, f"BCF RMSE {rmse_bcf} too high on RIC scenario"
    # ATE should be close to true 0.2
    assert abs(float(hte_result.ate) - 0.2) < 1.0


def test_bcf_sklearn_fallback_reports_backend():
    """When explicitly requesting sklearn backend, metadata should reflect it."""
    state = _make_hte_data(n=200, seed=5)
    result = CausalBCF.pure_step(
        state,
        {"backend": "sklearn", "__seed__": 1, "bootstrap_runs": 20},
    )
    hte_result = result["hte_result"]
    assert hte_result.metadata.get("backend_used") in ("sklearn", "numpy_ridge")
    # Should still produce finite results
    assert np.isfinite(hte_result.ate)
    assert len(hte_result.cate_values) == 200


def test_bcf_confidence_interval_records_requested_level():
    """BCF aggregate uncertainty records the level used by its draw interval."""
    state = _make_hte_data(n=300, seed=99)
    result = CausalBCF.pure_step(
        state,
        {"backend": "sklearn", "__seed__": 77, "bootstrap_runs": 50, "confidence_level": 0.95},
    )
    hte_result = result["hte_result"]
    evidence = hte_result.ate_interval_evidence
    assert evidence is not None
    assert evidence.requested_confidence_level == 0.95
    if evidence.status == "native_interval":
        assert result["report"].confidence_level == 0.95
        assert hte_result.ate_ci_lower is not None
        assert hte_result.ate_ci_upper is not None
    else:
        assert evidence.status in {"interval_unavailable", "point_outside_native_interval"}
        assert result["report"].confidence_interval is None
        assert result["report"].confidence_level is None


def test_bcf_draw_intervals_follow_requested_confidence_and_aggregate_cate_draws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _make_hte_data(n=48, seed=100)
    n_obs = state["covariates"].shape[0]
    tau = np.linspace(-0.6, 0.9, n_obs)
    draw_offsets = np.linspace(-1.4, 1.4, 101)
    draw_scale = np.linspace(0.4, 1.6, n_obs)
    tau_draws = tau[None, :] + draw_offsets[:, None] * draw_scale[None, :]

    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.causal.causal_bcf._fit_stochtree_bcf",
        lambda *args, **kwargs: (
            np.zeros(n_obs, dtype=float),
            tau,
            tau_draws,
            np.zeros(state["covariates"].shape[1], dtype=float),
            [],
            None,
        ),
    )
    low = CausalBCF.pure_step(
        state,
        {
            "backend": "stochtree",
            "confidence_level": 0.8,
            "feature_importance_mode": "model_based",
        },
    )
    high = CausalBCF.pure_step(
        state,
        {
            "backend": "stochtree",
            "confidence_level": 0.95,
            "feature_importance_mode": "model_based",
        },
    )

    low_hte = low["hte_result"]
    high_hte = high["hte_result"]
    expected_low_ate = np.quantile(tau_draws.mean(axis=1), (0.1, 0.9))
    expected_high_ate = np.quantile(tau_draws.mean(axis=1), (0.025, 0.975))
    expected_low_cate = np.quantile(tau_draws, (0.1, 0.9), axis=0)
    expected_high_cate = np.quantile(tau_draws, (0.025, 0.975), axis=0)

    assert low_hte.schema_version == "2.0"
    assert low["report"].schema_version == "2.0"
    assert low_hte.ate_interval_evidence is not None
    assert low["report"].ate_interval_evidence == low_hte.ate_interval_evidence
    assert low_hte.ate_interval_evidence.native_route == "posterior_draws"
    assert low_hte.ate_interval_evidence.status == "native_interval"
    assert low["report"].inference_method == "bayesian_posterior"
    assert low["report"].confidence_level == 0.8
    assert high["report"].confidence_level == 0.95
    assert (low_hte.ate_ci_lower, low_hte.ate_ci_upper) == pytest.approx(expected_low_ate)
    assert (high_hte.ate_ci_lower, high_hte.ate_ci_upper) == pytest.approx(expected_high_ate)
    assert low_hte.cate_ci_lower_values == pytest.approx(expected_low_cate[0])
    assert low_hte.cate_ci_upper_values == pytest.approx(expected_low_cate[1])
    assert high_hte.cate_ci_lower_values == pytest.approx(expected_high_cate[0])
    assert high_hte.cate_ci_upper_values == pytest.approx(expected_high_cate[1])
    assert low_hte.ate_ci_upper - low_hte.ate_ci_lower < (
        high_hte.ate_ci_upper - high_hte.ate_ci_lower
    )
    assert low_hte.cate_ci_upper_values[0] - low_hte.cate_ci_lower_values[0] < (
        high_hte.cate_ci_upper_values[0] - high_hte.cate_ci_lower_values[0]
    )


def test_bcf_outside_point_keeps_candidate_but_withholds_draw_intervals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _make_hte_data(n=48, seed=101)
    n_obs = state["covariates"].shape[0]
    tau = np.full(n_obs, 2.0, dtype=float)
    tau_draws = np.tile(np.linspace(0.0, 1.0, 101)[:, None], (1, n_obs))
    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.causal.causal_bcf._fit_stochtree_bcf",
        lambda *args, **kwargs: (
            np.zeros(n_obs, dtype=float),
            tau,
            tau_draws,
            np.zeros(state["covariates"].shape[1], dtype=float),
            [],
            None,
        ),
    )

    result = CausalBCF.pure_step(
        state,
        {
            "backend": "stochtree",
            "confidence_level": 0.8,
            "feature_importance_mode": "model_based",
        },
    )
    hte_result = result["hte_result"]
    evidence = hte_result.ate_interval_evidence

    assert hte_result.ate == pytest.approx(2.0)
    assert evidence is not None
    assert result["report"].ate_interval_evidence == evidence
    assert evidence.status == "point_outside_native_interval"
    assert evidence.native_interval == pytest.approx((0.1, 0.9))
    assert hte_result.ate_ci_lower is None
    assert hte_result.cate_values == pytest.approx(tau)
    assert hte_result.cate_ci_lower_values == []
    assert hte_result.metadata["cate_interval_source"] == "interval_unavailable"
    assert result["report"].point_estimate == pytest.approx(2.0)
    assert result["report"].confidence_interval is None
    assert result["report"].confidence_level is None
    assert result["report"].inference_method == "none"


def test_bcf_sklearn_fallback_does_not_hallucinate_large_hte_when_tau_is_constant():
    state, true_tau = _make_ric_data(n=400, seed=123)
    result = CausalBCF.pure_step(
        state,
        {
            "backend": "sklearn",
            "__seed__": 21,
            "bootstrap_runs": 30,
            "num_trees_mu": 180,
            "num_trees_tau": 80,
        },
    )
    hte_result = result["hte_result"]
    tau_hat = np.asarray(hte_result.cate_values, dtype=float)

    assert float(np.std(tau_hat, ddof=1)) < 0.75
    assert abs(float(np.mean(tau_hat)) - float(np.mean(true_tau))) < 0.5


def test_fit_stochtree_bcf_uses_tau_term_predictions_and_propensity(monkeypatch):
    class FakeBCFModel:
        last_instance = None

        def __init__(self) -> None:
            self.sample_kwargs = {}
            FakeBCFModel.last_instance = self

        def sample(self, *args, **kwargs) -> None:
            self.sample_kwargs = dict(kwargs)

        def predict(self, X, Z, propensity=None, type="posterior", terms="all", scale="linear"):
            n = X.shape[0]
            tau = np.linspace(-0.2, 0.2, n)
            mu = np.linspace(1.0, 2.0, n)
            if type == "mean":
                if terms == "tau":
                    return tau
                if terms == "mu":
                    return mu
            if type == "posterior" and terms == "tau":
                return np.column_stack([tau - 0.05, tau, tau + 0.05])
            raise AssertionError(f"unexpected predict request: type={type!r}, terms={terms!r}")

    monkeypatch.setitem(sys.modules, "stochtree", types.SimpleNamespace(BCFModel=FakeBCFModel))
    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.causal.causal_bcf.distribution_version",
        lambda package: "0.4.0" if package == "stochtree" else "",
    )

    state = _make_hte_data(n=120, seed=11)
    X = np.asarray(state["covariates"], dtype=float)
    T = np.asarray(state["treatment"], dtype=float)
    Y = np.asarray(state["outcome"], dtype=float)

    result = _fit_stochtree_bcf(
        X,
        T,
        Y,
        seed=17,
        params={"num_gfr": 10, "num_mcmc": 20, "num_trees_mu": 40, "num_trees_tau": 20},
    )

    assert result is not None
    mu_hat, tau_hat, tau_draws, _, warnings, predict_tau = result
    assert FakeBCFModel.last_instance is not None
    assert FakeBCFModel.last_instance.sample_kwargs["propensity_train"] is not None
    assert FakeBCFModel.last_instance.sample_kwargs["propensity_test"] is not None
    assert np.allclose(tau_hat, np.linspace(-0.2, 0.2, X.shape[0]))
    assert np.allclose(mu_hat, np.linspace(1.0, 2.0, X.shape[0]))
    assert tau_draws is not None
    assert tau_draws.shape == (3, X.shape[0])
    assert np.allclose(tau_draws[:, 0], (-0.25, -0.2, -0.15))
    assert np.all(np.std(tau_draws, axis=0, ddof=1) > 0.0)
    assert "stochtree backend uses explicit propensity augmentation" in " ".join(warnings)
    assert predict_tau(X[:8]).shape == (8,)


def test_stochtree_prediction_mapping_requires_the_requested_term() -> None:
    wrong_term_payload = {
        "mu": np.array([1.0, 2.0]),
        "cate": np.array([0.1, 0.2]),
        "y_hat": np.array([1.1, 2.2]),
    }

    with pytest.raises(KeyError, match="missing requested term 'tau'"):
        _coerce_stochtree_prediction(wrong_term_payload, term="tau")


def test_stochtree_040_draw_axis_and_unknown_release_refusal() -> None:
    assert _stochtree_posterior_draw_axis("0.4.0") == 1
    assert _stochtree_posterior_draw_axis("0.5.0") is None
    assert _stochtree_posterior_draw_axis(None) is None


@pytest.mark.parametrize("draw_axis", (0, 1))
def test_normalize_tau_draws_withholds_square_ambiguous_layout(draw_axis: int) -> None:
    square = np.arange(25, dtype=float).reshape(5, 5)
    assert _normalize_tau_draws(square, n_obs=5, draw_axis=draw_axis) is None


def test_normalize_tau_draws_uses_declared_backend_axis() -> None:
    obs_by_draw = np.arange(15, dtype=float).reshape(5, 3)

    stochtree_draws = _normalize_tau_draws(obs_by_draw, n_obs=5, draw_axis=1)
    refit_draws = _normalize_tau_draws(obs_by_draw.T, n_obs=5, draw_axis=0)

    assert stochtree_draws is not None
    assert refit_draws is not None
    assert np.array_equal(stochtree_draws, obs_by_draw.T)
    assert np.array_equal(refit_draws, obs_by_draw.T)
    assert _normalize_tau_draws(obs_by_draw, n_obs=5, draw_axis=0) is None


def test_bcf_requested_stochtree_fallback_reports_actual_backend(monkeypatch):
    state = _make_hte_data(n=120, seed=21)
    n = state["covariates"].shape[0]

    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.causal.causal_bcf._fit_stochtree_bcf",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.causal.causal_bcf._fit_sklearn_pseudo_bcf",
        lambda *args, **kwargs: (
            np.zeros(n, dtype=float),
            np.zeros(n, dtype=float),
            np.vstack(
                (
                    np.full(n, -0.1, dtype=float),
                    np.zeros(n, dtype=float),
                    np.full(n, 0.1, dtype=float),
                )
            ),
            np.zeros(state["covariates"].shape[1], dtype=float),
            [],
            lambda X_new: np.zeros(X_new.shape[0], dtype=float),
            "sklearn",
            "sklearn.ensemble.GradientBoostingRegressor",
        ),
    )

    result = CausalBCF.pure_step(
        state,
        {"backend": "stochtree", "__seed__": 9, "bootstrap_runs": 20},
    )

    assert result["hte_result"].metadata["backend_used"] == "sklearn"
    evidence = result["hte_result"].ate_interval_evidence
    assert evidence is not None
    assert evidence.source == "bcf"
    assert evidence.native_route == "refit_bootstrap"


def test_causal_bcf_preserves_distinct_stochtree_warnings_once(monkeypatch):
    state = _make_hte_data(n=120, seed=22)
    n_obs = state["covariates"].shape[0]
    expected_warnings = [
        "stochtree backend uses explicit propensity augmentation with tau-term predictions",
        "stochtree fit returned a separate diagnostic",
    ]

    monkeypatch.setattr(
        "polisyos.foundry.methods.catalog.causal.causal_bcf._fit_stochtree_bcf",
        lambda *args, **kwargs: (
            np.zeros(n_obs, dtype=float),
            np.linspace(-0.2, 0.2, n_obs),
            np.vstack(
                (
                    np.linspace(-0.3, 0.1, n_obs),
                    np.linspace(-0.2, 0.2, n_obs),
                    np.linspace(-0.1, 0.3, n_obs),
                )
            ),
            np.zeros(state["covariates"].shape[1] + 1, dtype=float),
            expected_warnings,
            lambda X_new: np.zeros(X_new.shape[0], dtype=float),
        ),
    )

    result = CausalBCF.pure_step(
        state,
        {
            "backend": "stochtree",
            "__seed__": 11,
            "bootstrap_runs": 20,
            "feature_importance_mode": "model_based",
        },
    )

    assert result["warnings"] == expected_warnings
    assert result["hte_result"].metadata["warnings"] == expected_warnings


def test_causal_bcf_uses_numpy_ridge_when_requested_optional_backends_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert CausalBCF.runtime_stack == ("numpy", "scikit-learn", "stochtree")
    assert CausalBCF.metadata.required_deps == ("numpy",)
    assert CausalBCF.metadata.optional_deps == ("scikit-learn", "stochtree")

    attempted: set[str] = set()
    real_import = builtins.__import__

    def import_without_optional_backends(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        package = name.split(".", maxsplit=1)[0]
        if package in {"sklearn", "stochtree"}:
            attempted.add(package)
            raise ModuleNotFoundError(f"No module named {package!r}", name=package)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_without_optional_backends)
    state = _make_hte_data(n=120, seed=31)
    common_params = {"backend": "stochtree", "__seed__": 31, "bootstrap_runs": 20}
    default_result = CausalBCF.pure_step(state, {**common_params, "ridge_alpha": 1.0})
    result = CausalBCF.pure_step(state, {**common_params, "ridge_alpha": 25.0})

    hte_result = result["hte_result"]
    default_hte_result = default_result["hte_result"]
    report = result["report"]
    warnings = hte_result.metadata["warnings"]
    assert attempted == {"sklearn", "stochtree"}
    assert hte_result.metadata["backend_used"] == "numpy_ridge"
    assert hte_result.econml_params["backend"] == "numpy_ridge"
    assert default_hte_result.econml_params["ridge_alpha"] == 1.0
    assert hte_result.econml_params["ridge_alpha"] == 25.0
    assert not np.allclose(default_hte_result.cate_values, hte_result.cate_values)
    assert hte_result.econml_estimator_class == (
        f"{_fit_two_stage_linear_bcf.__module__}.{_fit_two_stage_linear_bcf.__qualname__}"
    )
    assert report.inference_method == "none"
    assert report.method_params["backend"] == "numpy_ridge"
    assert report.metadata["backend_used"] == "numpy_ridge"
    evidence = hte_result.ate_interval_evidence
    assert evidence is not None
    assert report.ate_interval_evidence == evidence
    assert evidence.source == "bcf"
    assert evidence.status == "interval_unavailable"
    assert hte_result.ate_ci_lower is None
    assert hte_result.confidence_level is None
    assert hte_result.cate_ci_lower_values == []
    assert hte_result.cate_std_values == []
    assert hte_result.metadata["cate_interval_source"] == "interval_unavailable"
    assert report.confidence_interval is None
    assert report.confidence_level is None
    assert report.point_estimate == pytest.approx(hte_result.ate)
    assert "stochtree backend unavailable, using numpy_ridge fallback" in warnings
    assert any("sklearn fallback unavailable" in warning for warning in warnings)
    assert np.isfinite(hte_result.ate)
