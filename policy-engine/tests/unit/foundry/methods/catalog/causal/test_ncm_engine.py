"""Tests for NCMEngineMethod — Abduction-Action-Prediction for NCMs.

Coverage (15 tests):
  1.  test_validate_markov_condition_acyclic_independent — True for standard DAG NCM
  2.  test_validate_markov_condition_cyclic — False for cyclic NCM
  3.  test_abduce_exogenous_linear_exact — analytic U = Y - f(Pa)
  4.  test_abduce_exogenous_empty_evidence — returns empty dict
  5.  test_abduce_exogenous_delegates_to_scm_spec — uses _abduce_noises_unified
  6.  test_predict_from_abducted_linear — deterministic for linear equation
  7.  test_counterfactual_world_do_x_linear_chain — Y_x = 0.5 + 2.0 * x
  8.  test_counterfactual_world_respects_evidence — abduction pins U from evidence
  9.  test_parallel_worlds_k3_share_same_u — K=3 worlds, shared noise
 10.  test_parallel_worlds_k1_observational — single world, no intervention
 11.  test_twin_network_from_ncm_doubles_variables — result has 2n variables
 12.  test_ncm_engine_pure_step_runs — end-to-end dispatch, output keys present
 13.  test_ncm_engine_output_is_serializable — model_dump round-trip via json
 14.  test_ncm_engine_registered — NCMEngineMethod in registry
 15.  test_ncm_spec_validation_missing_exo_raises — model_validator error
"""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from polisyos.foundry.methods.catalog.causal import ncm_engine
from polisyos.foundry.methods.catalog.causal.ncm_engine import (
    NCMEngineMethod,
    NCMNonFiniteScalarDrawError,
    _abduce_exogenous,
    _counterfactual_world,
    _ncm_topological_order,
    _parallel_worlds,
    _predict_from_abducted,
    _twin_network_from_ncm,
    _validate_markov_condition,
)
from polisyos.foundry.methods.catalog.causal.protocols import NCMQueryData
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.ncm import ExogenousSpec, NCMSpec, StructuralEquation
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    StructuralCausalModelSpec,
)

# ── Helpers ────────────────────────────────────────────────────────────────────


def _chain_scm(*, noise_std: float = 0.0) -> StructuralCausalModelSpec:
    """Synthetic linear chain with a declared normal root prior, not empirical rows."""
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
    )
    return StructuralCausalModelSpec(
        graph=graph,
        mechanisms=[
            NodeMechanism(
                variable="X",
                parents=[],
                family=MechanismFamily.PARAMETRIC_PRIOR,
                family_params={"mean": 0.0, "std": 1.0},
                source=MechanismSource.DEFAULT,
            ),
            NodeMechanism(
                variable="Y",
                parents=["X"],
                family=MechanismFamily.LINEAR,
                family_params={
                    "intercept": 0.5,
                    "coefficients": {"X": 2.0},
                    "noise_std": noise_std,
                },
                source=MechanismSource.DEFAULT,
            ),
        ],
        fitted=False,
        fit_method="manual",
    )


def _chain_ncm(*, noise_std: float = 0.0) -> NCMSpec:
    """NCMSpec wrapping _chain_scm."""
    scm = _chain_scm(noise_std=noise_std)
    return NCMSpec(
        endogenous_vars=["X", "Y"],
        exogenous_specs=[
            ExogenousSpec(variable="U_X", associated_endogenous="X"),
            ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
        ],
        structural_equations=[
            StructuralEquation(
                variable="X",
                parents=[],
                exogenous="U_X",
                equation_type="linear",
                equation_params={"intercept": 0.0, "coefficients": {}},
            ),
            StructuralEquation(
                variable="Y",
                parents=["X"],
                exogenous="U_Y",
                equation_type="linear",
                equation_params={"intercept": 0.5, "coefficients": {"X": 2.0}},
            ),
        ],
        scm_spec=scm,
        is_acyclic=True,
    )


def _symbolic_chain_ncm() -> NCMSpec:
    """Symbolic NCMSpec (no scm_spec) for testing fallback code paths."""
    return NCMSpec(
        endogenous_vars=["X", "Y"],
        exogenous_specs=[
            ExogenousSpec(variable="U_X", associated_endogenous="X"),
            ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
        ],
        structural_equations=[
            StructuralEquation(
                variable="X",
                parents=[],
                exogenous="U_X",
                equation_type="linear",
                equation_params={"intercept": 1.0, "coefficients": {}},
            ),
            StructuralEquation(
                variable="Y",
                parents=["X"],
                exogenous="U_Y",
                equation_type="linear",
                equation_params={"intercept": 0.0, "coefficients": {"X": 3.0}},
            ),
        ],
        scm_spec=None,
        is_acyclic=True,
    )


