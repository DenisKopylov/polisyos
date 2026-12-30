from __future__ import annotations

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal import ensure_causal_methods_registered
from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.estimand_compiler import compile_estimand
from polisyos.foundry.methods.catalog.causal.kernel_lowering import build_kernel_estimator_spec
from polisyos.foundry.methods.catalog.causal.kernel_methods import (
    FitDensityRatio,
    KernelCMEPluginEstimator,
    KernelEffectTest,
    KernelTransportEstimator,
)
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.analytics.causal import EstimationStatus, ProofBundle
from polisyos.ir.analytics.estimand import make_backdoor_estimand, make_transport_reweight_estimand
from polisyos.ir.analytics.kernel_causal import load_kernel_estimator_spec


def _synthetic_state(seed: int = 7, n_obs: int = 160) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(n_obs, 2))
    logits = 0.8 * x[:, 0] - 0.3 * x[:, 1]
    probs = 1.0 / (1.0 + np.exp(-logits))
    treatment = rng.binomial(1, probs).astype(float)
    outcome = 0.9 * treatment + 0.5 * x[:, 0] + 0.2 * x[:, 1] + rng.normal(scale=0.35, size=n_obs)
    return {
        "covariates": x,
        "treatment": treatment,
        "outcome": outcome,
    }


def test_kernel_methods_register_under_kernel_namespaces() -> None:
    MethodRegistry.reset_instance()
    ensure_causal_methods_registered()
    registry = MethodRegistry.get_instance()

    kernel_names = {sig.name for sig in registry.query(namespace="causal.kernel")}
    nuisance_names = {sig.name for sig in registry.query(namespace="causal.kernel.nuisance")}

    assert {
        "cme_plugin",
        "frontdoor_cme",
        "transport_cme",
        "dr_cme",
        "kiv",
        "proximal_minimax",
        "kernel_semantics_diagnostics",
        "regularization_diagnostics",
        "effect_test",
        "refusal",
    }.issubset(kernel_names)
    assert {
        "fit_cme_y_given_xz",
        "fit_cme_m_given_x",
        "fit_cme_y_given_mx",
        "fit_density_ratio",
        "fit_propensity",
        "fit_kiv_first_stage",
        "fit_kiv_second_stage",
        "solve_proximal_bridge",
    }.issubset(nuisance_names)


def test_kernel_cme_plugin_returns_successful_distributional_report() -> None:
    ast = make_backdoor_estimand(
        treatment="T",
        outcome="Y",
        adjustment_set=("Z",),
        dataset_ref="ds1",
    )
    state = _synthetic_state()
    spec = build_kernel_estimator_spec(
        ast,
        shape="backdoor",
        identification_metadata={
            "kernel_lowering_requested": True,
            "distributional_query_kind": "interventional_law",
            "variable_roles": {"treatment": ("treatment",), "outcome": ("outcome",)},
        },
    )

    output = KernelCMEPluginEstimator.pure_step(
        state,
        {"kernel_spec": spec.model_dump(mode="json"), "__seed__": 11},
    )

    report = output["report"]
    assert report.status is EstimationStatus.SUCCESS
    assert output["kernel_report"]["effect_norm"] > 0.0
    assert output["result"]["characteristic"] is True


