"""Tests for Track G: CausalEngine Integration (G0–G6).

Tests cover:
  G0  – estimate() returns (report, node_outputs) tuple
  G1  – multi-domain source_domains routing to mz_id_algorithm
  G2  – _inject_diagnostic_nodes: PositivityDiagnostic always;
         SupportMismatchDiagnostic for TRANSPORT_REWEIGHT; idempotent
  G3  – sensitivity_result / diagnostic scores captured in EvidenceBundle
  G4  – CausalQueryValidator gate: ERROR → early NegativeCertificate
  G5  – skip_if_failed; nuisance-failure continuation; main-estimator break
  G6  – ProofStep enrichment; SuggestedExperiment fix in hedge cert
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
    EstimandShape,
    ExecutorGraph,
    ExecutorNode,
)
from polisyos.foundry.methods.catalog.causal.id_engine import (
    CtfQuery,
    IdentificationResult,
    IdentificationStatus,
    SourceDomain,
)
from polisyos.foundry.methods.selection.registry import registry_scope
from polisyos.ir.analytics.causal import CausalMethod, EstimationStatus
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
from polisyos.ir.analytics.estimand import make_backdoor_estimand
from polisyos.ir.analytics.evidence_bundle import EvidenceBundle
from polisyos.ir.analytics.interventions import (
    InterventionQuery,
    NodeIntervention,
    QueryTarget,
    QueryTargetKind,
    TransportIntervention,
    VariableAssignment,
)
from polisyos.ir.analytics.negative_certificate import (
    BlockingType,
    NegativeCertificate,
    SuggestedExperiment,
)
from polisyos.ir.analytics.query_validation_report import (
    QueryValidationReport,
    ValidationError,
    ValidationWarning,
)

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_dag(directed_edges: list[tuple[str, str]]) -> CausalGraphModel:
    nodes = list({n for e in directed_edges for n in e})
    edges = [
        CausalEdge(src=s, dst=d, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
        for s, d in directed_edges
    ]
    return CausalGraphModel(graph_type=GraphType.DAG, nodes=nodes, edges=edges)


def _minimal_ir(
    status: IdentificationStatus = IdentificationStatus.IDENTIFIED,
    estimand_ast: Any = None,
    proof_steps: list | None = None,
) -> IdentificationResult:
    return IdentificationResult(
        status=status,
        estimand_ast=estimand_ast,
        hedge_certificate=None,
        trace=[],
        required_distributions=[],
        proof_steps=proof_steps or [],
    )


def _make_graph() -> ExecutorGraph:
    return ExecutorGraph(nodes=(), edges=(), nuisance_schedule=(), run_id="test")


def _make_node(
    node_id: str = "n1",
    fqn: str = "causal.estimator.aipw",
    is_nuisance: bool = False,
    skip_if_failed: tuple = (),
) -> ExecutorNode:
    return ExecutorNode(
        node_id=node_id,
        method_fqn=fqn,
        method_version="1.0.0",
        params={},
        depends_on=(),
        reads_slots=(),
        writes_slots=(),
        is_nuisance=is_nuisance,
        dataset_ref=None,
        skip_if_failed=skip_if_failed,
    )


def _make_executor_graph(
    nodes: tuple = (),
    nuisance_schedule: tuple = (),
    run_id: str = "run1",
) -> ExecutorGraph:
    return ExecutorGraph(
        nodes=nodes,
        edges=(),
        nuisance_schedule=nuisance_schedule,
        total_folds=1,
        run_id=run_id,
        warnings=(),
    )


def _make_registry(node_behaviors: dict[str, Any]) -> MagicMock:
    """Build a mock MethodRegistry.

    node_behaviors: {method_fqn (without version): output_dict | Exception instance}
    """
    registry = MagicMock()

    def _get(fqn_full: str) -> MagicMock:
        fqn = fqn_full.split("@")[0]
        behavior = node_behaviors.get(fqn, {})
        method = MagicMock()
        if isinstance(behavior, Exception):
            method.pure_step.side_effect = behavior
        else:
            method.pure_step.return_value = behavior
        return method

    registry.get.side_effect = _get
    return registry


def _error_val_report() -> QueryValidationReport:
    return QueryValidationReport(
        is_valid=False,
        errors=(ValidationError(code="TREATMENT_MISSING", message="Treatment X not in graph"),),
    )


def _warning_val_report() -> QueryValidationReport:
    return QueryValidationReport(
        is_valid=True,
        errors=(),
        warnings=(ValidationWarning(code="SMALL_SAMPLE", message="n<50"),),
    )


def _clean_val_report() -> QueryValidationReport:
    return QueryValidationReport(is_valid=True)


# ---------------------------------------------------------------------------
# G0: estimate() returns tuple
# ---------------------------------------------------------------------------


class TestG0EstimateReturnType:
    def test_estimate_returns_two_tuple(self):
        """G0: estimate() returns (last_report, node_outputs) tuple."""
        node = _make_node(node_id="n1", fqn="causal.estimator.aipw")
        graph = _make_executor_graph(nodes=(node,))
        mock_report = MagicMock()
        registry = _make_registry({"causal.estimator.aipw": {"report": mock_report}})

        engine = CausalEngine(registry=registry)
        result = engine.estimate(graph, {})

        assert isinstance(result, tuple)
        assert len(result) == 2
        report, node_outputs = result
        assert report is mock_report
        assert "n1" in node_outputs

    def test_estimate_node_outputs_contain_raw_output(self):
        """G0: node_outputs maps node_id → pure_step output dict."""
        node = _make_node(node_id="my_node", fqn="causal.estimator.tmle")
        graph = _make_executor_graph(nodes=(node,))
        raw_output = {"report": MagicMock(), "extra_key": 42}
        registry = _make_registry({"causal.estimator.tmle": raw_output})

        engine = CausalEngine(registry=registry)
        _, node_outputs = engine.estimate(graph, {})

        assert "my_node" in node_outputs
        assert node_outputs["my_node"]["extra_key"] == 42


@pytest.fixture
def native_causal_engine() -> Iterator[CausalEngine]:
    from polisyos.foundry.methods.catalog.causal.causal_engine.artifacts import (
        _ensure_readiness_registry,
    )

    with registry_scope():
        registry = _ensure_readiness_registry(None)
        assert registry is not None
        yield CausalEngine(registry=registry)


def _native_backdoor_graph(
    engine: CausalEngine, n_covariates: int
) -> tuple[IdentificationResult, ExecutorGraph, ExecutorNode]:
    ast = make_backdoor_estimand(
        treatment="T",
        outcome="Y",
        adjustment_set=tuple(f"Z{i}" for i in range(n_covariates)),
    )
    identification = _minimal_ir(estimand_ast=ast)
    graph = engine.compile(identification, n_obs=500)
    node = next(
        node
        for node in graph.nodes
        if node.method_fqn in {"causal.treatment_effects.aipw", "causal.hte.double_ml"}
    )
    return identification, graph, node


def _native_backdoor_data(n_covariates: int) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(111)
    covariates = rng.normal(size=(500, n_covariates))
    treatment = (rng.random(500) < 1 / (1 + np.exp(-0.4 * covariates[:, 0]))).astype(float)
    outcome = 1.3 * treatment + 0.7 * covariates[:, 0] + rng.normal(scale=0.5, size=500)
    return {"X": covariates, "treatment": treatment, "outcome": outcome}


def test_estimate_executes_native_aipw_with_held_out_nuisance_predictions(
    native_causal_engine: CausalEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.foundry.methods.catalog.causal import tmle_core

    _, graph, estimator = _native_backdoor_graph(native_causal_engine, 1)
    estimator.params.update(
        propensity_backend="logistic",
        outcome_backend="linear",
        n_repeats=1,
        calibration_mode="none",
        ci_mode="wald",
    )
    data = _native_backdoor_data(1)
    fit = tmle_core._fit_crossfit_fold
    fitted: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def observe_fit(**kwargs: Any) -> dict[str, Any]:
        result = fit(**kwargs)
        fitted.append((kwargs, result))
        return result

    monkeypatch.setattr(tmle_core, "_fit_crossfit_fold", observe_fit)
    report, outputs = native_causal_engine.estimate(graph, data)
    native_output = outputs[estimator.node_id]
    assert report is native_output["report"]
    assert report.status is EstimationStatus.SUCCESS
    assert report.method is CausalMethod.AIPW
    assert report.point_estimate == pytest.approx(1.3, abs=0.25)
    assert native_output["result"]["nuisance_contract"]["random_seed"] == 42
    assert len(fitted) == graph.total_folds == 5
    test_rows = np.concatenate([kwargs["test_idx"] for kwargs, _ in fitted])
    np.testing.assert_array_equal(np.sort(test_rows), np.arange(500))
    for kwargs, _ in fitted:
        assert not np.intersect1d(kwargs["fit_idx"], kwargs["test_idx"]).size
        assert not np.intersect1d(kwargs["calib_idx"], kwargs["test_idx"]).size

    first_fold, first_result = fitted[0]
    held_out_changed = data["outcome"].copy()
    held_out_changed[first_fold["test_idx"]] += 15 * data["X"][first_fold["test_idx"], 0]
    fitted.clear()
    _, held_out_outputs = native_causal_engine.estimate(
        graph, {**data, "outcome": held_out_changed}
    )
    assert estimator.node_id in held_out_outputs
    held_out_fold, held_out_result = fitted[0]
    np.testing.assert_array_equal(held_out_fold["test_idx"], first_fold["test_idx"])
    for arm in ("mu0", "mu1"):
        np.testing.assert_allclose(held_out_result[arm], first_result[arm], atol=1e-12, rtol=1e-12)

    fit_changed = data["outcome"].copy()
    fit_changed[first_fold["fit_idx"]] += 2 * data["X"][first_fold["fit_idx"], 0]
    fitted.clear()
    _, fit_outputs = native_causal_engine.estimate(graph, {**data, "outcome": fit_changed})
    assert estimator.node_id in fit_outputs
    assert np.max(np.abs(fitted[0][1]["mu1"] - first_result["mu1"])) > 0.1


def test_estimate_returns_typed_failure_for_incomplete_native_aipw_input(
    native_causal_engine: CausalEngine,
) -> None:
    identification, graph, estimator = _native_backdoor_graph(native_causal_engine, 1)
    data = _native_backdoor_data(1)
    del data["outcome"]
    report, outputs = native_causal_engine.estimate(graph, data)

    assert report.status is EstimationStatus.INPUT_INVALID
    assert report.method is CausalMethod.AIPW
    assert report.metadata["failed_node_id"] == estimator.node_id
    assert report.point_estimate is None and report.confidence_interval is None
    assert report.sample_size == 500
    assert outputs[estimator.node_id]["report"] is report
    assert outputs[estimator.node_id]["warnings"] == [report.status_reason]
    assert set(outputs).isdisjoint(node.node_id for node in graph.nodes[2:])
    bundle = native_causal_engine.audit(
        identification, report, run_id="failed-fit", executor_graph=graph, node_outputs=outputs
    )
    failure = next(step for step in bundle.estimation_steps if step.node_id == estimator.node_id)
    assert failure.warnings == (report.status_reason,)


def test_estimate_delivers_strict_hte_data_to_native_dml(
    native_causal_engine: CausalEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.foundry.methods.catalog.causal._econml_adapter import ECONML_AVAILABLE
    from polisyos.foundry.methods.catalog.causal.dml import DoubleMachineLearning
    from polisyos.foundry.methods.catalog.causal.protocols import HTEObservationalData

    _, graph, estimator = _native_backdoor_graph(native_causal_engine, 6)
    data = _native_backdoor_data(6)
    run_native = DoubleMachineLearning.pure_step
    seen: list[HTEObservationalData] = []

    def observe_input(state: HTEObservationalData, params: Any) -> dict[str, Any]:
        seen.append(state)
        assert params["cv_folds"] == graph.total_folds == 5
        assert params["random_state"] == 42
        return run_native(state, params)

    monkeypatch.setattr(DoubleMachineLearning, "pure_step", staticmethod(observe_input))
    report, outputs = native_causal_engine.estimate(graph, data)
    assert len(seen) == 1
    assert isinstance(seen[0], HTEObservationalData)
    np.testing.assert_array_equal(seen[0].covariates, data["X"])
    assert report is outputs[estimator.node_id]["report"]
    assert report.method is CausalMethod.DOUBLE_ML
    if ECONML_AVAILABLE:
        assert report.status is EstimationStatus.SUCCESS
        assert report.point_estimate == pytest.approx(1.3, abs=0.25)
    else:
        assert report.status is EstimationStatus.NUMERICAL_FAILURE
        assert "Double ML backend unavailable" in report.status_reason
        assert report.point_estimate is None and report.confidence_interval is None
        assert set(outputs).isdisjoint(node.node_id for node in graph.nodes[2:])


def test_estimate_refuses_misaligned_dml_input_without_falling_back_to_x(
    native_causal_engine: CausalEngine,
) -> None:
    _, graph, estimator = _native_backdoor_graph(native_causal_engine, 6)
    data = _native_backdoor_data(6)
    report, outputs = native_causal_engine.estimate(graph, {**data, "covariates": data["X"][:-1]})

    assert report.status is EstimationStatus.INPUT_INVALID
    assert report.method is CausalMethod.DOUBLE_ML
    assert report.metadata["failed_node_id"] == estimator.node_id
    assert report.point_estimate is None and report.confidence_interval is None
    assert outputs[estimator.node_id]["report"] is report
    assert set(outputs).isdisjoint(node.node_id for node in graph.nodes[2:])


# ---------------------------------------------------------------------------
# G1: Multi-domain mz_id routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra_edge", [("X", "C"), ("C", "Y"), ("Y", "C"), ("C", "X")])
def test_idc_distribution_is_not_a_population_effect(
    native_causal_engine: CausalEngine, extra_edge: tuple[str, str]
) -> None:
    graph = _make_dag([("X", "Y"), extra_edge])
    query = InterventionQuery(
        target=QueryTarget(
            target_kind=QueryTargetKind.CONDITIONAL_DISTRIBUTION,
            outcome_variables=("Y",),
            conditioning=("C",),
        ),
        intervention=NodeIntervention(assignments=(VariableAssignment(variable="X", value=1),)),
    )
    data = _native_backdoor_data(1)
    data["X"] = (data["X"] > 0).astype(float)
    data["outcome"] += 2 * data["treatment"] * (data["X"][:, 0] - 0.5)
    report, audit, _ = native_causal_engine.run(
        "X", "Y", graph, data, n_obs=500, intervention_query=query
    )
    assert report is None
    assert audit.estimand_ast["identification_method"] == "idc"
    (step,) = audit.compilation_steps
    assert step.estimation_strategy == "refuse"
    assert step.estimand_shape == "conditional_distribution"
    assert "idc_conditional_law_execution_unavailable" in step.compiler_warnings
    assert not audit.estimation_steps


def test_idc_scope_survives_compiler_overrides(native_causal_engine: CausalEngine) -> None:
    from polisyos.foundry.methods.catalog.causal.estimand_compiler import (
        compile_estimand,
        compile_to_method_dag_nodes,
    )

    graph = _make_dag([("X", "Y"), ("C", "X")])
    identified = native_causal_engine.identify("X", "Y", graph, conditions=frozenset({"C"}))
    assert isinstance(identified, IdentificationResult)
    ast = identified.estimand_ast
    assert ast is not None and ast.identification_method == "idc"
    _, plan = compile_estimand(ast, run_id="idc", force_recursive=True)
    assert "idc_conditional_law_execution_unavailable" in plan.warnings
    ordinary = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("C",))
    recommendation, allowed = compile_estimand(ordinary, run_id="ate", n_obs=500)
    assert any(node.method_fqn == "causal.treatment_effects.aipw" for node in allowed.nodes)
    rebound = compile_to_method_dag_nodes(ast, recommendation, run_id="rebound")
    assert not rebound.nodes
    assert rebound.warnings == plan.warnings

    from polisyos.foundry.methods.catalog.causal.ast_lowerer import recursive_compile

    direct = recursive_compile(ast, run_id="direct", proof_steps=list(identified.proof_steps))
    assert not direct.nodes
    assert direct.warnings == plan.warnings
    assert direct.proof_steps == tuple(identified.proof_steps)


class TestG1MultiDomainRouting:
    def test_source_domains_len_gt1_routes_to_mz_id(self):
        """G1: source_domains=[d1, d2] → mz_id_algorithm called with that list."""
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        d1, d2 = MagicMock(), MagicMock()
        identified = _minimal_ir()

        with patch(
            "polisyos.foundry.methods.catalog.causal.causal_engine.mz_id_algorithm",
            return_value=identified,
        ) as mock_mz:
            result = engine.identify("X", "Y", graph, source_domains=[d1, d2])

        mock_mz.assert_called_once()
        assert mock_mz.call_args.kwargs["source_domains"] == [d1, d2]
        assert isinstance(result, IdentificationResult)

    def test_single_unqualified_source_falls_through_to_standard(self):
        """The legacy unqualified single-source call uses ordinary ID."""
        engine = CausalEngine()
        graph = _make_dag([("Z", "X"), ("X", "Y"), ("Z", "Y")])
        identified = _minimal_ir()

        with (
            patch(
                "polisyos.foundry.methods.catalog.causal.causal_engine.mz_id_algorithm",
            ) as mock_mz,
            patch(
                "polisyos.foundry.methods.catalog.causal.causal_engine.id_with_oracle_fallback",
                return_value=identified,
            ),
        ):
            engine.identify("X", "Y", graph, source_domains=[SourceDomain(domain_id="obs")])

        mock_mz.assert_not_called()

    def test_single_experimental_source_preserves_its_declared_regime(self):
        engine = CausalEngine()
        graph = _make_dag([("X", "M"), ("M", "Y")])
        exact = SourceDomain(
            domain_id="trial", dataset_ref="ds:trial", z_interventions=frozenset({"X"})
        )
        surrogate = SourceDomain(
            domain_id="trial", dataset_ref="ds:trial", z_interventions=frozenset({"M"})
        )

        identified = engine.identify("X", "Y", graph, source_domains=[exact])
        assert isinstance(identified, IdentificationResult)
        assert identified.status is IdentificationStatus.IDENTIFIED
        assert identified.required_distributions[0].intervention_set == ("X",)

        unresolved = engine.identify("X", "Y", graph, source_domains=[surrogate])
        assert isinstance(unresolved, IdentificationResult)
        assert unresolved.status is IdentificationStatus.ORACLE_NEEDED
        assert unresolved.metadata["limitation_reason"] == "z_experimental_derivation_unsupported"
        assert unresolved.estimand_ast is None
        assert unresolved.hedge_certificate is None

    def test_selection_on_experimental_outcome_preserves_oracle_needed(self):
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])

        unresolved = engine.identify(
            "X",
            "Y",
            graph,
            s_nodes=["Y"],
            z_interventions=frozenset({"X"}),
            dataset_ref="ds:trial",
        )

        assert isinstance(unresolved, IdentificationResult)
        assert unresolved.status is IdentificationStatus.ORACLE_NEEDED
        assert unresolved.metadata["limitation_reason"] == "mz_experimental_transport_unsupported"
        assert unresolved.hedge_certificate is None

    @pytest.mark.parametrize("with_observations", [False, True])
    def test_request_wide_selection_reaches_every_trial_and_observational_source(
        self, with_observations: bool
    ) -> None:
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        domains = [
            SourceDomain(
                domain_id="trial", dataset_ref="ds:trial", z_interventions=frozenset({"X"})
            )
        ]
        if with_observations:
            domains.append(SourceDomain(domain_id="observations", dataset_ref="ds:obs"))

        blocked = engine.identify("X", "Y", graph, source_domains=domains, s_nodes=["Y"])

        assert isinstance(blocked, IdentificationResult)
        assert blocked.status is IdentificationStatus.ORACLE_NEEDED
        assert blocked.estimand_ast is None
        assert blocked.hedge_certificate is None
        assert not blocked.required_distributions
        if with_observations:
            assert blocked.metadata["limitation_reason"] == "mz_source_domain_failures_disagree"
            assert blocked.metadata["candidate_domain_ids"] == ["observations", "trial"]
        else:
            assert blocked.metadata["limitation_reason"] == "mz_experimental_transport_unsupported"

        unshifted = engine.identify("X", "Y", graph, source_domains=domains)

        assert isinstance(unshifted, IdentificationResult)
        assert unshifted.status is IdentificationStatus.IDENTIFIED
        [leaf] = unshifted.required_distributions
        assert leaf.dataset_ref == "ds:trial"
        assert leaf.intervention_set == ("X",)

    @pytest.mark.parametrize("domain_count", [1, 2])
    def test_observational_sources_respect_request_wide_selection(self, domain_count: int) -> None:
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        domains = [
            SourceDomain(domain_id=f"obs-{number}", dataset_ref="ds:obs")
            for number in range(domain_count)
        ]

        shifted_outcome = engine.identify("X", "Y", graph, source_domains=domains, s_nodes=["Y"])

        if isinstance(shifted_outcome, NegativeCertificate):
            assert domain_count == 2
            assert shifted_outcome.blocking_type is BlockingType.S_NODE_UNRESOLVED
        else:
            assert isinstance(shifted_outcome, IdentificationResult)
            assert domain_count == 1
            assert shifted_outcome.status is IdentificationStatus.ORACLE_NEEDED
            assert shifted_outcome.estimand_ast is None

        shifted_treatment = engine.identify("X", "Y", graph, source_domains=domains, s_nodes=["X"])

        assert isinstance(shifted_treatment, IdentificationResult)
        assert shifted_treatment.status is IdentificationStatus.IDENTIFIED
        assert shifted_treatment.required_distributions[0].dataset_ref == "ds:obs"
        assert any(step.rule_name == "S_AUGMENT" for step in shifted_treatment.proof_steps)

    def test_distinct_exact_trial_sources_preserve_oracle_needed(self):
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        domains = [
            SourceDomain(domain_id=label, dataset_ref=label, z_interventions=frozenset({"X"}))
            for label in ("ds:trial-a", "ds:trial-b")
        ]

        unresolved = engine.identify("X", "Y", graph, source_domains=domains)

        assert isinstance(unresolved, IdentificationResult)
        assert unresolved.status is IdentificationStatus.ORACLE_NEEDED
        assert (
            unresolved.metadata["limitation_reason"]
            == "mz_equal_information_domain_estimands_disagree"
        )
        assert unresolved.hedge_certificate is None

    @pytest.mark.parametrize("context", ["trial", "z", "selection", "multi_study"])
    def test_conditional_transport_requires_a_conditional_derivation(self, context: str) -> None:
        engine = CausalEngine()
        graph = _make_dag([("X", "Y"), ("C", "Y")])
        contexts = {
            "trial": {
                "source_domains": [
                    SourceDomain(
                        domain_id="trial", dataset_ref="ds:trial", z_interventions=frozenset({"X"})
                    )
                ]
            },
            "z": {"z_interventions": frozenset({"X"})},
            "selection": {"s_nodes": ["X"]},
            "multi_study": {
                "source_domains": [
                    SourceDomain(domain_id="obs-a", dataset_ref="ds:obs"),
                    SourceDomain(domain_id="obs-b", dataset_ref="ds:obs"),
                ]
            },
        }
        conditions = frozenset({"C"})

        limited = engine.identify("X", "Y", graph, conditions=conditions, **contexts[context])

        assert isinstance(limited, IdentificationResult)
        assert limited.status is IdentificationStatus.ORACLE_NEEDED
        assert limited.metadata["limitation_reason"] == "conditional_transport_unsupported"
        assert limited.metadata["intervention_query"]["target"]["conditioning"] == ["C"]
        assert limited.estimand_ast is None
        assert limited.hedge_certificate is None
        assert not limited.required_distributions

        plain = engine.identify("X", "Y", graph, conditions=conditions)

        assert isinstance(plain, IdentificationResult)
        assert plain.status is IdentificationStatus.IDENTIFIED
        assert any("C" in leaf.conditioning for leaf in plain.required_distributions)

    def test_unqualified_experimental_ref_does_not_bind_an_observation_or_trial(self):
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        intervention = frozenset({"X"})

        unqualified = engine.identify(
            "X", "Y", graph, z_interventions=intervention, dataset_ref="ds:trial"
        )
        assert isinstance(unqualified, IdentificationResult)
        assert unqualified.status is IdentificationStatus.IDENTIFIED
        assert unqualified.estimand_ast is not None
        assert unqualified.estimand_ast.required_datasets() == []
        assert unqualified.required_distributions[0].intervention_set == ()
        assert unqualified.required_distributions[0].conditioning == ("X",)

        descriptor = SourceDomain(domain_id="trial", z_interventions=intervention)
        unbound_trial = engine.identify(
            "X", "Y", graph, source_domains=[descriptor], dataset_ref="ds:trial"
        )
        assert isinstance(unbound_trial, IdentificationResult)
        assert unbound_trial.status is IdentificationStatus.ORACLE_NEEDED
        assert unbound_trial.metadata["limitation_reason"] == "z_exact_experimental_law_missing"

        bound_trial = engine.identify(
            "X",
            "Y",
            graph,
            source_domains=[
                SourceDomain(
                    domain_id="trial", z_interventions=intervention, dataset_ref="ds:trial"
                )
            ],
        )
        assert isinstance(bound_trial, IdentificationResult)
        assert bound_trial.status is IdentificationStatus.IDENTIFIED
        assert bound_trial.required_distributions[0].intervention_set == ("X",)
        assert bound_trial.required_distributions[0].dataset_ref == "ds:trial"

        ctf = CtfQuery(outcome="Y", intervention=(("X", 1.0),), evidence=(("X", 1.0),), kind="ett")
        unqualified_ctf = engine.identify(
            "X",
            "Y",
            graph,
            counterfactual_query=ctf,
            z_interventions=intervention,
            dataset_ref="ds:trial",
        )
        assert isinstance(unqualified_ctf, IdentificationResult)
        assert unqualified_ctf.status is IdentificationStatus.ORACLE_NEEDED
        assert unqualified_ctf.metadata["limitation_reason"] == "ctf_experimental_law_unresolved"
        assert not unqualified_ctf.required_distributions

    def test_typed_conditional_target_requires_idc_or_a_conditional_transport_proof(self) -> None:
        engine = CausalEngine()
        graph = _make_dag([("X", "Y"), ("C", "Y")])
        intervention = NodeIntervention(assignments=(VariableAssignment(variable="X", value=1),))
        transport = TransportIntervention(
            source_domain="source",
            target_domain="target",
            selection_nodes=("X",),
            base_intervention=intervention,
        )
        conditional = QueryTarget(
            target_kind=QueryTargetKind.CONDITIONAL_DISTRIBUTION,
            outcome_variables=("Y",),
            conditioning=("C",),
        )

        limited = engine.identify(
            "X",
            "Y",
            graph,
            intervention_query=InterventionQuery(target=conditional, intervention=transport),
        )
        assert isinstance(limited, IdentificationResult)
        assert limited.status is IdentificationStatus.ORACLE_NEEDED
        assert limited.metadata["limitation_reason"] == "conditional_transport_unsupported"
        assert limited.estimand_ast is None
        assert limited.hedge_certificate is None
        assert not limited.required_distributions

        observed = engine.identify(
            "X",
            "Y",
            graph,
            intervention_query=InterventionQuery(target=conditional, intervention=intervention),
        )
        assert isinstance(observed, IdentificationResult)
        assert observed.status is IdentificationStatus.IDENTIFIED
        assert any("C" in leaf.conditioning for leaf in observed.required_distributions)

        unconditional = QueryTarget(
            target_kind=QueryTargetKind.DISTRIBUTION, outcome_variables=("Y",)
        )
        transported = engine.identify(
            "X",
            "Y",
            graph,
            intervention_query=InterventionQuery(target=unconditional, intervention=transport),
        )
        assert isinstance(transported, IdentificationResult)
        assert transported.status is IdentificationStatus.IDENTIFIED
        assert any(step.rule_name == "S_AUGMENT" for step in transported.proof_steps)

    def test_selection_only_sources_keep_the_selection_diagnostic(self):
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        domains = [
            SourceDomain(domain_id=label, dataset_ref=label, s_nodes=frozenset({"Y"}))
            for label in ("ds:source-a", "ds:source-b")
        ]

        unresolved = engine.identify("X", "Y", graph, source_domains=domains)

        assert isinstance(unresolved, NegativeCertificate)
        assert unresolved.blocking_type is BlockingType.S_NODE_UNRESOLVED
        assert unresolved.quantitative_diagnostics["identification_status"] == "oracle_needed"

    def test_s_nodes_z_int_still_calls_mz_id_single_domain(self):
        """G1: existing s_nodes+z_int path → mz_id_algorithm with single SourceDomain."""
        engine = CausalEngine()
        graph = _make_dag([("Z", "X"), ("X", "Y"), ("Z", "Y")])
        identified = _minimal_ir()

        with patch(
            "polisyos.foundry.methods.catalog.causal.causal_engine.mz_id_algorithm",
            return_value=identified,
        ) as mock_mz:
            result = engine.identify(
                "X",
                "Y",
                graph,
                s_nodes=["S"],
                z_interventions=frozenset({"Z"}),
            )

        mock_mz.assert_called_once()
        assert len(mock_mz.call_args.kwargs["source_domains"]) == 1
        assert isinstance(result, IdentificationResult)

    def test_run_forwards_source_domains(self):
        """G1: run() accepts source_domains and forwards to identify()."""
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        d1, d2 = MagicMock(), MagicMock()
        identified = _minimal_ir()

        with (
            patch.object(engine, "identify", return_value=identified) as mock_id,
            patch(
                "polisyos.foundry.methods.catalog.causal.query_validator.CausalQueryValidator"
            ) as MockVal,
            patch.object(engine, "compile", side_effect=ValueError("no ast")),
        ):
            MockVal.return_value.validate.return_value = _clean_val_report()
            engine.run("X", "Y", graph, source_domains=[d1, d2])

        call_kwargs = mock_id.call_args.kwargs
        assert call_kwargs.get("source_domains") == [d1, d2]

    def test_counterfactual_with_s_nodes_routes_to_ctf_transport(self):
        """G1: counterfactual + s_nodes must route to ctf_transportability, not plain ID*."""
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
        identified = _minimal_ir()

        with (
            patch(
                "polisyos.foundry.methods.catalog.causal.ctf_transport.build_ctf_selection_diagram",
                return_value=MagicMock(),
            ) as mock_build,
            patch(
                "polisyos.foundry.methods.catalog.causal.ctf_transport.ctf_transportability",
                return_value=identified,
            ) as mock_ctf_transport,
            patch(
                "polisyos.foundry.methods.catalog.causal.causal_engine.id_star_algorithm",
            ) as mock_id_star,
        ):
            result = engine.identify(
                "X",
                "Y",
                graph,
                s_nodes=["Y"],
                counterfactual_query=query,
            )

        mock_build.assert_called_once()
        mock_ctf_transport.assert_called_once()
        mock_id_star.assert_not_called()
        assert isinstance(result, IdentificationResult)

    def test_counterfactual_with_source_domains_routes_to_ctf_transport(self):
        """G1: counterfactual + source_domains must route to counterfactual transport."""
        engine = CausalEngine()
        graph = _make_dag([("X", "Y")])
        query = CtfQuery(outcome="Y", intervention=(("X", 1.0),), kind="single_world")
        domains = [
            SourceDomain(domain_id="d1", s_nodes=frozenset({"Y"}), dataset_ref="study_obs"),
            SourceDomain(domain_id="d2", z_interventions=frozenset({"X"}), dataset_ref="study_rct"),
        ]
        identified = _minimal_ir()

        with (
            patch(
                "polisyos.foundry.methods.catalog.causal.ctf_transport.build_ctf_selection_diagram",
                return_value=MagicMock(),
            ) as mock_build,
            patch(
                "polisyos.foundry.methods.catalog.causal.ctf_transport.ctf_transportability",
                return_value=identified,
            ) as mock_ctf_transport,
            patch(
                "polisyos.foundry.methods.catalog.causal.causal_engine.idc_star_algorithm",
            ) as mock_idc_star,
        ):
            result = engine.identify(
                "X",
                "Y",
                graph,
                source_domains=domains,
                counterfactual_query=query,
            )

        mock_build.assert_called_once()
        assert mock_ctf_transport.call_args.kwargs["source_domains"] == domains
        mock_idc_star.assert_not_called()
        assert isinstance(result, IdentificationResult)


# ---------------------------------------------------------------------------
# G2: Auto-diagnostic node injection
# ---------------------------------------------------------------------------


class TestG2DiagnosticInjection:
    def test_positivity_injected_always(self):
        """G2: PositivityDiagnostic node always added to empty graph."""
        engine = CausalEngine()
        graph = _make_executor_graph(nodes=(), run_id="r1")
        ast = MagicMock()

        with patch(
            "polisyos.foundry.methods.catalog.causal.estimand_compiler.classify_estimand",
            return_value=EstimandShape.BACKDOOR,
        ):
            result = engine._inject_diagnostic_nodes(graph, ast)

        fqns = {n.method_fqn for n in result.nodes}
        assert "causal.diagnostics.positivity" in fqns
        assert "causal.diagnostics.support_mismatch" not in fqns

    def test_support_mismatch_injected_for_transport_shape(self):
        """G2: TRANSPORT_REWEIGHT → both PositivityDiagnostic and SupportMismatch injected."""
        engine = CausalEngine()
        graph = _make_executor_graph(nodes=(), run_id="r2")
        ast = MagicMock()

        with patch(
            "polisyos.foundry.methods.catalog.causal.estimand_compiler.classify_estimand",
            return_value=EstimandShape.TRANSPORT_REWEIGHT,
        ):
            result = engine._inject_diagnostic_nodes(graph, ast)

        fqns = {n.method_fqn for n in result.nodes}
        assert "causal.diagnostics.positivity" in fqns
        assert "causal.diagnostics.support_mismatch" in fqns

    def test_injection_idempotent(self):
        """G2: Calling inject twice doesn't create duplicate nodes."""
        engine = CausalEngine()
        ast = MagicMock()

        with patch(
            "polisyos.foundry.methods.catalog.causal.estimand_compiler.classify_estimand",
            return_value=EstimandShape.BACKDOOR,
        ):
            g1 = engine._inject_diagnostic_nodes(_make_executor_graph(nodes=(), run_id="r3"), ast)
            g2 = engine._inject_diagnostic_nodes(g1, ast)

        positivity_count = sum(
            1 for n in g2.nodes if n.method_fqn == "causal.diagnostics.positivity"
        )
        assert positivity_count == 1

    def test_no_injection_when_ast_none(self):
        """G2: ast=None → returns the same ExecutorGraph object unchanged."""
        engine = CausalEngine()
        graph = _make_executor_graph(nodes=(), run_id="r4")
        result = engine._inject_diagnostic_nodes(graph, None)
        assert result is graph

    def test_inject_preserves_existing_nodes(self):
        """G2: Injected graph still contains original nodes."""
        engine = CausalEngine()
        existing = _make_node(node_id="orig", fqn="causal.estimator.aipw")
        graph = _make_executor_graph(nodes=(existing,), run_id="r5")
        ast = MagicMock()

        with patch(
            "polisyos.foundry.methods.catalog.causal.estimand_compiler.classify_estimand",
            return_value=EstimandShape.BACKDOOR,
        ):
            result = engine._inject_diagnostic_nodes(graph, ast)

        node_ids = {n.node_id for n in result.nodes}
        assert "orig" in node_ids