def _symbolic_nonlinear_ncm() -> NCMSpec:
    """Symbolic NCMSpec with a nonlinear polynomial noise equation."""
    return NCMSpec(
        endogenous_vars=["Y"],
        exogenous_specs=[
            ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
        ],
        structural_equations=[
            StructuralEquation(
                variable="Y",
                parents=[],
                exogenous="U_Y",
                equation_type="nonlinear",
                equation_params={
                    "noise_polynomial_coefficients": [1.0, -3.5, 1.5],
                    "prior_mean": 2.0,
                    "prior_std": 1.0,
                },
            ),
        ],
        scm_spec=None,
        is_acyclic=True,
    )


def _symbolic_expression_ncm() -> NCMSpec:
    """Scalar nonlinear NCM requiring numeric inversion rather than polynomial roots."""
    return NCMSpec(
        endogenous_vars=["Y"],
        exogenous_specs=[
            ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
        ],
        structural_equations=[
            StructuralEquation(
                variable="Y",
                parents=[],
                exogenous="U_Y",
                equation_type="nonlinear",
                equation_params={
                    "noise_expression": "deterministic + u + 0.25 * (u ** 3)",
                    "prior_mean": 0.0,
                    "prior_std": 1.0,
                    "observation_noise_scale": 0.05,
                    "mcmc_seed": 11,
                    "mcmc_samples": 500,
                    "mcmc_burn_in": 150,
                },
            ),
        ],
        scm_spec=None,
        is_acyclic=True,
    )


# ── Tests ──────────────────────────────────────────────────────────────────────


class TestValidateMarkovCondition:
    def test_validate_markov_condition_acyclic_independent(self):
        ncm = _chain_ncm()
        assert _validate_markov_condition(ncm) is True

    def test_validate_markov_condition_cyclic(self):
        ncm = NCMSpec(
            endogenous_vars=["X", "Y"],
            exogenous_specs=[
                ExogenousSpec(variable="U_X", associated_endogenous="X"),
                ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
            ],
            structural_equations=[
                StructuralEquation(
                    variable="X", parents=["Y"], exogenous="U_X", equation_type="linear"
                ),
                StructuralEquation(
                    variable="Y", parents=["X"], exogenous="U_Y", equation_type="linear"
                ),
            ],
            is_acyclic=False,
        )
        assert _validate_markov_condition(ncm) is False


class TestAbduceExogenous:
    def test_abduce_exogenous_empty_evidence(self):
        ncm = _chain_ncm()
        warnings: list[str] = []
        result = _abduce_exogenous(ncm, {}, "exact", warnings=warnings)
        assert result == {}

    def test_abduce_exogenous_delegates_to_scm_spec(self):
        """When scm_spec is present, delegation returns noise via _abduce_noises_unified."""
        ncm = _chain_ncm(noise_std=0.0)
        # With Y = 0.5 + 2.0 * X and no noise, abducted U_Y = Y - (0.5 + 2.0 * X)
        evidence = {"X": 1.0, "Y": 3.0}  # Y = 0.5 + 2*1 = 2.5, so U_Y = 0.5
        warnings: list[str] = []
        noise = _abduce_exogenous(ncm, evidence, "exact", warnings=warnings)
        assert "Y" in noise
        assert abs(noise["Y"] - 0.5) < 1e-9

    def test_abduce_exogenous_symbolic_linear_exact(self):
        """Symbolic NCM (no scm_spec): closed-form U = Y - f(Pa)."""
        ncm = _symbolic_chain_ncm()
        # Y = 3.0 * X, X = 1.0 (from equation_params intercept)
        # evidence: X=2.0 → X = 1.0 (intercept) + U_X → U_X = 1.0
        # Y = 3*2 + U_Y = 6 → U_Y = 0.0 for Y=6
        evidence = {"X": 2.0, "Y": 6.0}
        warnings: list[str] = []
        noise = _abduce_exogenous(ncm, evidence, "exact", warnings=warnings)
        assert "X" in noise
        assert abs(noise["X"] - 1.0) < 1e-9  # U_X = 2.0 - 1.0(intercept)
        assert "Y" in noise
        assert abs(noise["Y"]) < 1e-9  # U_Y = 6.0 - 3*2.0 = 0.0

    def test_linear_abduction_under_mcmc_is_explicitly_exact(self):
        ncm = _chain_ncm()
        evidence = {"X": 1.0, "Y": 2.5}
        warnings: list[str] = []
        result = _abduce_exogenous(ncm, evidence, "mcmc", warnings=warnings)
        assert math.isfinite(result["Y"])
        assert any("admits exact inversion" in w for w in warnings)


