"""Independent finite structural causal model truth tables for estimand checks."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.foundry.methods.catalog.causal.id_engine import (
    IdentificationStatus,
    id_algorithm,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType

_FIXTURE_PATH = Path(__file__).resolve().parents[5] / "fixtures" / "causal" / "toy_scms.json"


def _scenarios() -> tuple[dict[str, Any], ...]:
    payload = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "policyos.test.toy_scm_oracles.v1"
    return tuple(payload["scenarios"])


def _exact_effect(scenario: dict[str, Any]) -> tuple[float, tuple[float, float]]:
    unit_effects: list[tuple[float, int]] = []
    for exogenous_bits in itertools.product((0, 1), repeat=len(scenario["exogenous"])):
        one = _assignment_y(scenario, exogenous_bits, treatment_value=1)
        zero = _assignment_y(scenario, exogenous_bits, treatment_value=0)
        weight = 1.0
        for name, bit in zip(scenario["exogenous"], exogenous_bits, strict=True):
            p_one = scenario["exogenous"][name]
            weight *= p_one if bit else 1.0 - p_one
        unit_effects.append((weight, one - zero))
    mean = sum(weight * effect for weight, effect in unit_effects)
    values = [effect for _, effect in unit_effects]
    return mean, (float(min(values)), float(max(values)))


def _assignment_y(
    scenario: dict[str, Any], exogenous_bits: tuple[int, ...], *, treatment_value: int
) -> int:
    values = dict(zip(scenario["exogenous"], exogenous_bits, strict=True))
    treatment = scenario["treatment"]
    values[treatment] = treatment_value
    for variable in scenario["evaluation_order"]:
        if variable == treatment:
            continue
        equation = scenario["equations"][variable]
        row = "".join(str(values[parent]) for parent in equation["parents"])
        values[variable] = equation["truth_table"][row]
    return values[scenario["outcome"]]


@pytest.mark.parametrize("scenario", _scenarios(), ids=lambda scenario: scenario["id"])
def test_finite_scm_oracle_matches_closed_do_contrast_and_effect_range(scenario) -> None:
    mean, effect_range = _exact_effect(scenario)
    assert mean == pytest.approx(scenario["oracle"]["mean"])
    assert effect_range == pytest.approx(tuple(scenario["oracle"]["unit_effect_range"]))


def test_backdoor_adjustment_recovers_the_exact_observed_confounding_oracle() -> None:
    scenario = next(item for item in _scenarios() if item["id"] == "observed_backdoor_confounding")
    observed = dict.fromkeys(itertools.product((0, 1), repeat=3), 0.0)
    z_mass = {0: 0.0, 1: 0.0}
    for z, noise in itertools.product((0, 1), repeat=2):
        p_z = scenario["exogenous"]["Z"] if z else 1 - scenario["exogenous"]["Z"]
        p_noise = scenario["exogenous"]["E"] if noise else 1 - scenario["exogenous"]["E"]
        x = z ^ noise
        y = x | z
        observed[(x, z, y)] += p_z * p_noise
        z_mass[z] += p_z * p_noise

    adjusted = 0.0
    for z in (0, 1):
        conditional_difference = sum(
            y * observed[(1, z, y)] / sum(observed[(1, z, outcome)] for outcome in (0, 1))
            for y in (0, 1)
        ) - sum(
            y * observed[(0, z, y)] / sum(observed[(0, z, outcome)] for outcome in (0, 1))
            for y in (0, 1)
        )
        adjusted += z_mass[z] * conditional_difference
    assert adjusted == pytest.approx(scenario["oracle"]["mean"])


def test_same_observed_law_does_not_determine_the_do_effect() -> None:
    scenarios = {item["id"]: item for item in _scenarios()}
    hidden = scenarios["observationally_equivalent_hidden_cause"]
    direct = scenarios["observationally_equivalent_direct_cause"]

    def observed_law(scenario: dict[str, Any]) -> dict[tuple[int, int], float]:
        law = dict.fromkeys(itertools.product((0, 1), repeat=2), 0.0)
        for bit in (0, 1):
            weight = scenario["exogenous"]["U"] if bit else 1 - scenario["exogenous"]["U"]
            x = bit
            y = _assignment_y(scenario, (bit,), treatment_value=x)
            law[(x, y)] += weight
        return law

    assert observed_law(hidden) == observed_law(direct)
    assert _exact_effect(hidden)[0] == pytest.approx(0.0)
    assert _exact_effect(direct)[0] == pytest.approx(1.0)

    hidden_graph = CausalGraphModel(
        graph_type=GraphType.ADMG,
        nodes=["X", "Y"],
        edges=[
            CausalEdge(src="X", dst="Y"),
            CausalEdge(
                src="X",
                dst="Y",
                mark_src="arrow",
                mark_dst="arrow",
            ),
        ],
    )
    direct_graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
    )
    hidden_result = id_algorithm(
        treatment=frozenset({"X"}), outcome=frozenset({"Y"}), graph=hidden_graph
    )
    direct_result = id_algorithm(
        treatment=frozenset({"X"}), outcome=frozenset({"Y"}), graph=direct_graph
    )
    assert hidden_result.status is IdentificationStatus.HEDGE_FOUND
    assert direct_result.status is IdentificationStatus.IDENTIFIED
