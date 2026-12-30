from __future__ import annotations

import pytest

from polisyos.foundry.methods.catalog.policy import (
    ExAnteSimulationEstimator,
    ExAnteUsdSimulationEstimator,
    ensure_policy_methods_registered,
)
from polisyos.foundry.methods.registry import MethodRegistry


@pytest.fixture(autouse=True)
def _reset_method_registry():
    MethodRegistry.reset_instance()
    yield
    MethodRegistry.reset_instance()


def test_ex_ante_methods_register_distinct_units_and_share_results() -> None:
    ensure_policy_methods_registered()
    registry = MethodRegistry.get_instance()
    generic = registry.get("policy.evaluation.ex_ante_simulation@1.0.0")
    usd = registry.get("policy.evaluation.ex_ante_simulation_usd@1.0.0")

    assert generic is ExAnteSimulationEstimator
    assert usd is ExAnteUsdSimulationEstimator
    assert generic.signature.abi_digest() != usd.signature.abi_digest()
    generic_inputs = {
        slot.name: (slot.unit.dimension, slot.unit.symbol) for slot in generic.signature.input_slots
    }
    usd_inputs = {
        slot.name: (slot.unit.dimension, slot.unit.symbol) for slot in usd.signature.input_slots
    }
    assert generic_inputs == {
        "baseline": ("value", "amount"),
        "scenario": ("value", "amount"),
    }
    assert usd_inputs == {
        "baseline": ("currency", "USD"),
        "scenario": ("currency", "USD"),
    }

    state = {"baseline": [1.0, 2.0, 4.0], "scenario": [3.0, 1.0, 5.0]}
    assert generic.pure_step(state, {}) == usd.pure_step(state, {})
    for method in (generic, usd):
        interpretation = method.metadata.output_interpretation
        assert "scenario minus baseline" in interpretation
        assert "improvement" not in interpretation
        higher_cost = method.pure_step({"baseline": [1.0], "scenario": [3.0]}, {})
        assert higher_cost["result"]["mean_change"] == 2
        assert higher_cost["result"]["pct_gainers"] == 1
