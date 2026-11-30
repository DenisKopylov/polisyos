from __future__ import annotations

import numpy as np
import pytest

from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.microsim import SurveyMicroData

pytest.importorskip(
    "pytest_benchmark",
    reason="pytest-benchmark not installed; skipping perf tests",
)

pytestmark = pytest.mark.benchmark


def _run_method(registry, fqn: str, state: dict, params: dict) -> None:
    method = registry.get(fqn)
    method.pure_step(state, params)


@pytest.fixture(scope="module")
def sparse_demography_state(module_registry):
    rng = np.random.default_rng(42)
    n_records = 1500
    n_states = 12
    n_origin = 12
    transition = rng.uniform(0.01, 1.0, size=(n_origin, n_states))
    transition /= transition.sum(axis=1, keepdims=True)
    base_weights = rng.uniform(0.5, 3.0, size=n_records)
    origin_state_index = rng.integers(0, n_origin, size=n_records, dtype=np.int64)
    top_k_destinations = 3
    supported_transition = np.zeros_like(transition)
    for origin, row in enumerate(transition):
        destinations = np.argsort(row)[::-1][:top_k_destinations]
        destination_weights = row[destinations].copy()
        destination_weights /= float(np.sum(destination_weights))
        supported_transition[origin, destinations] = destination_weights
    origin_totals = np.bincount(
        origin_state_index,
        weights=base_weights,
        minlength=n_origin,
    )
    state = {
        "base_weights": base_weights,
        "origin_state_index": origin_state_index,
        "target_state_totals": origin_totals @ supported_transition,
        "transition_prior_matrix": transition,
    }
    calibration_method = module_registry.get("microsim.calibration.reweighting_calibration@1.0.0")
    calibration_result = MethodDispatcher.get_instance().dispatch(
        method_class=calibration_method,
        signature=calibration_method.signature,
        state=SurveyMicroData(
            market_income=np.random.default_rng(4200).uniform(10000.0, 50000.0, n_records),
            weights=base_weights,
            features=state["origin_state_index"][:, None],
            feature_names=["origin_state"],
        ),
        params={
            "target_total_weight": float(np.sum(base_weights)),
            "raking_targets": {
                "origin_state": {
                    str(int(category)): float(
                        np.sum(base_weights[state["origin_state_index"] == category])
                    )
                    for category in np.unique(state["origin_state_index"])
                }
            },
            "raking_target_mode": "totals",
        },
        seed=42,
    )
    calibration_report = calibration_result.output["microsim_calibration_report"]
    assert calibration_report is not None
    assert calibration_result.output["diagnostics"].decision == "pass"
    assert calibration_report["compatibility_status"] == "compatible"
    assert calibration_report["can_run_microsim"] is True
    assert np.array_equal(np.asarray(calibration_result.output["weights"]), base_weights)
    state["microsim_calibration_report"] = calibration_report
    return state


class TestDemographicConsistency:
    def test_survey_demographic_consistency(
        self, benchmark, sparse_demography_state, module_registry
    ):
        state = dict(sparse_demography_state)
        total_mass = float(np.sum(state["base_weights"]))
        state["target_state_totals"] = state["target_state_totals"] * (
            total_mass / float(np.sum(state["target_state_totals"]))
        )
        method = module_registry.get("simulation.demography.static_aging@1.0.0")
        params = {
            "mode": "deterministic",
            "top_k_destinations": 3,
            "tolerance": 1e-8,
        }
        observed = method.pure_step(state, params)["result"]
        assert observed.mode == "deterministic"
        assert np.all(np.isfinite(observed.aged_state_totals))
        assert observed.diagnostics["converged"] is True
        assert observed.diagnostics["iterations"] > 0
        assert observed.diagnostics["survivor_edge_count"] == 1500 * 3
        assert np.allclose(observed.aged_state_totals, state["target_state_totals"])
        assert np.isclose(float(np.sum(observed.aged_state_totals)), total_mass)

        benchmark.pedantic(
            _run_method,
            args=(
                module_registry,
                "simulation.demography.static_aging@1.0.0",
                state,
                params,
            ),
            iterations=2,
            rounds=4,
        )
        assert benchmark.stats["mean"] < 2.0
