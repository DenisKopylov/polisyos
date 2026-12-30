"""Admission and cancellation for large Scientist execution tiers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.resources import ResourceReservationError, WorkResourceProfile
from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeError, NodeOutcome, NodeSpec
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec


def _executor(tmp_path, parallelism: int, *, slot_timeout: float | None = None):
    node = MagicMock()
    node.spec.state_writes = []
    registry = MagicMock(spec=NodeRegistry)
    registry.get.return_value = node
    context = ExecutionContext(
        store=FileSystemCAS(tmp_path), run=MagicMock(), logger=MagicMock(), metrics=None
    )
    return AsyncWorkflowExecutor(
        context,
        registry,
        max_parallelism=parallelism,
        semaphore_timeout_s=slot_timeout,
    )


def _tier(count: int, *, error_policy: str = "continue"):
    invocations = {
        f"n{index}": NodeInvocation(alias=f"n{index}", node_id="test.pool@1.0.0")
        for index in range(count)
    }
    workflow = WorkflowSpec(
        workflow_id="pool_test", nodes=list(invocations.values()), error_policy=error_policy
    )
    return list(invocations), invocations, workflow


class _BlockingResourceTask:
    """A real registered synchronous producer with a controllable thread lifetime."""

    def __init__(self, callback, *, node_id="test.resource_task@1.0.0"):
        self.callback = callback
        self.spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse(node_id),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                capabilities=Capability.SCIENTIST_NODE,
                display_name="Resource admission witness",
                description="A synchronous counted node with a controlled lifetime.",
                tags=["test"],
            ),
            state_reads=[],
            state_writes=[],
        )

    def execute(self, ctx, state):
        del ctx
        self.callback()
        return NodeOutcome(status="ok", state=state)


def _resource_workflow(
    tmp_path, name, registry, profile, *, count=2, resource_deadline_ns=None, **kwargs
):
    run = MagicMock()
    run.artifact_tenant_context.return_value = None
    run.run_manifest.run_id = name
    run.trace_path = None
    run.finalize.return_value = ArtifactRef(
        artifact_id="sha256:" + "ab" * 32, kind="run", media_type="application/json"
    )
    context = ExecutionContext(
        store=FileSystemCAS(tmp_path / name), run=run, logger=logging.getLogger(__name__)
    )
    executor = AsyncWorkflowExecutor(
        context,
        registry,
        max_parallelism=2,
        resource_profile=profile,
        reservation_dir=tmp_path / "reservations",
        operation_timeout_s=60,
        resource_deadline_ns=resource_deadline_ns or time.time_ns() + 60_000_000_000,
        **kwargs,
    )
    workflow = WorkflowSpec(
        workflow_id=name.replace("-", "_"),
        nodes=[
            NodeInvocation(alias=f"n{i}", node_id="test.resource_task@1.0.0") for i in range(count)
        ],
    )
    return executor, workflow, ExperimentState(run_id=name)


def _resource_profile(capacity):
    return WorkResourceProfile(
        owner="test.scientist.concurrent",
        work_unit="node",
        memory_bytes_per_unit=1,
        memory_capacity_bytes=capacity,
        memory_estimate_source="test.measurement",
        capacity_source="test.capacity",
    )


def _workflow_request_id(state, workflow, alias):
    from polisyos.core.canon import CanonSpec, to_canonical_bytes

    invocation = next(node for node in workflow.nodes if node.alias == alias)

    return hashlib.sha256(
        to_canonical_bytes(
            {
                "kind": "scientist.workflow.node",
                "run_id": state.run_id,
                "workflow_id": workflow.workflow_id,
                "alias": alias,
                "node_id": str(invocation.node_id),
                "params": invocation.params,
            },
            CanonSpec(forbid_floats=False),
        )
    ).hexdigest()


@pytest.mark.asyncio
async def test_real_workflows_share_resource_capacity_and_adapt(tmp_path):
    release = threading.Event()
    two_started = threading.Event()
    three_started = threading.Event()
    lock = threading.Lock()
    active = peak = 0

    def produce():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
            if active >= 2:
                two_started.set()
            if active >= 3:
                three_started.set()
        try:
            assert release.wait(10)
        finally:
            with lock:
                active -= 1

    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(produce))
    first_executor, first_workflow, first_state = _resource_workflow(
        tmp_path, "first", registry, _resource_profile(3)
    )
    second_executor, second_workflow, second_state = _resource_workflow(
        tmp_path, "second", registry, _resource_profile(3)
    )
    first = asyncio.create_task(first_executor.execute(first_workflow, first_state))
    second = None
    try:
        assert await asyncio.to_thread(two_started.wait, 8)
        second = asyncio.create_task(second_executor.execute(second_workflow, second_state))
        assert await asyncio.to_thread(three_started.wait, 8)
        await asyncio.sleep(0.05)
        with lock:
            assert active == peak == 3
    finally:
        release.set()
    results = await asyncio.gather(first, second)
    assert all(result.report.status == "ok" for result in results)
    assert all(len(result.report.nodes) == 2 for result in results)


@pytest.mark.asyncio
async def test_queued_small_workflow_runs_between_nodes_of_long_workflow(tmp_path):
    """One long workflow cannot retain a slot across all of its ready nodes."""
    from polisyos.core.resources import inspect_work_request

    entered = threading.Event()
    release = threading.Event()
    order = []

    def first_long():
        order.append("long_first")
        entered.set()
        assert release.wait(10)

    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(first_long, node_id="test.long_first@1.0.0"))
    registry.register(
        _BlockingResourceTask(lambda: order.append("long_second"), node_id="test.long_second@1.0.0")
    )
    registry.register(
        _BlockingResourceTask(lambda: order.append("short"), node_id="test.short@1.0.0")
    )
    profile = _resource_profile(1)
    deadline_ns = time.time_ns() + 60_000_000_000
    long_executor, _, long_state = _resource_workflow(
        tmp_path, "long", registry, profile, resource_deadline_ns=deadline_ns
    )
    short_executor, _, short_state = _resource_workflow(
        tmp_path, "short", registry, profile, resource_deadline_ns=deadline_ns
    )
    long_workflow = WorkflowSpec(
        workflow_id="long",
        nodes=[
            NodeInvocation(alias="first", node_id="test.long_first@1.0.0"),
            NodeInvocation(alias="second", node_id="test.long_second@1.0.0", depends_on=["first"]),
        ],
    )
    short_workflow = WorkflowSpec(
        workflow_id="short",
        nodes=[NodeInvocation(alias="only", node_id="test.short@1.0.0")],
    )
    short_id = _workflow_request_id(short_state, short_workflow, "only")

    long_task = asyncio.create_task(long_executor.execute(long_workflow, long_state))
    short_task = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        short_task = asyncio.create_task(short_executor.execute(short_workflow, short_state))
        deadline = asyncio.get_running_loop().time() + 8
        while asyncio.get_running_loop().time() < deadline:
            status = await asyncio.to_thread(
                inspect_work_request,
                request_id=short_id,
                reservation_dir=tmp_path / "reservations",
            )
            if status is not None and status.state == "waiting":
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("short workflow was not recorded as waiting")
        assert order == ["long_first"]
    finally:
        release.set()
    results = await asyncio.gather(long_task, short_task)
    assert all(result.report.status == "ok" for result in results)
    assert order == ["long_first", "short", "long_second"]


@pytest.mark.asyncio
async def test_fail_fast_rechecks_a_resource_waiter_before_its_producer(tmp_path):
    """A queued node must not start after its tier peer has failed."""
    from polisyos.core.resources import inspect_work_request, reserve_work

    entered = threading.Event()
    release = threading.Event()
    calls = []

    class FailingTask(_BlockingResourceTask):
        def execute(self, ctx, state):
            del ctx
            calls.append(str(self.spec.metadata.component_id))
            entered.set()
            assert release.wait(10)
            return NodeOutcome(
                status="fail", state=state, error=NodeError(code="test.failure", message="x")
            )

    registry = NodeRegistry()
    registry.register(FailingTask(None, node_id="test.failing@1.0.0"))
    registry.register(FailingTask(None, node_id="test.failing_next@1.0.0"))
    profile = _resource_profile(2)
    executor, _, state = _resource_workflow(tmp_path, "fail_fast_resource", registry, profile)
    workflow = WorkflowSpec(
        workflow_id="fail_fast_resource",
        error_policy="fail_fast",
        nodes=[
            NodeInvocation(alias="first", node_id="test.failing@1.0.0"),
            NodeInvocation(alias="second", node_id="test.failing_next@1.0.0"),
        ],
    )
    request_ids = [_workflow_request_id(state, workflow, alias) for alias in ("first", "second")]
    with reserve_work(
        profile=profile, requested_units=1, reservation_dir=tmp_path / "reservations"
    ):
        task = asyncio.create_task(executor.execute(workflow, state))
        try:
            assert await asyncio.to_thread(entered.wait, 8)
            deadline = asyncio.get_running_loop().time() + 8
            while asyncio.get_running_loop().time() < deadline:
                statuses = await asyncio.gather(
                    *(
                        asyncio.to_thread(
                            inspect_work_request,
                            request_id=request_id,
                            reservation_dir=tmp_path / "reservations",
                        )
                        for request_id in request_ids
                    )
                )
                if any(status is not None and status.state == "waiting" for status in statuses):
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError(
                    f"no peer waited for the shared slot: statuses={statuses!r}, calls={calls!r}"
                )
        finally:
            release.set()
        result = await task
    assert len(calls) == 1
    assert sorted(record.status for record in result.report.nodes) == ["fail", "skip"]


@pytest.mark.asyncio
async def test_old_waiting_workflow_reattaches_before_later_short_workflow(tmp_path):
    """A killed and restarted real executor keeps its original FIFO position."""
    from polisyos.core.resources import inspect_work_request, reserve_work

    profile = _resource_profile(1)
    reservation_dir = tmp_path / "reservations"
    deadline_ns = time.time_ns() + 120_000_000_000
    order_file = tmp_path / "dispatch-order.txt"
    old_workflow = WorkflowSpec(
        workflow_id="old",
        nodes=[NodeInvocation(alias="n0", node_id="test.resource_task@1.0.0")],
    )
    old_state = ExperimentState(run_id="old")
    old_id = _workflow_request_id(old_state, old_workflow, "n0")
    registry = NodeRegistry()

    def record_short():
        with order_file.open("a", encoding="utf-8") as stream:
            stream.write("short\n")

    registry.register(_BlockingResourceTask(record_short))
    short_executor, short_workflow, short_state = _resource_workflow(
        tmp_path, "short", registry, profile, count=1, resource_deadline_ns=deadline_ns
    )
    short_id = _workflow_request_id(short_state, short_workflow, "n0")
    child_code = """
