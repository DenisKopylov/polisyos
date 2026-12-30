from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import inspect
import json
import logging
import multiprocessing
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import pytest
from _helpers.run_lifecycle import (
    ExpectedRunInterruption,
    interrupt_before_finalize,
    interrupt_before_finalize_async,
)

from polisyos.core.artifacts import ProducerInfo, PutOptions
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.components import (
    Capability,
    ComponentId,
    ComponentKind,
    ComponentMetadata,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.identity import PIIAccessLevel, PolicyOSRole
from polisyos.core.security.tenant_context import (
    get_current_access_scope_or_none,
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.fabric.connectors._event_stream_rows import EventStreamRows
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest, FetchResult
from polisyos.fabric.connectors.cache.store import ResultSerializer
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.sources.event_stream import EventStreamConnector
from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies
from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
from polisyos.scientist.orchestration.engine.checkpoint import (
    CASCheckpointHook,
    CheckpointError,
    _build_resume_workflow_spec,
    acquire_run_lock,
    compute_workflow_fingerprint,
    load_checkpoint,
    load_checkpoint_head,
    load_checkpoint_history,
    materialize_checkpoint_state,
    resolve_latest_checkpoint,
    resume_from_checkpoint,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
from polisyos.scientist.orchestration.engine.idempotency import (
    NodeCacheEntry,
    NodeResultCache,
    compute_idempotency_key,
)
from polisyos.scientist.orchestration.engine.protocol import (
    InputAwareNodeSpec,
    NodeError,
    NodeInputRule,
    NodeOutcome,
    NodeSpec,
    decode_node_outcome,
)
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.runner.local_runner import (
    LocalWorkflowRunner,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import (
    NodeInvocation,
    WorkflowSpec,
)

pytestmark = pytest.mark.integration


def _meta(raw: str, name: str) -> ComponentMetadata:
    return ComponentMetadata(
        component_id=ComponentId.parse(raw),
        kind=ComponentKind.SCIENTIST_NODE,
        abi_targets={"world_abi": "1.x"},
        display_name=name,
        description=f"{name} test node",
        tags=["test"],
        capabilities=Capability.SCIENTIST_NODE,
    )


class StepOneNode:
    calls = 0
    _spec = NodeSpec(
        metadata=_meta("scientist.node_step_one@1.0.0", "StepOne"),
        state_reads=["params.seed"],
        state_writes=["params.step1"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        StepOneNode.calls += 1
        new_state = state.model_copy(deep=True)
        new_state.params["step1"] = 1
        return NodeOutcome(status="ok", state=new_state)


class StepTwoNode:
    calls = 0
    _spec = NodeSpec(
        metadata=_meta("scientist.node_step_two@1.0.0", "StepTwo"),
        state_reads=["params.step1"],
        state_writes=["params.step2"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        StepTwoNode.calls += 1
        new_state = state.model_copy(deep=True)
        new_state.params["step2"] = int(new_state.params.get("step1", 0)) + 1
        return NodeOutcome(status="ok", state=new_state)


class FlakyFinalNode:
    calls = 0
    fail_once = True
    _spec = NodeSpec(
        metadata=_meta("scientist.node_flaky_final@1.0.0", "FlakyFinal"),
        state_reads=["params.step2"],
        state_writes=["params.final"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        FlakyFinalNode.calls += 1
        if FlakyFinalNode.fail_once:
            FlakyFinalNode.fail_once = False
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(code="node.flaky", message="simulated crash"),
            )

        new_state = state.model_copy(deep=True)
        new_state.params["final"] = True
        return NodeOutcome(status="ok", state=new_state)


class ParallelLeftNode:
    calls = 0
    _spec = NodeSpec(
        metadata=_meta("scientist.node_parallel_left@1.0.0", "ParallelLeft"),
        state_writes=["params.left"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        ParallelLeftNode.calls += 1
        new_state = state.model_copy(deep=True)
        new_state.params["left"] = 1
        return NodeOutcome(status="ok", state=new_state)


class ParallelRightNode:
    calls = 0
    _spec = NodeSpec(
        metadata=_meta("scientist.node_parallel_right@1.0.0", "ParallelRight"),
        state_writes=["params.right"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        ParallelRightNode.calls += 1
        new_state = state.model_copy(deep=True)
        new_state.params["right"] = 2
        return NodeOutcome(status="ok", state=new_state)


class FlakyAfterParallelNode:
    calls = 0
    fail_once = True
    _spec = NodeSpec(
        metadata=_meta("scientist.node_parallel_final@1.0.0", "ParallelFinal"),
        state_reads=["params.left", "params.right"],
        state_writes=["params.final"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        FlakyAfterParallelNode.calls += 1
        if FlakyAfterParallelNode.fail_once:
            FlakyAfterParallelNode.fail_once = False
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(code="node.flaky", message="parallel simulated crash"),
            )

        new_state = state.model_copy(deep=True)
        new_state.params["final"] = True
        return NodeOutcome(status="ok", state=new_state)


def _registry() -> NodeRegistry:
    reg = NodeRegistry()
    reg.register(StepOneNode())
    reg.register(StepTwoNode())
    reg.register(FlakyFinalNode())
    return reg


def _parallel_registry() -> NodeRegistry:
    reg = NodeRegistry()
    reg.register(ParallelLeftNode())
    reg.register(ParallelRightNode())
    reg.register(FlakyAfterParallelNode())
    return reg


def _workflow() -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="wf_checkpoint_resume",
        required_binds=["run_id"],
        error_policy="fail_fast",
        nodes=[
            NodeInvocation(
                alias="step1",
                node_id=ComponentId.parse("scientist.node_step_one@1.0.0"),
            ),
            NodeInvocation(
                alias="step2",
                node_id=ComponentId.parse("scientist.node_step_two@1.0.0"),
                depends_on=["step1"],
            ),
            NodeInvocation(
                alias="final",
                node_id=ComponentId.parse("scientist.node_flaky_final@1.0.0"),
                depends_on=["step2"],
            ),
        ],
    )


class _OnceAuditNode:
    """Observe a real node invocation across fresh process boundaries."""

    def __init__(self, node_spec: NodeSpec, log_path: str) -> None:
        self.node_id = str(node_spec.metadata.component_id)
        self.spec = InputAwareNodeSpec(
            metadata=node_spec.metadata,
            state_reads=node_spec.state_reads,
            state_writes=[*node_spec.state_writes, "artifacts_index"],
            produces=node_spec.produces,
            input_rules=tuple(NodeInputRule(path=path) for path in node_spec.state_reads),
        )
        self.log_path = log_path

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(f"{self.node_id}\n")
            handle.flush()
            os.fsync(handle.fileno())
        if self.node_id == "scientist.node_step_one@1.0.0":
            StepOneNode.calls += 1
            new_state = state.model_copy(deep=True)
            new_state.params["step1"] = 1
            outcome = NodeOutcome(status="ok", state=new_state)
        elif self.node_id == "scientist.node_step_two@1.0.0":
            StepTwoNode.calls += 1
            new_state = state.model_copy(deep=True)
            new_state.params["step2"] = int(new_state.params.get("step1", 0)) + 1
            outcome = NodeOutcome(status="ok", state=new_state)
        elif self.node_id == "scientist.node_flaky_final@1.0.0":
            FlakyFinalNode.calls += 1
            if FlakyFinalNode.fail_once:
                FlakyFinalNode.fail_once = False
                outcome = NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(code="node.flaky", message="simulated crash"),
                )
            else:
                new_state = state.model_copy(deep=True)
                new_state.params["final"] = True
                outcome = NodeOutcome(status="ok", state=new_state)
        else:
            raise AssertionError(f"unsupported checkpoint test node: {self.node_id}")
        if outcome.status != "ok":
            return outcome
        key = self.node_id
        ref = ctx.store.put_json(
            {"node": key},
            PutOptions(
                kind="scientist.test_resume_value",
                media_type="application/json",
                producer=ProducerInfo(component="tests.resume", version="1.0.0"),
            ),
            return_selected_profile=True,
        )
        outcome.state.artifacts_index[key] = ref
        outcome.artifacts.append(ref)
        return outcome


def _once_registry(log_path: str) -> NodeRegistry:
    registry = NodeRegistry()
    for node in (StepOneNode(), StepTwoNode(), FlakyFinalNode()):
        registry.register(_OnceAuditNode(node.spec, log_path))
    return registry


def _double_resume_worker(
    root: str,
    stage: int,
    queue: Any,
    resource_deadline_ns: int | None = None,
    reconcile_budget: bool | None = None,
    initial_checkpoint_ref: ArtifactRef | None = None,
) -> None:
    """Stop after an actual accepted checkpoint or finish the real resume."""
    os.environ["POLISYOS_RUNNER_BACKEND"] = "local"
    store = FileSystemCAS(Path(root))
    run_id = "R_res01_two_stops"
    workflow = _workflow()
    registry = _once_registry(str(Path(root) / "invocations.txt"))
    FlakyFinalNode.fail_once = False
    resource_kwargs: dict[str, Any] = {}
    if resource_deadline_ns is not None:
        from polisyos.core.resources import WorkResourceProfile

        resource_kwargs = {
            "resource_profile": WorkResourceProfile(
                owner="test.checkpoint.resume",
                work_unit="node",
                memory_bytes_per_unit=1,
                memory_capacity_bytes=1,
                memory_estimate_source="test.measurement",
                capacity_source="test.capacity",
            ),
            "reservation_dir": Path(root).parent / "resource-registry",
            "resource_execution_timeout_s": 120,
            "resource_deadline_ns": resource_deadline_ns,
        }
    if stage == 0:
        ctx, bundle = _context(store, run_id)

        lock = acquire_run_lock(Path(root) / "runs" / run_id, run_id=run_id, mode="execute")
        try:
            initial_state = ExperimentState(
                run_id=run_id,
                inputs={"registry_bundle_ref": bundle},
                params={"seed": 7},
                last_checkpoint_ref=initial_checkpoint_ref,
            )
            if resource_kwargs:
                from polisyos.common import async_tools

                original = CASCheckpointHook.on_node_complete_async

                async def stop_after_first(self: Any, **kwargs: Any) -> Any:
                    result = await original(self, **kwargs)
                    if kwargs["alias"] == "step1":
                        os._exit(71)
                    return result

                CASCheckpointHook.on_node_complete_async = stop_after_first  # type: ignore[method-assign]
                executor = AsyncWorkflowExecutor(
                    ctx,
                    registry,
                    checkpoint_hook=CASCheckpointHook(
                        store=store,
                        run_dir=Path(root) / "runs" / run_id,
                        run_lock_generation=lock.generation,
                        unbounded_io=True,
                    ),
                    resource_profile=resource_kwargs["resource_profile"],
                    reservation_dir=resource_kwargs["reservation_dir"],
                    operation_timeout_s=resource_kwargs["resource_execution_timeout_s"],
                    resource_deadline_ns=resource_kwargs["resource_deadline_ns"],
                    capture_workflow_execution_admission=True,
                )
                async_tools.run_coro_sync(
                    executor.execute(workflow, initial_state),
                    timeout_seconds=resource_kwargs["resource_execution_timeout_s"],
                )
            else:
                class FirstStop(CASCheckpointHook):
                    def on_node_complete(self, **kwargs: Any) -> Any:
                        result = super().on_node_complete(**kwargs)
                        if kwargs["alias"] == "step1":
                            os._exit(71)
                        return result

                checkpoint_hook = FirstStop(
                    store=store,
                    run_dir=Path(root) / "runs" / run_id,
                    run_lock_generation=lock.generation,
                )
                WorkflowExecutor(ctx, registry, checkpoint_hook=checkpoint_hook).execute(
                    workflow, initial_state
                )
        finally:
            lock.release()
    elif stage == 1:
        original = CASCheckpointHook.on_node_complete_async

        async def stop_after_second(self: Any, **kwargs: Any) -> Any:
            result = await original(self, **kwargs)
            if kwargs["alias"] == "step2":
                os._exit(72)
            return result

        CASCheckpointHook.on_node_complete_async = stop_after_second  # type: ignore[method-assign]
        resume_budget_kwargs = (
            {"require_reconciled_attempts": reconcile_budget is not False}
            if resource_kwargs
            else {}
        )
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            registry=registry,
            **resume_budget_kwargs,
            **resource_kwargs,
        )
    elif stage == 2:
        resume_budget_kwargs = (
            {"require_reconciled_attempts": True} if resource_kwargs else {}
        )
        result = resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            registry=registry,
            **resume_budget_kwargs,
            **resource_kwargs,
        )
        queue.put(
            {
                "status": result.report.status,
                "state": result.state.params,
                "registry_ref": result.state.inputs["registry_bundle_ref"].model_dump(mode="json"),
                "saved_refs": {
                    key: ref.model_dump(mode="json")
                    for key, ref in result.state.artifacts_index.items()
                },
                "node_output_refs": [
                    ref.model_dump(mode="json")
                    for node in result.report.nodes
                    for ref in node.artifacts
                ],
            }
        )
    else:
        resolved = resolve_latest_checkpoint(store, run_id)
        assert resolved is not None
        registry_ref = ExperimentState.model_validate(resolved[1].state).inputs[
            "registry_bundle_ref"
        ]
        control_id = "R_res01_uninterrupted_control"
        run = RunContext.start(store, registry_ref, run_id=control_id)
        ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("res01.control"))
        result = WorkflowExecutor(
            ctx, _once_registry(str(Path(root) / "control_invocations.txt"))
        ).execute(
            workflow,
            ExperimentState(
                run_id=control_id, inputs={"registry_bundle_ref": registry_ref}, params={"seed": 7}
            ),
        )
        queue.put(
            {
                "status": result.report.status,
                "state": result.state.params,
                "registry_ref": result.state.inputs["registry_bundle_ref"].model_dump(mode="json"),
                "saved_refs": {
                    key: ref.model_dump(mode="json")
                    for key, ref in result.state.artifacts_index.items()
                },
                "node_output_refs": [
                    ref.model_dump(mode="json")
                    for node in result.report.nodes
                    for ref in node.artifacts
                ],
            }
        )


def test_two_fresh_resumes_execute_each_node_once(tmp_path: Path) -> None:
    """A/B/C keep the original workflow identity across two real process stops."""
    root = tmp_path / "cas"
    process_context = multiprocessing.get_context("spawn")
    queue = process_context.Queue()
    workflow = _workflow()
    fingerprints: list[str] = []
    retained_refs: dict[str, ArtifactRef] = {}
    for stage, expected_exit in ((0, 71), (1, 72), (2, 0)):
        child = process_context.Process(
            target=_double_resume_worker, args=(str(root), stage, queue)
        )
        try:
            child.start()
            child.join(timeout=60)
            assert child.exitcode == expected_exit
        finally:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
        resolved = resolve_latest_checkpoint(FileSystemCAS(root), "R_res01_two_stops")
        assert resolved is not None
        head, checkpoint = resolved
        assert checkpoint.metadata.origin_workflow_fingerprint == compute_workflow_fingerprint(
            workflow
        )
        fingerprints.append(checkpoint.metadata.workflow_fingerprint)
        assert checkpoint.metadata.completed_nodes == ["step1", "step2", "final"][: stage + 1]
        checkpoint_state = ExperimentState.model_validate(
            materialize_checkpoint_state(FileSystemCAS(root), head.checkpoint_ref)
        )
        current_refs = checkpoint_state.artifacts_index
        assert len(current_refs) == stage + 1
        assert all(current_refs[key] == ref for key, ref in retained_refs.items())
        for ref in current_refs.values():
            assert ref.manifest_profile_sha256 is not None
            assert FileSystemCAS(root).verify(ref).ok
            assert FileSystemCAS(root).get_bytes(ref)
        retained_refs = dict(current_refs)
    observed = queue.get(timeout=5)
    queue.close()
    assert observed["status"] == "ok"
    assert len(observed["saved_refs"]) == 3
    assert observed["state"] == {"seed": 7, "step1": 1, "step2": 2, "final": True}
    assert fingerprints == [
        compute_workflow_fingerprint(workflow),
        compute_workflow_fingerprint(
            _build_resume_workflow_spec(workflow, completed_nodes=["step1"])
        ),
        compute_workflow_fingerprint(
            _build_resume_workflow_spec(workflow, completed_nodes=["step1", "step2"])
        ),
    ]
    events = (root / "invocations.txt").read_text(encoding="utf-8").splitlines()
    assert events == [str(inv.node_id) for inv in workflow.nodes]

    class PoisonRegistry:
        def get(self, _node_id: Any) -> Any:
            raise AssertionError("completed reopen must not look up a node")

    reopened = resume_from_checkpoint(
        FileSystemCAS(root), "R_res01_two_stops", workflow=workflow, registry=PoisonRegistry()
    )
    assert reopened.report.status == "ok" and reopened.report.nodes == []
    assert (root / "invocations.txt").read_text(encoding="utf-8").splitlines() == events
    control_queue = process_context.Queue()
    control = process_context.Process(
        target=_double_resume_worker, args=(str(root), 3, control_queue)
    )
    try:
        control.start()
        control.join(timeout=60)
        assert control.exitcode == 0
        control_observed = control_queue.get(timeout=5)
        control_events = (root / "control_invocations.txt").read_text(encoding="utf-8").splitlines()
        assert control_events == events
        assert control_observed["status"] == observed["status"]
        assert control_observed["state"] == observed["state"]
        assert control_observed["registry_ref"] == observed["registry_ref"]
        assert set(control_observed["saved_refs"]) == set(observed["saved_refs"])
        for key, ref in observed["saved_refs"].items():
            expected_ref = ArtifactRef.model_validate(ref)
            control_ref = ArtifactRef.model_validate(control_observed["saved_refs"][key])
            assert FileSystemCAS(root).get_bytes(expected_ref) == FileSystemCAS(root).get_bytes(
                control_ref
            )
    finally:
        if control.is_alive():
            control.terminate()
            control.join(timeout=5)
        control_queue.close()


def test_checkpoint_resume_reattaches_waiting_node_without_replaying_completed_work(
    tmp_path: Path,
) -> None:
    """The real checkpoint resume keeps a waiting node's ticket across process death."""
    from polisyos.core import run as core_run
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.resources import WorkResourceProfile, inspect_work_request, reserve_work

    root = tmp_path / "cas"
    reservation_dir = tmp_path / "resource-registry"
    store = FileSystemCAS(root)
    run_trace_path = root / "runs" / "R_res01_two_stops" / "trace.jsonl"
    deadline_ns = time.time_ns() + 300_000_000_000
    profile = WorkResourceProfile(
        owner="test.checkpoint.resume",
        work_unit="node",
        memory_bytes_per_unit=1,
        memory_capacity_bytes=1,
        memory_estimate_source="test.measurement",
        capacity_source="test.capacity",
    )
    workflow = _workflow()
    invocation = next(node for node in workflow.nodes if node.alias == "step2")
    request_id = hashlib.sha256(
        to_canonical_bytes(
            {
                "kind": "scientist.workflow.node",
                "run_id": "R_res01_two_stops",
                "workflow_id": workflow.workflow_id,
                "alias": invocation.alias,
                "node_id": str(invocation.node_id),
                "params": invocation.params,
            },
            CanonSpec(forbid_floats=False),
        )
    ).hexdigest()
    process_context = multiprocessing.get_context("spawn")
    result_queue = process_context.Queue()
    children: list[Any] = []
    held = None

    def start(stage: int, reconcile_budget: bool | None = None):
        child = process_context.Process(
            target=_double_resume_worker,
            args=(str(root), stage, result_queue, deadline_ns, reconcile_budget),
        )
        child.start()
        children.append(child)
        return child

    def wait_for_status(child, predicate):
        end = time.monotonic() + 60
        while time.monotonic() < end:
            if not child.is_alive():
                raise AssertionError(
                    f"resume process exited early: exitcode={child.exitcode}; "
                    f"invocations={invocation_trace()}; run_trace_tail={run_trace_tail()}"
                )
            status = inspect_work_request(request_id=request_id, reservation_dir=reservation_dir)
            if status is not None and predicate(status):
                return status
            time.sleep(0.05)
        raise AssertionError(
            "checkpoint resume did not reach the expected resource state; "
            f"invocations={invocation_trace()}; run_trace_tail={run_trace_tail()}"
        )

    def invocation_trace() -> list[str]:
        path = root / "invocations.txt"
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def run_trace_tail() -> list[str]:
        if not run_trace_path.exists():
            return []
        return run_trace_path.read_text(encoding="utf-8").splitlines()[-8:]

    try:
        first = start(0)
        first.join(timeout=60)
        assert first.exitcode == 71, (invocation_trace(), run_trace_tail())
        first_checkpoint = resolve_latest_checkpoint(store, "R_res01_two_stops")
        assert first_checkpoint is not None, run_trace_tail()
        first_checkpoint_ref = first_checkpoint[0].checkpoint_ref
        invocations_after_first_checkpoint = invocation_trace()
        trace_before_unreconciled_resume = run_trace_path.read_bytes()
        unreconciled = start(1, reconcile_budget=False)
        unreconciled.join(timeout=60)
        assert unreconciled.exitcode == 1, (invocation_trace(), run_trace_tail())
        assert invocation_trace() == invocations_after_first_checkpoint, run_trace_tail()
        assert run_trace_path.read_bytes() == trace_before_unreconciled_resume, run_trace_tail()
        assert inspect_work_request(request_id=request_id, reservation_dir=reservation_dir) is None

        held = reserve_work(profile=profile, requested_units=1, reservation_dir=reservation_dir)
        waiter = start(1)
        before = wait_for_status(
            waiter, lambda status: status.state == "waiting" and status.attached
        )
        waiter.kill()
        waiter.join(timeout=10)
        assert waiter.exitcode is not None
        orphan = inspect_work_request(request_id=request_id, reservation_dir=reservation_dir)
        assert orphan is not None and orphan.sequence == before.sequence and not orphan.attached

        resumed = start(1)
        reattached = wait_for_status(
            resumed, lambda status: status.state == "waiting" and status.attached
        )
        assert reattached.sequence == before.sequence
        held.release()
        resumed.join(timeout=60)
        assert resumed.exitcode == 72, (invocation_trace(), run_trace_tail())
        resumed_attempts = core_run.read_runtime_invocation_attempts(
            store, run_trace_path, run_id="R_res01_two_stops"
        )
        step_two_attempt = next(
            attempt
            for attempt in resumed_attempts
            if attempt.basis.node_alias == "step2" and attempt.outcome is not None
        )
        step_two_input_state = ExperimentState.model_validate(
            load_core_json_artifact(store, step_two_attempt.basis.input_state_ref)
        )
        assert step_two_input_state.last_checkpoint_ref == first_checkpoint_ref
        step_two_checkpoint = resolve_latest_checkpoint(store, "R_res01_two_stops")
        assert step_two_checkpoint is not None, run_trace_tail()
        step_two_checkpoint_ref = step_two_checkpoint[0].checkpoint_ref
        final = start(2)
        final.join(timeout=60)
        assert final.exitcode == 0, (invocation_trace(), run_trace_tail())
        final_attempt = next(
            attempt
            for attempt in core_run.read_runtime_invocation_attempts(
                store, run_trace_path, run_id="R_res01_two_stops"
            )
            if attempt.basis.node_alias == "final" and attempt.outcome is not None
        )
        final_input_state = ExperimentState.model_validate(
            load_core_json_artifact(store, final_attempt.basis.input_state_ref)
        )
        assert final_input_state.last_checkpoint_ref == step_two_checkpoint_ref
        observed = result_queue.get(timeout=5)
        assert observed["status"] == "ok"
        assert observed["state"] == {"seed": 7, "step1": 1, "step2": 2, "final": True}
        events = (root / "invocations.txt").read_text(encoding="utf-8").splitlines()
        assert events == [str(node.node_id) for node in workflow.nodes]
    finally:
        if held is not None:
            held.release()
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
        result_queue.close()


def test_reconciled_resume_rejects_foreign_checkpoint_pointer_before_dispatch(
    tmp_path: Path,
) -> None:
    """A foreign persisted checkpoint pointer is not replaced by the selected head."""
    root = tmp_path / "foreign-pointer-cas"
    store = FileSystemCAS(root)
    foreign_ref = store.put_json(
        {"run_id": "R_foreign_pointer"},
        PutOptions(kind="scientist.test_foreign_checkpoint", media_type="application/json"),
        return_selected_profile=True,
    )
    deadline_ns = time.time_ns() + 300_000_000_000
    process_context = multiprocessing.get_context("spawn")
    result_queue = process_context.Queue()
    run_trace_path = root / "runs" / "R_res01_two_stops" / "trace.jsonl"
    invocation_path = root / "invocations.txt"
    children: list[Any] = []

    def run_trace_tail() -> list[str]:
        if not run_trace_path.exists():
            return []
        return run_trace_path.read_text(encoding="utf-8").splitlines()[-8:]

    def start(stage: int):
        child = process_context.Process(
            target=_double_resume_worker,
            args=(str(root), stage, result_queue, deadline_ns, None, foreign_ref),
        )
        child.start()
        children.append(child)
        return child

    try:
        first = start(0)
        first.join(timeout=60)
        assert first.exitcode == 71, (run_trace_tail(),)
        trace_before_resume = run_trace_path.read_bytes()
        invocations_before_resume = invocation_path.read_text(encoding="utf-8").splitlines()

        rejected = start(1)
        rejected.join(timeout=60)
        assert rejected.exitcode == 1, (invocations_before_resume, run_trace_tail())
        assert invocation_path.read_text(encoding="utf-8").splitlines() == invocations_before_resume
        assert run_trace_path.read_bytes() == trace_before_resume
        head = load_checkpoint_head(run_trace_path.parent)
        assert head is not None
        resolved = resolve_latest_checkpoint(store, "R_res01_two_stops")
        assert resolved is not None
        assert resolved[0].checkpoint_ref == head.checkpoint_ref
        assert ExperimentState.model_validate(resolved[1].state).last_checkpoint_ref == foreign_ref
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
        result_queue.close()


def _parallel_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="wf_parallel_checkpoint_resume",
        required_binds=["run_id"],
        error_policy="fail_fast",
        nodes=[
            NodeInvocation(
                alias="left",
                node_id=ComponentId.parse("scientist.node_parallel_left@1.0.0"),
            ),
            NodeInvocation(
                alias="right",
                node_id=ComponentId.parse("scientist.node_parallel_right@1.0.0"),
            ),
            NodeInvocation(
                alias="final",
                node_id=ComponentId.parse("scientist.node_parallel_final@1.0.0"),
                depends_on=["left", "right"],
            ),
        ],
    )


@contextmanager
def _scoped_owner(tenant_id: str, cell_id: str) -> Iterator[None]:
    scope = AccessScope(
        tenant_id=tenant_id,
        cell_id=cell_id,
        principal_type="user",
        user_sub="checkpoint-test",
        roles=frozenset({PolicyOSRole.ADMIN}),
        max_pii_tier=PIIAccessLevel.NONE,
        mfa_verified=True,
    )
    token = set_current_access_scope(scope)
    try:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            yield
    finally:
        reset_current_access_scope(token)


def _context(
    store: FileSystemCAS,
    run_id: str,
    *,
    tenant_id: str | None = None,
    cell_id: str | None = None,
) -> tuple[ExecutionContext, object]:
    bundle = build_default_registry_bundle(store, return_selected_profile=True)
    run = RunContext.start(
        store=store,
        registry_bundle=bundle.bundle_ref,
        run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        access_scope=get_current_access_scope_or_none(),
    )
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("checkpoint_resume_test"))
    return ctx, bundle.bundle_ref


_EVENT_STREAM_RESUME_DATASET = "checkpoint-events"
_EVENT_STREAM_INITIAL_PAYLOAD = b' {"value": 1, "id": "a"}\r\n\n{"id":"b", "value":2}\n'
_EVENT_STREAM_REPLACEMENT_PAYLOAD = b'{"event_id":"changed","value":9}\n'
_EVENT_STREAM_INPUT_KEY = "event_stream_fetch_result_ref"


class _EventStreamCheckpointSeedNode:
    """Record a completed workflow node before a fresh-process resume."""

    _spec = NodeSpec(
        metadata=_meta("scientist.node_event_stream_checkpoint_seed@1.0.0", "EventStreamSeed"),
        state_writes=["params.event_stream_seeded"],
    )

    def __init__(self, invocation_log: Path) -> None:
        self._invocation_log = invocation_log

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        del ctx
        _record_event_stream_invocation(self._invocation_log, "seed")
        new_state = state.model_copy(deep=True)
        new_state.params["event_stream_seeded"] = True
        return NodeOutcome(status="ok", state=new_state)


class _ReadPinnedEventStreamNode:
    """Reopen one exact persisted source result and verify its original bytes."""

    _spec = NodeSpec(
        metadata=_meta("scientist.node_read_pinned_event_stream@1.0.0", "ReadPinnedEventStream"),
        state_reads=[f"inputs.{_EVENT_STREAM_INPUT_KEY}"],
        state_writes=[
            "params.event_stream_payload_sha256",
            "params.event_stream_version_content_hash",
            "params.event_stream_row_count",
        ],
    )

    def __init__(self, invocation_log: Path) -> None:
        self._invocation_log = invocation_log

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        ref = state.inputs[_EVENT_STREAM_INPUT_KEY]
        if ref.manifest_profile_sha256 is None or not ctx.store.verify(ref).ok:
            raise ValueError("event_stream_checkpoint_ref_not_verified")
        wire = ctx.store.get_bytes(ref)
        restored = ResultSerializer.deserialize(wire)
        if not isinstance(restored.data, EventStreamRows):
            raise TypeError("event_stream_checkpoint_payload_not_source_rows")
        payload = restored.data.verified_payload(restored.version)
        payload_digest = hashlib.sha256(payload).hexdigest()
        version_content_hash = f"sha256:{payload_digest}"
        if restored.version.content_hash != version_content_hash:
            raise ValueError("event_stream_checkpoint_payload_version_mismatch")
        if restored.row_count != len(restored.data):
            raise ValueError("event_stream_checkpoint_row_count_mismatch")

        _record_event_stream_invocation(self._invocation_log, "read")
        new_state = state.model_copy(deep=True)
        new_state.params["event_stream_payload_sha256"] = payload_digest
        new_state.params["event_stream_version_content_hash"] = restored.version.content_hash
        new_state.params["event_stream_row_count"] = restored.row_count
        return NodeOutcome(status="ok", state=new_state)


def _record_event_stream_invocation(path: Path, alias: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{alias}:{os.getpid()}\n")
        handle.flush()
        os.fsync(handle.fileno())


def _event_stream_resume_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="wf_event_stream_pinned_source_resume",
        required_binds=["run_id"],
        error_policy="fail_fast",
        nodes=[
            NodeInvocation(
                alias="seed",
                node_id=ComponentId.parse("scientist.node_event_stream_checkpoint_seed@1.0.0"),
            ),
            NodeInvocation(
                alias="read_source",
                node_id=ComponentId.parse("scientist.node_read_pinned_event_stream@1.0.0"),
                depends_on=["seed"],
            ),
        ],
    )


def _event_stream_resume_registry(invocation_log: Path) -> NodeRegistry:
    registry = NodeRegistry()
    registry.register(_EventStreamCheckpointSeedNode(invocation_log))
    registry.register(_ReadPinnedEventStreamNode(invocation_log))
    return registry


def _event_stream_resume_process(
    cas_root: str,
    stage: Literal["checkpoint", "resume"],
    selected_ref_payload: dict[str, Any] | None,
    result_queue: Any,
) -> None:
    """Publish one checkpoint or resume only from its persisted state in a new process."""
    os.environ["POLISYOS_RUNNER_BACKEND"] = "local"
    root = Path(cas_root)
    store = FileSystemCAS(root)
    run_id = "R_event_stream_source_resume"
    workflow = _event_stream_resume_workflow()
    registry = _event_stream_resume_registry(root / "event_stream_invocations.txt")
    if stage == "checkpoint":
        if selected_ref_payload is None:
            raise ValueError("event_stream_checkpoint_input_ref_required")
        selected_ref = ArtifactRef.model_validate(selected_ref_payload)
        if selected_ref.manifest_profile_sha256 is None:
            raise ValueError("event_stream_checkpoint_profile_required")
        ctx, bundle_ref = _context(store, run_id)

        class StopAfterSeed(CASCheckpointHook):
            def on_node_complete(self, **kwargs: Any) -> Any:
                result = super().on_node_complete(**kwargs)
                if kwargs["alias"] == "seed":
                    os._exit(71)
                return result

        lock = acquire_run_lock(root / "runs" / run_id, run_id=run_id, mode="execute")
        try:
            WorkflowExecutor(
                ctx,
                registry,
                checkpoint_hook=StopAfterSeed(
                    store=store,
                    run_dir=root / "runs" / run_id,
                    run_lock_generation=lock.generation,
                ),
            ).execute(
                workflow,
                ExperimentState(
                    run_id=run_id,
                    inputs={
                        "registry_bundle_ref": bundle_ref,
                        _EVENT_STREAM_INPUT_KEY: selected_ref,
                    },
                ),
            )
        finally:
            lock.release()
        return

    if selected_ref_payload is not None:
        raise ValueError("event_stream_resume_must_use_checkpoint_inputs")
    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=registry,
        checkpoint_policy="strict",
    )
    result_queue.put(
        {
            "pid": os.getpid(),
            "status": resumed.report.status,
            "params": resumed.state.params,
            "source_ref": resumed.state.inputs[_EVENT_STREAM_INPUT_KEY].model_dump(mode="json"),
        }
    )


def _assert_manifest_binds_ref(manifest: Any, ref: ArtifactRef) -> None:
    assert ref.manifest_profile_sha256 is not None
    assert any(
        item.artifact_id == ref.artifact_id
        and item.manifest_profile_sha256 == ref.manifest_profile_sha256
        for item in manifest.inputs
    )


def test_resume_uses_pinned_event_stream_payload_after_source_changes_in_fresh_process(
    tmp_path: Path,
) -> None:
    """Resume reads the selected source-version CAS bytes, never the changed URL."""
    source = tmp_path / "events.jsonl"
    source.write_bytes(_EVENT_STREAM_INITIAL_PAYLOAD)
    source_url = source.as_uri()
    cas_root = tmp_path / "cas"
    connector_registry = ConnectorRegistry()
    connector_registry.register(EventStreamConnector, config=ConnectionConfig(url=source_url))
    captured: list[tuple[FetchResult[Any], FetchResult[Any], ArtifactRef]] = []

    def capture_persisted_result(
        connector_id: str,
        dataset_id: str,
        request: FetchRequest,
        original: FetchResult[Any],
        persisted: FetchResult[Any],
        ref: ArtifactRef,
        evidence: object,
    ) -> None:
        assert connector_id == EventStreamConnector.connector_id
        assert dataset_id == request.dataset_id == _EVENT_STREAM_RESUME_DATASET
        assert persisted.data == original.data
        assert evidence is not None
        captured.append((original, persisted, ref))

    ingestion = run_orchestrated_ingestion(
        connector_manifest={
            "datasets": [
                {
                    "connector_id": EventStreamConnector.connector_id,
                    "dataset_id": _EVENT_STREAM_RESUME_DATASET,
                }
            ]
        },
        source="synthetic-checkpoint-event-stream",
        license_name="synthetic",
        cas_root=cas_root,
        connection_config=ConnectionConfig(url=source_url),
        ingestion_dependencies=resolve_ingestion_dependencies(registry=connector_registry),
        persisted_result_sink=capture_persisted_result,
    )
    assert ingestion.status == "completed" and ingestion.datasets_fetched == 1
    [(original, persisted, selected_ref)] = captured
    assert selected_ref.manifest_profile_sha256 is not None
    assert isinstance(persisted.data, EventStreamRows)
    original_payload = persisted.data.verified_payload(persisted.version)
    expected_payload_digest = hashlib.sha256(original_payload).hexdigest()
    assert isinstance(original.data, EventStreamRows)
    assert original.version == persisted.version
    assert original.data.verified_payload(original.version) == original_payload
    assert original_payload == _EVENT_STREAM_INITIAL_PAYLOAD

    initial_store = FileSystemCAS(cas_root)
    assert initial_store.verify(selected_ref).ok
    original_wire = initial_store.get_bytes(selected_ref)
    restored_before = ResultSerializer.deserialize(original_wire)
    assert isinstance(restored_before.data, EventStreamRows)
    assert restored_before.version.content_hash == f"sha256:{expected_payload_digest}"
    assert restored_before.data.verified_payload(restored_before.version) == original_payload

    process_context = multiprocessing.get_context("spawn")
    checkpoint_process = process_context.Process(
        target=_event_stream_resume_process,
        args=(
            str(cas_root),
            "checkpoint",
            selected_ref.model_dump(mode="json"),
            None,
        ),
    )
    checkpoint_process.start()
    checkpoint_process.join(timeout=60)
    if checkpoint_process.is_alive():
        checkpoint_process.terminate()
        checkpoint_process.join(timeout=5)
    assert checkpoint_process.exitcode == 71
    checkpoint_pid = checkpoint_process.pid

    resolved = resolve_latest_checkpoint(initial_store, "R_event_stream_source_resume")
    assert resolved is not None
    checkpoint_head, checkpoint = resolved
    assert checkpoint.metadata.completed_nodes == ["seed"]
    checkpoint_state = ExperimentState.model_validate(
        materialize_checkpoint_state(initial_store, checkpoint_head.checkpoint_ref)
    )
    assert checkpoint_state.inputs[_EVENT_STREAM_INPUT_KEY] == selected_ref
    _assert_manifest_binds_ref(
        initial_store.get_manifest(checkpoint_head.checkpoint_ref), selected_ref
    )

    source.write_bytes(_EVENT_STREAM_REPLACEMENT_PAYLOAD)
    assert source.as_uri() == source_url
    assert source.read_bytes() == _EVENT_STREAM_REPLACEMENT_PAYLOAD

    resume_queue = process_context.Queue()
    resume_process = process_context.Process(
        target=_event_stream_resume_process,
        args=(str(cas_root), "resume", None, resume_queue),
    )
    try:
        resume_process.start()
        resume_process.join(timeout=60)
        if resume_process.is_alive():
            resume_process.terminate()
            resume_process.join(timeout=5)
        assert resume_process.exitcode == 0
        observed = resume_queue.get(timeout=5)
    finally:
        resume_queue.close()
        resume_queue.join_thread()

    assert observed["status"] == "ok"
    assert observed["pid"] == resume_process.pid and observed["pid"] != checkpoint_pid
    assert ArtifactRef.model_validate(observed["source_ref"]) == selected_ref
    assert observed["params"]["event_stream_payload_sha256"] == expected_payload_digest
    assert observed["params"]["event_stream_version_content_hash"] == persisted.version.content_hash
    assert observed["params"]["event_stream_row_count"] == len(persisted.data) == 2

    invocation_lines = (
        (cas_root / "event_stream_invocations.txt").read_text(encoding="utf-8").splitlines()
    )
    assert invocation_lines == [f"seed:{checkpoint_pid}", f"read:{resume_process.pid}"]

    final_store = FileSystemCAS(cas_root)
    assert final_store.verify(selected_ref).ok
    assert final_store.get_bytes(selected_ref) == original_wire
    restored_after = ResultSerializer.deserialize(final_store.get_bytes(selected_ref))
    assert isinstance(restored_after.data, EventStreamRows)
    final_payload = restored_after.data.verified_payload(restored_after.version)
    assert final_payload == original_payload == _EVENT_STREAM_INITIAL_PAYLOAD
    assert restored_after.version.content_hash == (
        f"sha256:{hashlib.sha256(final_payload).hexdigest()}"
    )
    assert restored_after.data == [
        {"value": 1, "id": "a"},
        {"id": "b", "value": 2},
    ]
    final_resolved = resolve_latest_checkpoint(final_store, "R_event_stream_source_resume")
    assert final_resolved is not None
    final_head, final_checkpoint = final_resolved
    assert final_checkpoint.metadata.completed_nodes == ["seed", "read_source"]
    final_state = ExperimentState.model_validate(
        materialize_checkpoint_state(final_store, final_head.checkpoint_ref)
    )
    assert final_state.inputs[_EVENT_STREAM_INPUT_KEY] == selected_ref
    _assert_manifest_binds_ref(final_store.get_manifest(final_head.checkpoint_ref), selected_ref)


def _truncate_trace_without_cache_stores(trace_path: Path) -> None:
    records = []
    for line in trace_path.read_text("utf-8").splitlines():
        if not line.strip():
            continue
        evt = json.loads(line)
        if evt.get("event") == "NODE_CACHE_STORE":
            continue
        records.append(evt)
    trace_path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=True) for item in records) + "\n",
        encoding="utf-8",
    )


def test_resume_uses_checkpoint_cache_refs_when_trace_is_truncated(tmp_path: Path) -> None:
    StepOneNode.calls = 0
    StepTwoNode.calls = 0
    FlakyFinalNode.calls = 0
    FlakyFinalNode.fail_once = True

    store = FileSystemCAS(tmp_path)
    workflow = _workflow()
    run_id = "R_checkpoint_resume"

    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 7},
    )
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / run_id,
        checkpoint_policy="strict",
    )

    interrupt_before_finalize(
        ctx.run,
        lambda: WorkflowExecutor(ctx, _registry(), checkpoint_hook=hook).execute(workflow, state),
    )
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 1

    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    head, checkpoint_artifact = resolved
    assert head.sequence_number == 1
    assert checkpoint_artifact.metadata.completed_nodes == ["step1", "step2"]
    assert len(checkpoint_artifact.metadata.cache_entry_refs) >= 2

    trace_path = tmp_path / "runs" / run_id / "trace.jsonl"
    _truncate_trace_without_cache_stores(trace_path)

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )

    assert resumed.report.status == "ok"
    assert resumed.state.params.get("final") is True

    # step1/step2 should be skipped via cache warm-up from checkpoint metadata
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 2