class TestAbduceExogenousNonlinear:
    def test_abduce_exogenous_nonlinear_multi_root_policy(self):
        ncm = _symbolic_nonlinear_ncm()
        evidence = {"Y": 0.0}

        warnings: list[str] = []
        closest = _abduce_exogenous(
            ncm,
            evidence,
            "exact",
            warnings=warnings,
            root_selection_policy="closest_to_prior",
        )
        assert abs(closest["Y"] - 3.0) < 1e-9
        assert any("multiple real roots" in warning for warning in warnings)

        warnings = []
        smallest = _abduce_exogenous(
            ncm,
            evidence,
            "exact",
            warnings=warnings,
            root_selection_policy="smallest_magnitude",
        )
        assert abs(smallest["Y"] - 0.5) < 1e-9

        warnings = []
        averaged = _abduce_exogenous(
            ncm,
            evidence,
            "exact",
            warnings=warnings,
            root_selection_policy="all_roots_mcmc",
        )
        assert 0.5 < averaged["Y"] < 3.0

    def test_nonlinear_roundtrip_prediction(self):
        ncm = _symbolic_nonlinear_ncm()
        order = _ncm_topological_order(ncm)
        parents_map: dict[str, list[str]] = {}
        warnings: list[str] = []
        abducted = _abduce_exogenous(
            ncm,
            {"Y": 0.0},
            "exact",
            warnings=warnings,
            root_selection_policy="closest_to_prior",
        )
        predicted = _predict_from_abducted(ncm, abducted, {}, order, parents_map, warnings)
        assert abs(predicted["Y"]) < 1e-9

    def test_exact_nonlinear_numeric_solver_matches_expression_observation(self):
        ncm = _symbolic_expression_ncm()
        warnings: list[str] = []
        abducted = _abduce_exogenous(
            ncm,
            {"Y": 0.8},
            "exact",
            warnings=warnings,
            root_selection_policy="closest_to_prior",
        )
        order = _ncm_topological_order(ncm)
        predicted = _predict_from_abducted(ncm, abducted, {}, order, {}, warnings)
        assert abs(predicted["Y"] - 0.8) < 1e-5
        assert not any("falling back to exact" in warning for warning in warnings)

    def test_nonlinear_mcmc_and_variational_paths_are_real_approximations(self):
        ncm = _symbolic_expression_ncm()
        mcmc_warnings: list[str] = []
        variational_warnings: list[str] = []

        mcmc_noise = _abduce_exogenous(
            ncm,
            {"Y": 0.8},
            "mcmc",
            warnings=mcmc_warnings,
            root_selection_policy="closest_to_prior",
        )
        variational_noise = _abduce_exogenous(
            ncm,
            {"Y": 0.8},
            "variational",
            warnings=variational_warnings,
            root_selection_policy="closest_to_prior",
        )

        order = _ncm_topological_order(ncm)
        mcmc_pred = _predict_from_abducted(ncm, mcmc_noise, {}, order, {}, mcmc_warnings)
        variational_pred = _predict_from_abducted(
            ncm, variational_noise, {}, order, {}, variational_warnings
        )

        assert abs(mcmc_pred["Y"] - 0.8) < 0.1
        assert abs(variational_pred["Y"] - 0.8) < 0.05
        assert any(
            "Metropolis-Hastings posterior approximation" in warning for warning in mcmc_warnings
        )
        assert any(
            "variational/Laplace approximation" in warning for warning in variational_warnings
        )
        assert not any(
            "falling back to exact" in warning for warning in mcmc_warnings + variational_warnings
        )


