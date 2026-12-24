from __future__ import annotations

import os
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest

from polisyos.core.contracts import MetricValidationReportRef as CoreMetricValidationReportRef
from polisyos.ir import analytics, governance, kernel, loading, model_layer, registry, trinity
from polisyos.ir.api import (
    LOADING_FACADE_EXPORTS,
    MODEL_LAYER_FACADE_EXPORTS,
    REGISTRY_FACADE_EXPORTS,
)
from polisyos.ir.registry.refs import MetricValidationReportRef as IRMetricValidationReportRef


def test_causal_consumer_facade_exports_preserve_canonical_owner_identity() -> None:
    from polisyos import ir
    from polisyos.ir.analytics.causal import load_proof_bundle
    from polisyos.ir.analytics.causal_graph import graph_for_analysis, project_graph_to_dag
    from polisyos.ir.analytics.interventions import (
        InterventionContext,
        NodeIntervention,
        load_intervention_query,
    )
    from polisyos.ir.registry.refs import InterventionQueryRef, StructuralCausalModelSpecRef

    assert ir.InterventionQueryRef is InterventionQueryRef
    assert ir.InterventionContext is InterventionContext
    assert ir.NodeIntervention is NodeIntervention
    assert ir.StructuralCausalModelSpecRef is StructuralCausalModelSpecRef
    assert ir.load_proof_bundle is load_proof_bundle
    assert ir.load_intervention_query is load_intervention_query
    assert ir.graph_for_analysis is graph_for_analysis
    assert ir.project_graph_to_dag is project_graph_to_dag


def test_planning_and_control_routes_preserve_original_contract_types() -> None:
    from polisyos import scientist
    from polisyos.core import contracts
    from polisyos.core.contracts.feedback import DecisionMonitoringContract
    from polisyos.ir.analytics.uncertainty import UncertaintyCompatibilityError
    from polisyos.scientist.feedback.core import DecisionFeedbackService
    from polisyos.scientist.orchestration.llm.gateway_client import GatewayToolCall

    assert analytics.UncertaintyCompatibilityError is UncertaintyCompatibilityError
    assert scientist.GatewayToolCall is GatewayToolCall
    assert scientist.DecisionFeedbackService is DecisionFeedbackService
    assert contracts.DecisionMonitoringContract is DecisionMonitoringContract


def test_loading_facade_exports_owner_objects() -> None:
    from polisyos.ir.loading.citations import CitationRef
    from polisyos.ir.loading.fact_log import Fact, FactSegmentManifest

    assert loading.CitationRef is CitationRef
    assert loading.Fact is Fact
    assert loading.FactSegmentManifest is FactSegmentManifest
    assert set(loading.__all__) == set(LOADING_FACADE_EXPORTS)


def test_registry_facade_preserves_full_typed_reference_family() -> None:
    for name, (module_name, owner_name) in REGISTRY_FACADE_EXPORTS.items():
        assert getattr(registry, name) is getattr(import_module(module_name), owner_name)
    assert registry.MetricValidationReportRef is IRMetricValidationReportRef
    assert IRMetricValidationReportRef is not CoreMetricValidationReportRef


def test_model_and_existing_ir_facades_preserve_owner_identity() -> None:
    from polisyos.ir.analytics.partial_identification import BoundSoundnessLevel
    from polisyos.ir.governance.policy_spec import PolicySearchLevel
    from polisyos.ir.kernel.values import ParamValue
    from polisyos.ir.model_layer.types import SelectorOperator
    from polisyos.ir.trinity.loaders import load_trinity_bundle_artifact

    assert analytics.BoundSoundnessLevel is BoundSoundnessLevel
    assert governance.PolicySearchLevel is PolicySearchLevel
    assert kernel.ParamValue is ParamValue
    assert model_layer.SelectorOperator is SelectorOperator
    assert trinity.load_trinity_bundle_artifact is load_trinity_bundle_artifact
    assert set(model_layer.__all__) == set(MODEL_LAYER_FACADE_EXPORTS)


@pytest.mark.parametrize("order", ["facade-first", "owner-first"])
def test_backtest_facade_resolves_exact_owners_in_a_cold_process(order: str) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    probe = """
from importlib import import_module
import sys

name = "polisyos.ir.analytics"
pooling_path = f"{name}.backtest_pooling"
report_path = f"{name}.backtest"
if sys.argv[1] == "facade-first":
    facade = import_module(name)
    assert pooling_path not in sys.modules
    assert report_path not in sys.modules
    policy = facade.BacktestPoolingPolicy
    assert report_path not in sys.modules
    assert policy is import_module(pooling_path).BacktestPoolingPolicy
else:
    import_module(report_path)
    facade = import_module(name)

pooling = import_module(pooling_path)
report = import_module(report_path)
assert {"backtest", "backtest_pooling"}.isdisjoint(facade.__all__)
assert facade.BacktestPoolingProjection is pooling.BacktestPoolingProjection
assert facade.project_backtest_pooling is pooling.project_backtest_pooling
assert facade.load_backtest_report_candidate is report.load_backtest_report_candidate
"""
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
    result = subprocess.run(
        [sys.executable, "-c", probe, order],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_trinity_facade_lazily_caches_exact_loader_exports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaders = import_module("polisyos.ir.trinity.loaders")
    for name in ("load_trinity_bundle_artifact", "persist_trinity_bundle_artifact"):
        monkeypatch.delitem(vars(trinity), name, raising=False)
        assert name not in vars(trinity)
        assert getattr(trinity, name) is getattr(loaders, name)
        assert vars(trinity)[name] is getattr(loaders, name)

    with pytest.raises(AttributeError, match="does_not_exist"):
        _ = trinity.does_not_exist