@pytest.mark.parametrize(
    ("resume_tenant_id", "resume_cell_id"),
    [("tenant-b", "cell-a"), ("tenant-a", "cell-b")],
)
def test_resume_rejects_mismatched_tenant_or_cell_before_protected_action(
    tmp_path: Path,
    resume_tenant_id: str,
    resume_cell_id: str,
) -> None:
    StepOneNode.calls = 0
    StepTwoNode.calls = 0
    FlakyFinalNode.calls = 0
    FlakyFinalNode.fail_once = True

    store = FileSystemCAS(tmp_path).with_ambient_ownership_enforcement()
    workflow = _workflow()
    run_id = "R_checkpoint_tenant_scope"
    with _scoped_owner("tenant-a", "cell-a"):
        ctx, bundle_ref = _context(
            store,
            run_id,
            tenant_id="tenant-a",
            cell_id="cell-a",
        )
        state = ExperimentState(
            run_id=run_id,
            inputs={"registry_bundle_ref": bundle_ref},
            params={"seed": 13},
        )
        hook = CASCheckpointHook(
            store=store,
            run_dir=tmp_path / "runs" / run_id,
            checkpoint_policy="strict",
        )
        interrupt_before_finalize(
            ctx.run,
            lambda: WorkflowExecutor(ctx, _registry(), checkpoint_hook=hook).execute(
                workflow, state
            ),
        )
    protected_calls_before = (
        StepOneNode.calls,
        StepTwoNode.calls,
        FlakyFinalNode.calls,
    )
    trace_path = tmp_path / "runs" / run_id / "trace.jsonl"
    trace_before = trace_path.read_bytes()

    # The supported owned store refuses the foreign scope before checkpoint bytes are read.
    with (
        _scoped_owner(resume_tenant_id, resume_cell_id),
        pytest.raises(
            ArtifactOwnershipError,
            match=f"{resume_tenant_id}/{resume_cell_id} for read_raw_manifest",
        ),
    ):
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            registry=_registry(),
            registry_bundle_ref=bundle_ref,
            checkpoint_policy="strict",
        )

    assert (
        StepOneNode.calls,
        StepTwoNode.calls,
        FlakyFinalNode.calls,
    ) == protected_calls_before
    assert trace_path.read_bytes() == trace_before

    with _scoped_owner("tenant-a", "cell-a"):
        resumed = resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            registry=_registry(),
            registry_bundle_ref=bundle_ref,
            checkpoint_policy="strict",
        )

    assert resumed.report.status == "ok"
    assert resumed.state.params.get("final") is True
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 2


