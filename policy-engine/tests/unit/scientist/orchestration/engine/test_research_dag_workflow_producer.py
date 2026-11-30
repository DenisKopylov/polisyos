"""Selected Research DAG production and propagation over the real workflow engine."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from threading import Event, get_ident

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.trace import TraceRecord
from polisyos.runtime.http.services.adapters.core_run import (
    load_core_run,
    load_terminal_core_run_source,
)
from polisyos.scientist.methods.research_dag.invalidation import (
    SourceInvalidationEvent,
    propagate_source_invalidation,
)
from polisyos.scientist.methods.research_dag.persistence import RESEARCH_DAG_KIND, load_research_dag
from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_RESEARCH_DAG_REF
from polisyos.scientist.orchestration.engine import async_executor
from polisyos.scientist.orchestration.engine.checkpoint import CheckpointPublicationBudget
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.errors import WorkflowTimeoutError
from polisyos.scientist.orchestration.engine.executor import (
    WorkflowExecutionResult,
    WorkflowExecutor,
    WorkflowReport,
)
from polisyos.scientist.orchestration.engine.finalization import (
    FINAL_RESEARCH_DAG_STATE_PATH,
    FINAL_WORKFLOW_REPORT_STATE_PATH,
    WorkflowStateFinalization,
)
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.runner.local_runner import LocalWorkflowRunner
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec


class _ArtifactNode:
    def __init__(self, name: str, *, consumes_source: bool = False) -> None:
        self.name = name
        self.consumes_source = consumes_source
        self.spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse(f"scientist.node_dag_{name}@1.0.0"),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                display_name=f"DAG {name}",
                description="Bounded real workflow projection witness",
                capabilities=Capability.SCIENTIST_NODE,
            ),
            state_reads=["artifacts_index.source_ref"] if consumes_source else [],
            state_writes=["artifacts_index"],
        )

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        if self.consumes_source:
            # The dependent executes an actual CAS read, not only a scheduling edge.
            source_bytes = ctx.store.get_bytes(state.artifacts_index["source_ref"])
            assert source_bytes
        ref = ctx.store.put_json(
            {"witness": self.name},
            PutOptions(kind="scientist.dag_witness", media_type="application/json"),
            return_selected_profile=True,
        )
        output = state.model_copy(deep=True)
        output.artifacts_index[f"{self.name}_ref"] = ref
        return NodeOutcome(status="ok", state=output, artifacts=[ref])


def _execute_dag_workflow(
    backend: str,
    context: ExecutionContext,
    registry: NodeRegistry,
    workflow: WorkflowSpec,
    state: ExperimentState,
) -> WorkflowExecutionResult:
    if backend == "async":
        return asyncio.run(
            LocalWorkflowRunner(max_parallelism=1).execute_workflow(
                workflow, state, context, registry
            )
        )
    return WorkflowExecutor(context, registry).execute(workflow, state)


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_engine_selected_dag_reopens_and_propagates_only_real_branched_scope(
    tmp_path, backend: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run = RunContext.start(store=store, registry_bundle=bundle, run_id="R_dag_branch")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.dag_branch"))
    source = _ArtifactNode("source")
    dependent = _ArtifactNode("dependent", consumes_source=True)
    sibling = _ArtifactNode("independent")
    registry = NodeRegistry()
    for node in (source, dependent, sibling):
        registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="scientist_policy_design",
        nodes=[
            NodeInvocation(alias="source", node_id=source.spec.metadata.component_id),
            NodeInvocation(
                alias="dependent",
                node_id=dependent.spec.metadata.component_id,
                depends_on=["source"],
            ),
            NodeInvocation(alias="independent", node_id=sibling.spec.metadata.component_id),
        ],
    )
    result = _execute_dag_workflow(
        backend,
        ctx,
        registry,
        workflow,
        ExperimentState(run_id="R_dag_branch", params={"research_dag_enabled": True}),
    )
    store = FileSystemCAS(tmp_path / "cas")
    assert result.report.status == "ok"
    report_ref = result.state.reports_index["workflow_report"]
    report = WorkflowReport.model_validate_json(store.get_bytes(report_ref))
    assert {record.alias for record in report.nodes} == {"source", "dependent", "independent"}

    dag_ref = result.state.artifacts_index[ARTIFACT_RESEARCH_DAG_REF]
    assert dag_ref.manifest_profile_sha256 is not None
    assert store.verify(dag_ref).ok
    dag = load_research_dag(store, dag_ref)
    assert run.trace_path is not None
    terminal = load_terminal_core_run_source(
        store=store, core_runs_root=run.trace_path.parent.parent, run_id="R_dag_branch"
    )
    finalization_ref = terminal.workflow_finalization_ref
    assert finalization_ref is not None and finalization_ref.manifest_profile_sha256
    assert terminal.manifest.outputs.count(dag_ref) == 1
    assert store.verify(finalization_ref).ok
    finalization = WorkflowStateFinalization.model_validate_json(store.get_bytes(finalization_ref))
    assert store.verify(finalization.workflow_spec_ref).ok
    assert store.verify(finalization.final_state_ref).ok
    indexed = load_core_run(store=store, run_dir=run.trace_path.parent, recover_pending=False)
    assert indexed is not None
    assert indexed.experiment_state_ref == finalization.final_state_ref
    assert indexed.experiment_state_ref != finalization.prior_state_ref
    assert indexed.workflow_report_ref == report_ref
    assert (
        WorkflowSpec.model_validate_json(store.get_bytes(finalization.workflow_spec_ref))
        == workflow
    )
    persisted_state = ExperimentState.model_validate_json(
        store.get_bytes(finalization.final_state_ref)
    )
    assert persisted_state.artifacts_index[ARTIFACT_RESEARCH_DAG_REF] == dag_ref
    assert persisted_state.reports_index["workflow_report"] == report_ref
    assert store.verify(report_ref).ok
    assert any(
        binding.state_path == FINAL_RESEARCH_DAG_STATE_PATH and binding.artifact_ref == dag_ref
        for binding in finalization.output_bindings
    )
    source_ref = result.state.artifacts_index["source_ref"]
    independent_ref = result.state.artifacts_index["independent_ref"]
    assert source_ref != independent_ref
    assert store.verify(source_ref).ok and store.verify(independent_ref).ok
    event = SourceInvalidationEvent(
        event_id="invalidate-source",
        source_ref=source_ref,
        invalidation_type="withdrawn",
        reason="Bounded source-change witness.",
    )
    impact = propagate_source_invalidation(dag, event)
    assert set(impact.affected_node_ids) == {
        "scientist_policy_design:execution:source",
        "scientist_policy_design:execution:dependent",
    }
    assert "scientist_policy_design:execution:independent" not in impact.affected_node_ids
    assert store.verify(independent_ref).ok
    assert dag.metadata["actual_consumed_basis"] == "not_established"


@pytest.fixture
def single_dag_workflow(tmp_path):
    store = FileSystemCAS(tmp_path / "cas")
    bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run = RunContext.start(store=store, registry_bundle=bundle, run_id="R_dag_single")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.dag_single"))
    node = _ArtifactNode("single")
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="scientist_policy_design",
        nodes=[NodeInvocation(alias="single", node_id=node.spec.metadata.component_id)],
    )
    state = ExperimentState(run_id="R_dag_single", params={"research_dag_enabled": True})
    return ctx, registry, workflow, state


@pytest.mark.parametrize("backend", ["sync", "async"])
@pytest.mark.parametrize("case", ["disabled", "nonselected", "write_refused"])
def test_optional_research_dag_keeps_verified_report_without_sidecar(
    tmp_path, monkeypatch, single_dag_workflow, backend, case
):
    ctx, registry, workflow, state = single_dag_workflow
    if case == "disabled":
        state.params["research_dag_enabled"] = False
    if case == "nonselected":
        workflow = workflow.model_copy(update={"workflow_id": "scientist_unselected"})

    attempts = []
    original_put = ctx.store.put_bytes

    def observe_sidecar_write(data, options, *, return_selected_profile=False):
        if options.kind == RESEARCH_DAG_KIND:
            attempts.append(options.kind)
            raise OSError("selected_sidecar_write_refused")
        return original_put(data, options, return_selected_profile=return_selected_profile)

    monkeypatch.setattr(ctx.store, "put_bytes", observe_sidecar_write)
    result = _execute_dag_workflow(backend, ctx, registry, workflow, state)
    assert attempts == ([RESEARCH_DAG_KIND] if case == "write_refused" else [])
    assert result.report.status == "ok"

    reopened = FileSystemCAS(tmp_path / "cas")
    run_path = ctx.run.trace_path
    assert run_path is not None
    terminal = load_terminal_core_run_source(
        store=reopened, core_runs_root=run_path.parent.parent, run_id=state.run_id
    )
    assert terminal.workflow_finalization_ref is not None
    receipt = WorkflowStateFinalization.model_validate_json(
        reopened.get_bytes(terminal.workflow_finalization_ref)
    )
    assert not any(ref.kind == RESEARCH_DAG_KIND for ref in terminal.manifest.outputs)
    (report_binding,) = receipt.output_bindings
    assert report_binding.state_path == FINAL_WORKFLOW_REPORT_STATE_PATH
    restored = ExperimentState.model_validate_json(reopened.get_bytes(receipt.final_state_ref))
    assert ARTIFACT_RESEARCH_DAG_REF not in restored.artifacts_index
    assert restored.reports_index["workflow_report"] == report_binding.artifact_ref
    report = WorkflowReport.model_validate_json(reopened.get_bytes(report_binding.artifact_ref))
    assert [(node.alias, node.status) for node in report.nodes] == [("single", "ok")]


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cancel", "deadline"])
async def test_entered_research_dag_write_cannot_admit_output_after_owner_ends(
    tmp_path, monkeypatch, single_dag_workflow, end
):
    ctx, registry, workflow, state = single_dag_workflow
    entered = Event()
    release = Event()
    finished = Event()
    written: list[ArtifactRef] = []
    original_put = ctx.store.put_bytes

    def hold_file_write(data, options, *, return_selected_profile=False):
        if options.kind != RESEARCH_DAG_KIND:
            return original_put(data, options, return_selected_profile=return_selected_profile)
        entered.set()
        try:
            assert release.wait(5)
            reference = original_put(data, options, return_selected_profile=return_selected_profile)
            written.append(reference)
            return reference
        finally:
            finished.set()

    monkeypatch.setattr(ctx.store, "put_bytes", hold_file_write)
    deadline = datetime.now(UTC) + timedelta(seconds=2) if end == "deadline" else None
    runner = LocalWorkflowRunner(max_parallelism=1, workflow_deadline_at=deadline)
    task = asyncio.create_task(runner.execute_workflow(workflow, state, ctx, registry))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if end == "cancel":
            task.cancel()
            with pytest.raises(
                asyncio.CancelledError,
                match="execution_state=unknown; publication_operation=workflow_research_dag",
            ):
                await task
        else:
            with pytest.raises(WorkflowTimeoutError) as stopped:
                await task
            assert stopped.value.details["execution_state"] == "unknown"
            assert stopped.value.details["publication_operation"] == "workflow_research_dag"
        assert not finished.is_set()
        run_path = ctx.run.trace_path
        assert run_path is not None
        abandoned_trace = run_path.read_bytes()
        events = [TraceRecord.model_validate_json(line) for line in abandoned_trace.splitlines()]
        assert sum(event.event == "NODE_STARTED" for event in events) == 1
        assert all(event.event != "RUN_FINALIZED" for event in events)
        assert not any(
            ref.kind == RESEARCH_DAG_KIND for event in events for ref in event.refs.outputs
        )
    finally:
        release.set()
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 5)
        await asyncio.gather(task, return_exceptions=True)

    (reference,) = written
    fresh = FileSystemCAS(tmp_path / "cas")
    assert fresh.verify(reference).ok
    assert load_research_dag(fresh, reference).run_id == state.run_id
    assert run_path.read_bytes() == abandoned_trace
    assert all(ref != reference for ref in ctx.run.run_manifest.outputs)
    assert ARTIFACT_RESEARCH_DAG_REF not in state.artifacts_index


@pytest.mark.asyncio
async def test_cancel_after_research_dag_worker_check_prevents_owner_admission(
    monkeypatch, single_dag_workflow
):
    ctx, registry, workflow, state = single_dag_workflow
    owner_thread = get_ident()
    checked = Event()
    release = Event()
    worker_finished = Event()
    written: list[ArtifactRef] = []
    original_put = ctx.store.put_bytes
    original_check = CheckpointPublicationBudget.require_active
    original_worker = async_executor._persist_workflow_research_dag

    def remember_real_write(data, options, *, return_selected_profile=False):
        reference = original_put(data, options, return_selected_profile=return_selected_profile)
        if options.kind == RESEARCH_DAG_KIND:
            written.append(reference)
        return reference

    def hold_after_worker_check(budget, operation, *, execution_state="not_admitted"):
        original_check(budget, operation, execution_state=execution_state)
        if (
            operation == "workflow_research_dag"
            and execution_state == "unknown"
            and get_ident() != owner_thread
        ):
            checked.set()
            assert release.wait(5)

    def observe_worker_return(*args, **kwargs):
        try:
            return original_worker(*args, **kwargs)
        finally:
            worker_finished.set()

    monkeypatch.setattr(ctx.store, "put_bytes", remember_real_write)
    monkeypatch.setattr(CheckpointPublicationBudget, "require_active", hold_after_worker_check)
    monkeypatch.setattr(async_executor, "_persist_workflow_research_dag", observe_worker_return)
    runner = LocalWorkflowRunner(max_parallelism=1)
    task = asyncio.create_task(runner.execute_workflow(workflow, state, ctx, registry))
    try:
        assert await asyncio.to_thread(checked.wait, 5)
        (reference,) = written
        assert ctx.store.verify(reference).ok
        trace_path = ctx.run.trace_path
        assert trace_path is not None
        before = trace_path.read_bytes()
        task.cancel()
        release.set()
        # Keep the run owner alive while the admitted worker leaves its last
        # check. A worker-side run output would become durable in this gap.
        assert worker_finished.wait(5)
        after_worker = trace_path.read_bytes()
        with pytest.raises(
            asyncio.CancelledError, match="publication_operation=workflow_research_dag"
        ):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert after_worker == before
    assert all(ref != reference for ref in ctx.run.run_manifest.outputs)
    events = [
        TraceRecord.model_validate_json(line) for line in trace_path.read_bytes().splitlines()
    ]
    assert all(event.event != "RUN_FINALIZED" for event in events)


@pytest.mark.asyncio
async def test_cancel_after_research_dag_owner_admission_preserves_only_admitted_output(
    tmp_path, monkeypatch, single_dag_workflow
):
    ctx, registry, workflow, state = single_dag_workflow
    original_add = ctx.run.add_output

    def cancel_after_real_output(reference):
        original_add(reference)
        if reference.kind == RESEARCH_DAG_KIND:
            assert asyncio.current_task() is task
            task.cancel()

    monkeypatch.setattr(ctx.run, "add_output", cancel_after_real_output)
    runner = LocalWorkflowRunner(max_parallelism=1)
    task = asyncio.create_task(runner.execute_workflow(workflow, state, ctx, registry))
    with pytest.raises(
        asyncio.CancelledError,
        match="execution_state=unknown; publication_operation=workflow_research_dag_output",
    ):
        await task

    trace_path = ctx.run.trace_path
    assert trace_path is not None
    events = [
        TraceRecord.model_validate_json(line) for line in trace_path.read_bytes().splitlines()
    ]
    (reference,) = [
        ref
        for event in events
        if event.event == "RUN_OUTPUT_ADDED"
        for ref in event.refs.outputs
        if ref.kind == RESEARCH_DAG_KIND
    ]
    assert ctx.run.run_manifest.outputs.count(reference) == 1
    assert not any(
        ref.kind == "scientist.workflow_state_finalization" for ref in ctx.run.run_manifest.outputs
    )
    assert all(event.event != "RUN_FINALIZED" for event in events)
    fresh = FileSystemCAS(tmp_path / "cas")
    assert fresh.verify(reference).ok
    assert load_research_dag(fresh, reference).run_id == state.run_id