# ---------------------------------------------------------------------------
# G3: Sensitivity capture in EvidenceBundle
# ---------------------------------------------------------------------------


class TestG3SensitivityCapture:
    def _ir(self) -> IdentificationResult:
        return _minimal_ir()

    def test_raw_sensitivity_without_effect_scale_cannot_claim_an_e_value(self):
        """Unbound sensitivity stays limited even when the node reports a number."""
        engine = CausalEngine()
        sr = {"e_value": 2.5, "rosenbaum_gamma": 1.8}

        bundle = engine.audit(
            self._ir(),
            None,
            run_id="r1",
            node_outputs={"sens": {"sensitivity_result": sr}},
        )

        assert "e_value" not in bundle.diagnostic_scores
        assert bundle.diagnostic_scores.get("rosenbaum_gamma") == pytest.approx(1.8)

    def test_empty_node_outputs_returns_valid_bundle(self):
        """G3: node_outputs={} → audit() returns valid EvidenceBundle."""
        bundle = CausalEngine().audit(self._ir(), None, run_id="r2", node_outputs={})
        assert isinstance(bundle, EvidenceBundle)

    def test_diagnostic_keys_captured(self):
        """G3: ess_fraction / overlap_score captured from diagnostic node output."""
        engine = CausalEngine()
        bundle = engine.audit(
            self._ir(),
            None,
            run_id="r3",
            node_outputs={"diag": {"ess_fraction": 0.72, "overlap_score": 0.88}},
        )
        assert bundle.diagnostic_scores.get("ess_fraction") == pytest.approx(0.72)
        assert bundle.diagnostic_scores.get("overlap_score") == pytest.approx(0.88)

    def test_none_node_outputs_default_works(self):
        """G3: default node_outputs=None → audit() still works (backward compat)."""
        bundle = CausalEngine().audit(self._ir(), None, run_id="r4")
        assert isinstance(bundle, EvidenceBundle)

    def test_non_dict_output_value_ignored(self):
        """G3: non-dict value in node_outputs doesn't crash audit()."""
        engine = CausalEngine()
        bundle = engine.audit(
            self._ir(),
            None,
            run_id="r5",
            node_outputs={"broken": "not-a-dict"},  # type: ignore[arg-type]
        )
        assert isinstance(bundle, EvidenceBundle)


