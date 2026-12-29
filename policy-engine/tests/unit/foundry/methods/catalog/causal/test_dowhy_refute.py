from __future__ import annotations

import numpy as np
import pytest

from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.catalog.causal import dowhy_refute as refute_module
from polisyos.foundry.methods.causal import GraphCausalData, ensure_causal_methods_registered
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.analytics.causal import EstimationStatus, RefutationTestType


@pytest.fixture(autouse=True)
def _reset_globals():
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()
    yield
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()


def _confounded_fixture(n: int = 4000, seed: int = 123) -> GraphCausalData:
    rng = np.random.default_rng(seed)
    z = rng.normal(size=n)
    x = 0.9 * z + rng.normal(0.0, 0.3, size=n)
    y = 1.2 * x + 1.0 * z + rng.normal(0.0, 0.3, size=n)
    return GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_dot="digraph { Z -> X; Z -> Y; X -> Y; }",
        graph_ref="cas:graph:refute",
        covariates=["Z"],
    )


def _dispatch_report(data: GraphCausalData, *, params: dict[str, object] | None = None):
    ensure_causal_methods_registered()
    method_cls = MethodRegistry.get_instance().get("causal.refutation.dowhy_refute@1.0.0")
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state=data,
        params=params or {},
        seed=17,
    )
    return result.output["report"]


def test_dowhy_refute_graceful_fail_when_dependency_missing(monkeypatch):
    def _raise_import_error():
        raise ModuleNotFoundError("No module named 'dowhy'")

    monkeypatch.setattr(refute_module, "_load_dowhy_dependencies", _raise_import_error)
    report = _dispatch_report(_confounded_fixture(n=256))

    assert report.status == EstimationStatus.NUMERICAL_FAILURE
    assert report.status_reason is not None
    assert "backend unavailable" in report.status_reason.lower()


def test_dowhy_refute_marks_random_common_cause_passed_on_confounded_fixture():
    pytest.importorskip("dowhy")
    report = _dispatch_report(
        _confounded_fixture(),
        params={
            "method_name": "backdoor.linear_regression",
            "effect_ratio_tolerance": 0.5,
            "p_value_threshold": 0.0,
        },
    )

    tests = {item.test_type: item for item in report.refutation_results}
    assert RefutationTestType.RANDOM_COMMON_CAUSE in tests
    assert tests[RefutationTestType.RANDOM_COMMON_CAUSE].passed is True


@pytest.fixture
def fake_backend(monkeypatch):
    from types import SimpleNamespace

    backend = SimpleNamespace(estimate=1.0, rows={}, calls=[], has_interval=True)

    class _FakeEstimate:
        @property
        def value(self):
            return backend.estimate

        @staticmethod
        def get_standard_error():
            return 0.1

        @staticmethod
        def get_confidence_intervals():
            return (
                np.array([backend.estimate - 0.2, backend.estimate + 0.2])
                if backend.has_interval
                else None
            )

    class _FakeModel:
        def __init__(self, *, data, treatment, outcome, graph, estimand_type):
            del data, treatment, outcome, graph

        @staticmethod
        def identify_effect(*, proceed_when_unidentifiable: bool, estimand_type):
            del proceed_when_unidentifiable
            return "identified"

        @staticmethod
        def estimate_effect(*args, **kwargs):
            del args, kwargs
            return _FakeEstimate()

        @staticmethod
        def refute_estimate(*args, **kwargs):
            backend.calls.append(kwargs)
            value = backend.rows.get(kwargs["method_name"], TypeError("synthetic refuter failure"))
            if isinstance(value, Exception):
                raise value
            return value

    class _FakeDoWhy:
        CausalModel = _FakeModel

    class _FakePandas:
        @staticmethod
        def DataFrame(data, columns):
            return {"data": data, "columns": columns}

    monkeypatch.setattr(
        refute_module,
        "_load_dowhy_dependencies",
        lambda: (_FakeDoWhy(), _FakePandas()),
    )

    return backend