def test_kernel_compile_execute_and_audit_persists_kernel_spec(tmp_path) -> None:
    MethodRegistry.reset_instance()
    ensure_causal_methods_registered()
    registry = MethodRegistry.get_instance()
    store = FileSystemCAS(tmp_path / "cas")
    engine = CausalEngine(registry=registry, artifact_store=store)

    ast = make_backdoor_estimand(
        treatment="T",
        outcome="Y",
        adjustment_set=("Z",),
        dataset_ref="ds1",
    )
    recommendation, executor_graph = compile_estimand(
        ast,
        run_id="kernel-stage14",
        n_obs=160,
        identification_metadata={
            "kernel_lowering_requested": True,
            "kernel_template": "dr_cme",
            "distributional_query_kind": "interventional_law",
            "binary_treatment": True,
            "variable_roles": {"treatment": ("treatment",), "outcome": ("outcome",)},
        },
    )
    report, node_outputs = engine.estimate(executor_graph, _synthetic_state())

    assert recommendation.strategy.value == "dr_cme"
    assert report is not None
    assert report.status is EstimationStatus.SUCCESS

    bundle = engine.audit(
        None,
        report,
        run_id="kernel-stage14",
        executor_graph=executor_graph,
        node_outputs=node_outputs,
        proof_bundle=ProofBundle(
            proof_status="identified",
            proof_stratum="A0_trusted",
            theorem_family="id_algorithm",
            completeness_regime="complete",
            implementation_coverage="stage14.1",
            estimand_ast=ast.model_dump(mode="json"),
        ),
    )

    assert bundle.kernel_estimator_spec_ref is not None
    assert bundle.method_config["kernel_template"] == "dr_cme"
    assert bundle.diagnostic_scores["kernel_effect_norm"] > 0.0
    assert bundle.diagnostic_scores["kernel_characteristic"] == 1.0


def test_kernel_compile_execute_and_audit_persists_typed_refusal(tmp_path) -> None:
    MethodRegistry.reset_instance()
    ensure_causal_methods_registered()
    registry = MethodRegistry.get_instance()
    store = FileSystemCAS(tmp_path / "cas")
    engine = CausalEngine(registry=registry, artifact_store=store)

    ast = make_backdoor_estimand(
        treatment="T",
        outcome="Y",
        adjustment_set=("Z",),
        dataset_ref="ds1",
    ).model_copy(update={"identification_method": "iv"})
    recommendation, executor_graph = compile_estimand(
        ast,
        run_id="kernel-refusal-stage14",
        n_obs=160,
        identification_metadata={"kernel_lowering_requested": True},
    )

    report, node_outputs = engine.estimate(executor_graph, _synthetic_state())

    assert recommendation.strategy.value == "refuse"
    assert report is not None
    assert report.status is EstimationStatus.ASSUMPTION_FAILED
    assert report.status_reason == "kernel lowering blocked: operator_certificate_missing"
    refusal_outputs = [
        node_outputs[node.node_id]
        for node in executor_graph.nodes
        if node.method_fqn == "causal.kernel.refusal"
    ]
    assert len(refusal_outputs) == 1
    assert refusal_outputs[0]["result"] == {"blocking_reasons": ["operator_certificate_missing"]}

    bundle = engine.audit(
        None,
        report,
        run_id="kernel-refusal-stage14",
        executor_graph=executor_graph,
        node_outputs=node_outputs,
        proof_bundle=ProofBundle(
            proof_status="identified",
            proof_stratum="A0_trusted",
            theorem_family="iv_identification",
            completeness_regime="complete",
            implementation_coverage="stage14.1",
            estimand_ast=ast.model_dump(mode="json"),
        ),
    )

    assert bundle.kernel_estimator_spec_ref is not None
    refused_spec = load_kernel_estimator_spec(
        _ensure_ir_artifact_store(store), bundle.kernel_estimator_spec_ref
    )
    assert refused_spec.lowering_disposition.value == "proof_only"
    assert refused_spec.blocking_reasons == ("operator_certificate_missing",)
    assert bundle.method_config["kernel_lowering_disposition"] == "proof_only"


def _transport_params(**roles: tuple[str, ...]) -> dict:
    return {
        "kernel_spec": {
            "estimand_hash": "test-transport",
            "variable_roles": {"treatment": ("treatment",), "outcome": ("outcome",), **roles},
            "template": "transport_cme",
            "target_representation": "mean_embedding",
            "output_kernel": {"name": "rbf"},
        },
        "__seed__": 11,
    }


@pytest.mark.parametrize("target", [None, np.empty((0, 2)), [[0]], [[0, np.nan]]])
def test_transport_requires_an_observed_compatible_target(target) -> None:
    state = _synthetic_state(n_obs=16)
    if target is not None:
        state["target_covariates"] = np.asarray(target)
    output = KernelTransportEstimator.pure_step(state, _transport_params())
    assert output["report"].status is EstimationStatus.INPUT_INVALID
    assert "target" in output["report"].status_reason
    assert not output["kernel_report"]
    failed = FitDensityRatio.pure_step(state, _transport_params())
    assert failed["report"].status is EstimationStatus.INPUT_INVALID
    assert "target" in failed["report"].status_reason
    assert "density_ratio_weights" not in failed