def test_resume_falls_back_to_local_runner_when_distributed_backend_is_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "temporal")

    StepOneNode.calls = 0
    StepTwoNode.calls = 0
    FlakyFinalNode.calls = 0
    FlakyFinalNode.fail_once = True

    store = FileSystemCAS(tmp_path)
    workflow = _workflow()
    run_id = "R_checkpoint_resume_temporal_config"

    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 11},
    )
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / run_id,
        checkpoint_policy="strict",
    )

    interrupt_before_finalize(
        ctx.run,
        lambda: WorkflowExecutor(ctx, _registry(), checkpoint_hook=hook).execute(workflow, state),
    )
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 1

    trace_path = tmp_path / "runs" / run_id / "trace.jsonl"
    _truncate_trace_without_cache_stores(trace_path)

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )

    assert resumed.report.status == "ok"
    assert resumed.state.params.get("final") is True
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 2


def test_resume_uses_configured_distributed_runner_with_pruned_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "temporal")
    monkeypatch.setenv("POLISYOS_TEMPORAL_SERVER_URL", "grpc://unused")

    StepOneNode.calls = 0
    StepTwoNode.calls = 0
    FlakyFinalNode.calls = 0
    FlakyFinalNode.fail_once = True

    store = FileSystemCAS(tmp_path)
    workflow = _workflow()
    run_id = "R_checkpoint_resume_distributed_pruned"

    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 17},
    )
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / run_id,
        checkpoint_policy="strict",
    )

    interrupt_before_finalize(
        ctx.run,
        lambda: WorkflowExecutor(ctx, _registry(), checkpoint_hook=hook).execute(workflow, state),
    )
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 1

    trace_path = tmp_path / "runs" / run_id / "trace.jsonl"
    _truncate_trace_without_cache_stores(trace_path)

    class _CapturingRunner:
        def __init__(self) -> None:
            self.workflow_aliases: list[str] = []
            self.cache_seed_refs = None
            self.calls = 0

        async def execute_workflow(
            self,
            workflow,
            state,
            ctx,
            registry,
            *,
            checkpoint_hook=None,
            checkpoint_cache_seed_refs=None,
            max_parallelism=None,
        ):
            self.calls += 1
            self.workflow_aliases = [inv.alias for inv in workflow.nodes]
            self.cache_seed_refs = list(checkpoint_cache_seed_refs or [])
            return await AsyncWorkflowExecutor(
                ctx,
                registry,
                checkpoint_hook=checkpoint_hook,
                checkpoint_cache_seed_refs=checkpoint_cache_seed_refs,
                max_parallelism=max_parallelism or 4,
            ).execute(workflow, state)

    capturing_runner = _CapturingRunner()
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.engine.runner.config.build_workflow_runner",
        lambda config: capturing_runner,
    )

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )

    assert resumed.report.status == "ok"
    assert resumed.state.params.get("final") is True
    assert capturing_runner.calls == 1
    assert capturing_runner.workflow_aliases == ["final"]
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 2

    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    _, checkpoint_artifact = resolved
    assert checkpoint_artifact.metadata.completed_nodes == ["step1", "step2", "final"]


