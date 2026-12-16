from __future__ import annotations

from collections.abc import Mapping, Sequence

import pytest

import polisyos.berl.service as berl_service
from polisyos.berl.adapters.protocol import (
    AssumptionReport,
    ExplanationContext,
    RawExplanation,
    ScalarModel,
    UncertaintyReport,
)
from polisyos.berl.benchmarks.policy_tabular_suite import eligibility_rows, eligibility_score_model
from polisyos.berl.metrics.redundancy import RedundancyCluster
from polisyos.berl.service import ExplanationOrchestrator, ExplanationRequest

_SCOPE_OMITTED = object()


class _ResultAdapter:
    """Small deterministic adapter for BERL consumer-level semantic probes."""

    def __init__(
        self,
        method_id: str,
        attributions: Mapping[str, float],
        assumptions: Mapping[str, object] | None = None,
    ) -> None:
        self.method_id = method_id
        self._attributions = attributions
        self._raw_assumptions = assumptions or {}

    def explain(
        self,
        model: ScalarModel,
        x: Mapping[str, float],
        context: ExplanationContext,
    ) -> RawExplanation:
        del model, x, context
        return RawExplanation(
            method_id=self.method_id,
            attributions=self._attributions,
            assumptions=self._raw_assumptions,
        )

    def reconstruct_delta(
        self,
        explanation: RawExplanation,
        perturbation: Mapping[str, float],
    ) -> float:
        del explanation, perturbation
        return 0.0

    def estimator_uncertainty(self, explanation: RawExplanation) -> UncertaintyReport:
        del explanation
        return UncertaintyReport()

    def assumptions(self, context: ExplanationContext) -> AssumptionReport:
        return AssumptionReport(
            output_scale=context.output_scale,
            perturbation_distribution=context.perturbation_distribution,
            feature_dependence_policy=context.feature_dependence_policy,
        )


def test_orchestrator_returns_bounded_bundle_for_three_methods() -> None:
    rows = eligibility_rows()
    request = ExplanationRequest(
        prediction_id="prediction-1",
        row_id="row-1",
        x=rows[0],
        feature_names=("income", "assets", "employment_status", "household_size"),
        methods=("kernel_shap", "lime", "ale_local_bin"),
        output_name="eligibility_risk",
        output_scale="logit",
        feature_dependence_policy="marginal_interventional",
        background_rows=rows,
        n_eval_perturbations=64,
        residual_cap=10.0,
        adapter_params={
            "lime_sample_count": 64,
            "max_exact_shap_features": 6,
            "ale_bin_count": 4,
        },
    )

    bundle = ExplanationOrchestrator().explain(eligibility_score_model, request)

    assert bundle.methods
    assert {method.method_id for method in bundle.methods} == {
        "kernel_shap",
        "lime",
        "ale_local_bin",
    }
    assert all(method.infidelity is not None for method in bundle.methods)
    assert bundle.disagreement is not None
    assert bundle.disagreement.methods_compared == ["kernel_shap", "lime", "ale_local_bin"]


@pytest.mark.parametrize(
    ("scope", "expected_scope"),
    [
        pytest.param(_SCOPE_OMITTED, "local", id="omitted-scope-defaults-local"),
        pytest.param("local_bin_effect_evidence", "local_bin", id="adapter-local-bin-sentinel"),
        pytest.param("global_comparison_evidence", "global", id="adapter-global-sentinel"),
        pytest.param("local", "diagnostic", id="explicit-local-is-not-omission"),
        pytest.param("unrecognized_scope", "diagnostic", id="unknown-explicit-scope"),
        pytest.param(None, "diagnostic", id="null-explicit-scope"),
    ],
)
def test_adapter_scope_default_is_distinct_from_unknown_declaration(
    scope: object,
    expected_scope: str,
) -> None:
    raw_assumptions = {} if scope is _SCOPE_OMITTED else {"scope": scope}
    adapter = _ResultAdapter("scoped_method", {"x": 0.25}, raw_assumptions)
    request = ExplanationRequest(
        prediction_id="scope-check",
        row_id="row-1",
        x={"x": 1.0},
        feature_names=("x",),
        methods=("scoped_method",),
        n_eval_perturbations=2,
        random_seed=7,
        include_disagreement=False,
        include_redundancy=False,
    )

    bundle = ExplanationOrchestrator(adapters={"scoped_method": adapter}).explain(
        lambda features: features["x"],
        request,
    )

    method = bundle.methods[0]
    assert method.scope == expected_scope
    if expected_scope == "diagnostic":
        assert method.attributions == []
        assert method.infidelity is None
        assert bundle.faithfulness_claim == "unbounded"
        assert bundle.display_policy == "diagnostic_only"
        assert "scope" in str(method.params["diagnostic"])
    else:
        assert len(method.attributions) == 1
        assert method.attributions[0].feature == "x"
        assert method.infidelity is not None


