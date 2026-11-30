"""Measure a 500-observation DID chain and a two-variable LP dispatch.

Run with:
    pytest tests/unit/foundry/benchmarks/test_chain_perf.py -o 'python_classes=Benchmark*' \
        -m benchmark --benchmark-only -v
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import numpy as np
import pytest

from polisyos.ir.analytics.causal import CausalEffectReport, EstimationStatus

if TYPE_CHECKING:
    from polisyos.foundry.methods.backends.chain_executor import ChainExecutionResult
    from polisyos.foundry.methods.backends.protocol import MethodResult
    from polisyos.foundry.methods.components.composer import CompiledMethodChain

pytest.importorskip(
    "pytest_benchmark",
    reason="pytest-benchmark not installed; skipping perf tests",
)

pytestmark = pytest.mark.benchmark


@pytest.fixture(scope="module")
def sample_state():
    rng = np.random.default_rng(0)
    n_units = 125
    n_periods = 4
    return {
        "outcome": rng.standard_normal((n_units, n_periods)),
        "treatment": (rng.standard_normal(n_units) > 0).astype(float),
        "time_treatment": 2,
    }


@pytest.fixture(scope="module")
def did_chain(module_registry):
    """Build the measured single-node DID chain from the registered method."""
    from polisyos.foundry.methods.composer import MethodComposer

    composer = MethodComposer(registry=module_registry)
    composer.add("causal.inference.did.standard@1.0.0")
    return composer.build()


def _assert_did_result(
    chain: CompiledMethodChain, result: ChainExecutionResult, sample_size: int
) -> None:
    assert tuple(node_id for node_id, _ in result.node_results) == tuple(chain.execution_order)
    ((_, method_result),) = result.node_results
    report = method_result.slot_outputs["report"]
    assert isinstance(report, CausalEffectReport)
    assert report.status is EstimationStatus.SUCCESS, report.status_reason
    assert report.sample_size == sample_size
    assert report.point_estimate is not None and np.isfinite(report.point_estimate)


class BenchmarkChainExecution:
    def test_sync_chain_n500(self, benchmark, did_chain, sample_state, module_registry):
        """The synchronous DID must return a complete result within its timing bound."""
        results: list[ChainExecutionResult] = []
        iterations, rounds = 2, 3

        def _run() -> None:
            results.append(
                did_chain.execute_heterogeneous(state=sample_state, registry=module_registry)
            )

        benchmark.pedantic(_run, iterations=iterations, rounds=rounds)
        assert len(results) >= iterations * rounds
        for result in results:
            _assert_did_result(did_chain, result, sample_state["outcome"].size)
        assert benchmark.stats["mean"] < 5.0

    def test_async_chain_n500(self, benchmark, did_chain, sample_state, module_registry):
        """The async executor must return the selected DID result within its timing bound."""
        from polisyos.foundry.methods.backends.async_chain_executor import AsyncChainExecutor

        executor = AsyncChainExecutor(registry=module_registry)
        results: list[ChainExecutionResult] = []
        iterations, rounds = 1, 3

        def _run() -> None:
            results.append(
                asyncio.run(executor.execute(did_chain, initial_state=sample_state, params_map={}))
            )

        benchmark.pedantic(_run, iterations=iterations, rounds=rounds)
        assert len(results) >= iterations * rounds
        for result in results:
            _assert_did_result(did_chain, result, sample_state["outcome"].size)
        assert benchmark.stats["mean"] < 10.0


class BenchmarkDispatcher:
    def test_dispatch_overhead(self, benchmark, module_registry):
        """Dispatch must solve the selected LP within its timing bound."""
        from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
        from polisyos.foundry.methods.backends.protocol import SolverStatus
        from polisyos.foundry.methods.catalog.optimization.protocols import (
            AllocationItem,
            OptimizationProblem,
            ResourceConstraint,
        )

        fqn = "optimization.linear.resource_lp@1.0.0"
        method_cls = module_registry.get(fqn)
        signature = method_cls.signature
        dispatcher = MethodDispatcher.get_instance()
        state = OptimizationProblem(
            problem_id="dispatch-lp-benchmark",
            items=(
                AllocationItem(item_id="x", cost=0.0, benefit=1.0, max_units=5, is_integer=False),
                AllocationItem(item_id="y", cost=0.0, benefit=2.0, max_units=5, is_integer=False),
            ),
            constraints=(
                ResourceConstraint(constraint_id="limit_x", coefficients={"x": 1.0}, bound=5.0),
                ResourceConstraint(constraint_id="limit_y", coefficients={"y": 1.0}, bound=5.0),
            ),
        )
        results: list[MethodResult] = []
        iterations, rounds = 5, 10

        def _run() -> None:
            results.append(
                dispatcher.dispatch(
                    method_class=method_cls,
                    signature=signature,
                    state=state,
                    params={},
                    seed=0,
                )
            )

        benchmark.pedantic(_run, iterations=iterations, rounds=rounds)
        assert len(results) >= iterations * rounds
        for result in results:
            assert result.reproducibility.solver_status is SolverStatus.OPTIMAL
            payload = result.slot_outputs["result"]
            assert payload["status"] == SolverStatus.OPTIMAL.value
            assert payload["objective_value"] == pytest.approx(15.0)
            assert payload["variables"] == pytest.approx({"x": 5.0, "y": 5.0})
        assert benchmark.stats["mean"] < 2.0