@pytest.mark.asyncio
async def test_async_executor_resume_uses_checkpoint_cache_refs_when_trace_is_truncated(
    tmp_path: Path,
) -> None:
    StepOneNode.calls = 0
    StepTwoNode.calls = 0
    FlakyFinalNode.calls = 0
    FlakyFinalNode.fail_once = True

    store = FileSystemCAS(tmp_path)
    workflow = _workflow()
    run_id = "R_async_checkpoint_resume"

    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 7},
    )
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / run_id,
        checkpoint_policy="strict",
    )

    await interrupt_before_finalize_async(
        ctx.run,
        lambda: AsyncWorkflowExecutor(ctx, _registry(), checkpoint_hook=hook).execute(
            workflow, state
        ),
    )
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 1

    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    head, checkpoint_artifact = resolved
    assert head.sequence_number == 1
    assert checkpoint_artifact.metadata.completed_nodes == ["step1", "step2"]
    assert len(checkpoint_artifact.metadata.cache_entry_refs) >= 2

    trace_path = tmp_path / "runs" / run_id / "trace.jsonl"
    _truncate_trace_without_cache_stores(trace_path)

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )

    assert resumed.report.status == "ok"
    assert resumed.state.params.get("final") is True
    assert StepOneNode.calls == 1
    assert StepTwoNode.calls == 1
    assert FlakyFinalNode.calls == 2