import asyncio, runpy, sys
from pathlib import Path
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
module = runpy.run_path(sys.argv[1])
root, deadline, order_path, ready_path = Path(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5])
def produce():
    with order_path.open('a', encoding='utf-8') as stream:
        stream.write('old\\n')
registry = NodeRegistry()
registry.register(module['_BlockingResourceTask'](produce))
executor, workflow, state = module['_resource_workflow'](
    root, 'old', registry, module['_resource_profile'](1), count=1, resource_deadline_ns=deadline)
ready_path.write_text('ready', encoding='utf-8')
result = asyncio.run(executor.execute(workflow, state))
assert result.report.status == 'ok'
"""

    async def await_status(request_id, predicate, *, process=None):
        end = asyncio.get_running_loop().time() + 35
        while asyncio.get_running_loop().time() < end:
            if process is not None and process.poll() is not None:
                _out, err = await asyncio.to_thread(process.communicate)
                raise AssertionError(f"workflow process exited before admission: {err}")
            status = await asyncio.to_thread(
                inspect_work_request, request_id=request_id, reservation_dir=reservation_dir
            )
            if status is not None and predicate(status):
                return status
            await asyncio.sleep(0.05)
        raise AssertionError(f"work request {request_id} did not reach the expected state")

    async def await_ready(ready_path, *, process):
        end = asyncio.get_running_loop().time() + 120
        while asyncio.get_running_loop().time() < end:
            if process.poll() is not None:
                _out, err = await asyncio.to_thread(process.communicate)
                raise AssertionError(f"workflow process exited before readiness: {err}")
            if ready_path.exists():
                return
            await asyncio.sleep(0.05)
        raise AssertionError("workflow process did not become ready")

    def start_child(ready_name):
        return subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                child_code,
                str(Path(__file__).resolve()),
                str(tmp_path),
                str(deadline_ns),
                str(order_file),
                str(tmp_path / ready_name),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    held = await asyncio.to_thread(
        reserve_work, profile=profile, requested_units=1, reservation_dir=reservation_dir
    )
    first_process = restart_process = None
    short_task = None
    try:
        first_process = start_child("first-ready")
        await await_ready(tmp_path / "first-ready", process=first_process)
        old_wait = await await_status(
            old_id, lambda status: status.state == "waiting", process=first_process
        )
        first_process.kill()
        await asyncio.to_thread(first_process.communicate, timeout=10)
        orphan = await await_status(old_id, lambda status: status.state == "waiting")
        assert orphan.sequence == old_wait.sequence
        assert not order_file.exists()

        short_task = asyncio.create_task(short_executor.execute(short_workflow, short_state))
        short_wait = await await_status(short_id, lambda status: status.state == "waiting")
        assert old_wait.sequence < short_wait.sequence
        restart_process = start_child("restart-ready")
        await await_ready(tmp_path / "restart-ready", process=restart_process)
        reattached = await await_status(
            old_id,
            lambda status: status.state == "waiting" and status.attached,
            process=restart_process,
        )
        assert reattached.sequence == old_wait.sequence
        await asyncio.to_thread(held.release)
        _out, err = await asyncio.to_thread(restart_process.communicate, timeout=30)
        assert restart_process.returncode == 0, err
        result = await asyncio.wait_for(short_task, timeout=20)
        assert result.report.status == "ok"
        assert order_file.read_text(encoding="utf-8").splitlines() == ["old", "short"]
    finally:
        await asyncio.to_thread(held.release)
        for process in (first_process, restart_process):
            if process is not None and process.poll() is None:
                process.kill()
                await asyncio.to_thread(process.communicate, timeout=10)
        if short_task is not None and not short_task.done():
            short_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await short_task


@pytest.mark.asyncio
async def test_real_workflow_keeps_capacity_during_cancelled_node_thread(tmp_path):
    release = threading.Event()
    entered = threading.Event()

    def produce():
        entered.set()
        assert release.wait(10)

    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(produce))
    first_executor, first_workflow, first_state = _resource_workflow(
        tmp_path, "first", registry, _resource_profile(1), count=1
    )
    second_executor, second_workflow, second_state = _resource_workflow(
        tmp_path, "second", registry, _resource_profile(1), count=1
    )
    first = asyncio.create_task(first_executor.execute(first_workflow, first_state))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        first.cancel()
        await asyncio.sleep(0.05)
        first.cancel()
        await asyncio.sleep(0.05)
        assert not first.done()
        second = asyncio.create_task(second_executor.execute(second_workflow, second_state))
        await asyncio.sleep(0.1)
        assert not second.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    result = await second
    assert result.report.status == "ok"


@pytest.mark.asyncio
async def test_resource_lease_survives_cancelled_cache_input_preparation(tmp_path):
    """The preparer is physical node work even before the producer starts."""
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class BlockingPreparer(_BlockingResourceTask):
        def prepare_cache_input(self, ctx, state):
            del ctx, state
            entered.set()
            assert release.wait(10)
            return None

    first_registry = NodeRegistry()
    first_registry.register(BlockingPreparer(lambda: calls.append("cancelled")))
    second_registry = NodeRegistry()
    second_registry.register(_BlockingResourceTask(lambda: calls.append("next")))
    profile = _resource_profile(1)
    first_executor, first_workflow, first_state = _resource_workflow(
        tmp_path, "prepare-first", first_registry, profile, count=1
    )
    second_executor, second_workflow, second_state = _resource_workflow(
        tmp_path, "prepare-next", second_registry, profile, count=1
    )
    first = asyncio.create_task(first_executor.execute(first_workflow, first_state))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        first.cancel()
        await asyncio.sleep(0.05)
        first.cancel()
        second = asyncio.create_task(second_executor.execute(second_workflow, second_state))
        await asyncio.sleep(0.1)
        assert not first.done() and not second.done() and calls == []
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    result = await second
    assert result.report.status == "ok" and calls == ["next"]


@pytest.mark.asyncio
async def test_resource_lease_survives_cancelled_cache_hit_validation(tmp_path):
    """A user-defined cache validator cannot outlive its admitted resource slot."""
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class BlockingValidator(_BlockingResourceTask):
        def validate_cache_hit(self, ctx, state, cached_outcome):
            del ctx, state, cached_outcome
            entered.set()
            assert release.wait(10)
            return True

    first_registry = NodeRegistry()
    first_registry.register(BlockingValidator(lambda: calls.append("first")))
    next_registry = NodeRegistry()
    next_registry.register(_BlockingResourceTask(lambda: calls.append("next")))
    profile = _resource_profile(1)
    first_executor, _, first_state = _resource_workflow(
        tmp_path, "cache-first", first_registry, profile
    )
    first_workflow = WorkflowSpec(
        workflow_id="cache_first",
        nodes=[
            NodeInvocation(alias="n0", node_id="test.resource_task@1.0.0"),
            NodeInvocation(alias="n1", node_id="test.resource_task@1.0.0", depends_on=["n0"]),
        ],
    )
    next_executor, next_workflow, next_state = _resource_workflow(
        tmp_path, "cache-next", next_registry, profile, count=1
    )
    first = asyncio.create_task(first_executor.execute(first_workflow, first_state))
    next_task = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        assert calls == ["first"]
        first.cancel()
        await asyncio.sleep(0.05)
        first.cancel()
        next_task = asyncio.create_task(next_executor.execute(next_workflow, next_state))
        await asyncio.sleep(0.1)
        assert not first.done() and not next_task.done() and calls == ["first"]
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    result = await next_task
    assert result.report.status == "ok" and calls == ["first", "next"]


@pytest.mark.asyncio
async def test_resource_lease_survives_repeated_cancel_during_cache_publication(
    tmp_path, monkeypatch
):
    """A late cache writer stays joined after more than one cancellation."""
    from polisyos.scientist.orchestration.engine.idempotency import NodeResultCache

    entered = threading.Event()
    release = threading.Event()
    calls = []
    original_put = NodeResultCache.put

    def blocking_put(self, *args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original_put(self, *args, **kwargs)

    monkeypatch.setattr(NodeResultCache, "put", blocking_put)
    first_registry = NodeRegistry()
    first_registry.register(_BlockingResourceTask(lambda: calls.append("first")))
    next_registry = NodeRegistry()
    next_registry.register(_BlockingResourceTask(lambda: calls.append("next")))
    profile = _resource_profile(1)
    first_executor, first_workflow, first_state = _resource_workflow(
        tmp_path, "cache-write-first", first_registry, profile, count=1
    )
    next_executor, next_workflow, next_state = _resource_workflow(
        tmp_path, "cache-write-next", next_registry, profile, count=1
    )
    first = asyncio.create_task(first_executor.execute(first_workflow, first_state))
    next_task = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        assert calls == ["first"]
        first.cancel()
        await asyncio.sleep(0.05)
        first.cancel()
        next_task = asyncio.create_task(next_executor.execute(next_workflow, next_state))
        await asyncio.sleep(0.1)
        assert not first.done() and not next_task.done() and calls == ["first"]
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    result = await next_task
    assert result.report.status == "ok" and calls == ["first", "next"]


@pytest.mark.asyncio
async def test_resource_lease_survives_cancelled_attempt_state_publication(tmp_path, monkeypatch):
    """An entered CAS write must finish before the node releases its slot."""
    entered = threading.Event()
    release = threading.Event()
    calls = []
    count = 0
    count_lock = threading.Lock()
    original = FileSystemCAS.put_json

    def blocking_state_write(
        self, obj, opts, canon_spec=None, *, return_selected_profile=False, **kwargs
    ):
        nonlocal count
        if opts.kind == "scientist.experiment_state":
            with count_lock:
                count += 1
                selected = count == 2
            if selected:
                entered.set()
                assert release.wait(10)
        return original(
            self,
            obj,
            opts,
            canon_spec,
            return_selected_profile=return_selected_profile,
            **kwargs,
        )

    monkeypatch.setattr(FileSystemCAS, "put_json", blocking_state_write)
    first_registry = NodeRegistry()
    first_registry.register(_BlockingResourceTask(lambda: calls.append("first")))
    next_registry = NodeRegistry()
    next_registry.register(_BlockingResourceTask(lambda: calls.append("next")))
    profile = _resource_profile(1)
    first_executor, first_workflow, first_state = _resource_workflow(
        tmp_path, "state-first", first_registry, profile, count=1
    )
    next_executor, next_workflow, next_state = _resource_workflow(
        tmp_path, "state-next", next_registry, profile, count=1
    )
    first = asyncio.create_task(first_executor.execute(first_workflow, first_state))
    next_task = None
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        first.cancel()
        await asyncio.sleep(0.05)
        first.cancel()
        next_task = asyncio.create_task(next_executor.execute(next_workflow, next_state))
        await asyncio.sleep(0.1)
        assert not first.done() and not next_task.done() and calls == []
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    result = await next_task
    assert result.report.status == "ok" and calls == ["next"]


@pytest.mark.asyncio
async def test_profiled_checkpoint_waits_for_physical_write_after_repeated_cancellation(
    tmp_path, monkeypatch
):
    """The run owner outlives an entered checkpoint write and fences its head."""
    from polisyos.scientist.orchestration.engine.checkpoint import (
        CASCheckpointHook,
        load_checkpoint_head,
    )

    entered = threading.Event()
    release = threading.Event()
    original = FileSystemCAS.put_json

    def blocking_checkpoint(
        self, obj, opts, canon_spec=None, *, return_selected_profile=False, **kwargs
    ):
        if opts.kind == "scientist.checkpoint":
            entered.set()
            assert release.wait(10)
        return original(
            self,
            obj,
            opts,
            canon_spec,
            return_selected_profile=return_selected_profile,
            **kwargs,
        )

    monkeypatch.setattr(FileSystemCAS, "put_json", blocking_checkpoint)
    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(lambda: None))
    executor, workflow, state = _resource_workflow(
        tmp_path, "checkpoint-write", registry, _resource_profile(1), count=1
    )
    run_dir = tmp_path / "checkpoint-run"
    executor._checkpoint_hook = CASCheckpointHook(
        store=executor._ctx.store, run_dir=run_dir, unbounded_io=True
    )
    task = asyncio.create_task(executor.execute(workflow, state))
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.1)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert load_checkpoint_head(run_dir) is None


@pytest.mark.asyncio
async def test_profiled_checkpoint_refuses_unjoinable_store_before_node(tmp_path):
    from polisyos.scientist.orchestration.engine.checkpoint import CASCheckpointHook

    calls = []
    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(lambda: calls.append(True)))
    executor, workflow, state = _resource_workflow(
        tmp_path, "checkpoint-unsupported", registry, _resource_profile(1), count=1
    )
    executor._checkpoint_hook = CASCheckpointHook(
        store=executor._ctx.store, run_dir=tmp_path / "checkpoint-run"
    )
    with pytest.raises(ResourceReservationError, match="checkpoint_resource_store_lifetime"):
        await executor.execute(workflow, state)
    assert calls == []


@pytest.mark.asyncio
async def test_resource_refusal_in_preparation_is_not_hidden_as_cache_bypass(tmp_path):
    calls = []

    class RefusingPreparer(_BlockingResourceTask):
        def prepare_cache_input(self, ctx, state):
            del ctx, state
            raise ResourceReservationError("nested_resource_exceeds_parent_lease")

    registry = NodeRegistry()
    registry.register(RefusingPreparer(lambda: calls.append(True)))
    executor, workflow, state = _resource_workflow(
        tmp_path, "prepare-refused", registry, _resource_profile(1), count=1
    )
    with pytest.raises(ResourceReservationError, match="nested_resource_exceeds_parent_lease"):
        await executor.execute(workflow, state)
    assert calls == []


@pytest.mark.asyncio
async def test_resource_profile_refuses_unjoinable_timeout_before_execution(tmp_path):
    calls = []
    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(lambda: calls.append(True)))
    executor, workflow, state = _resource_workflow(
        tmp_path, "timed", registry, _resource_profile(2), workflow_timeout_s=1
    )
    with pytest.raises(ResourceReservationError, match="deadline_lifetime_not_established"):
        await executor.execute(workflow, state)
    assert calls == []


@pytest.mark.asyncio
async def test_local_runner_forwards_resource_profile_before_node_dispatch(tmp_path):
    from polisyos.core.resources import async_reserve_work
    from polisyos.scientist.orchestration.engine.runner.config import (
        WorkflowRunnerConfig,
        build_workflow_runner,
    )

    calls = []
    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(lambda: calls.append(True)))
    profile = _resource_profile(1)
    executor, workflow, state = _resource_workflow(tmp_path, "runner", registry, profile, count=1)
    runner = build_workflow_runner(
        WorkflowRunnerConfig(
            max_parallelism=1001,
            resource_profile=profile,
            reservation_dir=tmp_path / "reservations",
            operation_timeout_s=60,
            resource_deadline_ns=time.time_ns() + 60_000_000_000,
        )
    )
    async with async_reserve_work(
        profile=profile, requested_units=1, reservation_dir=tmp_path / "reservations"
    ):
        task = asyncio.create_task(
            runner.execute_workflow(workflow, state, executor._ctx, registry)
        )
        await asyncio.sleep(0.2)
        assert not task.done() and calls == []
    result = await task
    assert result.report.status == "ok"
    assert calls == [True]


@pytest.mark.asyncio
async def test_configured_runner_deadline_retains_active_physical_work(tmp_path):
    from polisyos.scientist.orchestration.engine.runner.config import (
        WorkflowRunnerConfig,
        build_workflow_runner,
    )

    entered = threading.Event()
    release = threading.Event()

    def produce():
        entered.set()
        assert release.wait(10)

    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(produce))
    profile = _resource_profile(1)
    executor, workflow, state = _resource_workflow(
        tmp_path, "runner_timeout", registry, profile, count=1
    )
    runner = build_workflow_runner(
        WorkflowRunnerConfig(
            max_parallelism=1,
            resource_profile=profile,
            reservation_dir=tmp_path / "reservations",
            operation_timeout_s=2.0,
            resource_deadline_ns=time.time_ns() + 60_000_000_000,
        )
    )
    task = asyncio.create_task(runner.execute_workflow(workflow, state, executor._ctx, registry))
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        await asyncio.sleep(2.1)
        assert not task.done()
        from polisyos.core.resources import async_reserve_work

        with pytest.raises(ResourceReservationError, match="memory_capacity_exhausted"):
            async with async_reserve_work(
                profile=profile, requested_units=1, reservation_dir=tmp_path / "reservations"
            ):
                raise AssertionError("a running producer must retain its capacity")
    finally:
        release.set()
    with pytest.raises(TimeoutError):
        await task


def test_default_workflow_builder_routes_the_selected_profile_to_real_node(tmp_path, monkeypatch):
    from polisyos.common import async_tools
    from polisyos.core.resources import reserve_work
    from polisyos.scientist.orchestration.workflows import builder

    calls = []
    selected_timeouts = []
    registry = NodeRegistry()
    registry.register(_BlockingResourceTask(lambda: calls.append(True)))
    profile = _resource_profile(1)
    executor, workflow, state = _resource_workflow(tmp_path, "builder", registry, profile, count=1)
    registry_ref = ArtifactRef(
        artifact_id="sha256:" + "bc" * 32,
        kind="core.registry_bundle",
        media_type="application/json",
    )
    lock = MagicMock()
    lock.generation = "test-generation"
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    monkeypatch.setenv("POLISYOS_RUNNER_MAX_PARALLELISM", "1001")
    monkeypatch.setattr(
        builder, "_prepare_workflow_state", lambda initial_state, **_: initial_state
    )
    monkeypatch.setattr(builder, "_ensure_snapshot_bind", lambda _: None)
    monkeypatch.setattr(
        builder, "_attach_foundry_method_obligation_report_if_required", lambda *a, **k: None
    )
    monkeypatch.setattr(
        builder, "_attach_foundry_method_report_if_required", lambda result, **_: result
    )
    monkeypatch.setattr(builder, "_maybe_enforce_quota", lambda **_: None)
    monkeypatch.setattr(builder, "acquire_run_lock", lambda *a, **k: lock)
    monkeypatch.setattr(builder, "build_execution_context", lambda *a, **k: executor._ctx)
    monkeypatch.setattr(builder, "_propagate_runtime_run_metadata", lambda *a: None)
    monkeypatch.setattr(builder, "build_registry_with_builtin_nodes", lambda: registry)
    monkeypatch.setattr(builder, "CASCheckpointHook", lambda **_: None)
    monkeypatch.setattr(builder, "_maybe_create_provenance_dag", lambda _: None)
    monkeypatch.setattr(builder, "_default_execution_workflow", lambda _: workflow)
    original_run_coro = async_tools.run_coro_sync

    def run_coro_with_observation(coro, *, timeout_seconds=None):
        selected_timeouts.append(timeout_seconds)
        return original_run_coro(coro, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(async_tools, "run_coro_sync", run_coro_with_observation)
    resource_deadline_ns = time.time_ns() + 60_000_000_000

    def run():
        return builder.run_selected_workflow(
            state,
            store=executor._ctx.store,
            registry_bundle_ref=registry_ref,
            foundry=object(),
            resource_profile=profile,
            reservation_dir=tmp_path / "reservations",
            resource_execution_timeout_s=60,
            resource_deadline_ns=resource_deadline_ns,
        )

    with (
        reserve_work(
            profile=profile, requested_units=1, reservation_dir=tmp_path / "reservations"
        ) as held,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(run)
        try:
            time.sleep(0.3)
            assert not future.done() and calls == []
        finally:
            held.release()
        result = future.result(timeout=10)
    assert result.report.status == "ok"
    assert calls == [True]
    assert len(selected_timeouts) == 1
    assert all(30 < timeout <= 60 for timeout in selected_timeouts)


@pytest.mark.parametrize("workflow_id", ["scientist_discovery", "scientist_policy_design"])
def test_builtin_builder_admits_actual_workflow_nodes_through_shared_resource(
    tmp_path, monkeypatch, workflow_id
):
    """Run discovery's real DAG and a real connected policy-design prefix."""
    from polisyos.core.resources import inspect_work_request, reserve_work
    from polisyos.scientist.orchestration.workflows import builder
    from polisyos.scientist.orchestration.workflows.discovery import discovery_workflow_spec
    from polisyos.scientist.orchestration.workflows.policy_design import policy_design_workflow_spec

    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")
    profile = _resource_profile(1)
    reservation_dir = tmp_path / "reservations"
    resource_deadline_ns = time.time_ns() + 180_000_000_000
    state = ExperimentState(
        run_id=f"R_resource_{workflow_id}",
        params={"workflow_id": workflow_id, "policy_question": "Improve local transport access"},
    )
    if workflow_id == "scientist_discovery":
        workflow = discovery_workflow_spec()
    else:
        complete_workflow = policy_design_workflow_spec()
        workflow = complete_workflow.model_copy(update={"nodes": complete_workflow.nodes[:2]})
        monkeypatch.setattr(builder, "_policy_design_execution_workflow", lambda _: workflow)
    first = workflow.nodes[0].alias
    request_id = _workflow_request_id(state, workflow, first)
    store = FileSystemCAS(tmp_path / "cas")
    if workflow_id == "scientist_policy_design":
        state.inputs["data_snapshot_ref"] = store.put_json(
            {"rows": []},
            PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
        )

    with (
        reserve_work(profile=profile, requested_units=1, reservation_dir=reservation_dir) as held,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(
            builder.run_selected_workflow,
            state,
            store=store,
            resource_profile=profile,
            reservation_dir=reservation_dir,
            resource_execution_timeout_s=120,
            resource_deadline_ns=resource_deadline_ns,
        )
        try:
            end = time.monotonic() + 60
            while time.monotonic() < end:
                if future.done():
                    future.result()
                    raise AssertionError("workflow finished without waiting for its resource")
                status = inspect_work_request(
                    request_id=request_id, reservation_dir=reservation_dir
                )
                if status is not None and status.state == "waiting":
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("actual builtin workflow did not enter resource queue")
        finally:
            held.release()
        result = future.result(timeout=60)
    assert [record.alias for record in result.report.nodes] == [
        node.alias for node in workflow.nodes
    ]
    assert result.report.nodes[0].status == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["selected", "default", "policy", "discovery", "resume"])