def test_disagreement_builds_one_membership_set_and_preserves_conflict_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: tuple[Mapping[str, float], ...] = (
        {"salary": 1.0, "wage": 1.0, "risk": 1.0, "credit": -1.0},
        {"salary": 2.0, "wage": 2.0, "risk": -1.0, "credit": 1.0},
        {"salary": 3.0, "wage": 3.0, "risk": 1.0, "credit": 1.0},
        {"salary": 4.0, "wage": 4.0, "risk": -1.0, "credit": -1.0},
    )
    cluster_calls = 0
    original_detect = berl_service.detect_redundancy_clusters

    def count_clusters(
        background_rows: Sequence[Mapping[str, float]],
        *,
        corr_threshold: float = 0.8,
        domain_groups: Mapping[str, Sequence[str]] | None = None,
    ) -> tuple[RedundancyCluster, ...]:
        nonlocal cluster_calls
        cluster_calls += 1
        return original_detect(
            background_rows,
            corr_threshold=corr_threshold,
            domain_groups=domain_groups,
        )

    monkeypatch.setattr(berl_service, "detect_redundancy_clusters", count_clusters)
    adapters = {
        "first": _ResultAdapter(
            "first",
            {"salary": 3.0, "wage": -2.0, "risk": -1.0, "credit": 0.5},
        ),
        "second": _ResultAdapter(
            "second",
            {"salary": -3.0, "wage": 2.0, "risk": 1.0, "credit": -0.5},
        ),
    }
    request = ExplanationRequest(
        prediction_id="disagreement-check",
        row_id="row-1",
        x=rows[0],
        feature_names=("salary", "wage", "risk", "credit"),
        methods=("first", "second"),
        background_rows=rows,
        n_eval_perturbations=4,
        perturbation_radius=0.1,
        residual_cap=10.0,
        random_seed=7,
    )

    bundle = ExplanationOrchestrator(adapters=adapters).explain(
        lambda features: sum(features.values()),
        request,
    )

    assert cluster_calls == 2
    assert bundle.disagreement is not None
    assert bundle.disagreement.methods_compared == ["first", "second"]
    assert bundle.disagreement.sign_conflict_features == ["credit", "risk", "salary", "wage"]
    assert bundle.disagreement.redundancy_adjusted_conflicts == ["credit", "risk"]
    assert bundle.disagreement.flags == [
        "methods_disagree_on_sign",
        "feature_level_non_identifiable",
    ]
    assert [cluster.features for cluster in bundle.redundancy.clusters] == [["salary", "wage"]]


def test_orchestrator_fails_closed_for_missing_adapter() -> None:
    request = ExplanationRequest(
        prediction_id="prediction-1",
        row_id="row-1",
        x={"x1": 1.0},
        feature_names=("x1",),
        methods=("missing_adapter",),
        n_eval_perturbations=8,
    )

    bundle = ExplanationOrchestrator().explain(lambda features: features["x1"], request)

    assert bundle.faithfulness_claim == "unbounded"
    assert bundle.display_policy == "diagnostic_only"
    assert bundle.methods[0].scope == "diagnostic"
