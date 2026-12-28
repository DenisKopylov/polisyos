"""Verify large workflow execution against an independent small oracle."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from polisyos.core.artifacts.canonical_profile import load_core_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec

pytestmark = pytest.mark.integration


class _ScaleTask:
    """One small deterministic task with an observable execution count."""

    def __init__(self, *, node_id: str, operation: str, work_index: int | None = None) -> None:
        self.operation = operation
        self.work_index = work_index
        self.calls = 0
        self.spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse(node_id),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                capabilities=Capability.SCIENTIST_NODE,
                display_name="Workflow scale oracle task",
                description="Small deterministic task for workflow integration coverage.",
                tags=["test", "scale-oracle"],
            ),
            state_reads=["params"],
            state_writes=["params"],
        )

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        del ctx
        self.calls += 1
        params = state.params
        if self.operation == "shared":
            params["shared"] = 1
        elif self.operation == "left":
            params["left"] = int(params["shared"]) * 2
        elif self.operation == "right":
            params["right"] = int(params["shared"]) * 3
        elif self.operation == "work":
            assert self.work_index is not None
            params[f"work_{self.work_index:04d}"] = int(params["shared"]) + self.work_index
        elif self.operation == "join":
            work_total = sum(int(params[f"work_{index:04d}"]) for index in range(897))
            params["value"] = int(params["left"]) + int(params["right"]) + work_total
        elif self.operation == "increment":
            params["value"] = int(params["value"]) + 1
        else:  # pragma: no cover - the constructor below is the closed source of operations.
            raise AssertionError(f"unknown scale task operation {self.operation!r}")
        return NodeOutcome(status="ok", state=state)


def _execution_context(store: FileSystemCAS, run_id: str) -> ExecutionContext:
    run = MagicMock()
    run.artifact_tenant_context.return_value = None
    run.run_manifest.run_id = run_id
    run.trace_path = None
    run.finalize.return_value = ArtifactRef(
        artifact_id="sha256:" + "ab" * 32,
        kind="run",
        media_type="application/json",
    )
    return ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))


@pytest.mark.asyncio
async def test_1001_real_dependent_tasks_execute_diamond_once_and_reopen_result(
    tmp_path: Path,
) -> None:
    """Run 1001 tasks, including a shared diamond producer, and verify the saved result."""
    run_id = "workflow-scale-oracle-1001"
    registry = NodeRegistry()
    invocations: list[NodeInvocation] = []
    tasks: list[_ScaleTask] = []

    def add_task(
        alias: str,
        operation: str,
        depends_on: list[str],
        *,
        work_index: int | None = None,
    ) -> None:
        node_id = f"test.workflow_scale_task_{len(tasks):04d}@1.0.0"
        task = _ScaleTask(node_id=node_id, operation=operation, work_index=work_index)
        registry.register(task)
        tasks.append(task)
        invocations.append(NodeInvocation(alias=alias, node_id=node_id, depends_on=depends_on))

    add_task("shared", "shared", [])
    add_task("left", "left", ["shared"])
    add_task("right", "right", ["shared"])
    work_aliases = []
    for index in range(897):
        alias = f"work_{index:04d}"
        add_task(alias, "work", ["shared"], work_index=index)
        work_aliases.append(alias)
    add_task("join", "join", ["left", "right", *work_aliases])
    previous = "join"
    for index in range(100):
        alias = f"tail_{index:04d}"
        add_task(alias, "increment", [previous])
        previous = alias

    assert len(invocations) == 1001
    workflow = WorkflowSpec(
        workflow_id="workflow_scale_oracle_1001",
        nodes=invocations,
        error_policy="fail_fast",
    )
    store = FileSystemCAS(tmp_path / "cas")
    result = await AsyncWorkflowExecutor(
        _execution_context(store, run_id), registry, max_parallelism=2
    ).execute(workflow, ExperimentState(run_id=run_id))

    assert result.report.status == "ok"
    assert len(result.report.nodes) == 1001
    assert {row.alias for row in result.report.nodes} == {
        invocation.alias for invocation in invocations
    }
    assert all(row.status == "ok" for row in result.report.nodes)
    assert sum(task.calls for task in tasks) == 1001
    assert tasks[0].calls == 1

    expected = {"shared": 1, "left": 2, "right": 3}
    expected.update({f"work_{index:04d}": 1 + index for index in range(897)})
    expected["value"] = 2 + 3 + sum(range(1, 898))
    for _ in range(100):
        expected["value"] += 1
    assert result.state.params == expected

    receipt = {
        "schema_version": "1.0",
        "run_id": run_id,
        "workflow_id": workflow.workflow_id,
        "task_count": len(result.report.nodes),
        "successful_task_count": sum(row.status == "ok" for row in result.report.nodes),
        "shared_producer_execution_count": tasks[0].calls,
        "result": dict(result.state.params),
    }
    receipt_ref = store.put_json(
        receipt,
        PutOptions(kind="test.workflow_scale_oracle_receipt", media_type="application/json"),
        return_selected_profile=True,
    )
    assert store.verify(receipt_ref).ok
    reopened = load_core_json_artifact(store, receipt_ref)
    assert reopened == receipt
    assert reopened["result"] == expected


@pytest.mark.asyncio
async def test_readiness_executor_runs_a_bounded_serial_frontier(tmp_path: Path) -> None:
    """Exercise serial continuation with a small count that exposes scheduler growth."""
    run_id = "workflow-readiness-serial-100"
    registry = NodeRegistry()
    invocations: list[NodeInvocation] = []
    tasks: list[_ScaleTask] = []
    previous: str | None = None
    for index in range(100):
        alias = f"serial_{index:03d}"
        node_id = f"test.readiness_scale_task_{index:04d}@1.0.0"
        task = _ScaleTask(node_id=node_id, operation="increment")
        registry.register(task)
        tasks.append(task)
        invocations.append(
            NodeInvocation(
                alias=alias,
                node_id=node_id,
                depends_on=[] if previous is None else [previous],
            )
        )
        previous = alias

    workflow = WorkflowSpec(
        workflow_id="workflow_readiness_serial_100",
        nodes=invocations,
        error_policy="continue",
    )
    result = await AsyncWorkflowExecutor(
        _execution_context(FileSystemCAS(tmp_path / "cas"), run_id), registry, max_parallelism=2
    ).execute(workflow, ExperimentState(run_id=run_id, params={"value": 0}))

    assert result.report.status == "ok"
    assert len(result.report.nodes) == 100
    assert all(row.status == "ok" for row in result.report.nodes)
    assert sum(task.calls for task in tasks) == 100
    assert result.state.params == {"value": 100}