async def test_profiled_sync_entrypoints_refuse_running_loop_before_ownership(
    tmp_path, monkeypatch, entrypoint
):
    """A timed-out sync bridge may not release a lock while its thread is alive."""
    from polisyos.scientist.orchestration.engine import checkpoint
    from polisyos.scientist.orchestration.workflows import builder

    locks = []
    monkeypatch.setattr(builder, "acquire_run_lock", lambda *args, **kwargs: locks.append(True))
    monkeypatch.setattr(checkpoint, "acquire_run_lock", lambda *args, **kwargs: locks.append(True))
    state = ExperimentState(run_id="R_resource_active_loop")
    store = FileSystemCAS(tmp_path / "cas")
    options = {
        "resource_profile": _resource_profile(1),
        "resource_execution_timeout_s": 60,
        "resource_deadline_ns": time.time_ns() + 60_000_000_000,
    }
    call = {
        "selected": partial(builder.run_selected_workflow, state, store=store, **options),
        "default": partial(builder.run_default_workflow, state, store=store, **options),
        "policy": partial(builder.run_policy_design_workflow, state, store=store, **options),
        "discovery": partial(builder.run_discovery_workflow, state, store=store, **options),
        "resume": partial(checkpoint.resume_from_checkpoint, store, state.run_id, **options),
    }[entrypoint]
    with pytest.raises(ResourceReservationError, match="sync_inside_running_loop"):
        call()
    assert locks == []