class TestAbduceExogenousMultiNode:
    def test_multi_node_simultaneous_abduction(self):
        """Multi-node abduction: recover all exogenous variables simultaneously."""
        ncm = NCMSpec(
            endogenous_vars=["X", "M", "Y"],
            exogenous_specs=[
                ExogenousSpec(variable="U_X", associated_endogenous="X"),
                ExogenousSpec(variable="U_M", associated_endogenous="M"),
                ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
            ],
            structural_equations=[
                StructuralEquation(
                    variable="X",
                    parents=[],
                    exogenous="U_X",
                    equation_type="linear",
                    equation_params={"intercept": 1.0, "coefficients": {}},
                ),
                StructuralEquation(
                    variable="M",
                    parents=["X"],
                    exogenous="U_M",
                    equation_type="linear",
                    equation_params={"intercept": 0.0, "coefficients": {"X": 2.0}},
                ),
                StructuralEquation(
                    variable="Y",
                    parents=["X", "M"],
                    exogenous="U_Y",
                    equation_type="linear",
                    equation_params={"intercept": -1.0, "coefficients": {"X": 1.0, "M": 0.5}},
                ),
            ],
            scm_spec=None,
            is_acyclic=True,
        )
        # X=3 → U_X=3-1=2, M=7 → U_M=7-2*3=1, Y=5 → U_Y=5-(-1+3+0.5*7)=5-5.5=-0.5
        evidence = {"X": 3.0, "M": 7.0, "Y": 5.0}
        warnings: list[str] = []
        noise = _abduce_exogenous(ncm, evidence, "exact", warnings=warnings)
        assert abs(noise["X"] - 2.0) < 1e-9
        assert abs(noise["M"] - 1.0) < 1e-9
        assert abs(noise["Y"] - (-0.5)) < 1e-9

        # Roundtrip: predict from abducted noise with no interventions should
        # recover evidence.
        order = _ncm_topological_order(ncm)
        parents_map = {eq.variable: eq.parents for eq in ncm.structural_equations}
        predicted = _predict_from_abducted(ncm, noise, {}, order, parents_map, warnings)
        assert abs(predicted["X"] - 3.0) < 1e-9
        assert abs(predicted["M"] - 7.0) < 1e-9
        assert abs(predicted["Y"] - 5.0) < 1e-9


class TestPredictFromAbducted:
    def test_predict_from_abducted_linear(self):
        ncm = _chain_ncm()
        order = _ncm_topological_order(ncm)
        from polisyos.foundry.methods.catalog.causal.gcm_query import _parents_by_node

        parents_map = _parents_by_node(ncm.scm_spec)
        warnings: list[str] = []
        # With U_Y = 0, Y = 0.5 + 2.0 * 1.0 = 2.5
        result = _predict_from_abducted(
            ncm, {"X": 0.0, "Y": 0.0}, {"X": 1.0}, order, parents_map, warnings
        )
        assert abs(result["Y"] - 2.5) < 1e-9

    def test_predict_intervention_overrides_equation(self):
        ncm = _chain_ncm()
        order = _ncm_topological_order(ncm)
        from polisyos.foundry.methods.catalog.causal.gcm_query import _parents_by_node

        parents_map = _parents_by_node(ncm.scm_spec)
        warnings: list[str] = []
        # do(Y=99.0) overrides structural equation
        result = _predict_from_abducted(
            ncm, {}, {"X": 1.0, "Y": 99.0}, order, parents_map, warnings
        )
        assert result["Y"] == 99.0


class TestCounterfactualWorld:
    def test_counterfactual_world_do_x_linear_chain(self):
        """Y_{do(X=x)} = 0.5 + 2.0 * x for deterministic chain."""
        ncm = _chain_ncm(noise_std=0.0)
        for x_val in [0.0, 1.0, 2.5, -1.0]:
            warnings: list[str] = []
            result = _counterfactual_world(ncm, {"X": x_val}, {}, "exact", warnings=warnings)
            expected_y = 0.5 + 2.0 * x_val
            assert abs(result["Y"] - expected_y) < 1e-9, f"Failed for X={x_val}"

    def test_counterfactual_world_respects_evidence(self):
        """Evidence pins factual world; counterfactual uses abducted U."""
        ncm = _chain_ncm(noise_std=0.0)
        # Factual: X=1.0, Y=5.0 → U_Y = 5.0 - (0.5 + 2.0*1.0) = 2.5
        # Counterfactual do(X=2.0): Y = 0.5 + 2.0*2.0 + 2.5 = 7.0
        evidence = {"X": 1.0, "Y": 5.0}
        warnings: list[str] = []
        result = _counterfactual_world(ncm, {"X": 2.0}, evidence, "exact", warnings=warnings)
        assert abs(result["Y"] - 7.0) < 1e-9