class _SimulatedWorkerStopError(RuntimeError):
    """Stop immediately after a checkpoint becomes the durable head."""


class _StopAfterTierCheckpoint(CASCheckpointHook):
    async def on_tier_complete_async(
        self,
        *,
        state: ExperimentState,
        alias: str,
        node_id: str,
        completed_nodes: list[str],
        workflow_id: str,
        workflow_fingerprint: str,
        cache_entry_refs: list[ArtifactRef],
    ) -> None:
        await super().on_tier_complete_async(
            state=state,
            alias=alias,
            node_id=node_id,
            completed_nodes=completed_nodes,
            workflow_id=workflow_id,
            workflow_fingerprint=workflow_fingerprint,
            cache_entry_refs=cache_entry_refs,
        )
        raise _SimulatedWorkerStopError("worker stopped after checkpoint publication")


class _NodeOnlyCASCheckpointHook:
    """Expose only the single-node callback of the real CAS checkpoint owner."""

    def __init__(self, delegate: CASCheckpointHook) -> None:
        self._delegate = delegate
        self.calls = 0

    async def on_node_complete_async(self, **kwargs: Any) -> Any:
        self.calls += 1
        return await self._delegate.on_node_complete_async(**kwargs)


def _resume_parallel_tier_in_fresh_process(
    cas_root: str,
    run_id: str,
    bundle_ref_payload: dict[str, Any],
    result_queue: Any,
) -> None:
    """Read and resume a durable tier head without the writer's process state."""
    ParallelLeftNode.calls = 0
    ParallelRightNode.calls = 0
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = False

    reopened_store = FileSystemCAS(Path(cas_root))
    resolved = resolve_latest_checkpoint(reopened_store, run_id)
    assert resolved is not None
    head, checkpoint_artifact = resolved
    assert checkpoint_artifact.state is not None

    resumed = resume_from_checkpoint(
        reopened_store,
        run_id,
        workflow=_parallel_workflow(),
        registry=_parallel_registry(),
        registry_bundle_ref=ArtifactRef.model_validate(bundle_ref_payload),
        checkpoint_policy="strict",
    )
    result_queue.put(
        {
            "pid": os.getpid(),
            "sequence_number": head.sequence_number,
            "completed_nodes": checkpoint_artifact.metadata.completed_nodes,
            "checkpoint_params": checkpoint_artifact.state["params"],
            "report_status": resumed.report.status,
            "resumed_params": resumed.state.params,
            "peer_calls": [ParallelLeftNode.calls, ParallelRightNode.calls],
            "final_calls": FlakyAfterParallelNode.calls,
        }
    )


@pytest.mark.asyncio
async def test_parallel_tier_rejects_node_only_hook_before_any_side_effect(
    tmp_path: Path,
) -> None:
    ParallelLeftNode.calls = 0
    ParallelRightNode.calls = 0
    FlakyAfterParallelNode.calls = 0

    store = FileSystemCAS(tmp_path)
    workflow = _parallel_workflow()
    run_id = "R_async_parallel_node_only_hook_refused"
    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 31},
    )
    hook = _NodeOnlyCASCheckpointHook(
        CASCheckpointHook(
            store=store,
            run_dir=tmp_path / "runs" / run_id,
            checkpoint_policy="strict",
        )
    )

    with pytest.raises(CheckpointError, match="parallel_tier_requires_atomic_checkpoint_hook"):
        await LocalWorkflowRunner(max_parallelism=2).execute_workflow(
            workflow,
            state,
            ctx,
            _parallel_registry(),
            checkpoint_hook=hook,  # type: ignore[arg-type]
        )

    assert ParallelLeftNode.calls == 0
    assert ParallelRightNode.calls == 0
    assert FlakyAfterParallelNode.calls == 0
    assert hook.calls == 0
    assert resolve_latest_checkpoint(store, run_id) is None


@pytest.mark.asyncio
async def test_parallel_tier_checkpoint_survives_stop_without_reapplying_any_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ParallelLeftNode.calls = 0
    ParallelRightNode.calls = 0
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = True

    store = FileSystemCAS(tmp_path)
    workflow = _parallel_workflow()
    run_id = "R_async_parallel_stop_after_tier_checkpoint"
    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 29},
    )
    hook = _StopAfterTierCheckpoint(
        store=store,
        run_dir=tmp_path / "runs" / run_id,
        checkpoint_policy="strict",
    )

    with pytest.raises(_SimulatedWorkerStopError):
        await LocalWorkflowRunner(max_parallelism=2).execute_workflow(
            workflow,
            state,
            ctx,
            _parallel_registry(),
            checkpoint_hook=hook,
        )

    assert ParallelLeftNode.calls == 1
    assert ParallelRightNode.calls == 1
    assert FlakyAfterParallelNode.calls == 0

    assert isinstance(bundle_ref, ArtifactRef)
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    process_context = multiprocessing.get_context("spawn")
    result_queue = process_context.Queue()
    child = process_context.Process(
        target=_resume_parallel_tier_in_fresh_process,
        args=(str(tmp_path), run_id, bundle_ref.model_dump(mode="json"), result_queue),
    )
    try:
        child.start()
        child.join(timeout=60)
        assert child.exitcode == 0
        observed = result_queue.get(timeout=5)
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=5)
        result_queue.close()

    assert observed["pid"] != os.getpid()
    assert observed["completed_nodes"] == ["left", "right"]
    assert observed["checkpoint_params"] == {"seed": 29, "left": 1, "right": 2}
    assert observed["sequence_number"] == 1
    assert observed["report_status"] == "ok"
    assert observed["resumed_params"] == {
        "seed": 29,
        "left": 1,
        "right": 2,
        "final": True,
    }
    assert observed["peer_calls"] == [0, 0]
    assert observed["final_calls"] == 1
    assert ParallelLeftNode.calls == 1
    assert ParallelRightNode.calls == 1
    assert FlakyAfterParallelNode.calls == 0