def test_workflow_builder_requires_an_explicit_overall_resource_timeout():
    from polisyos.scientist.orchestration.workflows import builder

    with pytest.raises(ValueError, match="resource_execution_timeout_required"):
        builder.run_selected_workflow(
            ExperimentState(run_id="no-timeout"), resource_profile=_resource_profile(1)
        )
    with pytest.raises(ValueError, match="resource_absolute_deadline_required"):
        builder.run_selected_workflow(
            ExperimentState(run_id="no-deadline"),
            resource_profile=_resource_profile(1),
            resource_execution_timeout_s=60,
        )
    selected = builder._resource_execution_deadline(_resource_profile(1), 60, 10**400)
    assert selected is not None and 50 < selected - time.monotonic() <= 60


def test_dependency_closure_preserves_order_with_compact_storage():
    invocations = {
        f"n{index}": NodeInvocation(
            alias=f"n{index}",
            node_id="test.pool@1.0.0",
            depends_on=[] if index == 0 else [f"n{index - 1}"],
        )
        for index in range(1001)
    }
    masks, indexes = AsyncWorkflowExecutor._readiness_ancestors(invocations)
    assert masks["n0"] == 0
    assert masks["n1000"] == (1 << 1000) - 1
    assert masks["n500"] & (1 << indexes["n0"])
    assert not masks["n500"] & (1 << indexes["n501"])
    assert sum(sys.getsizeof(mask) for mask in masks.values()) < 200_000

    diamond = {
        alias: NodeInvocation(alias=alias, node_id="test.pool@1.0.0", depends_on=dependencies)
        for alias, dependencies in [
            ("root", []),
            ("left", ["root"]),
            ("right", ["root"]),
            ("join", ["left", "right"]),
            ("separate", []),
        ]
    }
    masks, indexes = AsyncWorkflowExecutor._readiness_ancestors(diamond)
    assert masks["join"] == sum(1 << indexes[name] for name in ("root", "left", "right"))
    assert masks["separate"] == 0
    assert not masks["left"] & (1 << indexes["right"])