class TestParallelWorlds:
    @pytest.mark.parametrize(
        ("family", "parameters", "refusal"),
        [
            (MechanismFamily.EMPIRICAL, {"mean": 0.0, "std": 1.0}, "has no observed rows"),
            (
                MechanismFamily.PARAMETRIC_PRIOR,
                {"mean": 0.0, "std": -1.0},
                "invalid parametric prior",
            ),
        ],
    )
    def test_only_fully_replaced_root_can_omit_a_natural_draw(
        self, family: MechanismFamily, parameters: dict[str, float], refusal: str
    ) -> None:
        payload = _chain_ncm().model_dump(mode="python")
        payload["scm_spec"]["mechanisms"][0].update(family=family, family_params=parameters)
        ncm = NCMSpec.model_validate(payload)

        def run(interventions: list[dict[str, float]]) -> list[dict[str, np.ndarray]]:
            return _parallel_worlds(
                ncm,
                interventions,
                {},
                "exact",
                n_samples=3,
                rng=np.random.default_rng(11),
                warnings=[],
            )

        first, second = run([{"X": 1.0}, {"X": 2.0}])
        np.testing.assert_array_equal(second["Y"] - first["Y"], np.full(3, 2.0))
        for worlds in ([{}], [{"X": 1.0}, {}]):
            with pytest.raises(ValueError, match=refusal):
                run(worlds)

    @pytest.mark.parametrize("root", ["symbolic", "prior", "observed"])
    def test_same_seed_separate_worlds_match_paired_draws(self, root: str) -> None:
        """Changing a treatment must not change the noise of its descendants."""
        ncm = _symbolic_chain_ncm() if root == "symbolic" else _chain_ncm(noise_std=0.4)
        if root == "observed":
            payload = ncm.model_dump(mode="python")
            payload["scm_spec"]["mechanisms"][0].update(
                family=MechanismFamily.EMPIRICAL,
                source=MechanismSource.DATA_FITTED,
                family_params={
                    "observed_samples": [0.0, 2.0],
                    "observed_samples_source": "synthetic paired fixture",
                    "observed_sample_alignment": "fixture row order",
                    "joint_sample_group": "paired fixture",
                    "observed_row_ids": ["fixture:0", "fixture:1"],
                },
            )
            ncm = NCMSpec.model_validate(payload)

        def draw(
            interventions: list[dict[str, float]], seed: int = 11
        ) -> list[dict[str, np.ndarray]]:
            return _parallel_worlds(
                ncm,
                interventions,
                {},
                "exact",
                n_samples=32,
                rng=np.random.default_rng(seed),
                warnings=[],
            )

        natural, treated = draw([{}, {"X": 1.0}])
        separate = draw([{"X": 1.0}])[0]
        np.testing.assert_array_equal(draw([{}])[0]["Y"], natural["Y"])
        np.testing.assert_array_equal(separate["Y"], treated["Y"])
        assert np.ptp(treated["Y"]) > 0
        assert not np.array_equal(treated["Y"], draw([{"X": 1.0}], seed=12)[0]["Y"])

    def test_parallel_worlds_k3_share_same_u(self):
        """K=3 worlds with different X values — should share noise."""
        ncm = _chain_ncm(noise_std=0.5)
        rng = np.random.default_rng(42)
        warnings: list[str] = []
        n_samples = 1000
        interventions = [{"X": 0.0}, {"X": 1.0}, {"X": 2.0}]
        worlds = _parallel_worlds(
            ncm, interventions, {}, "exact", n_samples=n_samples, rng=rng, warnings=warnings
        )

        assert len(worlds) == 3
        for w in worlds:
            assert "Y" in w
            assert len(w["Y"]) == n_samples
            assert np.all(np.isfinite(w["Y"]))

        # E[Y_{do(X=1)}] - E[Y_{do(X=0)}] ≈ 2.0 (the coefficient)
        diff = np.mean(worlds[1]["Y"]) - np.mean(worlds[0]["Y"])
        assert abs(diff - 2.0) < 0.15  # loose tolerance for MC

    def test_parallel_worlds_k1_observational(self):
        """Single world with empty intervention = observational."""
        ncm = _chain_ncm(noise_std=1.0)
        rng = np.random.default_rng(0)
        warnings: list[str] = []
        worlds = _parallel_worlds(ncm, [{}], {}, "exact", n_samples=500, rng=rng, warnings=warnings)
        assert len(worlds) == 1
        assert "Y" in worlds[0]
        assert len(worlds[0]["Y"]) == 500


class TestTwinNetworkFromNCM:
    def test_twin_network_doubles_variables(self):
        ncm = _chain_ncm()
        twin = _twin_network_from_ncm(ncm)
        assert len(twin.endogenous_vars) == 2 * len(ncm.endogenous_vars)
        assert "X__0" in twin.endogenous_vars
        assert "X__1" in twin.endogenous_vars
        assert "Y__0" in twin.endogenous_vars
        assert "Y__1" in twin.endogenous_vars

    def test_twin_network_scm_spec_is_none(self):
        ncm = _chain_ncm()
        twin = _twin_network_from_ncm(ncm)
        assert twin.scm_spec is None