@pytest.mark.asyncio
async def test_async_executor_parallel_tier_checkpoints_merged_state_for_resume(
    tmp_path: Path,
) -> None:
    ParallelLeftNode.calls = 0
    ParallelRightNode.calls = 0
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = True

    store = FileSystemCAS(tmp_path)
    workflow = _parallel_workflow()
    run_id = "R_async_parallel_resume"

    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 3},
    )
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / run_id,
        checkpoint_policy="strict",
    )

    await interrupt_before_finalize_async(
        ctx.run,
        lambda: AsyncWorkflowExecutor(
            ctx,
            _parallel_registry(),
            checkpoint_hook=hook,
            max_parallelism=2,
        ).execute(workflow, state),
    )
    assert ParallelLeftNode.calls == 1
    assert ParallelRightNode.calls == 1
    assert FlakyAfterParallelNode.calls == 1

    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    head, checkpoint_artifact = resolved
    assert head.sequence_number == 1
    assert checkpoint_artifact.metadata.completed_nodes == ["left", "right"]
    assert checkpoint_artifact.state is not None
    assert checkpoint_artifact.state["params"]["left"] == 1
    assert checkpoint_artifact.state["params"]["right"] == 2
    assert "final" not in checkpoint_artifact.state["params"]
    assert len(checkpoint_artifact.metadata.cache_entry_refs) >= 2

    trace_path = tmp_path / "runs" / run_id / "trace.jsonl"
    _truncate_trace_without_cache_stores(trace_path)

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_parallel_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )

    assert resumed.report.status == "ok"
    assert resumed.state.params["left"] == 1
    assert resumed.state.params["right"] == 2
    assert resumed.state.params["final"] is True
    assert ParallelLeftNode.calls == 1
    assert ParallelRightNode.calls == 1
    assert FlakyAfterParallelNode.calls == 2


class FailOnceParallelRightNode:
    """Fail its first call so checkpoint policies can be observed across resume."""

    calls = 0
    fail_once = True
    _spec = NodeSpec(
        metadata=_meta("scientist.node_parallel_right@1.0.0", "FlakyParallelRight"),
        state_writes=["params.right"],
    )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        type(self).calls += 1
        if type(self).fail_once:
            type(self).fail_once = False
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(code="node.flaky", message="simulated peer failure"),
            )

        new_state = state.model_copy(deep=True)
        new_state.params["right"] = 2
        return NodeOutcome(status="ok", state=new_state)


def _seeded_parallel_workflow(
    *, error_policy: Literal["fail_fast", "continue"] = "fail_fast"
) -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="wf_seeded_parallel_checkpoint_resume",
        required_binds=["run_id"],
        error_policy=error_policy,
        nodes=[
            NodeInvocation(
                alias="seed",
                node_id=ComponentId.parse("scientist.node_step_one@1.0.0"),
            ),
            NodeInvocation(
                alias="left",
                node_id=ComponentId.parse("scientist.node_parallel_left@1.0.0"),
                depends_on=["seed"],
            ),
            NodeInvocation(
                alias="right",
                node_id=ComponentId.parse("scientist.node_parallel_right@1.0.0"),
                depends_on=["seed"],
            ),
            NodeInvocation(
                alias="final",
                node_id=ComponentId.parse("scientist.node_parallel_final@1.0.0"),
                depends_on=["left", "right"],
            ),
        ],
    )


def _seeded_parallel_registry(*, right_node: Any | None = None) -> NodeRegistry:
    registry = NodeRegistry()
    for node in (
        StepOneNode(),
        ParallelLeftNode(),
        right_node or ParallelRightNode(),
        FlakyAfterParallelNode(),
    ):
        registry.register(node)
    return registry


def _seed_parallel_checkpoint(
    store: FileSystemCAS,
    *,
    run_id: str,
    workflow: WorkflowSpec,
) -> tuple[ExecutionContext, ArtifactRef, ExperimentState]:
    ctx, bundle_ref = _context(store, run_id)
    state = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={"seed": 29},
    )
    StepOneNode.calls = 0
    seeded = StepOneNode().execute(ctx, state)
    hook = CASCheckpointHook(
        store=store,
        run_dir=Path(store.root) / "runs" / run_id,
        checkpoint_policy="strict",
    )
    hook.mark_completed_node_status_established(prior_completed_nodes=[])
    hook.on_node_complete(
        state=seeded.state,
        alias="seed",
        node_id=str(workflow.nodes[0].node_id),
        completed_nodes=["seed"],
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        cache_entry_ref=None,
    )
    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    _, checkpoint = resolved
    assert checkpoint.state is not None
    assert checkpoint.metadata.completed_nodes == ["seed"]
    assert checkpoint.state["params"] == {"seed": 29, "step1": 1}
    ctx.run.suspend_for_resume()
    return ctx, bundle_ref, seeded.state


def _install_b73_left_frontier_removal() -> dict[str, Any]:
    """Omit one completed peer in the spawned child, pinned to the owner source."""
    executor_module = importlib.import_module(
        "polisyos.scientist.orchestration.engine.async_executor"
    )
    executor_class = executor_module.AsyncWorkflowExecutor
    if executor_class is not AsyncWorkflowExecutor:
        raise AssertionError("B73 removal probe loaded a different executor class")

    module_path = Path(executor_module.__file__).resolve()
    class_path = Path(inspect.getsourcefile(executor_class) or "").resolve()
    code_path = Path(executor_class._execute_admitted.__code__.co_filename).resolve()
    if class_path != module_path or code_path != module_path:
        raise AssertionError("B73 removal probe executor source origin changed")
    source_bytes = module_path.read_bytes()
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    if source_sha256 != ("d32c9066207047c5a6341e4c6347442923dcf4b42c6513ef41e7160223ee0351"):
        raise AssertionError("B73 removal probe executor source digest changed")

    source_tree = ast.parse(source_bytes.decode("utf-8"), filename=str(module_path))
    executor_classes = [
        node
        for node in source_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AsyncWorkflowExecutor"
    ]
    if len(executor_classes) != 1:
        raise AssertionError("B73 removal probe found an unexpected executor class count")
    execute_methods = [
        node
        for node in executor_classes[0].body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_execute_admitted"
    ]
    if len(execute_methods) != 1 or execute_methods[0].decorator_list:
        raise AssertionError("B73 removal probe found an unexpected execute method")

    def is_completed_frontier_extend(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "extend"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "completed_nodes"
            and len(node.args) == 1
            and not node.keywords
        )

    def has_original_frontier_argument(node: ast.Call) -> bool:
        return isinstance(node.args[0], ast.Name) and node.args[0].id == "tier_completed"

    all_frontier_extends = [
        node for node in ast.walk(source_tree) if is_completed_frontier_extend(node)
    ]
    if len(all_frontier_extends) != 1 or not has_original_frontier_argument(
        all_frontier_extends[0]
    ):
        raise AssertionError("B73 removal probe found an unexpected frontier producer count")

    original_method = copy.deepcopy(execute_methods[0])
    mutant_method = copy.deepcopy(execute_methods[0])
    mutant_frontier_extends = [
        node for node in ast.walk(mutant_method) if is_completed_frontier_extend(node)
    ]
    if len(mutant_frontier_extends) != 1:
        raise AssertionError("B73 removal probe could not isolate the frontier producer")
    original_argument = copy.deepcopy(mutant_frontier_extends[0].args[0])
    alias = "b73_frontier_alias"
    mutant_frontier_extends[0].args[0] = ast.GeneratorExp(
        elt=ast.Name(id=alias, ctx=ast.Load()),
        generators=[
            ast.comprehension(
                target=ast.Name(id=alias, ctx=ast.Store()),
                iter=ast.Name(id="tier_completed", ctx=ast.Load()),
                ifs=[
                    ast.Compare(
                        left=ast.Name(id=alias, ctx=ast.Load()),
                        ops=[ast.NotEq()],
                        comparators=[ast.Constant(value="left")],
                    )
                ],
                is_async=0,
            )
        ],
    )

    restored_method = copy.deepcopy(mutant_method)
    restored_frontier_extends = [
        node for node in ast.walk(restored_method) if is_completed_frontier_extend(node)
    ]
    if len(restored_frontier_extends) != 1:
        raise AssertionError("B73 removal probe restoration lost the frontier producer")
    restored_frontier_extends[0].args[0] = original_argument
    if ast.dump(restored_method, include_attributes=False) != ast.dump(
        original_method, include_attributes=False
    ):
        raise AssertionError("B73 removal probe changed AST outside the target argument")

    mutated_expression = ast.unparse(mutant_frontier_extends[0])
    compiled_module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            mutant_method,
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(compiled_module)
    namespace = dict(executor_module.__dict__)
    exec(  # noqa: S102 - source-pinned AST removal probe
        compile(compiled_module, filename=str(module_path), mode="exec"),
        namespace,
    )
    replacement = namespace.get("_execute_admitted")
    if replacement is None or not inspect.iscoroutinefunction(replacement):
        raise AssertionError("B73 removal probe did not compile the async owner method")
    if Path(replacement.__code__.co_filename).resolve() != module_path:
        raise AssertionError("B73 removal probe replacement lost source identity")
    executor_class._execute_admitted = replacement
    return {
        "source_sha256": source_sha256,
        "method": "AsyncWorkflowExecutor._execute_admitted",
        "original_expression": "completed_nodes.extend(tier_completed)",
        "mutated_expression": mutated_expression,
        "mutant_installed": True,
    }


def _b73_pause_writer_at_owner_phase(
    cas_root: str,
    run_id: str,
    bundle_ref_payload: dict[str, Any],
    cut: Literal["after_artifact_before_head", "after_head_before_history"],
    remove_left_from_frontier: bool,
    phase_queue: Any,
    release_event: Any,
) -> None:
    os.environ["POLISYOS_RUNNER_BACKEND"] = "local"
    os.environ["POLISYOS_RUNNER_MAX_PARALLELISM"] = "2"
    ParallelLeftNode.calls = 0
    ParallelRightNode.calls = 0
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = False

    store = FileSystemCAS(Path(cas_root))
    bundle_ref = ArtifactRef.model_validate(bundle_ref_payload)
    workflow = _seeded_parallel_workflow()
    checkpoint_module = importlib.import_module(
        "polisyos.scientist.orchestration.engine.checkpoint"
    )
    mutation_receipt: dict[str, Any] | None = None
    if remove_left_from_frontier:
        if cut != "after_artifact_before_head":
            raise AssertionError("B73 removal probe is limited to the first publication cut")
        try:
            mutation_receipt = _install_b73_left_frontier_removal()
        except Exception as exc:
            phase_queue.put({"phase": "probe_error", "error": repr(exc)})
            raise

    if cut == "after_artifact_before_head":
        original_update_head = checkpoint_module.update_checkpoint_head

        def pause_before_head(run_dir: Path, **kwargs: Any) -> Any:
            checkpoint_ref = kwargs["checkpoint_ref"]
            phase_queue.put(
                {
                    "phase": cut,
                    "mutation_receipt": mutation_receipt,
                    "checkpoint_ref": checkpoint_ref.model_dump(mode="json"),
                    "sequence_number": kwargs["sequence_number"],
                    "left_calls": ParallelLeftNode.calls,
                    "right_calls": ParallelRightNode.calls,
                    "final_calls": FlakyAfterParallelNode.calls,
                }
            )
            release_event.wait(180)
            return original_update_head(run_dir, **kwargs)

        checkpoint_module.update_checkpoint_head = pause_before_head
    elif cut == "after_head_before_history":
        original_append_history = checkpoint_module.append_checkpoint_history

        def pause_before_history(run_dir: Path, head: Any) -> None:
            phase_queue.put(
                {
                    "phase": cut,
                    "mutation_receipt": mutation_receipt,
                    "checkpoint_ref": head.checkpoint_ref.model_dump(mode="json"),
                    "sequence_number": head.sequence_number,
                    "left_calls": ParallelLeftNode.calls,
                    "right_calls": ParallelRightNode.calls,
                    "final_calls": FlakyAfterParallelNode.calls,
                }
            )
            release_event.wait(180)
            original_append_history(run_dir, head)

        checkpoint_module.append_checkpoint_history = pause_before_history
    else:  # pragma: no cover - the process target receives only the two declared cuts.
        raise AssertionError(f"unknown checkpoint cut: {cut}")

    resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_seeded_parallel_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )


