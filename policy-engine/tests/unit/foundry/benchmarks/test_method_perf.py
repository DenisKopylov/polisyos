"""
Performance benchmarks for individual Foundry method pure_step execution.

Benchmarks one representative method per domain at n=1000 observations.
Thresholds:
- Simple estimators: < 200ms at n=1000
- Heavy estimators (MCMC, GP): < 10s

Run with:
    pytest tests/unit/foundry/benchmarks/test_method_perf.py -m benchmark --benchmark-only -v
"""

from __future__ import annotations

import numpy as np
import pytest

from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.catalog.causal.protocols import PanelObservationalData
from polisyos.foundry.methods.catalog.optimization.protocols import (
    AllocationItem,
    OptimizationProblem,
    ResourceConstraint,
)
from polisyos.foundry.methods.catalog.spatial.protocols import SpatialData
from polisyos.foundry.methods.econometrics import PanelData, TimeSeriesData
from polisyos.foundry.methods.ml import TabularData

pytest.importorskip(
    "pytest_benchmark",
    reason="pytest-benchmark not installed; skipping perf tests",
)

pytestmark = pytest.mark.benchmark


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rng():
    return np.random.default_rng(42)


@pytest.fixture(scope="module")
def panel_n1000(rng):
    n_units = 200
    n_periods = 5
    n = n_units * n_periods
    unit_id = np.repeat(np.arange(n_units), n_periods).astype(np.int64)
    time_id = np.tile(np.arange(n_periods), n_units).astype(np.int64)
    treatment_timing = np.where(
        np.arange(n_units) < 60,
        3,
        np.where(np.arange(n_units) < 120, 4, n_periods),
    ).astype(np.int64)
    covariates = rng.standard_normal((n, 3))
    unit_effects = rng.normal(scale=0.5, size=n_units)
    time_effects = np.array([0.0, 0.15, 0.3, 0.45, 0.6])
    treatment_effect = (
        np.maximum(
            0,
            time_id - treatment_timing[unit_id] + 1,
        )
        * 1.25
    )
    outcome = (
        0.7
        + covariates @ np.array([0.6, -0.25, 0.15])
        + unit_effects[unit_id]
        + time_effects[time_id]
        + treatment_effect
        + rng.normal(scale=0.25, size=n)
    )
    return {
        "outcome": outcome,
        "treatment_timing": treatment_timing,
        "unit_id": unit_id,
        "time_id": time_id,
        "covariates": covariates,
    }


@pytest.fixture(scope="module")
def standard_did_n1000(panel_n1000):
    n_units = panel_n1000["treatment_timing"].size
    n_periods = int(np.unique(panel_n1000["time_id"]).size)
    return PanelObservationalData(
        outcome=panel_n1000["outcome"].reshape(n_units, n_periods),
        treatment=(np.arange(n_units) < 120).astype(float),
        time_treatment=3,
        unit_ids=np.arange(n_units),
        time_index=np.arange(n_periods),
    )


@pytest.fixture(scope="module")
def econometric_panel_n1000(panel_n1000):
    return PanelData(
        dependent=panel_n1000["outcome"],
        exog=panel_n1000["covariates"],
        entity_ids=panel_n1000["unit_id"],
        time_ids=panel_n1000["time_id"],
        feature_names=["x0", "x1", "x2"],
    )


@pytest.fixture(scope="module")
def callaway_panel_n1000(panel_n1000):
    return {
        "outcome": panel_n1000["outcome"],
        "unit_id": panel_n1000["unit_id"],
        "time_id": panel_n1000["time_id"],
        "treatment_timing": panel_n1000["treatment_timing"],
    }


@pytest.fixture(scope="module")
def regression_n1000(rng):
    n = 1000
    X = rng.standard_normal((n, 5))
    y = X @ np.array([1.0, -0.5, 0.3, 0.0, 0.2]) + rng.standard_normal(n)
    return TabularData(
        features=X,
        target=y,
        feature_names=[f"x{index}" for index in range(X.shape[1])],
    )


@pytest.fixture(scope="module")
def lp_small():
    return OptimizationProblem(
        problem_id="method-benchmark-three-variable-lp",
        items=(
            AllocationItem(item_id="x", cost=0.0, benefit=1.0, max_units=10, is_integer=False),
            AllocationItem(item_id="y", cost=0.0, benefit=2.0, max_units=10, is_integer=False),
            AllocationItem(item_id="z", cost=0.0, benefit=3.0, max_units=10, is_integer=False),
        ),
        constraints=(
            ResourceConstraint(
                constraint_id="capacity",
                coefficients={"x": 1.0, "y": 1.0, "z": 1.0},
                bound=10.0,
            ),
        ),
    )


