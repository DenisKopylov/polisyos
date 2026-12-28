"""Owner-bound long node timeout and resume deadline behavior."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.errors import WorkflowTimeoutError
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
from tests._helpers.run_lifecycle import resume_same_run


class _WaitingNode:
    """A real async node that remains pending until its owner cancels it."""

    def __init__(self) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse("scientist.node_timeout_owner_probe@1.0.0"),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                display_name="Timeout owner probe",
                description="Actual asynchronous node for owner deadline checks",
                capabilities=Capability.SCIENTIST_NODE,
            ),
            state_writes=["params.finished"],
        )

    def execute(self, _ctx: ExecutionContext, _state: ExperimentState) -> NodeOutcome:
        raise AssertionError("the test node must use its asynchronous implementation")

    async def execute_async(self, _ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        self.calls += 1
        self.entered.set()
        await asyncio.Event().wait()
        state.params["finished"] = True
        return NodeOutcome(status="ok", state=state)


def _make_context(store: FileSystemCAS, *, run_id: str, previous: RunContext | None = None):
    if previous is None:
        bundle = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(store, bundle.bundle_ref, run_id=run_id)
    else:
        run = resume_same_run(store, previous)
    return ExecutionContext(store=store, run=run, logger=logging.getLogger("timeout-owner"))


@pytest.mark.asyncio
async def test_long_node_timeout_uses_short_owner_deadline_and_does_not_reset_on_resume(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    node = _WaitingNode()
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="long_node_timeout_owner",
        nodes=[
            NodeInvocation(
                alias="wait",
                node_id=node.spec.metadata.component_id,
                timeout_s=3601.0,
            )
        ],
    )
    run_id = "R_long_node_timeout"
    ctx = _make_context(store, run_id=run_id)
    owner_deadline = datetime.now(UTC) + timedelta(seconds=1)
    executor = AsyncWorkflowExecutor(ctx, registry, workflow_deadline_at=owner_deadline)

    first_attempt = asyncio.create_task(executor.execute(workflow, ExperimentState(run_id=run_id)))
    await asyncio.wait_for(node.entered.wait(), timeout=5)
    with pytest.raises(WorkflowTimeoutError):
        await first_attempt

    assert node.calls == 1
    assert ctx.run._suspended

    resumed_ctx = _make_context(store, run_id=run_id, previous=ctx.run)
    resumed_executor = AsyncWorkflowExecutor(
        resumed_ctx,
        registry,
        workflow_deadline_at=owner_deadline,
    )
    with pytest.raises(WorkflowTimeoutError, match="deadline expired before dispatch"):
        await resumed_executor.execute(workflow, ExperimentState(run_id=run_id))

    assert node.calls == 1
    assert resumed_ctx.run._suspended