# ---------------------------------------------------------------------------
# G4: Query validation gate
# ---------------------------------------------------------------------------


class TestG4ValidationGate:
    _VALIDATOR_PATH = "polisyos.foundry.methods.catalog.causal.query_validator.CausalQueryValidator"

    def test_error_report_returns_negative_cert_before_compile(self):
        """G4: Validator ERROR → (None, bundle, NegativeCertificate) without compile."""
        engine = CausalEngine()
        identified = _minimal_ir()

        with (
            patch.object(engine, "identify", return_value=identified),
            patch(self._VALIDATOR_PATH) as MockVal,
            patch.object(engine, "compile") as mock_compile,
        ):
            MockVal.return_value.validate.return_value = _error_val_report()
            report, bundle, cert = engine.run("X", "Y", MagicMock())

        assert report is None
        assert isinstance(bundle, EvidenceBundle)
        assert isinstance(cert, NegativeCertificate)
        assert cert.blocking_type == BlockingType.MISSING_DISTRIBUTION
        assert "Treatment X not in graph" in cert.blocking_description
        mock_compile.assert_not_called()

    def test_warning_only_does_not_block(self):
        """G4: WARNING-only report → validation passes, execution continues to compile."""
        engine = CausalEngine()
        identified = _minimal_ir()

        with (
            patch.object(engine, "identify", return_value=identified),
            patch(self._VALIDATOR_PATH) as MockVal,
            patch.object(engine, "compile", side_effect=ValueError("compile fail")),
        ):
            MockVal.return_value.validate.return_value = _warning_val_report()
            report, bundle, cert = engine.run("X", "Y", MagicMock())

        # Reached compile → cert is from compile failure, not validation
        assert cert is not None
        assert "Compilation failed" in cert.blocking_description

    def test_clean_report_continues_to_compilation(self):
        """G4: No errors → validation gate passes, compile step reached."""
        engine = CausalEngine()
        identified = _minimal_ir()

        with (
            patch.object(engine, "identify", return_value=identified),
            patch(self._VALIDATOR_PATH) as MockVal,
            patch.object(engine, "compile", side_effect=ValueError("compile fail")),
        ):
            MockVal.return_value.validate.return_value = _clean_val_report()
            _, _, cert = engine.run("X", "Y", MagicMock())

        assert cert is not None
        assert "Compilation failed" in cert.blocking_description