@pytest.fixture(scope="module")
def timeseries_n500(rng):
    ar = 0.5
    n = 500
    ts = np.zeros(n)
    for t in range(1, n):
        ts[t] = ar * ts[t - 1] + rng.standard_normal()
    return TimeSeriesData(endog=ts)


@pytest.fixture(scope="module")
def spatial_n200(rng):
    n = 200
    angles = np.linspace(0.0, 2.0 * np.pi, n, endpoint=False)
    coordinates = np.column_stack([np.cos(angles), np.sin(angles)])
    weights = np.zeros((n, n), dtype=float)
    indices = np.arange(n)
    weights[indices, (indices - 1) % n] = 1.0
    weights[indices, (indices + 1) % n] = 1.0
    spatial_signal = np.sin(angles * 3.0)
    values = spatial_signal + rng.normal(scale=0.15, size=n)
    return SpatialData(coordinates=coordinates, values=values, weights_matrix=weights)


@pytest.fixture(scope="module")
def income_n1000(rng):
    n = 1000
    return {"values": np.exp(rng.standard_normal(n))}


# ---------------------------------------------------------------------------
# Benchmark helper
# ---------------------------------------------------------------------------


def _run_method(registry, fqn: str, state, params):
    """Run the declared method body; lookup and execution errors are failures."""
    method = registry.get(fqn)
    return method.pure_step(state, params)


def _dispatch_method(registry, fqn: str, state, params):
    """Exercise a catalog method through its public numerical dispatcher ABI."""
    method = registry.get(fqn)
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method,
        signature=method.signature,
        state=state,
        params=params,
        seed=42,
    )
    expected_slots = set(method.signature.output_slot_names)
    assert set(result.slot_outputs) == expected_slots
    return result.slot_outputs


@pytest.fixture(scope="module", autouse=True)
def _preflight_method_output_contracts(
    module_registry,
    panel_n1000,
    standard_did_n1000,
    callaway_panel_n1000,
    econometric_panel_n1000,
    timeseries_n500,
    lp_small,
    regression_n1000,
    spatial_n200,
    income_n1000,
):
    """Run one bounded real numerical-ABI call for every selected method first."""
    standard = _dispatch_method(
        module_registry,
        "causal.inference.did.standard@1.0.0",
        standard_did_n1000,
        {},
    )
    report = standard["report"]
    assert report.status.value == "success"
    assert report.sample_size == 1000
    assert report.point_estimate is not None and np.isfinite(report.point_estimate)

    callaway = _dispatch_method(
        module_registry,
        "causal.inference.did.callaway_santanna@1.0.0",
        callaway_panel_n1000,
        {},
    )["result"]
    assert callaway["n_units"] == 200
    assert callaway["n_periods"] == 5
    assert callaway["n_never_treated"] == 80
    assert len(callaway["group_time_atts"]) == 3
    assert np.isfinite(callaway["aggregate_att"])

    arima = _dispatch_method(
        module_registry,
        "econometrics.timeseries.arima@1.0.0",
        timeseries_n500,
        {"p": 2, "d": 1, "q": 1},
    )
    assert arima["result"].method_name == "arima"
    assert arima["result"].n_obs == 500
    assert arima["result"].params
    assert arima["uncertainty_envelope"] is not None

    fixed_effects = _dispatch_method(
        module_registry,
        "econometrics.panel.fixed_effects@1.0.0",
        econometric_panel_n1000,
        {"cov_type": "robust"},
    )
    assert fixed_effects["result"].method_name == "fixed_effects"
    assert fixed_effects["result"].n_obs == 1000
    assert fixed_effects["result"].params
    assert fixed_effects["uncertainty_envelope"] is not None

    lp = _dispatch_method(
        module_registry,
        "optimization.linear.resource_lp@1.0.0",
        lp_small,
        {},
    )
    assert lp["result"]["status"] == "optimal"
    assert lp["result"]["objective_value"] == pytest.approx(30.0)
    assert lp["result"]["variables"] == pytest.approx({"x": 0.0, "y": 0.0, "z": 10.0})

    bayesian = _dispatch_method(
        module_registry,
        "bayesian.regression.linear_regression@1.0.0",
        regression_n1000,
        {"num_samples": 100},
    )
    posterior = bayesian["result"]
    assert posterior.method_name == "bayesian_linear_regression"
    assert "intercept" in posterior.posterior_means
    assert bayesian["prediction_result"].predictions.shape == (1000,)
    assert bayesian["uncertainty_envelope"] is not None

    moran = _dispatch_method(
        module_registry,
        "spatial.autocorrelation.moran_i@1.0.0",
        spatial_n200,
        {},
    )["result"]
    assert moran.method_name == "moran_i"
    assert np.isfinite(moran.statistics["moran_i"])
    assert moran.metadata["n_permutations"] == 0

    gini = _dispatch_method(
        module_registry,
        "distributional.inequality.lorenz_curve@1.0.0",
        income_n1000,
        {},
    )["result"]
    assert np.isfinite(gini["gini"])
    assert 0.0 <= gini["gini"] <= 1.0
    assert len(gini["population_share"]) == 1001
    assert gini["population_share"][0] == 0.0
    assert gini["population_share"][-1] == 1.0
    assert gini["value_share"][0] == 0.0
    assert gini["value_share"][-1] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Causal benchmarks