def test_transport_averages_over_target_instead_of_zipping_source_weights() -> None:
    state = _synthetic_state(n_obs=16)
    rows = state["covariates"]
    target = np.repeat(rows[[0, 1]], [12, 4], axis=0)
    weights = np.arange(1, 17, dtype=float)

    def estimate(population, ratios):
        result = KernelTransportEstimator.pure_step(
            {**state, "population": population, "density_ratio_weights": ratios},
            _transport_params(target_covariates=("population",)),
        )
        assert result["report"].status is EstimationStatus.SUCCESS
        return result

    a = estimate(rows[[0]], weights)
    b = estimate(rows[[1]], weights)
    full = estimate(target, weights)
    reverse = estimate(target[::-1], weights)
    small = estimate(target[[0, 1, 2, -1]], weights[::-1])
    for key in ("mu_treated", "mu_control", "effect_embedding"):
        first, second = (np.array(out["kernel_effect"][key]) for out in (a, b))
        assert not np.allclose(first, second)
        reference = 0.75 * first + 0.25 * second
        for result in (full, reverse, small):
            np.testing.assert_allclose(result["kernel_effect"][key], reference, atol=1e-12)
    assert reverse["report"].confidence_interval == full["report"].confidence_interval
    assert full["kernel_report"]["target_sample_size"] == 16
    assert small["kernel_report"]["target_sample_size"] == 4


def test_density_ratio_corrects_domain_prior_and_requires_distinct_roles() -> None:
    state = _synthetic_state(n_obs=16)
    state["population"] = np.repeat(state["covariates"], 3, axis=0)
    params = _transport_params(target_covariates=("population",))
    weights = FitDensityRatio.pure_step(state, params)["density_ratio_weights"]
    np.testing.assert_allclose(weights, np.ones(16), atol=1e-9)
    canonical = {**state, "target_covariates": state["population"]}
    weights = FitDensityRatio.pure_step(canonical, _transport_params())["density_ratio_weights"]
    np.testing.assert_allclose(weights, np.ones(16), atol=1e-9)
    canonical["target_covariates"] = state["population"] + 1
    for inputs, options in [
        (canonical, params),
        (canonical, _transport_params(target_covariates=("absent",))),
        (state, _transport_params(target_covariates=("covariates",))),
    ]:
        output = KernelTransportEstimator.pure_step(inputs, options)
        assert output["report"].status is EstimationStatus.INPUT_INVALID
        failed = FitDensityRatio.pure_step(inputs, options)
        assert failed["report"].status is EstimationStatus.INPUT_INVALID
        assert "target" in failed["report"].status_reason


def test_kernel_norm_cannot_be_tested_against_scalar_mean_differences() -> None:
    state = _synthetic_state(n_obs=16)
    state["outcome"] *= 1.0e-6
    output = KernelEffectTest.pure_step(
        {**state, "kernel_effect": {"effect_norm": 1.0}}, _transport_params()
    )
    test = output["kernel_effect_test"]
    assert not test["passed"]
    assert test.get("p_value") is None
    assert test["status"] == "not_established"


