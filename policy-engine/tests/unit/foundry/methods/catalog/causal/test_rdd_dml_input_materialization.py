from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pytest
from pydantic import ValidationError

from polisyos.foundry.methods.catalog.causal._econml_adapter import build_hte_data
from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.causal_engine.artifacts import (
    _ensure_readiness_registry,
)
from polisyos.foundry.methods.catalog.causal.diagnostics import PositivityDiagnostic
from polisyos.foundry.methods.catalog.causal.dml import DoubleMachineLearning
from polisyos.foundry.methods.catalog.causal.estimand_compiler import ExecutorGraph, ExecutorNode
from polisyos.foundry.methods.catalog.causal.id_engine import (
    IdentificationResult,
    IdentificationStatus,
)
from polisyos.foundry.methods.catalog.causal.protocols import (
    HTEObservationalData,
    RDDObservationalData,
)
from polisyos.foundry.methods.catalog.causal.rdd import RegressionDiscontinuity
from polisyos.foundry.methods.components.io import materialize_method_input
from polisyos.foundry.methods.selection.registry import registry_scope
from polisyos.ir.analytics.causal import CausalMethod, EstimationStatus
from polisyos.ir.analytics.estimand import make_backdoor_estimand


def _rdd_vectors() -> tuple[np.ndarray, np.ndarray, float]:
    running_variable = np.linspace(-1.0, 1.0, 201)
    cutoff = 0.2
    outcome = 0.4 * running_variable + 2.5 * (running_variable >= cutoff)
    return outcome, running_variable, cutoff