# ---------------------------------------------------------------------------
# G5: Conditional execution (skip_if_failed)
# ---------------------------------------------------------------------------


class TestG5ConditionalExecution:
    def test_nuisance_failure_does_not_break_loop(self):
        """G5: Failed nuisance node → loop continues, subsequent main node executes."""
        nuisance_id, main_id = "nuisance1", "main1"
        mock_report = MagicMock()
        graph = _make_executor_graph(
            nodes=(
                _make_node(node_id=nuisance_id, fqn="causal.nuisance.prop", is_nuisance=True),
                _make_node(node_id=main_id, fqn="causal.estimator.aipw"),
            ),
            nuisance_schedule=(nuisance_id,),
        )
        registry = _make_registry(
            {
                "causal.nuisance.prop": RuntimeError("nuisance failed"),
                "causal.estimator.aipw": {"report": mock_report},
            }
        )
        engine = CausalEngine(registry=registry)
        last_report, node_outputs = engine.estimate(graph, {})

        assert last_report is mock_report
        assert main_id in node_outputs

    def test_skip_if_failed_skips_dependent_node(self):
        """G5: Node with skip_if_failed=(A,) → not executed when A (nuisance) failed."""
        nuisance_id, dependent_id, independent_id = "nuisance1", "dep1", "indep1"
        mock_report = MagicMock()
        graph = _make_executor_graph(
            nodes=(
                _make_node(node_id=nuisance_id, fqn="causal.nuisance.prop", is_nuisance=True),
                _make_node(
                    node_id=dependent_id,
                    fqn="causal.estimator.aipw",
                    skip_if_failed=(nuisance_id,),
                ),
                _make_node(node_id=independent_id, fqn="causal.estimator.tmle"),
            ),
            nuisance_schedule=(nuisance_id,),
        )
        registry = _make_registry(
            {
                "causal.nuisance.prop": RuntimeError("nuisance failed"),
                "causal.estimator.aipw": {"report": MagicMock()},
                "causal.estimator.tmle": {"report": mock_report},
            }
        )
        engine = CausalEngine(registry=registry)
        last_report, node_outputs = engine.estimate(graph, {})

        assert dependent_id not in node_outputs  # skipped via skip_if_failed
        assert independent_id in node_outputs  # ran normally

    def test_main_estimator_failure_breaks_and_does_not_execute_subsequent(self):
        """G5: Main estimator failure → loop breaks; subsequent node not executed.

        Note: failure-report building is best-effort (CausalEffectReport validation
        may fail for 'unknown' method values), so we assert only the G5 invariant —
        that the loop broke and the subsequent node was never invoked.
        """
        main_id, subsequent_id = "main1", "sub1"
        graph = _make_executor_graph(
            nodes=(
                _make_node(node_id=main_id, fqn="causal.estimator.aipw"),
                _make_node(node_id=subsequent_id, fqn="causal.estimator.dr"),
            ),
        )
        registry = _make_registry(
            {
                "causal.estimator.aipw": RuntimeError("exploded"),
                "causal.estimator.dr": {"report": MagicMock()},
            }
        )
        engine = CausalEngine(registry=registry)
        _, node_outputs = engine.estimate(graph, {})

        # G5 invariant: loop broke after main failure → subsequent never ran
        assert subsequent_id not in node_outputs
        # main node itself also not in outputs (exception before assignment)
        assert main_id not in node_outputs