def test_dowhy_refute_always_emits_four_required_tests(fake_backend):
    report = _dispatch_report(_confounded_fixture(n=256))

    assert len(report.refutation_results) == 4
    assert {item.test_type for item in report.refutation_results} == {
        RefutationTestType.PLACEBO_TREATMENT,
        RefutationTestType.RANDOM_COMMON_CAUSE,
        RefutationTestType.DATA_SUBSET,
        RefutationTestType.BOOTSTRAP,
    }
    assert all(item.passed is False for item in report.refutation_results)

    assert len(fake_backend.calls) == 4
    assert all(
        row.refuted_estimate is None and row.effect_ratio is None
        for row in report.refutation_results
    )


@pytest.mark.parametrize(
    ("result", "p"),
    [(None, 0.9), (float("nan"), 0.9), (1.0, None), (1.0, float("nan")), (1.0, 0.001), (1.0, 2.0)],
)
def test_incomplete_or_rejected_diagnostic_never_earns_robustness(fake_backend, result, p):
    from types import SimpleNamespace

    from polisyos.scientist.nodes.builtins.decide.run_policy_funnel_level5 import (
        _build_vulnerabilities,
    )
    from polisyos.scientist.policy_design.objectives import _robustness_score

    for _, name in refute_module.DoWhyRefute._REFUTER_METHODS:
        fake_backend.rows[name] = SimpleNamespace(
            new_effect=result, refutation_result={"p_value": p}
        )
    report = _dispatch_report(_confounded_fixture(n=128))
    assert all(not row.passed for row in report.refutation_results)
    assert _robustness_score(report) == 0
    failures = _build_vulnerabilities(
        evaluation=None, distributional=None, causal_report=report, governance_report=None
    )
    assert len(failures) == 4
    if result is None or not np.isfinite(result):
        assert all(
            row.refuted_estimate is None and row.effect_ratio is None
            for row in report.refutation_results
        )
        assert all(row.objective_value is None for row in failures)
        assert all(
            row.statistic is None
            for row in report.diagnostics
            if row.test_name.startswith("refutation.")
        )
        with pytest.raises(ValueError):
            type(report.refutation_results[0]).model_validate(
                {**report.refutation_results[0].model_dump(), "passed": True}
            )


@pytest.mark.parametrize(
    ("original", "value", "expected"),
    [
        (1.0, 0.0, [True, False, False, False]),
        (-1.0, -1.0, [False, True, True, True]),
        (0.0, 0.0, [True] * 4),
        (0.0, 1.0, [False] * 4),
    ],
)
def test_refuters_use_distinct_targets_with_reproducible_streams(
    fake_backend, original, value, expected
):
    from types import SimpleNamespace

    fake_backend.estimate = original
    for _, name in refute_module.DoWhyRefute._REFUTER_METHODS:
        fake_backend.rows[name] = SimpleNamespace(
            new_effect=value, refutation_result={"p_value": 0.51}
        )
    report = _dispatch_report(_confounded_fixture(n=256))
    assert [row.passed for row in report.refutation_results] == expected
    assert [
        row.passes_current_check(report.point_estimate) for row in report.refutation_results
    ] == expected
    assert [row.p_value for row in report.refutation_results] == [0.51] * 4
    assert (
        all(row.effect_ratio is None for row in report.refutation_results)
        if original == 0.0
        else all(row.effect_ratio == value / original for row in report.refutation_results)
    )
    assert len(fake_backend.calls) == 4
    tokens = [tuple(call["random_state"].randint(0, 2**30, size=3)) for call in fake_backend.calls]
    assert len(set(tokens)) == 4
    again = _dispatch_report(_confounded_fixture(n=256))
    assert again.model_dump_json() == report.model_dump_json()
    assert tokens == [
        tuple(call["random_state"].randint(0, 2**30, size=3)) for call in fake_backend.calls[4:]
    ]


def test_unavailable_interval_cannot_be_replaced_with_epsilon(fake_backend):
    fake_backend.has_interval = False
    report = _dispatch_report(_confounded_fixture(n=128))
    assert report.status == EstimationStatus.NUMERICAL_FAILURE
    assert report.point_estimate == 1.0 and report.confidence_interval is None
    assert not report.refutation_results and not fake_backend.calls