def _assert_tier_cache_entries_bind_node_identity_and_content(
    store: FileSystemCAS,
    *,
    run_id: str,
    workflow: WorkflowSpec,
    completed_nodes: list[str],
    checkpoint_state: dict[str, Any],
    cache_entry_refs: list[ArtifactRef],
) -> tuple[str, ...]:
    """Resolve and verify cache entries for exactly the committed peer nodes."""
    peer_values = {"left": 1, "right": 2}
    expected_invocations = {
        invocation.alias: invocation
        for invocation in workflow.nodes
        if invocation.alias in peer_values and invocation.alias in completed_nodes
    }
    assert len(cache_entry_refs) == len(expected_invocations)
    artifact_ids = [str(ref.artifact_id) for ref in cache_entry_refs]
    assert len(artifact_ids) == len(set(artifact_ids))

    invocations_by_node_id = {
        str(invocation.node_id): invocation for invocation in expected_invocations.values()
    }
    observed_aliases: set[str] = set()
    proof_reader = NodeResultCache(store, run_id=run_id)
    peer_input_state = ExperimentState.model_validate(checkpoint_state)
    for alias in peer_values:
        peer_input_state.params.pop(alias, None)
    assert peer_input_state.params == {"seed": 29, "step1": 1}
    registry = _seeded_parallel_registry()
    for ref in cache_entry_refs:
        assert ref.kind == "scientist.node_cache_entry"
        payload = from_canonical_bytes(store.get_bytes(ref.artifact_id))
        entry = NodeCacheEntry.model_validate(payload)
        assert entry.schema_version == "2.0"
        assert entry.run_id == run_id
        invocation = invocations_by_node_id.get(entry.node_id)
        assert invocation is not None
        assert invocation.alias not in observed_aliases
        expected_key = compute_idempotency_key(
            spec=registry.get(invocation.node_id).spec,
            state=peer_input_state,
            bind_params=invocation.params,
        )
        assert entry.idempotency_key == expected_key
        assert entry.outcome_payload is not None
        assert entry.outcome_ref is None
        outcome = decode_node_outcome(entry.outcome_payload)
        assert outcome.status == "ok"
        assert outcome.state.run_id == run_id
        assert outcome.state.params.get(invocation.alias) == peer_values[invocation.alias]
        # The existing cache reader verifies CAS integrity, manifest profile,
        # run binding, and the versioned replay proof including the cache key.
        assert proof_reader.seed_from_entry_refs([ref]) == 1
        observed_aliases.add(invocation.alias)

    assert observed_aliases == set(expected_invocations)
    return tuple(sorted(observed_aliases))


def _cache_hit_aliases(cas_root: str, run_id: str) -> list[str]:
    trace_records = [
        json.loads(line)
        for line in (Path(cas_root) / "runs" / run_id / "trace.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    return sorted(
        record["phase"].removeprefix("scientist.node.")
        for record in trace_records
        if record["event"] == "NODE_CACHE_HIT"
    )


def _b73_fresh_reader_then_resume(
    cas_root: str,
    run_id: str,
    bundle_ref_payload: dict[str, Any],
    result_queue: Any,
) -> None:
    """Reopen, verify committed peer entries, and resume from a new process."""
    os.environ["POLISYOS_RUNNER_BACKEND"] = "local"
    os.environ["POLISYOS_RUNNER_MAX_PARALLELISM"] = "2"
    ParallelLeftNode.calls = 0
    ParallelRightNode.calls = 0
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = False

    store = FileSystemCAS(Path(cas_root))
    bundle_ref = ArtifactRef.model_validate(bundle_ref_payload)
    workflow = _seeded_parallel_workflow()
    before = resolve_latest_checkpoint(store, run_id)
    if before is None:
        raise AssertionError("fresh reader did not resolve a committed checkpoint")
    head, checkpoint = before
    assert checkpoint.state is not None
    verified_cache_aliases = _assert_tier_cache_entries_bind_node_identity_and_content(
        store,
        run_id=run_id,
        workflow=workflow,
        completed_nodes=checkpoint.metadata.completed_nodes,
        checkpoint_state=checkpoint.state,
        cache_entry_refs=checkpoint.metadata.cache_entry_refs,
    )
    before_resume = {
        "sequence_number": head.sequence_number,
        "checkpoint_ref": str(head.checkpoint_ref.artifact_id),
        "completed_nodes": list(checkpoint.metadata.completed_nodes),
        "params": dict(checkpoint.state["params"]),
        "cache_entry_refs": [str(ref.artifact_id) for ref in checkpoint.metadata.cache_entry_refs],
        "cache_aliases": list(verified_cache_aliases),
        "workflow_fingerprint": checkpoint.metadata.workflow_fingerprint,
        "origin_workflow_fingerprint": checkpoint.metadata.origin_workflow_fingerprint,
    }

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_seeded_parallel_registry(),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )
    result_queue.put(
        {
            "pid": os.getpid(),
            "before_resume": before_resume,
            "report_status": resumed.report.status,
            "resumed_aliases": [record.alias for record in resumed.report.nodes],
            "cache_hit_aliases": _cache_hit_aliases(cas_root, run_id),
            "resumed_params": dict(resumed.state.params),
            "peer_calls": [ParallelLeftNode.calls, ParallelRightNode.calls],
            "final_calls": FlakyAfterParallelNode.calls,
        }
    )


def test_seeded_checkpoint_publication_cuts_reopen_old_or_complete_frontier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh reader follows only the atomic head's committed tier frontier."""
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    monkeypatch.setenv("POLISYOS_RUNNER_MAX_PARALLELISM", "2")
    process_context = multiprocessing.get_context("spawn")
    for cut in ("after_artifact_before_head", "after_head_before_history"):
        store = FileSystemCAS(tmp_path / cut)
        workflow = _seeded_parallel_workflow()
        run_id = f"R_b73_seeded_publication_cut_{cut}"
        _, bundle_ref, _ = _seed_parallel_checkpoint(store, run_id=run_id, workflow=workflow)
        run_dir = Path(store.root) / "runs" / run_id
        seed_head = load_checkpoint_head(run_dir)
        assert seed_head is not None
        seed_checkpoint = load_checkpoint(store, seed_head.checkpoint_ref)
        seed_completed_nodes = list(seed_checkpoint.metadata.completed_nodes)
        assert seed_completed_nodes == ["seed"]
        expected_origin_fingerprint = compute_workflow_fingerprint(workflow)
        expected_residual_fingerprint = compute_workflow_fingerprint(
            _build_resume_workflow_spec(
                workflow,
                completed_nodes=seed_completed_nodes,
            )
        )
        phase_queue = process_context.Queue()
        release_event = process_context.Event()
        writer = process_context.Process(
            target=_b73_pause_writer_at_owner_phase,
            args=(
                str(store.root),
                run_id,
                bundle_ref.model_dump(mode="json"),
                cut,
                os.environ.get("POLISYOS_B73_REMOVE_LEFT_FRONTIER") == "1"
                and cut == "after_artifact_before_head",
                phase_queue,
                release_event,
            ),
        )
        try:
            writer.start()
            observed = phase_queue.get(timeout=60)
            assert observed["phase"] == cut
            remove_left_for_cut = (
                os.environ.get("POLISYOS_B73_REMOVE_LEFT_FRONTIER") == "1"
                and cut == "after_artifact_before_head"
            )
            if remove_left_for_cut:
                assert observed["mutation_receipt"] == {
                    "source_sha256": (
                        "d32c9066207047c5a6341e4c6347442923dcf4b42c6513ef41e7160223ee0351"
                    ),
                    "method": "AsyncWorkflowExecutor._execute_admitted",
                    "original_expression": "completed_nodes.extend(tier_completed)",
                    "mutated_expression": (
                        "completed_nodes.extend(("
                        "b73_frontier_alias for b73_frontier_alias "
                        "in tier_completed if b73_frontier_alias != 'left'))"
                    ),
                    "mutant_installed": True,
                }
            else:
                assert observed["mutation_receipt"] is None
            assert observed["left_calls"] == 1
            assert observed["right_calls"] == 1
            assert observed["final_calls"] == 0

            observed_ref = ArtifactRef.model_validate(observed["checkpoint_ref"])
            history = load_checkpoint_history(run_dir)
            history_refs = (
                []
                if history is None
                else [str(entry.checkpoint_ref.artifact_id) for entry in history.entries]
            )
            if cut == "after_artifact_before_head":
                current_head = load_checkpoint_head(run_dir)
                assert current_head == seed_head
                assert str(observed_ref.artifact_id) not in history_refs
                uncommitted = load_checkpoint(store, observed_ref)
                uncommitted_state = materialize_checkpoint_state(store, observed_ref)
                assert (
                    uncommitted.metadata.completed_node_status_contract == "native_node_outcome_v1"
                )
                assert uncommitted_state["params"] == {
                    "seed": 29,
                    "step1": 1,
                    "left": 1,
                    "right": 2,
                }
                _assert_tier_cache_entries_bind_node_identity_and_content(
                    store,
                    run_id=run_id,
                    workflow=workflow,
                    completed_nodes=["seed", "left", "right"],
                    checkpoint_state=uncommitted_state,
                    cache_entry_refs=uncommitted.metadata.cache_entry_refs,
                )
                assert uncommitted.metadata.completed_nodes == ["seed", "left", "right"]
                expected_before_resume = ["seed"]
                expected_resumed_aliases = ["left", "right", "final"]
                expected_cache_hits = ["left", "right"]
            else:
                current_head = load_checkpoint_head(run_dir)
                assert current_head is not None
                assert current_head.checkpoint_ref == observed_ref
                assert current_head.sequence_number == observed["sequence_number"]
                assert str(observed_ref.artifact_id) not in history_refs
                expected_before_resume = ["seed", "left", "right"]
                expected_resumed_aliases = ["final"]
                expected_cache_hits = []

            writer.terminate()
            writer.join(timeout=5)
            assert not writer.is_alive()
            assert writer.exitcode != 0
        finally:
            if writer.is_alive():
                writer.terminate()
                writer.join(timeout=5)
            phase_queue.close()

        result_queue = process_context.Queue()
        reader = process_context.Process(
            target=_b73_fresh_reader_then_resume,
            args=(
                str(store.root),
                run_id,
                bundle_ref.model_dump(mode="json"),
                result_queue,
            ),
        )
        try:
            reader.start()
            reader.join(timeout=60)
            result = result_queue.get(timeout=5)
            assert reader.exitcode == 0, result
        finally:
            if reader.is_alive():
                reader.terminate()
                reader.join(timeout=5)
            result_queue.close()

        assert result["pid"] != os.getpid()
        assert result["before_resume"]["origin_workflow_fingerprint"] == (
            expected_origin_fingerprint
        )
        expected_current_fingerprint = (
            expected_origin_fingerprint
            if cut == "after_artifact_before_head"
            else expected_residual_fingerprint
        )
        assert result["before_resume"]["workflow_fingerprint"] == (expected_current_fingerprint)
        assert result["before_resume"]["completed_nodes"] == expected_before_resume
        if cut == "after_head_before_history":
            assert result["before_resume"]["params"] == {
                "seed": 29,
                "step1": 1,
                "left": 1,
                "right": 2,
            }
            assert result["before_resume"]["cache_aliases"] == ["left", "right"]
        else:
            assert result["before_resume"]["params"] == {"seed": 29, "step1": 1}
            assert result["before_resume"]["cache_entry_refs"] == []
            assert result["before_resume"]["cache_aliases"] == []
        assert result["report_status"] == "ok"
        assert result["resumed_params"] == {
            "seed": 29,
            "step1": 1,
            "left": 1,
            "right": 2,
            "final": True,
        }
        # Head publication controls the residual plan. Verified trace-cache replay
        # can avoid producer calls for residual peers without promoting the staged head.
        assert result["resumed_aliases"] == expected_resumed_aliases
        assert result["cache_hit_aliases"] == expected_cache_hits
        assert result["peer_calls"] == [0, 0]
        assert result["final_calls"] == 1


