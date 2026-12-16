"""Check joint intervention semantics on a synthetic, centred safe-day outcome."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from typing import Any

import numpy as np
import pytest

from polisyos.foundry.agent_sim.world import (
    SyntheticWorld,
    SyntheticWorldDGP,
    TruthSpec,
    WorldFamily,
)
from polisyos.ir.governance import (
    InterventionSpec,
    KPISpec,
    ObjectiveSpec,
    PolicySpec,
    ProblemDomain,
    ProblemFrame,
    ScheduleSpec,
    SelectorPredicate,
    SuccessCriterion,
)
from polisyos.ir.model_layer import OptimizationDirection, SelectorOperator

_EDGES: tuple[tuple[str, ...], ...] = (
    ("funds", "cooling"),
    ("cooling", "safe_days"),
    ("access", "safe_days"),
    ("cooling", "access", "safe_days"),
)


def _action(
    intervention_id: str,
    kind: str,
    params: dict[str, Decimal],
    *,
    prerequisites: tuple[str, ...] = (),
) -> InterventionSpec:
    """Build the existing typed intervention used by the local scenario runner."""
    return InterventionSpec(
        intervention_id=intervention_id,
        kind=kind,
        target=SelectorPredicate(
            field="population", operator=SelectorOperator.EQUALS, value="households"
        ),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params=params,
        execution_prerequisites=list(prerequisites),
        target_population_type="households",
        target_region_ids=["synthetic_region"],
        measurement_expectations={
            "target_metric": "safe_days",
            "intended_direction": "increase",
            "candidate_only": True,
        },
    )


def _policy(policy_id: str, actions: list[InterventionSpec]) -> PolicySpec:
    return PolicySpec(
        schema_version="1.1",
        policy_id=policy_id,
        interventions=actions,
        description="Increase heat-safe days for selected synthetic households.",
    )


def _simulate(
    *,
    world: SyntheticWorld,
    baseline: np.ndarray,
    truth: float,
    frame: ProblemFrame,
    policy: PolicySpec,
    edges: tuple[tuple[str, ...], ...] = _EDGES,
    identification_status: str = "established_inside_synthetic_fixture",
    transport_status: str = "within_synthetic_fixture_only",
) -> dict[str, Any]:
    """Compose typed actions locally; this is not a production policy-world bridge."""
    edge_set = set(edges)
    funds = 0.0
    cooling = 0.0
    access = 0.0
    completed: set[str] = set()
    execution: list[dict[str, str]] = []
    unknown_reason: str | None = None

    for action in policy.interventions:
        unmet = set(action.execution_prerequisites) - completed
        if unmet:
            execution.append(
                {
                    "intervention_id": action.intervention_id,
                    "status": "not_executed",
                    "reason": "execution_prerequisite_unmet",
                }
            )
            continue
        params = {key: float(value) for key, value in action.params.items()}
        if not action.enabled:
            execution.append({"intervention_id": action.intervention_id, "status": "disabled"})
            continue
        if action.kind == "provide_funds":
            funds += params["funds_delta"]
            execution.append({"intervention_id": action.intervention_id, "status": "applied"})
        elif action.kind == "install_cooling":
            cost = params["funding_requirement"]
            capacity = params["cooling_capacity_delta"]
            if capacity > 0 and cost > 0 and funds >= cost:
                if ("funds", "cooling") not in edge_set:
                    unknown_reason = "causal_link_not_established:funds_to_cooling"
                    execution.append(
                        {"intervention_id": action.intervention_id, "status": "unknown"}
                    )
                    break
                funds -= cost
                cooling += capacity
                execution.append({"intervention_id": action.intervention_id, "status": "applied"})
            else:
                execution.append(
                    {
                        "intervention_id": action.intervention_id,
                        "status": "not_executed",
                        "reason": "insufficient_funds_or_zero_action",
                    }
                )
        elif action.kind == "health_access":
            access += params["access_delta"]
            execution.append({"intervention_id": action.intervention_id, "status": "applied"})
        else:
            raise AssertionError(f"unexpected local intervention kind: {action.kind}")
        if execution[-1]["status"] == "applied":
            completed.add(action.intervention_id)

    if unknown_reason is None and cooling > 0 and ("cooling", "safe_days") not in edge_set:
        unknown_reason = "causal_link_not_established:cooling_to_outcome"
    if unknown_reason is None and access > 0 and ("access", "safe_days") not in edge_set:
        unknown_reason = "causal_link_not_established:access_to_outcome"
    if (
        unknown_reason is None
        and cooling > 0
        and access > 0
        and ("cooling", "access", "safe_days") not in edge_set
    ):
        unknown_reason = "causal_link_not_established:cooling_access_interaction"

    limits = []
    if identification_status != "established_inside_synthetic_fixture":
        limits.append("identification_not_established_for_policy_population")
    if transport_status != "within_synthetic_fixture_only":
        limits.append("transport_to_real_policy_population_not_established")

    base_result: dict[str, Any] = {
        "inputs": {
            "policy_spec": policy.model_dump(mode="json"),
            "causal_edges": [list(edge) for edge in edges],
            "identification_status": identification_status,
            "transport_status": transport_status,
        },
        "execution": execution,
        "direct_state": {"funds": funds, "cooling": cooling, "access": access},
        "authority": "none",
        "authoritative_for": [],
        "limits": limits,
    }
    if unknown_reason is not None:
        return {
            **base_result,
            "status": "limited",
            "effect_status": "unknown",
            "unknown_reason": unknown_reason,
            "predicted_effect": None,
            "outcome_delta": None,
            "trajectory": None,
            "world_evaluation": None,
            "meets_success_criterion": None,
            "recommendation": "review_required",
        }

    outcome_delta = 0.1 * cooling + 0.1 * access + 0.2 * cooling * access
    trajectory = baseline + outcome_delta
    predicted_effect = float(np.mean(trajectory - baseline))
    # The binary synthetic treatment encodes only the full joint bundle.
    # Its known truth is not an oracle for any single operator or reordered pair.
    evaluation = None
    if cooling == access == 1.0 and not limits:
        evaluation = world.evaluate(
            predictions={"causal.ate": predicted_effect},
            metrics=("abs_error",),
            hooks=("coverage",),
        )
    criterion = frame.success_criteria[0]
    assert criterion.operator == ">=" and criterion.kpi_id == "safe_days"
    meets = predicted_effect >= float(criterion.threshold)
    limited = bool(limits)
    return {
        **base_result,
        "status": "limited" if limited else "candidate",
        "effect_status": "conditional_candidate" if limited else "candidate",
        "unknown_reason": None,
        "predicted_effect": predicted_effect,
        "outcome_delta": np.full_like(baseline, outcome_delta).tolist(),
        "trajectory": trajectory.tolist(),
        "world_evaluation": evaluation.model_dump(mode="json") if evaluation else None,
        "meets_success_criterion": meets,
        "recommendation": "review_required" if limited else ("candidate" if meets else "defer"),
        "truth_effect": truth if evaluation else None,
    }


def test_policy_counterfactual_composition_is_order_sensitive_and_fails_closed() -> None:
    """Exercise a small, replayable synthetic decision without claiming real-world authority."""
    world_spec = SyntheticWorldDGP(
        world_id="policy_composition_heat_safety_v1",
        family=WorldFamily.CROSS_SECTIONAL,
        seed=20261216,
        n_units=16,
        n_features=2,
        noise_scale=0.2,
        treatment_effect=0.4,
        heterogeneity_scale=0.0,
        confounding_strength=0.0,
        truth=TruthSpec(
            include_bayesian=False,
            include_ml=False,
            include_forecasting=False,
            include_econometrics=False,
            include_survey=False,
            include_distributional=False,
            include_causal=True,
        ),
    )
    world = SyntheticWorld.from_spec(world_spec)
    sample = world.sample(split="train", observed=False)
    assert not isinstance(sample, list)
    baseline = np.asarray(sample.columns["potential_outcome_0"], dtype=float)
    truth_manifest = world.truth(targets=("causal.ate",))
    truth = float(truth_manifest.targets["causal.ate"]["value"])
    artifact = world.artifact(split="train")

    frame = ProblemFrame(
        problem_id="synthetic_heat_safety",
        domain=ProblemDomain.ENVIRONMENTAL,
        objectives=[
            ObjectiveSpec(
                objective_id="increase_safe_days",
                metric_id="safe_days",
                direction=OptimizationDirection.MAXIMIZE,
                target=Decimal("0.3"),
            )
        ],
        kpis=[
            KPISpec(
                kpi_id="safe_days",
                metric_id="safe_days",
                direction=OptimizationDirection.MAXIMIZE,
                target_value=Decimal("0.3"),
            )
        ],
        success_criteria=[
            SuccessCriterion(
                criterion_id="safe_days_floor",
                kpi_id="safe_days",
                operator=">=",
                threshold=Decimal("0.3"),
            )
        ],
        narrative="Increase heat-safe days for selected households.",
    )

    def funding() -> InterventionSpec:
        return _action("funding", "provide_funds", {"funds_delta": Decimal("2")})

    def cooling(*, depends_on_funding: bool = False) -> InterventionSpec:
        return _action(
            "cooling",
            "install_cooling",
            {
                "funding_requirement": Decimal("2"),
                "cooling_capacity_delta": Decimal("1"),
            },
            prerequisites=("funding",) if depends_on_funding else (),
        )

    def access(amount: str = "1") -> InterventionSpec:
        return _action("access", "health_access", {"access_delta": Decimal(amount)})

    baseline_policy = _policy("baseline", [])
    zero_policy = _policy(
        "zero_action",
        [
            funding().model_copy(update={"params": {"funds_delta": Decimal("0")}}),
            cooling(depends_on_funding=True).model_copy(
                update={
                    "params": {
                        "funding_requirement": Decimal("0"),
                        "cooling_capacity_delta": Decimal("0"),
                    }
                }
            ),
            access("0"),
        ],
    )
    individual_policies = {
        "funding": _policy("individual_funding", [funding()]),
        "cooling": _policy("individual_cooling", [cooling()]),
        "access": _policy("individual_access", [access()]),
    }
    funding_then_cooling = _policy(
        "pair_funding_then_cooling", [funding(), cooling(depends_on_funding=True)]
    )
    cooling_then_funding = _policy(
        "pair_cooling_then_funding", [cooling(depends_on_funding=True), funding()]
    )
    funding_then_access = _policy("pair_funding_then_access", [funding(), access()])
    access_then_funding = _policy("pair_access_then_funding", [access(), funding()])
    joint = _policy(
        "joint_policy",
        [funding(), cooling(depends_on_funding=True), access()],
    )
    direct_low_policy = _policy("direct_effect_control", [access("0.5")])
    direct_high_policy = _policy("direct_effect_control", [access("4")])

    scenarios: dict[str, dict[str, Any]] = {
        "baseline": _simulate(
            world=world, baseline=baseline, truth=truth, frame=frame, policy=baseline_policy
        ),
        "zero_action": _simulate(
            world=world, baseline=baseline, truth=truth, frame=frame, policy=zero_policy
        ),
    }
    for name, policy in individual_policies.items():
        scenarios[f"individual_{name}"] = _simulate(
            world=world, baseline=baseline, truth=truth, frame=frame, policy=policy
        )
    for name, policy in (
        ("funding_then_cooling", funding_then_cooling),
        ("cooling_then_funding", cooling_then_funding),
        ("funding_then_access", funding_then_access),
        ("access_then_funding", access_then_funding),
        ("joint", joint),
        ("direct_low", direct_low_policy),
        ("direct_high", direct_high_policy),
    ):
        scenarios[name] = _simulate(
            world=world, baseline=baseline, truth=truth, frame=frame, policy=policy
        )
    scenarios["joint_link_removed"] = _simulate(
        world=world,
        baseline=baseline,
        truth=truth,
        frame=frame,
        policy=joint,
        edges=tuple(edge for edge in _EDGES if edge != ("cooling", "safe_days")),
    )
    scenarios["joint_underidentified"] = _simulate(
        world=world,
        baseline=baseline,
        truth=truth,
        frame=frame,
        policy=joint,
        identification_status="not_established_for_real_policy_population",
    )
    scenarios["joint_nontransported"] = _simulate(
        world=world,
        baseline=baseline,
        truth=truth,
        frame=frame,
        policy=joint,
        transport_status="not_established_to_real_policy_population",
    )

    replay_world = SyntheticWorld.from_spec(world_spec)
    replay_sample = replay_world.sample(split="train", observed=False)
    replay_truth = replay_world.truth(targets=("causal.ate",))
    replay_artifact = replay_world.artifact(split="train")
    replay = {
        "same_sample": replay_sample.model_dump(mode="json") == sample.model_dump(mode="json"),
        "same_truth": replay_truth.model_dump(mode="json")
        == truth_manifest.model_dump(mode="json"),
        "same_artifact": replay_artifact.model_dump(mode="json")
        == artifact.model_dump(mode="json"),
        "replay_key": artifact.replay_key,
    }

    mismatched_spec = world_spec.model_copy(update={"treatment_effect": 0.15})
    mismatched_world = SyntheticWorld.from_spec(mismatched_spec)
    mismatch = mismatched_world.evaluate(
        predictions={"causal.ate": scenarios["joint"]["predicted_effect"]},
        metrics=("abs_error",),
        hooks=("coverage",),
    )
    assert mismatch.metrics["causal.ate.abs_error"] == pytest.approx(0.25)
    np.testing.assert_allclose(
        scenarios["joint"]["trajectory"], sample.columns["potential_outcome_1"], atol=1e-12
    )
    experiment = {
        "falsification": {
            "world_spec": mismatched_spec.model_dump(mode="json"),
            "fixed_prediction_error": mismatch.model_dump(mode="json"),
        },
        "synthetic_truth_scope": "full_joint_vs_baseline_only",
        "unit": "change in heat-safe days, centred on a synthetic reference",
        "scope": "test_local_synthetic_counterfactual_only",
        "world_spec": world_spec.model_dump(mode="json"),
        "world_artifact": artifact.model_dump(mode="json"),
        "synthetic_sample": sample.model_dump(mode="json"),
        "truth_manifest": truth_manifest.model_dump(mode="json"),
        "problem_frame": frame.model_dump(mode="json"),
        "mechanism_equation": "safe_days = baseline + 0.1*cooling + 0.1*access + 0.2*cooling*access",
        "causal_edges": [list(edge) for edge in _EDGES],
        "scenarios": scenarios,
        "replay": replay,
        "persistence": "SyntheticWorld manifest refs are synthetic URIs; this test does not write a CAS artifact.",
        "authority": "none",
        "authority_note": "Synthetic truth is not real policy evidence.",
    }

    np.testing.assert_array_equal(
        scenarios["baseline"]["trajectory"], scenarios["zero_action"]["trajectory"]
    )
    assert scenarios["baseline"]["predicted_effect"] == 0.0
    assert scenarios["zero_action"]["predicted_effect"] == 0.0
    assert len(individual_policies) == 3
    assert [
        scenarios[f"individual_{name}"]["predicted_effect"] for name in individual_policies
    ] == [
        0.0,
        0.0,
        pytest.approx(0.1),
    ]
    assert scenarios["funding_then_cooling"]["predicted_effect"] == pytest.approx(0.1)
    assert scenarios["cooling_then_funding"]["predicted_effect"] == 0.0
    np.testing.assert_array_equal(
        scenarios["funding_then_access"]["trajectory"],
        scenarios["access_then_funding"]["trajectory"],
    )
    assert scenarios["funding_then_access"]["predicted_effect"] == pytest.approx(0.1)
    assert scenarios["access_then_funding"]["predicted_effect"] == pytest.approx(0.1)
    additive = sum(
        scenarios[f"individual_{name}"]["predicted_effect"] for name in individual_policies
    )
    assert additive == pytest.approx(0.1)
    assert scenarios["joint"]["predicted_effect"] - additive == pytest.approx(0.3)
    assert scenarios["joint"]["predicted_effect"] == pytest.approx(truth)
    assert scenarios["joint"]["world_evaluation"]["metrics"][
        "causal.ate.abs_error"
    ] == pytest.approx(0.0)
    assert scenarios["joint"]["meets_success_criterion"] is True

    low = scenarios["direct_low"]
    high = scenarios["direct_high"]
    low_without_direct_value = deepcopy(low["inputs"]["policy_spec"])
    high_without_direct_value = deepcopy(high["inputs"]["policy_spec"])
    low_without_direct_value["interventions"][0]["params"] = {}
    high_without_direct_value["interventions"][0]["params"] = {}
    assert low_without_direct_value == high_without_direct_value
    assert low["trajectory"] != high["trajectory"]
    assert low["predicted_effect"] == pytest.approx(0.05)
    assert high["predicted_effect"] == pytest.approx(0.4)
    assert low["meets_success_criterion"] is False
    assert high["meets_success_criterion"] is True
    assert low["recommendation"] == "defer" and high["recommendation"] == "candidate"

    removed = scenarios["joint_link_removed"]
    assert removed["inputs"]["policy_spec"] == scenarios["joint"]["inputs"]["policy_spec"]
    assert removed["direct_state"] == scenarios["joint"]["direct_state"]
    assert removed["execution"] == scenarios["joint"]["execution"]
    assert removed["effect_status"] == "unknown"
    assert removed["predicted_effect"] is None
    assert removed["trajectory"] is None and removed["world_evaluation"] is None
    assert removed["recommendation"] == "review_required"
    for limited_name in ("joint_underidentified", "joint_nontransported"):
        limited = scenarios[limited_name]
        assert limited["status"] == "limited"
        assert limited["recommendation"] == "review_required"
        assert limited["authority"] == "none" and limited["authoritative_for"] == []
        assert limited["predicted_effect"] == pytest.approx(scenarios["joint"]["predicted_effect"])
        assert limited["limits"]

    assert replay == {
        "same_sample": True,
        "same_truth": True,
        "same_artifact": True,
        "replay_key": artifact.replay_key,
    }
    assert experiment["authority"] == "none"