class TestNCMEnginePureStep:
    def test_ncm_engine_pure_step_runs(self):
        ncm = _chain_ncm(noise_std=0.3)
        query_data = NCMQueryData(
            ncm_spec=ncm,
            evidence={"X": 1.0},
            interventions=[{"X": 0.0}, {"X": 1.0}],
            query_vars=["Y"],
            n_samples=200,
        )
        result = NCMEngineMethod.pure_step(
            {"ncm_query_data": query_data},
            {"__seed__": 7},
        )
        assert "counterfactual_result" in result
        cr = result["counterfactual_result"]
        assert cr["n_worlds"] == 2
        assert cr["n_samples"] == 200
        assert len(cr["world_summaries"]) == 2
        # Each world summary should have Y statistics
        for ws in cr["world_summaries"]:
            assert "Y" in ws
            assert math.isfinite(ws["Y"]["mean"])

    def test_missing_intervention_and_explicit_zero_are_distinct(self):
        """An omitted action preserves the natural law; do(X=0) fixes the value."""
        ncm = _chain_ncm(noise_std=0.0)

        def run(interventions: list[dict[str, float]]) -> dict:
            query_data = NCMQueryData(
                ncm_spec=ncm,
                interventions=interventions,
                query_vars=["X", "Y"],
                n_samples=32,
            )
            result = NCMEngineMethod.pure_step(
                {"ncm_query_data": query_data},
                {"__seed__": 41},
            )
            return result["counterfactual_result"]["world_summaries"][0]

        natural_world = run([])
        explicit_noop_world = run([{}])
        zero_intervention_world = run([{"X": 0.0}])

        assert natural_world == explicit_noop_world
        assert natural_world["X"]["mean"] != zero_intervention_world["X"]["mean"]
        assert zero_intervention_world["X"]["mean"] == 0.0
        assert natural_world["Y"]["mean"] == pytest.approx(0.5 + 2.0 * natural_world["X"]["mean"])
        assert zero_intervention_world["Y"]["mean"] == pytest.approx(0.5)

    def test_parallel_intervention_factorial_matches_interaction_oracle(self):
        """Four same-seed worlds recover the independent structural interaction."""
        ncm = NCMSpec(
            endogenous_vars=["A", "B", "Y"],
            exogenous_specs=[
                ExogenousSpec(variable="U_A", associated_endogenous="A"),
                ExogenousSpec(variable="U_B", associated_endogenous="B"),
                ExogenousSpec(variable="U_Y", associated_endogenous="Y"),
            ],
            structural_equations=[
                StructuralEquation(
                    variable="A",
                    parents=[],
                    exogenous="U_A",
                    equation_type="linear",
                    equation_params={"intercept": 0.0, "coefficients": {}},
                ),
                StructuralEquation(
                    variable="B",
                    parents=[],
                    exogenous="U_B",
                    equation_type="linear",
                    equation_params={"intercept": 0.0, "coefficients": {}},
                ),
                StructuralEquation(
                    variable="Y",
                    parents=["A", "B"],
                    exogenous="U_Y",
                    equation_type="nonlinear",
                    equation_params={
                        "intercept": 1.0,
                        "coefficients": {"A": 2.0, "B": 3.0},
                        "noise_expression": "deterministic + 4.0 * A * B + u",
                    },
                ),
            ],
            is_acyclic=True,
        )
        query_data = NCMQueryData(
            ncm_spec=ncm,
            interventions=[
                {"A": 0.0, "B": 0.0},
                {"A": 1.0, "B": 0.0},
                {"A": 0.0, "B": 1.0},
                {"A": 1.0, "B": 1.0},
            ],
            query_vars=["Y"],
            n_samples=32,
        )

        result = NCMEngineMethod.pure_step(
            {"ncm_query_data": query_data},
            {"__seed__": 73},
        )["counterfactual_result"]
        baseline, a_only, b_only, both = result["world_summaries"]

        interaction = (
            both["Y"]["mean"] - a_only["Y"]["mean"] - b_only["Y"]["mean"] + baseline["Y"]["mean"]
        )
        assert result["n_worlds"] == 4
        assert interaction == pytest.approx(4.0)

    def test_ncm_engine_output_is_serializable(self):
        ncm = _chain_ncm()
        query_data = NCMQueryData(
            ncm_spec=ncm,
            interventions=[{"X": 1.0}],
            n_samples=100,
        )
        result = NCMEngineMethod.pure_step({"ncm_query_data": query_data}, {"__seed__": 1})
        # Should be JSON-serializable
        dumped = json.dumps(result["counterfactual_result"])
        reloaded = json.loads(dumped)
        assert reloaded["n_worlds"] == 1

    def test_nonfinite_scalar_draw_is_typed_separately_from_bad_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        query_data = NCMQueryData(
            ncm_spec=_chain_ncm(),
            interventions=[{"X": 0.0}],
            query_vars=["Y"],
            n_samples=1,
        )
        message = "ncm world summary must contain finite scalar draws: Y"
        assert NCMEngineMethod.NonFiniteScalarDrawError is NCMNonFiniteScalarDrawError
        monkeypatch.setattr(
            ncm_engine,
            "_parallel_worlds",
            lambda *_args, **_kwargs: [{"Y": [math.nan]}],
        )
        with pytest.raises(NCMNonFiniteScalarDrawError, match=message) as nonfinite:
            NCMEngineMethod.pure_step({"ncm_query_data": query_data}, {})
        assert nonfinite.value.outcome_variable == "Y"

        monkeypatch.setattr(
            ncm_engine,
            "_parallel_worlds",
            lambda *_args, **_kwargs: [{"Y": [[1.0]]}],
        )
        with pytest.raises(ValueError, match=message) as malformed:
            NCMEngineMethod.pure_step({"ncm_query_data": query_data}, {})
        assert type(malformed.value) is ValueError

    def test_ncm_engine_registered(self):
        from polisyos.foundry.methods.catalog.causal import ensure_causal_methods_registered
        from polisyos.foundry.methods.registry import MethodRegistry

        MethodRegistry.reset_instance()
        ensure_causal_methods_registered()
        reg = MethodRegistry.get_instance()
        # NCMEngineMethod should be findable
        all_sigs = reg.list_all()
        names = [s.fqn for s in all_sigs]
        matches = [name for name in names if "ncm_engine" in name]
        assert len(matches) >= 1, f"NCMEngineMethod not found in registry; found: {names}"
        MethodRegistry.reset_instance()