def _b73_failure_policy_writer(
    cas_root: str,
    run_id: str,
    bundle_ref_payload: dict[str, Any],
    error_policy: Literal["fail_fast", "continue"],
    result_queue: Any,
) -> None:
    """Run the first failed tier attempt through the actual resume owner."""
    os.environ["POLISYOS_RUNNER_BACKEND"] = "local"
    os.environ["POLISYOS_RUNNER_MAX_PARALLELISM"] = "2"
    StepOneNode.calls = 0
    ParallelLeftNode.calls = 0
    FailOnceParallelRightNode.calls = 0
    FailOnceParallelRightNode.fail_once = True
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = False

    store = FileSystemCAS(Path(cas_root))
    bundle_ref = ArtifactRef.model_validate(bundle_ref_payload)
    workflow = _seeded_parallel_workflow(error_policy=error_policy)
    terminal_status: str | None = None
    original_finalize = RunContext.finalize

    def interrupt_failed_finalize(
        run: RunContext, status: str = "ok", **_kwargs: Any
    ) -> ArtifactRef:
        nonlocal terminal_status
        assert run.run_manifest.run_id == run_id
        terminal_status = status
        raise ExpectedRunInterruption

    RunContext.finalize = interrupt_failed_finalize
    try:
        with pytest.raises(ExpectedRunInterruption):
            resume_from_checkpoint(
                store,
                run_id,
                workflow=workflow,
                registry=_seeded_parallel_registry(right_node=FailOnceParallelRightNode()),
                registry_bundle_ref=bundle_ref,
                checkpoint_policy="strict",
            )
    finally:
        RunContext.finalize = original_finalize
    resolved = resolve_latest_checkpoint(store, run_id)
    if resolved is None:
        raise AssertionError("writer did not resolve a checkpoint after first attempt")
    head, checkpoint = resolved
    if checkpoint.state is None:
        raise AssertionError("writer checkpoint omitted state")
    result_queue.put(
        {
            "pid": os.getpid(),
            "report_status": terminal_status,
            "sequence_number": head.sequence_number,
            "checkpoint_ref": str(head.checkpoint_ref.artifact_id),
            "completed_nodes": list(checkpoint.metadata.completed_nodes),
            "params": dict(checkpoint.state["params"]),
            "cache_entry_refs": [
                str(ref.artifact_id) for ref in checkpoint.metadata.cache_entry_refs
            ],
            "peer_calls": [ParallelLeftNode.calls, FailOnceParallelRightNode.calls],
        }
    )


def _b73_failure_policy_fresh_reader(
    cas_root: str,
    run_id: str,
    bundle_ref_payload: dict[str, Any],
    error_policy: Literal["fail_fast", "continue"],
    expected_current_fingerprint: str,
    right_fails_once: bool,
    result_queue: Any,
) -> None:
    """Retry a failed tier from CAS with a fresh process and explicit transient control."""
    os.environ["POLISYOS_RUNNER_BACKEND"] = "local"
    os.environ["POLISYOS_RUNNER_MAX_PARALLELISM"] = "2"
    StepOneNode.calls = 0
    ParallelLeftNode.calls = 0
    FailOnceParallelRightNode.calls = 0
    # The first process consumed the transient failure. Set the reader behavior
    # explicitly rather than depending on process-local class state inheritance.
    FailOnceParallelRightNode.fail_once = right_fails_once
    FlakyAfterParallelNode.calls = 0
    FlakyAfterParallelNode.fail_once = False

    store = FileSystemCAS(Path(cas_root))
    bundle_ref = ArtifactRef.model_validate(bundle_ref_payload)
    workflow = _seeded_parallel_workflow(error_policy=error_policy)
    before = resolve_latest_checkpoint(store, run_id)
    if before is None:
        raise AssertionError("fresh failure-policy reader found no checkpoint")
    head, checkpoint = before
    if checkpoint.state is None:
        raise AssertionError("fresh failure-policy checkpoint omitted state")
    cache_aliases = _assert_tier_cache_entries_bind_node_identity_and_content(
        store,
        run_id=run_id,
        workflow=workflow,
        completed_nodes=checkpoint.metadata.completed_nodes,
        checkpoint_state=checkpoint.state,
        cache_entry_refs=checkpoint.metadata.cache_entry_refs,
    )
    origin_fingerprint = compute_workflow_fingerprint(workflow)
    current_fingerprint = checkpoint.metadata.workflow_fingerprint
    if checkpoint.metadata.origin_workflow_fingerprint != origin_fingerprint:
        raise AssertionError("reopened checkpoint origin workflow fingerprint changed")
    if current_fingerprint != expected_current_fingerprint:
        raise AssertionError("reopened checkpoint residual workflow fingerprint changed")

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        registry=_seeded_parallel_registry(right_node=FailOnceParallelRightNode()),
        registry_bundle_ref=bundle_ref,
        checkpoint_policy="strict",
    )
    result_queue.put(
        {
            "pid": os.getpid(),
            "before_resume": {
                "sequence_number": head.sequence_number,
                "checkpoint_ref": str(head.checkpoint_ref.artifact_id),
                "completed_nodes": list(checkpoint.metadata.completed_nodes),
                "params": dict(checkpoint.state["params"]),
                "cache_entry_refs": [
                    str(ref.artifact_id) for ref in checkpoint.metadata.cache_entry_refs
                ],
                "cache_aliases": list(cache_aliases),
                "workflow_fingerprint": current_fingerprint,
                "origin_workflow_fingerprint": (checkpoint.metadata.origin_workflow_fingerprint),
            },
            "report_status": resumed.report.status,
            "resumed_aliases": [record.alias for record in resumed.report.nodes],
            "cache_hit_aliases": _cache_hit_aliases(cas_root, run_id),
            "resumed_params": dict(resumed.state.params),
            "peer_calls": [ParallelLeftNode.calls, FailOnceParallelRightNode.calls],
            "final_calls": FlakyAfterParallelNode.calls,
        }
    )


def test_parallel_resume_fail_fast_rolls_back_and_continue_commits_only_successful_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh readers retry only the peers absent from the durable frontier."""
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    monkeypatch.setenv("POLISYOS_RUNNER_MAX_PARALLELISM", "2")
    process_context = multiprocessing.get_context("spawn")

    error_policies: tuple[Literal["fail_fast", "continue"], ...] = ("fail_fast", "continue")
    for error_policy in error_policies:
        store = FileSystemCAS(tmp_path / error_policy)
        workflow = _seeded_parallel_workflow(error_policy=error_policy)
        run_id = f"R_b73_failure_policy_{error_policy}"
        _, bundle_ref, _ = _seed_parallel_checkpoint(store, run_id=run_id, workflow=workflow)
        seed = resolve_latest_checkpoint(store, run_id)
        assert seed is not None
        _, seed_checkpoint = seed
        assert seed_checkpoint.state is not None
        expected_origin_fingerprint = compute_workflow_fingerprint(workflow)
        expected_residual_fingerprint = compute_workflow_fingerprint(
            _build_resume_workflow_spec(
                workflow,
                completed_nodes=list(seed_checkpoint.metadata.completed_nodes),
            )
        )
        expected_current_fingerprint = (
            expected_origin_fingerprint
            if error_policy == "fail_fast"
            else expected_residual_fingerprint
        )

        writer_queue = process_context.Queue()
        writer = process_context.Process(
            target=_b73_failure_policy_writer,
            args=(
                str(store.root),
                run_id,
                bundle_ref.model_dump(mode="json"),
                error_policy,
                writer_queue,
            ),
        )
        try:
            writer.start()
            writer.join(timeout=60)
            assert writer.exitcode == 0
            first = writer_queue.get(timeout=5)
        finally:
            if writer.is_alive():
                writer.terminate()
                writer.join(timeout=5)
            writer_queue.close()

        assert first["pid"] != os.getpid()
        assert first["report_status"] == "fail"
        assert first["peer_calls"] == [1, 1]
        if error_policy == "fail_fast":
            assert first["completed_nodes"] == ["seed"]
            assert first["params"] == {"seed": 29, "step1": 1}
            assert first["cache_entry_refs"] == []
        else:
            assert first["completed_nodes"] == ["seed", "left"]
            assert first["params"] == {"seed": 29, "step1": 1, "left": 1}
            assert len(first["cache_entry_refs"]) == 1

        reader_queue = process_context.Queue()
        reader = process_context.Process(
            target=_b73_failure_policy_fresh_reader,
            args=(
                str(store.root),
                run_id,
                bundle_ref.model_dump(mode="json"),
                error_policy,
                expected_current_fingerprint,
                False,
                reader_queue,
            ),
        )
        try:
            reader.start()
            reader.join(timeout=60)
            assert reader.exitcode == 0
            retried = reader_queue.get(timeout=5)
        finally:
            if reader.is_alive():
                reader.terminate()
                reader.join(timeout=5)
            reader_queue.close()

        assert retried["pid"] != first["pid"]
        before = retried["before_resume"]
        assert before["origin_workflow_fingerprint"] == expected_origin_fingerprint
        assert before["workflow_fingerprint"] == expected_current_fingerprint
        assert retried["report_status"] == "ok"
        assert retried["resumed_params"] == {
            "seed": 29,
            "step1": 1,
            "left": 1,
            "right": 2,
            "final": True,
        }
        assert retried["resumed_aliases"] == (
            ["left", "right", "final"] if error_policy == "fail_fast" else ["right", "final"]
        )
        assert retried["cache_hit_aliases"] == (["left"] if error_policy == "fail_fast" else [])
        assert retried["peer_calls"] == [0, 1]
        assert retried["final_calls"] == 1
        if error_policy == "fail_fast":
            assert before["completed_nodes"] == ["seed"]
            assert before["params"] == {"seed": 29, "step1": 1}
            assert before["cache_entry_refs"] == []
            assert before["cache_aliases"] == []
        else:
            assert before["completed_nodes"] == ["seed", "left"]
            assert before["params"] == {"seed": 29, "step1": 1, "left": 1}
            assert before["cache_aliases"] == ["left"]
            assert len(before["cache_entry_refs"]) == 1