@pytest.mark.asyncio
@pytest.mark.parametrize("parallelism", [1, 3])
async def test_large_tier_creates_only_worker_tasks(tmp_path, monkeypatch, parallelism):
    executor = _executor(tmp_path, parallelism)
    aliases, invocations, workflow = _tier(1001)
    state = ExperimentState(run_id="large-tier")
    active = 0
    peak_active = 0
    peak_workers = 0
    calls = []

    async def execute_node(alias, invocation, input_state, selected_workflow, **kwargs):
        nonlocal active, peak_active, peak_workers
        del invocation, selected_workflow, kwargs
        calls.append(alias)
        active += 1
        peak_active = max(peak_active, active)
        peak_workers = max(
            peak_workers,
            sum(
                "_run_parallel_tier.<locals>._worker" in task.get_coro().__qualname__
                for task in asyncio.all_tasks()
            ),
        )
        await asyncio.sleep(0)
        active -= 1
        return NodeOutcome(status="ok", state=input_state), 0, False, None

    monkeypatch.setattr(executor, "_execute_node", execute_node)
    records, _, failed, _ = await executor._run_parallel_tier(
        aliases, invocations, state, workflow, "fingerprint", []
    )

    assert calls == aliases
    assert [record.alias for record in records] == aliases
    assert all(record.status == "ok" for record in records)
    assert not failed
    assert peak_active == peak_workers == parallelism