class TestNCMSpecValidation:
    def test_ncm_spec_validation_missing_exo_raises(self):
        """model_validator should raise when equation has no matching ExogenousSpec."""
        with pytest.raises(ValueError, match="no ExogenousSpec"):
            NCMSpec(
                endogenous_vars=["X", "Y"],
                exogenous_specs=[
                    ExogenousSpec(variable="U_X", associated_endogenous="X"),
                    # Missing U_Y for Y!
                ],
                structural_equations=[
                    StructuralEquation(
                        variable="X", parents=[], exogenous="U_X", equation_type="linear"
                    ),
                    StructuralEquation(
                        variable="Y", parents=["X"], exogenous="U_Y", equation_type="linear"
                    ),
                ],
            )

    def test_ncm_spec_schema_round_trip(self):
        ncm = _chain_ncm()
        dumped = ncm.model_dump(mode="json")
        restored = NCMSpec.model_validate(dumped)
        assert restored.endogenous_vars == ncm.endogenous_vars
        assert len(restored.structural_equations) == len(ncm.structural_equations)


def test_ncm_summary_does_not_sample_auxiliary_ambient_quantile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = NCMQueryData(
        ncm_spec=_symbolic_chain_ncm(),
        evidence={},
        interventions=[{"X": 0.0}],
        query_vars=["Y"],
        n_samples=32,
    )

    def auxiliary_quantile(*args, **kwargs):
        raise AssertionError("auxiliary global normal draws are not a quantile")

    monkeypatch.setattr(np.random, "standard_normal", auxiliary_quantile)
    results = []
    for ambient_seed in (1, 999):
        np.random.seed(ambient_seed)
        before = np.random.get_state()
        output = NCMEngineMethod.pure_step(
            {"ncm_query_data": query}, {"__seed__": 7, "confidence_level": 0.95}
        )["counterfactual_result"]
        after = np.random.get_state()
        assert before[0] == after[0]
        np.testing.assert_array_equal(before[1], after[1])
        assert before[2:] == after[2:]
        output.pop("computation_time_seconds")
        results.append(output)
    assert results[0] == results[1]


@pytest.mark.parametrize(
    "confidence", [0.0, 1.0, -0.1, 1.1, float("nan"), float("inf"), float("-inf")]
)
def test_ncm_invalid_confidence_refuses_before_world_sampling(
    monkeypatch: pytest.MonkeyPatch, confidence: float
) -> None:
    import polisyos.foundry.methods.catalog.causal.ncm_engine as module

    def forbidden(*args, **kwargs):
        raise AssertionError("invalid confidence reached model sampling")

    monkeypatch.setattr(module, "_parallel_worlds", forbidden)
    query = NCMQueryData(ncm_spec=_chain_ncm(), n_samples=2)
    with pytest.raises(ValueError, match="confidence_level"):
        module.NCMEngineMethod.pure_step(
            {"ncm_query_data": query}, {"confidence_level": confidence}
        )