def test_transport_population_reaches_compiled_kernel_and_audit(tmp_path) -> None:
    MethodRegistry.reset_instance()
    ensure_causal_methods_registered()
    store = FileSystemCAS(tmp_path / "cas")
    engine = CausalEngine(registry=MethodRegistry.get_instance(), artifact_store=store)
    ast = make_transport_reweight_estimand(treatment="T", outcome="Y", reweighting_vars=("Z",))
    recommendation, graph = compile_estimand(
        ast,
        run_id="kernel-transport",
        n_obs=16,
        identification_metadata={
            "kernel_lowering_requested": True,
            "kernel_template": "transport_cme",
            "distributional_query_kind": "interventional_law",
        },
    )
    assert recommendation.strategy.value == "kernel_transport_reweight"
    state = _synthetic_state(n_obs=16)
    denied, _ = engine.estimate(graph, state)
    assert denied is not None and denied.status is EstimationStatus.INPUT_INVALID
    assert "target" in denied.status_reason
    target = state["covariates"][[0, 0, 0, 1]]
    report, outputs = engine.estimate(graph, {**state, "target_covariates": target})
    assert report is not None and report.status is EstimationStatus.SUCCESS
    direct = KernelTransportEstimator.pure_step(
        {**state, "target_covariates": target}, _transport_params()
    )
    assert report.point_estimate == pytest.approx(direct["report"].point_estimate)
    revised, _ = engine.estimate(graph, {**state, "target_covariates": target[[0, 3, 3, 3]]})
    assert revised.status is EstimationStatus.SUCCESS
    assert revised.point_estimate != pytest.approx(report.point_estimate)
    bundle = engine.audit(
        None,
        report,
        run_id="kernel-transport",
        executor_graph=graph,
        node_outputs=outputs,
        proof_bundle=ProofBundle(
            proof_status="identified",
            proof_stratum="A0_trusted",
            theorem_family="transport",
            completeness_regime="complete",
            implementation_coverage="stage14.1",
            estimand_ast=ast.model_dump(mode="json"),
        ),
    )
    assert bundle.diagnostic_scores["kernel_effect_norm"] == pytest.approx(report.point_estimate)
    assert "kernel_effect_test_p_value" not in bundle.diagnostic_scores


@pytest.mark.parametrize(
    ("roles", "outcome_key"),
    [
        ({"target_covariates": ("Y",)}, "Y"),
        ({"outcome": ("X_target",)}, "X_target"),
        ({"outcome": ("target_covariates",)}, "target_covariates"),
        ({"target_covariates": ("treatment",)}, "Y"),
    ],
)
def test_compiled_transport_cannot_reuse_an_observed_role_as_target(
    roles, outcome_key, tmp_path
) -> None:
    MethodRegistry.reset_instance()
    ensure_causal_methods_registered()
    engine = CausalEngine(
        registry=MethodRegistry.get_instance(), artifact_store=FileSystemCAS(tmp_path / "cas")
    )
    ast = make_transport_reweight_estimand(treatment="T", outcome="Y", reweighting_vars=("Z",))
    _, graph = compile_estimand(
        ast,
        run_id="transport-roles",
        n_obs=16,
        identification_metadata={
            "kernel_lowering_requested": True,
            "kernel_template": "transport_cme",
            "distributional_query_kind": "interventional_law",
            "variable_roles": roles,
        },
    )
    state = _synthetic_state(n_obs=16)
    state["covariates"] = state["covariates"][:, :1]
    state[outcome_key] = state.pop("outcome")
    direct = KernelTransportEstimator.pure_step(state, _transport_params(**roles))
    assert direct["report"].status is EstimationStatus.INPUT_INVALID
    assert "target" in direct["report"].status_reason
    report, _ = engine.estimate(graph, state)
    assert report is not None and report.status is EstimationStatus.INPUT_INVALID
    assert "target" in report.status_reason


@pytest.mark.parametrize("replicas", [3, 1024])
def test_identical_populations_keep_unit_ratios_without_dense_row_weights(
    replicas: int, monkeypatch
) -> None:
    state = _synthetic_state(n_obs=4)
    state["covariates"] = np.zeros((4, 1))
    state["target_covariates"] = np.repeat(state["covariates"], replicas, axis=0)
    if replicas > 3:

        def no_dense_diagonal(*args, **kwargs):
            pytest.fail("overlap attempted to allocate an observation-by-observation matrix")

        monkeypatch.setattr(np, "diag", no_dense_diagonal)
    output = FitDensityRatio.pure_step(state, _transport_params())
    np.testing.assert_allclose(output["density_ratio_weights"], np.ones(4), atol=1e-9)
    assert output["result"]["ess_fraction"] == pytest.approx(1.0)