@pytest.mark.asyncio
async def test_immediate_tier_results_yield_to_other_runs(tmp_path, monkeypatch):
    executor = _executor(tmp_path, 1)
    aliases, invocations, workflow = _tier(30)
    state = ExperimentState(run_id="fairness")
    other_run_ready = asyncio.Event()
    observed = []

    async def immediate(alias, invocation, input_state, selected_workflow, **kwargs):
        del invocation, selected_workflow, kwargs
        if alias == "n0":
            asyncio.get_running_loop().call_soon(other_run_ready.set)
        if alias == "n1":
            observed.append(other_run_ready.is_set())
        return NodeOutcome(status="ok", state=input_state), 0, False, None

    monkeypatch.setattr(executor, "_execute_node", immediate)
    await executor._run_parallel_tier(aliases, invocations, state, workflow, "fingerprint", [])
    assert observed == [True]


@pytest.mark.asyncio
async def test_small_run_completes_while_large_tier_is_draining(tmp_path, monkeypatch):
    big = _executor(tmp_path / "big", 1)
    small = _executor(tmp_path / "small", 1)
    big_aliases, big_invocations, big_workflow = _tier(100)
    small_aliases, small_invocations, small_workflow = _tier(1)
    small_finished = asyncio.Event()
    observed = []
    small_task = None

    async def small_node(alias, invocation, input_state, selected_workflow, **kwargs):
        del alias, invocation, selected_workflow, kwargs
        return NodeOutcome(status="ok", state=input_state), 0, False, None

    async def run_small():
        records, _, _, _ = await small._run_parallel_tier(
            small_aliases,
            small_invocations,
            ExperimentState(run_id="small"),
            small_workflow,
            "fingerprint",
            [],
        )
        assert records[0].status == "ok"
        small_finished.set()

    async def big_node(alias, invocation, input_state, selected_workflow, **kwargs):
        nonlocal small_task
        del invocation, selected_workflow, kwargs
        if alias == "n0":
            small_task = asyncio.create_task(run_small())
        if alias == "n99":
            observed.append(small_finished.is_set())
        return NodeOutcome(status="ok", state=input_state), 0, False, None

    monkeypatch.setattr(small, "_execute_node", small_node)
    monkeypatch.setattr(big, "_execute_node", big_node)
    await big._run_parallel_tier(
        big_aliases,
        big_invocations,
        ExperimentState(run_id="big"),
        big_workflow,
        "fingerprint",
        [],
    )
    assert small_task is not None
    await small_task
    assert observed == [True]