def _hte_payload() -> dict[str, np.ndarray]:
    n_obs = 40
    return {
        "outcome": np.linspace(0.0, 1.0, n_obs),
        "treatment": np.asarray([0, 1] * (n_obs // 2)),
        "covariates": np.column_stack((np.linspace(-1.0, 1.0, n_obs), np.ones(n_obs, dtype=float))),
    }


def test_rdd_bound_vectors_keep_cutoff_from_typed_fallback_and_reach_estimator() -> None:
    outcome, running_variable, cutoff = _rdd_vectors()
    fallback = RDDObservationalData(
        outcome=np.zeros_like(outcome),
        running_variable=np.zeros_like(running_variable),
        cutoff=cutoff,
    )

    state = materialize_method_input(
        method_class=RegressionDiscontinuity,
        signature=RegressionDiscontinuity.signature,
        bound_inputs={"outcome": outcome, "running_variable": running_variable},
        fallback_state=fallback,
    )

    assert isinstance(state, RDDObservationalData)
    assert state.cutoff == cutoff
    assert np.array_equal(state.outcome, outcome)
    assert np.array_equal(state.running_variable, running_variable)
    report = RegressionDiscontinuity.pure_step(
        state,
        {"bandwidth": 0.5, "kernel": "uniform", "manipulation_test": False},
    )["report"]
    assert report.status is EstimationStatus.SUCCESS
    assert report.point_estimate == pytest.approx(2.5, abs=1e-8)


def test_rdd_bound_vectors_without_any_cutoff_fail_closed() -> None:
    outcome, running_variable, _cutoff = _rdd_vectors()

    with pytest.raises(ValidationError, match="cutoff"):
        materialize_method_input(
            method_class=RegressionDiscontinuity,
            signature=RegressionDiscontinuity.signature,
            bound_inputs={"outcome": outcome, "running_variable": running_variable},
            fallback_state={},
        )


@pytest.mark.parametrize("structured", [False, True], ids=["mapping", "typed-model"])
def test_dml_input_materializer_preserves_existing_structured_hte_payloads(
    structured: bool,
) -> None:
    payload = _hte_payload()
    source: HTEObservationalData | dict[str, np.ndarray]
    source = HTEObservationalData(**payload) if structured else payload

    state = materialize_method_input(
        method_class=DoubleMachineLearning,
        signature=DoubleMachineLearning.signature,
        bound_inputs={"hte_data": source},
        fallback_state={},
    )

    assert isinstance(state, HTEObservationalData)
    adapted = build_hte_data(state)
    assert np.array_equal(adapted.y, payload["outcome"])
    assert np.array_equal(adapted.t, payload["treatment"])
    assert np.array_equal(adapted.x, payload["covariates"])


def test_dml_input_materializer_rejects_matrix_without_a_column_contract() -> None:
    payload = _hte_payload()
    matrix = np.column_stack((payload["outcome"], payload["treatment"], payload["covariates"]))

    with pytest.raises(ValidationError):
        materialize_method_input(
            method_class=DoubleMachineLearning,
            signature=DoubleMachineLearning.signature,
            bound_inputs={"hte_data": matrix},
            fallback_state={},
        )


def _dml_observations() -> dict[str, np.ndarray]:
    rng = np.random.default_rng(918)
    covariates = rng.normal(size=(500, 6))
    confounders = rng.normal(size=(500, 1))
    treatment_probability = 1.0 / (1.0 + np.exp(-0.5 * (covariates[:, 0] + confounders[:, 0])))
    treatment = (rng.random(500) < treatment_probability).astype(int)
    outcome = 1.4 * treatment + 0.6 * covariates[:, 0] + confounders[:, 0]
    outcome += rng.normal(scale=0.25, size=500)
    return {
        "outcome": outcome,
        "treatment": treatment,
        "covariates": covariates,
        "confounders": confounders,
    }


type _NativeDMLCase = tuple[CausalEngine, ExecutorGraph, ExecutorNode, ExecutorNode]


@pytest.fixture
def native_dml() -> Iterator[_NativeDMLCase]:
    with registry_scope():
        registry = _ensure_readiness_registry(None)
        assert registry is not None
        engine = CausalEngine(registry=registry)
        ident = IdentificationResult(
            status=IdentificationStatus.IDENTIFIED,
            estimand_ast=make_backdoor_estimand(
                treatment="T", outcome="Y", adjustment_set=tuple(f"Z{i}" for i in range(7))
            ),
            hedge_certificate=None,
            trace=[],
            required_distributions=[],
            proof_steps=[],
        )
        graph = engine.compile(ident, n_obs=500, covariate_dim=7)
        estimator = next(node for node in graph.nodes if node.method_fqn == "causal.hte.double_ml")
        positivity = next(node for node in graph.nodes if node.node_id in estimator.depends_on)
        assert positivity.method_fqn == "causal.diagnostics.positivity_check"
        yield engine, graph, estimator, positivity


@pytest.mark.parametrize("structured", [False, True], ids=["mapping", "typed-model"])
def test_native_dml_nested_input_matches_flat_fit_and_overlap(
    native_dml: _NativeDMLCase, structured: bool
) -> None:
    pytest.importorskip("econml.dml")
    engine, graph, estimator, positivity = native_dml
    observations = _dml_observations()
    legacy_flat = {
        "X": observations["covariates"],
        **{key: value for key, value in observations.items() if key != "covariates"},
    }
    nested = HTEObservationalData.model_validate(observations) if structured else observations
    flat_report, flat_outputs = engine.estimate(graph, legacy_flat)
    nested_report, nested_outputs = engine.estimate(graph, {"hte_data": nested})
    assert nested_report.status is EstimationStatus.SUCCESS
    assert flat_report.status is EstimationStatus.SUCCESS
    assert nested_report.method is CausalMethod.DOUBLE_ML
    assert nested_report.sample_size == flat_report.sample_size == 500
    assert nested_report.point_estimate == pytest.approx(1.4, abs=0.2)
    assert nested_report.point_estimate == pytest.approx(flat_report.point_estimate)
    assert nested_outputs[estimator.node_id]["report"] is nested_report
    expected_overlap = PositivityDiagnostic.pure_step(
        {
            "X": np.column_stack((observations["covariates"], observations["confounders"])),
            "treatment": observations["treatment"],
        },
        positivity.params,
    )["result"]
    assert flat_outputs[positivity.node_id]["result"] == expected_overlap
    assert nested_outputs[positivity.node_id]["result"] == expected_overlap


def test_native_dml_preflight_uses_selected_covariates_and_confounders(
    native_dml: _NativeDMLCase,
) -> None:
    engine, graph, _, positivity = native_dml
    observations = _dml_observations()
    conflicting_alias = observations["covariates"].copy()
    conflicting_alias[:, 0] = observations["treatment"]
    data = {**observations, "X": conflicting_alias}
    readiness, outputs = engine._run_readiness_preflight(
        executor_graph=graph, data_dict=data, sample_size=500, fallback_data_available=True
    )
    expected_overlap = PositivityDiagnostic.pure_step(
        {
            "X": np.column_stack((observations["covariates"], observations["confounders"])),
            "treatment": observations["treatment"],
        },
        positivity.params,
    )["result"]
    assert readiness.can_run_estimation
    assert outputs[positivity.node_id]["result"] == expected_overlap

    support_bound_by_confounder = {
        **observations,
        "confounders": observations["treatment"][:, None],
    }
    readiness, outputs = engine._run_readiness_preflight(
        executor_graph=graph,
        data_dict={"hte_data": support_bound_by_confounder},
        sample_size=4,
        fallback_data_available=False,
    )
    assert readiness.sample_size == 500
    assert not readiness.can_run_estimation
    assert "low_overlap_score" in readiness.blocking_reasons
    assert not outputs[positivity.node_id]["result"]["passes_positivity"]


def test_native_dml_does_not_probe_legacy_x_when_canonical_sample_is_invalid(
    native_dml: _NativeDMLCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, graph, estimator, _ = native_dml
    observations = _dml_observations()
    invalid = {**observations, "covariates": observations["covariates"][:-1]}
    invalid["X"] = observations["covariates"]

    def wrong_sample(*args: object) -> None:
        pytest.fail("positivity reached a sample the selected estimator could not consume")

    monkeypatch.setattr(PositivityDiagnostic, "pure_step", staticmethod(wrong_sample))
    readiness, outputs = engine._run_readiness_preflight(
        executor_graph=graph, data_dict=invalid, sample_size=500, fallback_data_available=True
    )
    assert not readiness.can_run_estimation
    assert outputs == {}
    report, outputs = engine.estimate(graph, invalid)
    assert report.status is EstimationStatus.INPUT_INVALID
    assert report.sample_size == 500
    assert report.metadata["failed_node_id"] == estimator.node_id
    assert list(outputs) == [estimator.node_id]