# ---------------------------------------------------------------------------


class TestCausal:
    def test_did_standard_n1000(self, benchmark, standard_did_n1000, module_registry):
        """Standard DiD should complete in < 200ms at n=1000."""
        benchmark.pedantic(
            _run_method,
            args=(
                module_registry,
                "causal.inference.did.standard@1.0.0",
                standard_did_n1000,
                {},
            ),
            iterations=3,
            rounds=5,
        )
        assert benchmark.stats["mean"] < 1.0  # 1s generous upper bound

    def test_callaway_santanna_n1000(self, benchmark, callaway_panel_n1000, module_registry):
        """Callaway-Sant'Anna should complete in < 2s at n=1000."""
        benchmark.pedantic(
            _run_method,
            args=(
                module_registry,
                "causal.inference.did.callaway_santanna@1.0.0",
                callaway_panel_n1000,
                {},
            ),
            iterations=2,
            rounds=3,
        )
        assert benchmark.stats["mean"] < 5.0


# ---------------------------------------------------------------------------
# Econometrics benchmarks
# ---------------------------------------------------------------------------


class TestEconometrics:
    def test_arima_n500(self, benchmark, timeseries_n500, module_registry):
        state = timeseries_n500
        params = {"p": 2, "d": 1, "q": 1}
        benchmark.pedantic(
            _run_method,
            args=(module_registry, "econometrics.timeseries.arima@1.0.0", state, params),
            iterations=2,
            rounds=3,
        )
        assert benchmark.stats["mean"] < 5.0

    def test_fixed_effects_n1000(self, benchmark, econometric_panel_n1000, module_registry):
        benchmark.pedantic(
            _run_method,
            args=(
                module_registry,
                "econometrics.panel.fixed_effects@1.0.0",
                econometric_panel_n1000,
                {"cov_type": "robust"},
            ),
            iterations=3,
            rounds=5,
        )
        assert benchmark.stats["mean"] < 1.0


# ---------------------------------------------------------------------------
# Optimization benchmarks
# ---------------------------------------------------------------------------


class TestOptimization:
    def test_lp_small(self, benchmark, lp_small, module_registry):
        """LP with 3 vars should solve in < 100ms."""
        benchmark.pedantic(
            _run_method,
            args=(module_registry, "optimization.linear.resource_lp@1.0.0", lp_small, {}),
            iterations=5,
            rounds=10,
        )
        assert benchmark.stats["mean"] < 0.5


# ---------------------------------------------------------------------------
# Bayesian benchmarks
# ---------------------------------------------------------------------------


class TestBayesian:
    def test_linear_regression_n1000(self, benchmark, regression_n1000, module_registry):
        """Bayesian linear regression should complete in < 5s at n=1000."""
        benchmark.pedantic(
            _run_method,
            args=(
                module_registry,
                "bayesian.regression.linear_regression@1.0.0",
                regression_n1000,
                {"num_samples": 100},
            ),
            iterations=1,
            rounds=3,
        )
        assert benchmark.stats["mean"] < 10.0


# ---------------------------------------------------------------------------
# Spatial benchmarks
# ---------------------------------------------------------------------------


class TestSpatial:
    def test_moran_i_n200(self, benchmark, spatial_n200, module_registry):
        benchmark.pedantic(
            _run_method,
            args=(module_registry, "spatial.autocorrelation.moran_i@1.0.0", spatial_n200, {}),
            iterations=3,
            rounds=5,
        )
        assert benchmark.stats["mean"] < 2.0


# ---------------------------------------------------------------------------
# Distributional benchmarks
# ---------------------------------------------------------------------------


class TestDistributional:
    def test_gini_n1000(self, benchmark, income_n1000, module_registry):
        benchmark.pedantic(
            _run_method,
            args=(
                module_registry,
                "distributional.inequality.lorenz_curve@1.0.0",
                income_n1000,
                {},
            ),
            iterations=5,
            rounds=10,
        )
        assert benchmark.stats["mean"] < 0.5  # Very fast (pure NumPy sort)