@pytest.mark.asyncio
async def test_slot_timeout_counts_time_before_worker_admission(tmp_path, monkeypatch):
    executor = _executor(tmp_path, 1, slot_timeout=0.1)
    aliases, invocations, workflow = _tier(4)
    state = ExperimentState(run_id="slot-timeout")
    calls = []

    async def execute_node(alias, invocation, input_state, selected_workflow, **kwargs):
        del invocation, selected_workflow, kwargs
        calls.append(alias)
        await asyncio.sleep(0.15)
        return NodeOutcome(status="ok", state=input_state), 0, False, None

    monkeypatch.setattr(executor, "_execute_node", execute_node)
    records, _, failed, _ = await executor._run_parallel_tier(
        aliases, invocations, state, workflow, "fingerprint", []
    )
    assert calls == ["n0"]
    assert failed == {"n1", "n2", "n3"}
    assert all(record.error.code == "node.semaphore_timeout" for record in records[1:])


@pytest.mark.asyncio
async def test_fail_fast_and_parent_cancellation_do_not_admit_waiting_nodes(tmp_path, monkeypatch):
    executor = _executor(tmp_path, 1)
    aliases, invocations, workflow = _tier(8, error_policy="fail_fast")
    state = ExperimentState(run_id="fail-fast")
    calls = []

    async def fail_first(alias, invocation, input_state, selected_workflow, **kwargs):
        del invocation, selected_workflow, kwargs
        calls.append(alias)
        return (
            NodeOutcome(
                status="fail", state=input_state, error=NodeError(code="test.failure", message="x")
            ),
            0,
            False,
            None,
        )

    monkeypatch.setattr(executor, "_execute_node", fail_first)
    records, _, _, _ = await executor._run_parallel_tier(
        aliases, invocations, state, workflow, "fingerprint", []
    )
    assert calls == ["n0"]
    assert [record.status for record in records] == ["fail", *("skip" for _ in range(7))]

    started = asyncio.Event()
    blocked = asyncio.Event()
    calls.clear()

    async def wait_until_cancelled(alias, invocation, input_state, selected_workflow, **kwargs):
        del invocation, selected_workflow, kwargs
        calls.append(alias)
        started.set()
        await blocked.wait()
        return NodeOutcome(status="ok", state=input_state), 0, False, None

    monkeypatch.setattr(executor, "_execute_node", wait_until_cancelled)
    task = asyncio.create_task(
        executor._run_parallel_tier(aliases, invocations, state, workflow, "fingerprint", [])
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["n0"]