# ---------------------------------------------------------------------------
# G6: ProofStep enrichment + SuggestedExperiment fix
# ---------------------------------------------------------------------------


class TestG6AuditEnrichment:
    def test_proof_step_rule_formal_name_populated(self):
        """G6: IRProofStep.rule_formal_name == IDProofStep.rule_name."""
        id_step = MagicMock()
        id_step.rule_name = "backdoor_criterion"
        id_step.applied_to_graph_state = "G[do(X)]"
        id_step.consequent_vars = ["Y"]
        id_step.depth = 2

        bundle = CausalEngine().audit(_minimal_ir(proof_steps=[id_step]), None, run_id="r1")

        assert len(bundle.proof_steps) == 1
        step = bundle.proof_steps[0]
        assert step.rule_formal_name == "backdoor_criterion"
        assert step.applicable_theorem == "do-calculus depth=2"
        assert step.graph_state_after == "G[do(X)]"
        assert step.graph_state_before == ""

    def test_applicable_theorem_empty_when_depth_is_none(self):
        """G6: proof step with depth=None → applicable_theorem == ''."""
        id_step = MagicMock()
        id_step.rule_name = "frontdoor"
        id_step.applied_to_graph_state = ""
        id_step.consequent_vars = []
        id_step.depth = None

        bundle = CausalEngine().audit(_minimal_ir(proof_steps=[id_step]), None, run_id="r2")
        assert bundle.proof_steps[0].applicable_theorem == ""

    def test_hedge_cert_wraps_string_into_suggested_experiment(self):
        """G6: _hedge_to_negative_cert wraps string hint → SuggestedExperiment."""
        required_data = MagicMock()
        required_data.missing_distributions = []
        required_data.suggested_experiment = "Run RCT on X in target domain"
        required_data.alternative_identification = None

        cert = MagicMock()
        cert.hedge_forest = frozenset({"X"})
        cert.hedge_root = frozenset({"Y"})
        cert.required_data = required_data
        cert.description = "hedge found"

        ir = IdentificationResult(
            status=IdentificationStatus.HEDGE_FOUND,
            estimand_ast=None,
            hedge_certificate=cert,
            trace=[],
            required_distributions=[],
        )
        neg_cert = CausalEngine()._hedge_to_negative_cert(ir)

        assert len(neg_cert.suggested_experiments) == 1
        se = neg_cert.suggested_experiments[0]
        assert isinstance(se, SuggestedExperiment)
        assert se.description == "Run RCT on X in target domain"

    def test_hedge_cert_empty_suggested_experiment_gets_auto_suggestion(self):
        """G6 (Track 6 update): suggested_experiment=None → auto_suggest_experiments() populates RCT."""
        required_data = MagicMock()
        required_data.missing_distributions = []
        required_data.suggested_experiment = None
        required_data.alternative_identification = None

        cert = MagicMock()
        cert.hedge_forest = frozenset()
        cert.hedge_root = frozenset()
        cert.required_data = required_data
        cert.description = ""

        ir = IdentificationResult(
            status=IdentificationStatus.HEDGE_FOUND,
            estimand_ast=None,
            hedge_certificate=cert,
            trace=[],
            required_distributions=[],
        )
        neg_cert = CausalEngine()._hedge_to_negative_cert(ir)

        # Track 6: auto_suggest_experiments always fills in at least one RCT suggestion
        assert len(neg_cert.suggested_experiments) >= 1
        assert neg_cert.suggested_experiments[0].design_type == "RCT"