@pytest.mark.parametrize(
    "n_samples, confidence, reason",
    [
        (1, 0.95, "singleton_monte_carlo_mean"),
        (8, np.nextafter(0.0, 1.0), "normal_quantile_not_representable"),
    ],
)
def test_ncm_unavailable_interval_preserves_actual_mean_and_sample_count(
    n_samples: int, confidence: float, reason: str
) -> None:
    query = NCMQueryData(
        ncm_spec=_symbolic_chain_ncm(),
        evidence={},
        interventions=[{"X": 1.0}],
        query_vars=["Y"],
        n_samples=n_samples,
    )
    output = NCMEngineMethod.pure_step(
        {"ncm_query_data": query}, {"__seed__": 7, "confidence_level": confidence}
    )["counterfactual_result"]
    summary = output["world_summaries"][0]["Y"]
    assert output["schema_version"] == "2.0"
    assert summary["n_samples"] == n_samples
    assert math.isfinite(summary["mean"]) and math.isfinite(summary["std"])
    assert summary["ci_lower"] is None and summary["ci_upper"] is None
    assert summary["interval_status"] == "not_estimated"
    assert reason in summary["interval_limitations"]


@pytest.mark.parametrize("confidence", [0.5, 0.8, 0.95, 0.99, np.nextafter(1.0, 0.0)])
def test_ncm_normal_reference_interval_uses_confidence_and_independent_tail_oracle(
    confidence: float,
) -> None:
    # DEC-SIM-03-02: binary64,32 actual model draws,one world. This validates
    # deterministic normal-reference arithmetic, not empirical CI coverage.
    query = NCMQueryData(
        ncm_spec=_symbolic_chain_ncm(),
        evidence={},
        interventions=[{"X": 1.0}],
        query_vars=["Y"],
        n_samples=32,
    )
    output = NCMEngineMethod.pure_step(
        {"ncm_query_data": query}, {"__seed__": 7, "confidence_level": confidence}
    )["counterfactual_result"]
    point = output["world_summaries"][0]["Y"]
    assert point["std"] > 0.0
    assert point["interval_status"] == "descriptive_unqualified"
    assert point["interval_profile"] == "ncm_normal_reference_mean_ddof0.v1"
    assert "coverage_not_established" in point["interval_limitations"]
    z = (point["mean"] - point["ci_lower"]) * math.sqrt(32) / point["std"]
    target_tail = (1.0 - confidence) / 2.0
    observed_tail = math.erfc(z / math.sqrt(2.0)) / 2.0
    # Reconstructing z through endpoint subtraction and erfc amplifies a few
    # binary64 rounding steps by at most the q<=9 tail conditioning here.
    assert abs(observed_tail - target_tail) <= 2048 * np.finfo(float).eps * target_tail
    assert point["ci_upper"] >= point["mean"] >= point["ci_lower"]


def test_causal_engine_preserves_versioned_unavailable_ncm_interval() -> None:
    from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine

    query = NCMQueryData(
        ncm_spec=_symbolic_chain_ncm(),
        evidence={"X": 1.0, "Y": 3.0},
        interventions=[{"X": 2.0}],
        query_vars=["Y"],
        n_samples=1,
    )
    result = CausalEngine(registry=None, knowledge_base=None).counterfactual_query(
        query, query="counterfactual", evidence=dict(query.evidence)
    )
    restored = json.loads(json.dumps(result, allow_nan=False))
    assert restored["schema_version"] == "2.0"
    summary = restored["world_summaries"][0]["Y"]
    assert summary["mean"] == 6.0
    assert summary["std"] == 0.0
    assert summary["n_samples"] == 1
    assert summary["ci_lower"] is summary["ci_upper"] is None
    assert summary["interval_status"] == "not_estimated"
    assert "coverage_not_established" in summary["interval_limitations"]


def test_ncm_summary_refuses_missing_empirical_root_rows() -> None:
    # The synthetic root prior above must not make an unobserved empirical
    # root silently admissible. Exercise the actual sampling boundary.
    payload = _chain_ncm().model_dump(mode="python")
    payload["scm_spec"]["mechanisms"][0]["family"] = MechanismFamily.EMPIRICAL
    query = NCMQueryData(ncm_spec=NCMSpec.model_validate(payload), n_samples=2)
    with pytest.raises(ValueError, match="empirical root 'X' has no observed rows"):
        NCMEngineMethod.pure_step({"ncm_query_data": query}, {"__seed__": 7})
