from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, get_ident
from time import sleep

import pytest

import polisyos.scientist.orchestration.engine.executor as sync_executor
from polisyos.core.artifacts import ArtifactWriteOptions, read_core_manifest_profile
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo, artifact_ref_identity_key
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts.skip_blockers import SKIP_BLOCKER_REQUIRED_FIELDS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run import context as run_context
from polisyos.core.run.context import RunContext
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.tenant_context import clear_tenant_context, tenant_scope
from polisyos.core.trace import TraceRecord
from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
from polisyos.runtime.quality.memory_influence import (
    MemoryInfluenceRecord,
    assert_memory_influence_not_claim_evidence,
)
from polisyos.scientist.methods.search.lessons import LessonQuery, LessonRegistry, load_lesson_card
from polisyos.scientist.methods.search.transfer_context import anonymize_tenant_id
from polisyos.scientist.orchestration.engine import async_executor
from polisyos.scientist.orchestration.engine.builtins import builtin_nodes
from polisyos.scientist.orchestration.engine.checkpoint import CheckpointPublicationBudget
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.errors import (
    CycleDetectedError,
    UnknownNodeError,
    WorkflowTimeoutError,
)
from polisyos.scientist.orchestration.engine.executor import (
    WorkflowExecutionResult,
    WorkflowExecutor,
    WorkflowReport,
    _emit_workflow_memory_authority,
    _ensure_memory_authority_for_serious_output,
)
from polisyos.scientist.orchestration.engine.finalization import (
    FINAL_WORKFLOW_REPORT_STATE_PATH,
    WorkflowStateFinalization,
)
from polisyos.scientist.orchestration.engine.idempotency import (
    NodeResultCache,
    compute_idempotency_key,
)
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.runner.local_runner import LocalWorkflowRunner
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
from polisyos.scientist.orchestration.memory import (
    BalancedMemoryKind,
    BalancedMemoryScope,
    MemoryApplicabilityContext,
    MemorySourceKind,
    MemorySourceStatus,
    MemoryVisibility,
    ReflexiveMemoryFacade,
    build_balanced_memory_record,
    retrieve_balanced_memories_from_registry,
)
from polisyos.scientist.orchestration.memory.authority import (
    AuthorizedNLAdvisoryMemoryRequest,
    MemoryAuthorityRecord,
    MemoryUseAdmission,
    _persist_memory_authority_record,
    build_no_memory_abstention_record,
)


class AlwaysFailNode:
    def __init__(self) -> None:
        metadata = ComponentMetadata(
            component_id=ComponentId.parse("scientist.node_fail@1.0.0"),
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name="Fail",
            description="Always fails",
            capabilities=Capability.SCIENTIST_NODE,
        )
        self._spec = NodeSpec(metadata=metadata)

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        return NodeOutcome(
            status="fail",
            state=state,
            error=NodeError(code="node.fail", message="boom"),
        )


class AlwaysSkipAnalyticNode:
    def __init__(self) -> None:
        metadata = ComponentMetadata(
            component_id=ComponentId.parse("scientist.node_run_causal_queries_test@1.0.0"),
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name="Skip Causal",
            description="Skips a causal analytic node",
            capabilities=Capability.SCIENTIST_NODE,
        )
        self._spec = NodeSpec(metadata=metadata)

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        return NodeOutcome(
            status="skip",
            state=state,
            events=[
                NodeEvent(
                    level="info",
                    code="causal_query_missing",
                    message="No params.causal_query; skip causal query execution.",
                    attrs={
                        "skip_reason": "missing_causal_query",
                        "missing_input": "params.causal_query",
                    },
                )
            ],
        )


class MutatesNestedDeclaredWriteNode:
    def __init__(self) -> None:
        metadata = ComponentMetadata(
            component_id=ComponentId.parse("scientist.node_mutate_nested@1.0.0"),
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name="Mutate Nested",
            description="Mutates a declared nested write path",
            capabilities=Capability.SCIENTIST_NODE,
        )
        self._spec = NodeSpec(
            metadata=metadata,
            state_reads=["params.nested"],
            state_writes=["params.nested.items"],
        )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        state.params["nested"]["items"].append("node")
        return NodeOutcome(status="ok", state=state)


class CacheableSuccessNode:
    def __init__(self) -> None:
        metadata = ComponentMetadata(
            component_id=ComponentId.parse("scientist.node_cacheable_success@1.0.0"),
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name="Cacheable Success",
            description="Succeeds and remains cache-enabled",
            capabilities=Capability.SCIENTIST_NODE,
        )
        self._spec = NodeSpec(metadata=metadata)

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        return NodeOutcome(status="ok", state=state)


class BindFailNode:
    def __init__(self) -> None:
        metadata = ComponentMetadata(
            component_id=ComponentId.parse("scientist.node_bind_fail@1.0.0"),
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name="Bind Fail",
            description="Raises during bind",
            capabilities=Capability.SCIENTIST_NODE,
        )
        self._spec = NodeSpec(metadata=metadata)

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def bind(self, params):
        raise RuntimeError(f"bind exploded for {sorted(params)}")

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        raise AssertionError("execute should not be called when bind fails")


class ExecuteLookupFailNode:
    def __init__(self) -> None:
        metadata = ComponentMetadata(
            component_id=ComponentId.parse("scientist.node_execute_lookup_fail@1.0.0"),
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name="Execute Lookup Fail",
            description="Raises LookupError during execute",
            capabilities=Capability.SCIENTIST_NODE,
        )
        self._spec = NodeSpec(metadata=metadata)

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        raise KeyError("missing dependency")


class SelectedArtifactOutputNode:
    """Test node that persists an artifact and selects it in workflow state."""

    def __init__(
        self,
        *,
        node_name: str = "selected_output",
        payload: object | None = None,
        declared_refs: list[ArtifactRef] | None = None,
        selected_refs: dict[str, ArtifactRef] | None = None,
        status: str = "ok",
    ) -> None:
        self.payload = payload
        self.declared_refs = declared_refs
        self.selected_refs = selected_refs
        self.status = status
        self.calls = 0
        self._spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse(f"scientist.node_{node_name}@1.0.0"),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                display_name="Selected output test",
                description="Persists and returns a selected output artifact",
                capabilities=Capability.SCIENTIST_NODE,
            ),
            state_writes=["artifacts_index"],
        )

    @property
    def spec(self) -> NodeSpec:
        return self._spec

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        self.calls += 1
        persisted_ref = None
        if self.payload is not None:
            persisted_ref = ctx.store.put_json(
                self.payload,
                PutOptions(
                    kind="test.selected_output",
                    media_type="application/json",
                    schema=SchemaInfo(name="test.SelectedOutput", version="1.0"),
                ),
                return_selected_profile=True,
            )
        declared_refs = self.declared_refs
        if declared_refs is None:
            declared_refs = [persisted_ref] if persisted_ref is not None else []
        selected_refs = self.selected_refs
        if selected_refs is None and persisted_ref is not None:
            selected_refs = {"selected_output": persisted_ref}
        next_state = state.model_copy(deep=True)
        for key, ref in (selected_refs or {}).items():
            next_state.artifacts_index[key] = ref
        if self.status == "fail":
            return NodeOutcome(
                status="fail",
                state=next_state,
                artifacts=declared_refs,
                error=NodeError(code="node.test_failure", message="expected test failure"),
            )
        return NodeOutcome(status="ok", state=next_state, artifacts=declared_refs)


class FailingProvenanceDag:
    def record_node_execution(self, **kwargs) -> None:
        raise OSError("provenance unavailable")

    def record_node_failure(self, **kwargs) -> None:
        raise OSError("provenance unavailable")

    def finalize(self) -> None:
        return None

    def to_prov_json(self) -> dict[str, object]:
        return {"records": []}


def _ctx_and_registry(tmp_path, *, return_selected_profile=False):
    store = FileSystemCAS(tmp_path)
    bundle = build_default_registry_bundle(store, return_selected_profile=return_selected_profile)
    run = RunContext.start(store=store, registry_bundle=bundle.bundle_ref, run_id="R_test")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test"))
    registry = NodeRegistry()
    for node in builtin_nodes():
        registry.register(node)
    return store, bundle, ctx, registry


def test_executor_runs_dag_and_emits_trace(tmp_path):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path, return_selected_profile=True)

    workflow = WorkflowSpec(
        workflow_id="engine_smoke",
        required_binds=["run_id"],
        nodes=[
            NodeInvocation(
                alias="set",
                node_id=ComponentId.parse("scientist.node_set_state@1.0.0"),
                params={"key": "foo", "value": "bar"},
            ),
            NodeInvocation(
                alias="emit",
                node_id=ComponentId.parse("scientist.node_emit_artifact@1.0.0"),
                params={"key": "dummy", "payload": {"ok": True}},
                depends_on=["set"],
            ),
            NodeInvocation(
                alias="noop",
                node_id=ComponentId.parse("scientist.node_noop@1.0.0"),
                params={},
                depends_on=["emit"],
            ),
        ],
    )

    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    executor = WorkflowExecutor(ctx, registry)
    result = executor.execute(workflow, state)

    assert result.state.params.get("foo") == "bar"
    assert "dummy" in result.state.artifacts_index
    assert [rec.alias for rec in result.report.nodes] == ["set", "emit", "noop"]

    trace_ref = ctx.run.run_manifest.trace_ref
    assert trace_ref is not None
    trace_data = store.get_bytes(trace_ref.artifact_id).decode("utf-8")
    events = [json.loads(line) for line in trace_data.splitlines() if line.strip()]
    node_events = [evt for evt in events if evt.get("phase", "").startswith("scientist.node.")]
    aliases = {evt["phase"].split(".")[-1] for evt in node_events}
    assert {"set", "emit", "noop"}.issubset(aliases)

    # The public executor records its exact per-attempt basis through the run
    # owner, and a fresh method call reloads that chain from the persisted trace.
    attempts = run_context._read_runtime_invocation_attempts(
        store, ctx.run.trace_path, run_id=state.run_id
    )
    assert {attempt.basis.node_alias for attempt in attempts} == {"set", "emit", "noop"}
    invocations_by_alias = {inv.alias: inv for inv in workflow.nodes}
    for attempt in attempts:
        assert attempt.outcome is not None
        assert attempt.outcome.status == "ok"
        assert attempt.basis.workflow_spec_ref.manifest_profile_sha256 is not None
        assert attempt.basis.input_state_ref.manifest_profile_sha256 is not None
        persisted_workflow = WorkflowSpec.model_validate_json(
            store.get_bytes(attempt.basis.workflow_spec_ref)
        )
        persisted_input = ExperimentState.model_validate_json(
            store.get_bytes(attempt.basis.input_state_ref)
        )
        assert persisted_workflow.workflow_id == workflow.workflow_id
        assert attempt.basis.node_alias in invocations_by_alias
        assert attempt.basis.component_id == str(
            invocations_by_alias[attempt.basis.node_alias].node_id
        )
        assert persisted_input.run_id == state.run_id


def _execute_memory_workflow(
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


def _admit_balanced_memory(
    tmp_path: Path,
    ctx: ExecutionContext,
    workflow: WorkflowSpec,
    state: ExperimentState,
    *,
    source_status: MemorySourceStatus = MemorySourceStatus.VERIFIED,
    authoritative_for: tuple[str, ...] | None = None,
    expires_at: datetime | None = None,
) -> tuple[ExecutionContext, ArtifactRef, ArtifactRef]:
    owner = ctx.run.artifact_tenant_context()
    assert owner is not None
    lesson_registry = LessonRegistry(root=tmp_path / "balanced-lessons", store=ctx.store)
    facade = ReflexiveMemoryFacade(lesson_registry)
    memory = build_balanced_memory_record(
        kind=BalancedMemoryKind.SUCCESS,
        summary="Verified source comparison improves future search guidance.",
        pattern_type="verified_source_comparison",
        stage_name="research",
        source_run_id="R_memory_source",
        candidate_hash="candidate-memory-source",
        scope=BalancedMemoryScope(
            visibility=MemoryVisibility.DOMAIN,
            domain="general",
            workflow_id=workflow.workflow_id,
            task_family="policy",
            expires_at=expires_at,
        ),
        source_kind=MemorySourceKind.DETERMINISTIC_PRODUCER,
        source_status=source_status,
        created_at=ctx.run.run_manifest.started_at,
        guidance="Search the primary source before comparing secondary estimates.",
    )
    if authoritative_for is not None:
        memory = memory.model_copy(
            update={
                "authority_boundary": memory.authority_boundary.model_copy(
                    update={"authoritative_for": authoritative_for}
                )
            }
        )
    facade.record_balanced_memory(memory)
    applicability_context = MemoryApplicabilityContext(
        run_id=state.run_id,
        tenant_hash=anonymize_tenant_id(owner.tenant_id),
        domain="general",
        workflow_id=workflow.workflow_id,
        task_family="policy",
        now=ctx.run.run_manifest.started_at,
    )
    retrieval = retrieve_balanced_memories_from_registry(
        lesson_registry,
        LessonQuery(
            domain="general",
            task_family="policy",
            tenant_hash=anonymize_tenant_id(owner.tenant_id),
            limit=1,
        ),
        context=applicability_context,
        limit=1,
    )
    (selected,) = retrieval.retrieved_memories
    (retrieval_event,) = [
        event
        for event in retrieval.events
        if event.action == "retrieved" and event.lesson_id == selected.memory.memory_id
    ]
    assert selected.source_artifact_ref is not None
    request_ref = ctx.store.put_json(
        {
            "run_id": state.run_id,
            "tenant_id": owner.tenant_id,
            "cell_id": owner.cell_id,
            "memory_use_intent": "advisory_run_memory.v1",
            "nl_request_snapshot": {
                "schema_version": "polisyos.runtime.control_nl_request_snapshot.v6",
                "request": {"memory_use_intent": "advisory_run_memory.v1"},
            },
        },
        ArtifactWriteOptions(
            kind="runtime.control_job_payload.natural_language_run",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.runtime.ControlJobPayload", version="1.0"),
            tenant_context=owner,
        ),
        return_selected_profile=True,
    )
    admission = MemoryUseAdmission(
        run_id=state.run_id,
        tenant_id=owner.tenant_id,
        cell_id=owner.cell_id,
        actor_subject="user-memory-requester",
        retrieval_registry=lesson_registry,
        authorized_request_ref=request_ref,
        applicability_context=applicability_context,
        selected_memory=selected,
        retrieval_event=retrieval_event,
    )
    return replace(ctx, memory_use_admission=admission), selected.source_artifact_ref, request_ref


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_emits_memory_authority_before_serious_run_nodes(tmp_path, backend):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    workflow = WorkflowSpec(
        workflow_id="serious_memory_authority",
        required_binds=["run_id"],
        nodes=[
            NodeInvocation(
                alias="noop",
                node_id=ComponentId.parse("scientist.node_noop@1.0.0"),
                params={},
            ),
        ],
    )
    state = ExperimentState(
        run_id="R_test",
        execution_profile="production",
        inputs={"registry_bundle_ref": bundle.bundle_ref},
        params={
            "tenant_id": "tenant-wave35g",
            "cell_id": "cell-wave35g",
            "prompt_authority_refs": {
                "serious_run_prompt": "tests/fixtures/policy_design_case/serious_prompt.md"
            },
        },
    )

    result = _execute_memory_workflow(backend, ctx, registry, workflow, state)

    record = result.state.params["memory_authority_record"]
    memory_ref = ArtifactRef.model_validate(result.state.params["memory_authority_record_ref"])
    assert memory_ref.manifest_profile_sha256 is not None
    stored = MemoryAuthorityRecord.model_validate_json(store.get_bytes(memory_ref))
    assert stored.to_trace_dict() == record
    assert record["authority_kind"] == "no_memory_abstention"
    assert record["runtime_owned"] is True
    assert record["memory_used"] is False
    assert record["replay_surface_empty"] is True
    assert record["emitted_before_serious_output_influence"] is True
    assert record["tenant_scope"] == {
        "tenant_id": "not_established",
        "cell_id": "not_established",
    }
    assert (
        record["prompt_authority_refs"]["serious_run_prompt"]
        == "tests/fixtures/policy_design_case/serious_prompt.md"
    )
    assert "workflow_executor" in record["tool_authority_refs"]

    trace_ref = ctx.run.run_manifest.trace_ref
    assert trace_ref is not None
    trace_data = store.get_bytes(trace_ref.artifact_id).decode("utf-8")
    events = [TraceRecord.model_validate_json(line) for line in trace_data.splitlines()]
    memory_event_index = next(
        index for index, event in enumerate(events) if event.event == "MEMORY_AUTHORITY_RECORDED"
    )
    first_node_start_index = next(
        index for index, event in enumerate(events) if event.event == "NODE_STARTED"
    )
    assert memory_event_index < first_node_start_index
    memory_event = events[memory_event_index]
    assert memory_event.refs.outputs == [memory_ref]
    assert (memory_event.tenant_id, memory_event.cell_id) == (None, None)


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_persists_runtime_selected_balanced_memory_before_serious_run_nodes(
    tmp_path: Path, scoped_memory_workflow, backend: str
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, source_ref, request_ref = _admit_balanced_memory(tmp_path, ctx, workflow, initial)

    result = _execute_memory_workflow(backend, ctx, registry, workflow, initial)

    authority_payload = result.state.params["memory_authority_record"]
    authority = MemoryAuthorityRecord.model_validate(
        {
            key: value
            for key, value in authority_payload.items()
            if key not in {"tenant_scope", "emitted_before_serious_output_influence"}
        }
    )
    authority_ref = ArtifactRef.model_validate(result.state.params["memory_authority_record_ref"])
    influence_ref = ArtifactRef.model_validate(result.state.params["memory_influence_record_ref"])
    assert authority.authority_kind == "memory_use_authority"
    assert authority.memory_used is True
    assert authority.selected_memory_refs
    assert authority.retrieval_event_refs
    assert authority.applicability_refs == [str(influence_ref.artifact_id)]

    fresh_store = FileSystemCAS(tmp_path / "cas").for_tenant(
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "cell-memory"
    )
    fresh_authority = MemoryAuthorityRecord.model_validate_json(
        fresh_store.get_bytes(authority_ref)
    )
    influence = MemoryInfluenceRecord.model_validate_json(fresh_store.get_bytes(influence_ref))
    manifest, _profile = read_core_manifest_profile(fresh_store, influence_ref)
    assert manifest.artifact_schema == SchemaInfo(
        name="polisyos.runtime.quality.MemoryInfluenceRecord", version="1.0"
    )
    assert fresh_authority == authority
    assert influence.run_id == initial.run_id
    assert influence.memory_id == authority.selected_memory_refs[0]
    assert "current_claim_evidence" in influence.may_not_use_for
    assert influence.influence_modes
    assert influence.applicability_reasons == tuple(
        ctx.memory_use_admission.selected_memory.applicability.reasons
    )
    persisted_applicability = influence.metadata["applicability"]
    selected_applicability = ctx.memory_use_admission.selected_memory.applicability
    assert persisted_applicability["memory_id"] == selected_applicability.memory_id
    assert persisted_applicability["reasons"] == list(selected_applicability.reasons)
    assert persisted_applicability["scope"] == selected_applicability.scope
    assert persisted_applicability["decay_status"] == selected_applicability.decay_status
    assert (
        datetime.fromisoformat(influence.metadata["applicability_evaluated_at"]).tzinfo is not None
    )
    assert influence.evidence_slot_refs == ()
    assert influence.closes_claim_ids == ()
    assert_memory_influence_not_claim_evidence(influence)

    source_card = load_lesson_card(fresh_store, source_ref)
    assert source_card.lesson_id == authority.selected_memory_refs[0]
    events = _memory_trace(ctx.run)
    memory_event_index = next(
        index for index, event in enumerate(events) if event.event == "MEMORY_AUTHORITY_RECORDED"
    )
    first_node_index = next(
        index for index, event in enumerate(events) if event.event == "NODE_STARTED"
    )
    memory_event = events[memory_event_index]
    assert memory_event_index < first_node_index
    assert memory_event.refs.inputs == [request_ref, source_ref, influence_ref]
    assert memory_event.refs.outputs == [authority_ref, influence_ref]


def test_executor_requires_current_memory_index_and_runtime_applicability_scope(
    tmp_path: Path, scoped_memory_workflow
) -> None:
    ctx, _registry, workflow, initial = scoped_memory_workflow
    ctx, _source_ref, _request_ref = _admit_balanced_memory(tmp_path, ctx, workflow, initial)
    admission = ctx.memory_use_admission
    assert admission is not None and admission.selected_memory is not None
    registry = admission.retrieval_registry
    assert registry is not None

    assert registry.invalidate(admission.selected_memory.memory.memory_id, "test invalidation")
    with pytest.raises(ValueError, match="memory_authority_current_index_selection_mismatch"):
        _execute_memory_workflow("sync", ctx, _registry, workflow, initial)
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )


def test_executor_rejects_caller_selected_memory_tenant_hash(
    tmp_path: Path, scoped_memory_workflow
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, _source_ref, _request_ref = _admit_balanced_memory(tmp_path, ctx, workflow, initial)
    admission = ctx.memory_use_admission
    assert admission is not None
    context = admission.applicability_context
    changed = context.model_copy(update={"tenant_hash": "caller-selected-foreign-hash"})
    ctx = replace(
        ctx,
        memory_use_admission=admission.model_copy(update={"applicability_context": changed}),
    )
    with pytest.raises(ValueError, match="memory_authority_applicability_runtime_binding_mismatch"):
        _execute_memory_workflow("sync", ctx, registry, workflow, initial)
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )


def test_executor_uses_runtime_admission_time_not_admission_context_clock(
    tmp_path: Path, scoped_memory_workflow, monkeypatch
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, _source_ref, _request_ref = _admit_balanced_memory(tmp_path, ctx, workflow, initial)
    admission = ctx.memory_use_admission
    assert admission is not None
    caller_time = admission.applicability_context.now + timedelta(days=300)
    context = admission.applicability_context.model_copy(update={"now": caller_time})
    ctx = replace(
        ctx,
        memory_use_admission=admission.model_copy(update={"applicability_context": context}),
    )
    runtime_time = datetime.now(UTC)
    monkeypatch.setattr(sync_executor, "_memory_application_now", lambda: runtime_time)

    result = _execute_memory_workflow("sync", ctx, registry, workflow, initial)

    influence_ref = ArtifactRef.model_validate(result.state.params["memory_influence_record_ref"])
    influence = MemoryInfluenceRecord.model_validate_json(ctx.store.get_bytes(influence_ref))
    assert influence.metadata["applicability_evaluated_at"] == runtime_time.isoformat()
    assert influence.metadata["applicability_evaluated_at"] != caller_time.isoformat()


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_refuses_memory_expired_before_first_application_without_nodes(
    tmp_path: Path, scoped_memory_workflow, backend: str
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    expires_at = datetime.now(UTC) + timedelta(milliseconds=50)
    ctx, _source_ref, _request_ref = _admit_balanced_memory(
        tmp_path, ctx, workflow, initial, expires_at=expires_at
    )
    assert ctx.run.run_manifest.started_at < expires_at
    wait_seconds = max(0.0, (expires_at - datetime.now(UTC)).total_seconds() + 0.02)
    if wait_seconds:
        sleep(wait_seconds)

    with pytest.raises(
        ValueError,
        match="memory_authority_source_expired_before_application",
    ):
        _execute_memory_workflow(backend, ctx, registry, workflow, initial)
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_rechecks_memory_expiry_after_authority_cas_before_owner_event(
    tmp_path: Path, scoped_memory_workflow, backend: str, monkeypatch
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    expires_at = datetime.now(UTC) + timedelta(seconds=2)
    ctx, _source_ref, _request_ref = _admit_balanced_memory(
        tmp_path, ctx, workflow, initial, expires_at=expires_at
    )
    application_times: list[datetime] = []
    actual_clock = sync_executor._memory_application_now

    def capture_runtime_time() -> datetime:
        current = actual_clock()
        application_times.append(current)
        return current

    monkeypatch.setattr(sync_executor, "_memory_application_now", capture_runtime_time)
    persist_authority = sync_executor._persist_memory_authority_record
    cas_returned = False

    def hold_authority_handoff_until_expired(*args, **kwargs):
        nonlocal cas_returned
        authority_ref = persist_authority(*args, **kwargs)
        cas_returned = True
        if application_times and application_times[0] < expires_at:
            delay = (expires_at - datetime.now(UTC)).total_seconds() + 0.02
            if delay > 0:
                sleep(delay)
        return authority_ref

    monkeypatch.setattr(
        sync_executor,
        "_persist_memory_authority_record",
        hold_authority_handoff_until_expired,
    )

    with pytest.raises(
        ValueError,
        match="memory_authority_source_expired_before_application",
    ):
        _execute_memory_workflow(backend, ctx, registry, workflow, initial)

    assert cas_returned is True
    assert len(application_times) == 2
    assert application_times[0] < expires_at < application_times[1]
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )


def test_executor_rejects_nonverified_memory_status_before_first_influence(
    tmp_path: Path, scoped_memory_workflow
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, _source_ref, _request_ref = _admit_balanced_memory(
        tmp_path,
        ctx,
        workflow,
        initial,
        source_status=MemorySourceStatus.CANDIDATE_UNVERIFIED,
    )
    with pytest.raises(ValueError, match="memory_authority_source_status_not_verified"):
        _execute_memory_workflow("sync", ctx, registry, workflow, initial)
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )


def test_executor_rejects_noncanonical_memory_future_authorities_before_first_influence(
    tmp_path: Path, scoped_memory_workflow
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, _source_ref, _request_ref = _admit_balanced_memory(
        tmp_path,
        ctx,
        workflow,
        initial,
        authoritative_for=("future_search", "current_claim_authority"),
    )
    with pytest.raises(ValueError, match="memory_authority_source_status_not_verified"):
        _execute_memory_workflow("sync", ctx, registry, workflow, initial)
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )


def test_executor_replays_exact_memory_owner_event_after_expiry_and_index_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped_memory_workflow
) -> None:
    ctx, _registry, workflow, initial = scoped_memory_workflow
    expires_at = datetime.now(UTC) + timedelta(seconds=3)
    ctx, source_ref, request_ref = _admit_balanced_memory(
        tmp_path, ctx, workflow, initial, expires_at=expires_at
    )

    produced_state, publication = _ensure_memory_authority_for_serious_output(
        ctx,
        initial,
        workflow_id=workflow.workflow_id,
    )
    assert publication is not None and publication.influence_ref is not None
    influence = MemoryInfluenceRecord.model_validate_json(
        ctx.store.get_bytes(publication.influence_ref)
    )
    assert datetime.fromisoformat(influence.metadata["applicability_evaluated_at"]) < expires_at
    _emit_workflow_memory_authority(ctx, publication)
    registry = ctx.memory_use_admission.retrieval_registry
    assert registry is not None
    selected = ctx.memory_use_admission.selected_memory
    assert selected is not None
    assert registry.invalidate(selected.memory.memory_id, "invalidated after admitted event")
    wait_seconds = max(0.0, (expires_at - datetime.now(UTC)).total_seconds() + 0.02)
    if wait_seconds:
        sleep(wait_seconds)

    replayed_state, replay_publication = _ensure_memory_authority_for_serious_output(
        ctx,
        produced_state,
        workflow_id=workflow.workflow_id,
    )
    assert replay_publication is None
    assert (
        replayed_state.params["memory_authority_record_ref"]
        == produced_state.params["memory_authority_record_ref"]
    )
    assert (
        replayed_state.params["memory_influence_record_ref"]
        == produced_state.params["memory_influence_record_ref"]
    )
    (memory_event,) = [
        event for event in _memory_trace(ctx.run) if event.event == "MEMORY_AUTHORITY_RECORDED"
    ]
    assert memory_event.refs.inputs == [
        request_ref,
        source_ref,
        publication.influence_ref,
    ]
    assert sum(event.event == "MEMORY_AUTHORITY_RECORDED" for event in _memory_trace(ctx.run)) == 1

    schema_provider = sync_executor._memory_influence_artifact_schema
    schema_checks = []

    def wrong_wire_version() -> SchemaInfo:
        schema_checks.append("replay compared the selected schema")
        return schema_provider().model_copy(update={"version": "2.0"})

    with monkeypatch.context() as mutation:
        mutation.setattr(sync_executor, "_memory_influence_artifact_schema", wrong_wire_version)
        with pytest.raises(ValueError, match="memory_authority_history_not_established"):
            _ensure_memory_authority_for_serious_output(
                ctx, produced_state, workflow_id=workflow.workflow_id
            )
    assert schema_checks == ["replay compared the selected schema"]

    forged_state = produced_state.model_copy(deep=True)
    forged_ref = ArtifactRef.model_validate(forged_state.params["memory_influence_record_ref"])
    forged_state.params["memory_influence_record_ref"] = forged_ref.model_copy(
        update={"manifest_profile_sha256": "0" * 64}
    ).model_dump(mode="json")
    with pytest.raises(ValueError, match="memory_authority_history_not_established"):
        _ensure_memory_authority_for_serious_output(
            ctx,
            forged_state,
            workflow_id=workflow.workflow_id,
        )


@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("positive", None),
        ("missing_typed_intent", "memory_authority_authorized_request_binding_mismatch"),
        ("missing_active_input", "memory_authority_request_not_active_run_input"),
        ("foreign_job", "memory_authority_authorized_request_binding_mismatch"),
    ],
)
def test_control_owned_memory_requires_exact_selected_job_request_input(
    tmp_path: Path, scoped_memory_workflow, case: str, refusal: str | None
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, _source_ref, _prior_request_ref = _admit_balanced_memory(tmp_path, ctx, workflow, initial)
    owner = ctx.run.artifact_tenant_context()
    assert owner is not None and owner.cell_id is not None
    control_job_id = "control-job-memory"
    job_run_id = "control-run-memory"
    ctx.run.update_manifest(control_job_id=control_job_id)
    request_ref = ctx.store.put_json(
        {
            "run_id": job_run_id,
            "tenant_id": owner.tenant_id,
            "cell_id": owner.cell_id,
            "memory_use_intent": "advisory_run_memory.v1",
            "nl_request_snapshot": {
                "schema_version": "polisyos.runtime.control_nl_request_snapshot.v6",
                "request": {"memory_use_intent": "advisory_run_memory.v1"},
            },
        },
        ArtifactWriteOptions(
            kind="runtime.control_job_payload.natural_language_run",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.runtime.ControlJobPayload", version="1.0"),
            tenant_context=owner,
        ),
        return_selected_profile=True,
    )
    source_admission = ctx.memory_use_admission
    assert source_admission is not None
    typed_request = AuthorizedNLAdvisoryMemoryRequest(
        control_job_id="foreign-job" if case == "foreign_job" else control_job_id,
        job_run_id=job_run_id,
        tenant_id=owner.tenant_id,
        cell_id=owner.cell_id,
        actor_subject=source_admission.actor_subject,
        authorized_request_ref=request_ref,
    )
    admission = MemoryUseAdmission(
        run_id=source_admission.run_id,
        tenant_id=owner.tenant_id,
        cell_id=owner.cell_id,
        actor_subject=source_admission.actor_subject,
        authorized_nl_request=(None if case == "missing_typed_intent" else typed_request),
        retrieval_registry=source_admission.retrieval_registry,
        authorized_request_ref=request_ref,
        applicability_context=source_admission.applicability_context,
        selected_memory=source_admission.selected_memory,
        retrieval_event=source_admission.retrieval_event,
    )
    if case != "missing_active_input":
        ctx.run.add_input(request_ref)
    ctx = replace(ctx, memory_use_admission=admission)

    if refusal is not None:
        with pytest.raises(ValueError, match=refusal):
            _execute_memory_workflow("sync", ctx, registry, workflow, initial)
        assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
            event.event for event in _memory_trace(ctx.run)
        )
        return

    result = _execute_memory_workflow("sync", ctx, registry, workflow, initial)
    assert result.report.status == "ok"
    (memory_event,) = [
        event for event in _memory_trace(ctx.run) if event.event == "MEMORY_AUTHORITY_RECORDED"
    ]
    assert memory_event.refs.inputs[0] == request_ref
    assert memory_event.refs.inputs[0].manifest_profile_sha256 is not None


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_refuses_runtime_selected_memory_owned_by_another_tenant(
    tmp_path: Path, scoped_memory_workflow, backend: str
) -> None:
    source_ctx, registry, workflow, source_state = scoped_memory_workflow
    source_ctx, source_ref, _source_request_ref = _admit_balanced_memory(
        tmp_path, source_ctx, workflow, source_state
    )
    source_admission = source_ctx.memory_use_admission
    assert source_admission is not None
    assert source_admission.selected_memory is not None
    assert source_admission.retrieval_event is not None

    foreign_tenant = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    foreign_cell = "cell-foreign-memory"
    foreign_run_id = "R_foreign_memory_use"
    with tenant_scope(None, tenant_id=foreign_tenant, cell_id=foreign_cell):
        foreign_ctx = _start_scoped_memory_run(
            tmp_path / "cas",
            tenant=foreign_tenant,
            cell=foreign_cell,
            run_id=foreign_run_id,
        )
        owner = foreign_ctx.run.artifact_tenant_context()
        assert owner is not None
        request_ref = foreign_ctx.store.put_json(
            {
                "run_id": foreign_run_id,
                "tenant_id": owner.tenant_id,
                "cell_id": owner.cell_id,
                "memory_use_intent": "advisory_run_memory.v1",
                "nl_request_snapshot": {
                    "schema_version": "polisyos.runtime.control_nl_request_snapshot.v6",
                    "request": {"memory_use_intent": "advisory_run_memory.v1"},
                },
            },
            ArtifactWriteOptions(
                kind="runtime.control_job_payload.natural_language_run",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.runtime.ControlJobPayload", version="1.0"),
                tenant_context=owner,
            ),
            return_selected_profile=True,
        )
        foreign_context = source_admission.applicability_context.model_copy(
            update={
                "run_id": foreign_run_id,
                "tenant_hash": anonymize_tenant_id(owner.tenant_id),
                "now": foreign_ctx.run.run_manifest.started_at,
            }
        )
        foreign_event = source_admission.retrieval_event.model_copy(
            update={"run_id": foreign_run_id}
        )
        foreign_admission = MemoryUseAdmission(
            run_id=foreign_run_id,
            tenant_id=owner.tenant_id,
            cell_id=owner.cell_id,
            actor_subject=source_admission.actor_subject,
            retrieval_registry=source_admission.retrieval_registry,
            authorized_request_ref=request_ref,
            applicability_context=foreign_context,
            selected_memory=source_admission.selected_memory,
            retrieval_event=foreign_event,
            contamination_policy=source_admission.contamination_policy,
        )
        foreign_ctx = replace(foreign_ctx, memory_use_admission=foreign_admission)
        foreign_state = ExperimentState(
            run_id=foreign_run_id,
            execution_profile="production",
            inputs={"registry_bundle_ref": foreign_ctx.run.run_manifest.registry_bundle},
        )

        with pytest.raises(ValueError, match="memory_authority_current_index_selection_mismatch"):
            _execute_memory_workflow(backend, foreign_ctx, registry, workflow, foreign_state)

        assert not {
            "MEMORY_AUTHORITY_RECORDED",
            "NODE_STARTED",
            "RUN_FINALIZED",
        }.intersection(event.event for event in _memory_trace(foreign_ctx.run))
        foreign_store = FileSystemCAS(tmp_path / "cas").for_tenant(foreign_tenant, foreign_cell)
        with pytest.raises(OSError):
            foreign_store.get_bytes(source_ref)


def _start_scoped_memory_run(
    cas_root: Path, *, tenant: str, cell: str, run_id: str
) -> ExecutionContext:
    store = FileSystemCAS(cas_root).for_tenant(tenant, cell)
    bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    access = AccessScope.for_service(
        tenant_id=tenant, cell_id=cell, spiffe_id="spiffe://policyos/test-memory-owner"
    )
    run = RunContext.start(
        store=store,
        registry_bundle=bundle,
        run_id=run_id,
        tenant_id=tenant,
        cell_id=cell,
        access_scope=access,
    )
    return ExecutionContext(store=store, run=run, logger=logging.getLogger("memory"))


@pytest.fixture
def scoped_memory_workflow(tmp_path):
    tenant = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell = "cell-memory"
    run_id = "R_serious_memory"
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        context = _start_scoped_memory_run(
            tmp_path / "cas", tenant=tenant, cell=cell, run_id=run_id
        )
        bundle = context.run.run_manifest.registry_bundle
        registry = NodeRegistry()
        noop_id = ComponentId.parse("scientist.node_noop@1.0.0")
        registry.register(
            next(node for node in builtin_nodes() if node.spec.metadata.component_id == noop_id)
        )
        workflow = WorkflowSpec(
            workflow_id="retained_memory_authority",
            required_binds=["run_id"],
            nodes=[NodeInvocation(alias="noop", node_id=noop_id)],
        )
        initial = ExperimentState(
            run_id=run_id,
            execution_profile="production",
            inputs={"registry_bundle_ref": bundle},
        )
        yield context, registry, workflow, initial


def _memory_trace(run: RunContext) -> list[TraceRecord]:
    assert run.trace_path is not None
    return [
        TraceRecord.model_validate_json(line) for line in run.trace_path.read_text().splitlines()
    ]


def _resume_after_memory_producer(monkeypatch, tmp_path, ctx, registry, workflow, initial):
    original_emit = ctx.run.emit

    def stop_after_memory_event(phase, event, **kwargs):
        original_emit(phase, event, **kwargs)
        if event == "MEMORY_AUTHORITY_RECORDED":
            raise OSError("parked_after_memory_producer")

    with monkeypatch.context() as interruption:
        interruption.setattr(ctx.run, "emit", stop_after_memory_event)
        with pytest.raises(OSError, match="parked_after_memory_producer"):
            _execute_memory_workflow("sync", ctx, registry, workflow, initial)
    return _reopen_memory_producer(tmp_path, ctx, initial)


def _reopen_memory_producer(tmp_path, ctx, initial):
    events = _memory_trace(ctx.run)
    assert not any(event.event == "NODE_STARTED" for event in events)
    (memory_event,) = [event for event in events if event.event == "MEMORY_AUTHORITY_RECORDED"]
    (ref,) = memory_event.refs.outputs
    assert memory_event.tenant_id and memory_event.cell_id
    assert ref.manifest_profile_sha256
    fresh_store = FileSystemCAS(tmp_path / "cas").for_tenant(
        memory_event.tenant_id, memory_event.cell_id
    )
    record = MemoryAuthorityRecord.model_validate_json(fresh_store.get_bytes(ref))
    assert (record.run_id, record.tenant_id, record.cell_id) == (
        initial.run_id,
        memory_event.tenant_id,
        memory_event.cell_id,
    )
    assert record.authority_kind == "no_memory_abstention"
    assert ctx.run.trace_path is not None
    resumed = RunContext.resume(
        fresh_store,
        run_id=initial.run_id,
        run_dir=ctx.run.trace_path.parent,
        registry_bundle=initial.inputs["registry_bundle_ref"],
        producer=None,
        env=None,
        access_scope=ctx.run.access_scope,
    )
    return ExecutionContext(store=fresh_store, run=resumed, logger=ctx.logger), record, ref


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_empty_serious_workflow_reopens_selected_finalization(
    tmp_path: Path, scoped_memory_workflow, backend: str
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    workflow = workflow.model_copy(update={"nodes": []})

    result = _execute_memory_workflow(backend, ctx, registry, workflow, initial)

    assert result.report.status == "ok"
    assert result.report.nodes == []
    assert ctx.run.trace_path is not None
    trace_path = ctx.run.trace_path
    events = _memory_trace(ctx.run)
    assert all(event.event != "NODE_STARTED" for event in events)
    (memory_event,) = [event for event in events if event.event == "MEMORY_AUTHORITY_RECORDED"]
    assert events[-1].event == "RUN_FINALIZED"
    assert memory_event.tenant_id and memory_event.cell_id
    (memory_ref,) = memory_event.refs.outputs

    fresh = FileSystemCAS(tmp_path / "cas").for_tenant(memory_event.tenant_id, memory_event.cell_id)
    terminal = load_terminal_core_run_source(
        store=fresh, core_runs_root=trace_path.parent.parent, run_id=initial.run_id
    )
    finalization_ref = terminal.workflow_finalization_ref
    assert finalization_ref is not None and fresh.verify(finalization_ref).ok
    finalization = WorkflowStateFinalization.model_validate_json(fresh.get_bytes(finalization_ref))
    assert (
        WorkflowSpec.model_validate_json(fresh.get_bytes(finalization.workflow_spec_ref))
        == workflow
    )
    (binding,) = finalization.output_bindings
    assert binding.state_path == FINAL_WORKFLOW_REPORT_STATE_PATH
    assert binding.artifact_ref == result.state.reports_index["workflow_report"]
    assert binding.artifact_ref.manifest_profile_sha256 is not None
    assert fresh.verify(binding.artifact_ref).ok
    assert (
        WorkflowReport.model_validate_json(fresh.get_bytes(binding.artifact_ref)) == result.report
    )
    persisted_state = ExperimentState.model_validate_json(
        fresh.get_bytes(finalization.final_state_ref)
    )
    assert persisted_state.reports_index["workflow_report"] == binding.artifact_ref
    assert (
        ArtifactRef.model_validate(persisted_state.params["memory_authority_record_ref"])
        == memory_ref
    )
    record = MemoryAuthorityRecord.model_validate_json(fresh.get_bytes(memory_ref))
    assert record.authority_kind == "no_memory_abstention"
    assert record.to_trace_dict() == persisted_state.params["memory_authority_record"]


@pytest.mark.parametrize("backend", ["sync", "async"])
@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("own_trace", None),
        ("owned_event_only", None),
        ("scope_restamp", "memory_authority_scope_mismatch"),
        ("missing_trace_scope", "memory_authority_trace_projection_mismatch"),
        ("missing_selector", "memory_authority_producer_not_established"),
        ("changed_record", "memory_authority_evidence_mismatch"),
        ("missing_blob", "memory_authority_producer_evidence_unavailable"),
        ("same_scope_forged", "memory_authority_producer_not_established"),
        ("legacy_unbound_trace", "memory_authority_history_not_established"),
        ("candidate", None),
    ],
)
def test_executor_revalidates_retained_memory_authority_before_admission(
    tmp_path, monkeypatch, scoped_memory_workflow, backend: str, case: str, refusal: str | None
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    memory_ref = None
    if case == "candidate":
        initial.execution_profile = "dev"
        payload = {"unverified_candidate": True}
        initial.params["memory_authority_record"] = payload
    elif case == "legacy_unbound_trace":
        payload = None
        ctx.run.emit("scientist.memory.authority", "MEMORY_AUTHORITY_RECORDED")
    else:
        if case == "same_scope_forged":
            owner = ctx.run.artifact_tenant_context()
            assert owner is not None and owner.cell_id is not None
            record = build_no_memory_abstention_record(
                run_id=initial.run_id,
                tenant_id=owner.tenant_id,
                cell_id=owner.cell_id,
                replay_surface_empty=True,
                prompt_authority_refs={"prompt": "runtime://prompt/memory-scope"},
                tool_authority_refs={"memory": "runtime://tool/memory-scope"},
                contamination_checks=[
                    {
                        "check_id": "bound_scope",
                        "status": "pass",
                        "contamination_detected": False,
                        "evidence_ref": "runtime://memory/none",
                    }
                ],
                emission_order=0,
                serious_output_influence_order=1,
            )
            memory_ref = _persist_memory_authority_record(ctx.store, record, tenant_context=owner)
        else:
            ctx, record, memory_ref = _resume_after_memory_producer(
                monkeypatch, tmp_path, ctx, registry, workflow, initial
            )
        if case == "scope_restamp":
            record = record.model_copy(update={"tenant_id": "foreign-tenant"})
        if case == "changed_record":
            record = record.model_copy(update={"reviewer_note": "client asserted"})
        payload = record.to_trace_dict()
        if case == "missing_trace_scope":
            del payload["tenant_scope"]
        if case != "owned_event_only":
            initial.params["memory_authority_record"] = payload
            if case != "missing_selector":
                initial.params["memory_authority_record_ref"] = memory_ref.model_dump(mode="json")

    before = [event.event for event in _memory_trace(ctx.run)]
    removed_blob = None
    if case == "missing_blob":
        assert memory_ref is not None
        original_blob, _ = ctx.store._paths(memory_ref.artifact_id)
        removed_blob = original_blob.rename(tmp_path / "saved-memory-record.blob")
    try:
        if refusal is not None:
            with pytest.raises(ValueError, match=refusal):
                _execute_memory_workflow(backend, ctx, registry, workflow, initial)
        else:
            result = _execute_memory_workflow(backend, ctx, registry, workflow, initial)
            assert result.run_ref is not None and result.report.status == "ok"
            assert result.state.params["memory_authority_record"] == payload
            if memory_ref is not None:
                assert (
                    ArtifactRef.model_validate(result.state.params["memory_authority_record_ref"])
                    == memory_ref
                )
    finally:
        if removed_blob is not None:
            removed_blob.rename(original_blob)

    events = [event.event for event in _memory_trace(ctx.run)]
    assert events.count("MEMORY_AUTHORITY_RECORDED") == before.count("MEMORY_AUTHORITY_RECORDED")
    if refusal is not None:
        assert not {"NODE_STARTED", "RUN_FINALIZED"}.intersection(events)
    else:
        assert events.count("NODE_STARTED") == 1 and events.count("RUN_FINALIZED") == 1
        if memory_ref is not None:
            assert events.index("MEMORY_AUTHORITY_RECORDED") < events.index("NODE_STARTED")


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_refuses_unverified_selected_memory(tmp_path, scoped_memory_workflow, backend):
    ctx, registry, workflow, initial = scoped_memory_workflow
    initial.params["selected_memory_refs"] = ["memory://lessons/claimed"]
    with pytest.raises(ValueError, match="memory_authority_selection_not_established"):
        _execute_memory_workflow(backend, ctx, registry, workflow, initial)
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )

    with clear_tenant_context():
        _, bundle, unscoped, registry = _ctx_and_registry(tmp_path / "unscoped")
        unscoped_state = ExperimentState(
            run_id="R_test",
            execution_profile="production",
            inputs={"registry_bundle_ref": bundle.bundle_ref},
            params={
                **initial.params,
                "tenant_id": "client-claimed",
                "cell_id": "client-claimed",
            },
        )
        with pytest.raises(ValueError, match="memory_authority_scope_not_established"):
            _execute_memory_workflow(backend, unscoped, registry, workflow, unscoped_state)
        assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED"}.intersection(
            event.event for event in _memory_trace(unscoped.run)
        )


@pytest.mark.parametrize("backend", ["sync", "async"])
def test_executor_refuses_genuine_foreign_memory_record_ref(
    tmp_path: Path, monkeypatch, scoped_memory_workflow, backend: str
) -> None:
    ctx, registry, workflow, initial = scoped_memory_workflow
    ctx, own_record, own_ref = _resume_after_memory_producer(
        monkeypatch, tmp_path, ctx, registry, workflow, initial
    )
    foreign_tenant = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    foreign_cell = "cell-foreign-memory"
    foreign_run_id = "R_foreign_memory"
    with tenant_scope(None, tenant_id=foreign_tenant, cell_id=foreign_cell):
        foreign_ctx = _start_scoped_memory_run(
            tmp_path / "cas", tenant=foreign_tenant, cell=foreign_cell, run_id=foreign_run_id
        )
        foreign_state = ExperimentState(
            run_id=foreign_run_id,
            execution_profile=initial.execution_profile,
            inputs={"registry_bundle_ref": foreign_ctx.run.run_manifest.registry_bundle},
        )
        foreign_result = _execute_memory_workflow(
            backend, foreign_ctx, registry, workflow, foreign_state
        )
        assert foreign_result.report.status == "ok"
        (foreign_event,) = [
            event
            for event in _memory_trace(foreign_ctx.run)
            if event.event == "MEMORY_AUTHORITY_RECORDED"
        ]
        (foreign_ref,) = foreign_event.refs.outputs
        assert foreign_ref != own_ref and foreign_ref.manifest_profile_sha256 is not None
        foreign_reader = FileSystemCAS(tmp_path / "cas").for_tenant(foreign_tenant, foreign_cell)
        assert foreign_reader.verify(foreign_ref).ok
        foreign_record = MemoryAuthorityRecord.model_validate_json(
            foreign_reader.get_bytes(foreign_ref)
        )
        assert (foreign_record.run_id, foreign_record.tenant_id, foreign_record.cell_id) == (
            foreign_run_id,
            foreign_tenant,
            foreign_cell,
        )
        assert foreign_record.authority_kind == "no_memory_abstention"

    initial.params["memory_authority_record"] = own_record.to_trace_dict()
    initial.params["memory_authority_record_ref"] = foreign_ref.model_dump(mode="json")
    assert ctx.run.trace_path is not None
    trace_path = ctx.run.trace_path
    before = trace_path.read_bytes()
    with pytest.raises(ValueError, match="memory_authority_producer_not_established"):
        _execute_memory_workflow(backend, ctx, registry, workflow, initial)
    assert trace_path.read_bytes() == before

    resumed, reopened_record, reopened_ref = _reopen_memory_producer(tmp_path, ctx, initial)
    assert (reopened_record, reopened_ref) == (own_record, own_ref)
    initial.params["memory_authority_record_ref"] = own_ref.model_dump(mode="json")
    result = _execute_memory_workflow(backend, resumed, registry, workflow, initial)
    assert result.report.status == "ok"
    assert ArtifactRef.model_validate(result.state.params["memory_authority_record_ref"]) == own_ref
    events = [event.event for event in _memory_trace(resumed.run)]
    assert events.count("MEMORY_AUTHORITY_RECORDED") == 1
    assert events.count("NODE_STARTED") == 1
    assert events.count("RUN_FINALIZED") == 1


@pytest.mark.asyncio
async def test_async_executor_cancellation_after_memory_worker_check_admits_no_event(
    monkeypatch, scoped_memory_workflow
):
    ctx, registry, workflow, initial = scoped_memory_workflow
    owner_thread = get_ident()
    checked = Event()
    release = Event()
    worker_finished = Event()
    physically_written: list[ArtifactRef] = []
    original_put = ctx.store.put_bytes
    original_check = CheckpointPublicationBudget.require_active
    original_worker = async_executor._ensure_memory_authority_for_serious_output

    def remember_memory_write(data, options, *, return_selected_profile=False):
        reference = original_put(data, options, return_selected_profile=return_selected_profile)
        if options.kind == "scientist.memory_authority_record":
            physically_written.append(reference)
        return reference

    def hold_after_worker_check(budget, operation, *, execution_state="not_admitted"):
        original_check(budget, operation, execution_state=execution_state)
        if (
            operation == "workflow_memory_authority"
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

    monkeypatch.setattr(ctx.store, "put_bytes", remember_memory_write)
    monkeypatch.setattr(CheckpointPublicationBudget, "require_active", hold_after_worker_check)
    monkeypatch.setattr(
        async_executor, "_ensure_memory_authority_for_serious_output", observe_worker_return
    )
    runner = LocalWorkflowRunner(max_parallelism=1)
    task = asyncio.create_task(runner.execute_workflow(workflow, initial, ctx, registry))
    try:
        assert await asyncio.to_thread(checked.wait, 5)
        (ref,) = physically_written
        assert ref.manifest_profile_sha256 and ctx.store.verify(ref).ok
        assert ctx.run.trace_path is not None
        before = ctx.run.trace_path.read_bytes()
        task.cancel()
        release.set()
        # Observe the worker's return before the owner resumes cancellation cleanup.
        assert worker_finished.wait(5)
        after_worker = ctx.run.trace_path.read_bytes()
        with pytest.raises(
            asyncio.CancelledError,
            match="execution_state=unknown; publication_operation=workflow_memory_authority",
        ):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert after_worker == before
    assert not {"MEMORY_AUTHORITY_RECORDED", "NODE_STARTED", "RUN_FINALIZED"}.intersection(
        event.event for event in _memory_trace(ctx.run)
    )
    assert "memory_authority_record" not in initial.params


@pytest.mark.asyncio
async def test_async_executor_memory_event_deadline_expires_after_worker_before_admission(
    monkeypatch, scoped_memory_workflow
):
    ctx, registry, workflow, initial = scoped_memory_workflow
    trace_path = ctx.run.trace_path
    assert trace_path is not None
    before = trace_path.read_bytes()
    original_worker_wait = async_executor._run_checkpoint_blocking

    async def hold_prepared_authority(*args, publication_budget, operation, **kwargs):
        result = await original_worker_wait(
            *args, publication_budget=publication_budget, operation=operation, **kwargs
        )
        if operation == "workflow_memory_authority":
            _, authority_to_record = result
            assert authority_to_record is not None
            reference = authority_to_record.authority_ref
            assert reference.manifest_profile_sha256 and ctx.store.verify(reference).ok
            remaining = publication_budget.remaining_seconds(operation)
            assert remaining is not None and remaining > 0
            await asyncio.sleep(remaining + 0.025)
        return result

    monkeypatch.setattr(async_executor, "_run_checkpoint_blocking", hold_prepared_authority)
    runner = LocalWorkflowRunner(
        max_parallelism=1, workflow_deadline_at=datetime.now(UTC) + timedelta(seconds=2)
    )
    with pytest.raises(WorkflowTimeoutError) as stopped:
        await runner.execute_workflow(workflow, initial, ctx, registry)
    assert stopped.value.details["execution_state"] == "not_admitted"
    assert stopped.value.details["publication_operation"] == "workflow_memory_authority_event"
    assert trace_path.read_bytes() == before
    assert "memory_authority_record" not in initial.params


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "deadline"])
async def test_async_executor_stopping_after_memory_event_retains_exact_owned_record(
    tmp_path, monkeypatch, scoped_memory_workflow, stop
):
    ctx, registry, workflow, initial = scoped_memory_workflow
    original_emit = ctx.run.trace.emit
    deadline = datetime.now(UTC) + timedelta(seconds=2) if stop == "deadline" else None

    def stop_after_owned_event(record):
        original_emit(record)
        if record.event == "MEMORY_AUTHORITY_RECORDED":
            assert asyncio.current_task() is task
            if deadline is None:
                task.cancel()
            else:
                remaining = (deadline - datetime.now(UTC)).total_seconds()
                assert remaining > 0
                sleep(remaining + 0.025)

    monkeypatch.setattr(ctx.run.trace, "emit", stop_after_owned_event)
    runner = LocalWorkflowRunner(max_parallelism=1, workflow_deadline_at=deadline)
    task = asyncio.create_task(runner.execute_workflow(workflow, initial, ctx, registry))
    if deadline is None:
        with pytest.raises(
            asyncio.CancelledError,
            match="execution_state=unknown; publication_operation=workflow_memory_authority_event",
        ):
            await task
    else:
        with pytest.raises(WorkflowTimeoutError) as stopped:
            await task
        assert stopped.value.details["execution_state"] == "unknown"
        assert stopped.value.details["publication_operation"] == "workflow_memory_authority_event"
    events = _memory_trace(ctx.run)
    assert not {"NODE_STARTED", "RUN_FINALIZED"}.intersection(event.event for event in events)
    assert "memory_authority_record" not in initial.params

    reopened, record, ref = _reopen_memory_producer(tmp_path, ctx, initial)
    resumed = await LocalWorkflowRunner(max_parallelism=1).execute_workflow(
        workflow, initial, reopened, registry
    )
    assert resumed.report.status == "ok"
    assert resumed.state.params["memory_authority_record"] == record.to_trace_dict()
    assert ArtifactRef.model_validate(resumed.state.params["memory_authority_record_ref"]) == ref
    resumed_events = [event.event for event in _memory_trace(reopened.run)]
    assert resumed_events.count("MEMORY_AUTHORITY_RECORDED") == 1
    assert resumed_events.count("NODE_STARTED") == resumed_events.count("RUN_FINALIZED") == 1
    assert resumed_events.index("MEMORY_AUTHORITY_RECORDED") < resumed_events.index("NODE_STARTED")


def test_executor_unknown_node(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    workflow = WorkflowSpec(
        workflow_id="unknown_node",
        nodes=[
            NodeInvocation(
                alias="missing",
                node_id=ComponentId.parse("scientist.node_missing@1.0.0"),
            )
        ],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    executor = WorkflowExecutor(ctx, registry)
    with pytest.raises(UnknownNodeError):
        executor.execute(workflow, state)


def test_executor_cycle_detected(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    workflow = WorkflowSpec(
        workflow_id="cycle",
        nodes=[
            NodeInvocation(
                alias="a",
                node_id=ComponentId.parse("scientist.node_noop@1.0.0"),
                depends_on=["b"],
            ),
            NodeInvocation(
                alias="b",
                node_id=ComponentId.parse("scientist.node_noop@1.0.0"),
                depends_on=["a"],
            ),
        ],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    executor = WorkflowExecutor(ctx, registry)
    with pytest.raises(CycleDetectedError):
        executor.execute(workflow, state)


def test_skip_propagation_continue_policy(tmp_path):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    registry.register(AlwaysFailNode())

    workflow = WorkflowSpec(
        workflow_id="continue",
        error_policy="continue",
        nodes=[
            NodeInvocation(
                alias="fail",
                node_id=ComponentId.parse("scientist.node_fail@1.0.0"),
            ),
            NodeInvocation(
                alias="downstream",
                node_id=ComponentId.parse("scientist.node_noop@1.0.0"),
                depends_on=["fail"],
            ),
        ],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    executor = WorkflowExecutor(ctx, registry)
    result = executor.execute(workflow, state)

    statuses = {rec.alias: rec.status for rec in result.report.nodes}
    assert statuses["fail"] == "fail"
    assert statuses["downstream"] == "skip"
    downstream = next(rec for rec in result.report.nodes if rec.alias == "downstream")
    assert downstream.skip_reason == "upstream_failed"

    assert result.run_ref is not None
    finalized = json.loads(store.get_bytes(result.run_ref.artifact_id))
    assert finalized["errors"] == [{"node": "fail", "code": "node.fail", "message": "boom"}]


def test_executor_persists_typed_skip_blocker_for_skipped_analytic_node(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    registry.register(AlwaysSkipAnalyticNode())

    workflow = WorkflowSpec(
        workflow_id="skip_blocker_report",
        nodes=[
            NodeInvocation(
                alias="run_causal_queries",
                node_id=ComponentId.parse("scientist.node_run_causal_queries_test@1.0.0"),
            ),
        ],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    executor = WorkflowExecutor(ctx, registry)
    result = executor.execute(workflow, state)

    record = result.report.nodes[0]

    assert record.status == "skip"
    assert record.skip_blocker is not None
    payload = record.skip_blocker.model_dump(mode="json")
    assert set(SKIP_BLOCKER_REQUIRED_FIELDS) <= set(payload)
    assert payload["reason"] == "missing_causal_query"
    assert payload["missing_input"] == "params.causal_query"
    assert payload["scorecard_blocking_policy"] == "blocks_scorecard_pass"


def test_executor_branch_state_isolates_declared_nested_writes(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    registry.register(MutatesNestedDeclaredWriteNode())

    workflow = WorkflowSpec(
        workflow_id="branch_state",
        nodes=[
            NodeInvocation(
                alias="mutate",
                node_id=ComponentId.parse("scientist.node_mutate_nested@1.0.0"),
            )
        ],
    )
    state = ExperimentState(
        run_id="R_test",
        inputs={"registry_bundle_ref": bundle.bundle_ref},
        params={"nested": {"items": ["base"]}},
    )

    executor = WorkflowExecutor(ctx, registry)
    result = executor.execute(workflow, state)

    assert result.state.params["nested"]["items"] == ["base", "node"]
    assert state.params["nested"]["items"] == ["base"]


def test_executor_decodes_typed_node_result_without_discarding_output_contract(
    tmp_path, monkeypatch
):
    from polisyos.scientist.orchestration.engine import executor
    from polisyos.scientist.orchestration.engine.protocol import OutputAwareNodeOutcome

    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    issued = []
    consumed = []
    decode = executor.decode_node_outcome

    class Producer(CacheableSuccessNode):
        def execute(self, ctx, state):
            outcome = OutputAwareNodeOutcome(status="ok", state=state, output_dispositions=())
            issued.append(outcome)
            return outcome

    def observe(value):
        result = decode(value)
        consumed.append(result)
        return result

    node = Producer()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="preserve_output_contract",
        nodes=[NodeInvocation(alias="producer", node_id=node.spec.metadata.component_id)],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    monkeypatch.setattr(executor, "decode_node_outcome", observe)
    result = WorkflowExecutor(ctx, registry).execute(workflow, state)
    assert result.report.status == "ok"
    assert len(issued) == len(consumed) == 1
    assert consumed[0] is issued[0]
    assert type(consumed[0]) is OutputAwareNodeOutcome
    assert consumed[0].outcome_schema_version == "polisyos.scientist.output_aware_node_outcome.v1"


def test_executor_logs_cache_write_bypass_as_node_event(tmp_path, monkeypatch, caplog):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    registry.register(CacheableSuccessNode())

    workflow = WorkflowSpec(
        workflow_id="cache_bypass_warning",
        nodes=[
            NodeInvocation(
                alias="cacheable",
                node_id=ComponentId.parse("scientist.node_cacheable_success@1.0.0"),
            )
        ],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})

    def _raise_put(self, key, node_id, outcome):
        raise OSError("cache store unavailable")

    monkeypatch.setattr(
        "polisyos.scientist.orchestration.engine.idempotency.NodeResultCache.put",
        _raise_put,
    )

    executor = WorkflowExecutor(ctx, registry)
    with caplog.at_level(logging.WARNING, logger="test"):
        result = executor.execute(workflow, state)

    assert result.report.status == "ok"
    assert any(
        "Node result cache write bypassed" in record.getMessage() for record in caplog.records
    )


def test_executor_logs_provenance_recording_degraded_as_node_event(tmp_path, caplog):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    registry.register(CacheableSuccessNode())

    workflow = WorkflowSpec(
        workflow_id="provenance_warning",
        nodes=[
            NodeInvocation(
                alias="cacheable",
                node_id=ComponentId.parse("scientist.node_cacheable_success@1.0.0"),
            )
        ],
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})

    executor = WorkflowExecutor(ctx, registry, provenance_dag=FailingProvenanceDag())
    with caplog.at_level(logging.WARNING, logger="test"):
        result = executor.execute(workflow, state)

    assert result.report.status == "ok"
    assert any(
        "Node provenance recording degraded" in record.getMessage() for record in caplog.records
    )


def test_executor_reports_bind_failure_as_typed_node_error(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    node = BindFailNode()
    registry.register(node)

    workflow = WorkflowSpec(
        workflow_id="bind_failure",
        nodes=[
            NodeInvocation(
                alias="bind_fail",
                node_id=ComponentId.parse("scientist.node_bind_fail@1.0.0"),
                params={"country": "UA"},
            )
        ],
        error_policy="continue",
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})

    executor = WorkflowExecutor(ctx, registry)
    result = executor.execute(workflow, state)

    assert result.report.status == "fail"
    record = result.report.nodes[0]
    assert record.status == "fail"
    assert record.error is not None
    assert record.error.code == "node.bind_failed"
    assert record.error.details["type"] == "RuntimeError"
    assert state.params == {}


def test_executor_reports_lookup_runtime_failure_as_typed_node_error(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path)
    registry.register(ExecuteLookupFailNode())

    workflow = WorkflowSpec(
        workflow_id="execute_lookup_failure",
        nodes=[
            NodeInvocation(
                alias="lookup_fail",
                node_id=ComponentId.parse("scientist.node_execute_lookup_fail@1.0.0"),
            )
        ],
        error_policy="continue",
    )
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})

    executor = WorkflowExecutor(ctx, registry)
    result = executor.execute(workflow, state)

    assert result.report.status == "fail"
    record = result.report.nodes[0]
    assert record.status == "fail"
    assert record.error is not None
    assert record.error.code == "node.exception"
    assert record.error.details["type"] == "KeyError"
    assert result.state.params == {}


def test_executor_publishes_only_verified_selected_node_output_views(tmp_path):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path, return_selected_profile=True)
    node = SelectedArtifactOutputNode(payload={"outcome": "selected"})
    registry.register(node)
    state = ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref})
    workflow = WorkflowSpec(
        workflow_id="selected_output_publish",
        nodes=[NodeInvocation(alias="produce", node_id=node.spec.metadata.component_id)],
    )

    result = WorkflowExecutor(ctx, registry).execute(workflow, state)

    assert result.report.status == "ok"
    produced_ref = result.report.nodes[0].artifacts[0]
    assert produced_ref.manifest_profile_sha256 is not None
    assert store.verify(produced_ref).ok
    output_identities = [artifact_ref_identity_key(ref) for ref in ctx.run.run_manifest.outputs]
    assert output_identities.count(artifact_ref_identity_key(produced_ref)) == 1


def test_executor_refuses_nonexistent_and_wrong_selected_profile_outputs(tmp_path):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path, return_selected_profile=True)
    options_v1 = PutOptions(
        kind="test.selected_output",
        media_type="application/json",
        schema=SchemaInfo(name="test.SelectedOutput", version="1.0"),
    )
    options_v2 = PutOptions(
        kind="test.selected_output",
        media_type="application/json",
        schema=SchemaInfo(name="test.SelectedOutput", version="2.0"),
    )
    payload = {"same_blob": True}
    selected_ref = store.put_json(payload, options_v1, return_selected_profile=True)
    wrong_profile_ref = store.put_json(payload, options_v2, return_selected_profile=True)
    assert selected_ref.artifact_id == wrong_profile_ref.artifact_id
    assert selected_ref.manifest_profile_sha256 != wrong_profile_ref.manifest_profile_sha256

    profile_node = SelectedArtifactOutputNode(
        node_name="wrong_profile",
        declared_refs=[wrong_profile_ref],
        selected_refs={"selected_output": selected_ref},
    )
    registry.register(profile_node)
    workflow = WorkflowSpec(
        workflow_id="reject_unbound_outputs",
        nodes=[
            NodeInvocation(alias="wrong_profile", node_id=profile_node.spec.metadata.component_id),
        ],
    )

    result = WorkflowExecutor(ctx, registry).execute(
        workflow,
        ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref}),
    )

    assert result.report.status == "ok"
    output_identities = {artifact_ref_identity_key(ref) for ref in ctx.run.run_manifest.outputs}
    assert artifact_ref_identity_key(selected_ref) not in output_identities
    assert artifact_ref_identity_key(wrong_profile_ref) not in output_identities


def test_executor_rejects_nonexistent_node_output_before_manifest_mapping(tmp_path):
    _, bundle, ctx, registry = _ctx_and_registry(tmp_path, return_selected_profile=True)
    fake_ref = ArtifactRef(
        artifact_id="sha256:" + "ab" * 32,
        kind="test.selected_output",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "cd" * 32,
    )
    node = SelectedArtifactOutputNode(
        node_name="nonexistent_output",
        declared_refs=[fake_ref],
        selected_refs={"nonexistent": fake_ref},
    )
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="reject_nonexistent_node_output",
        nodes=[NodeInvocation(alias="nonexistent", node_id=node.spec.metadata.component_id)],
    )

    result = WorkflowExecutor(ctx, registry).execute(
        workflow,
        ExperimentState(run_id="R_test", inputs={"registry_bundle_ref": bundle.bundle_ref}),
    )

    assert result.report.status == "fail"
    assert result.report.nodes[0].status == "fail"
    assert artifact_ref_identity_key(fake_ref) not in {
        artifact_ref_identity_key(ref) for ref in ctx.run.run_manifest.outputs
    }


def test_executor_publishes_selected_successful_refs_including_replayed_input(tmp_path):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path, return_selected_profile=True)
    preseed_only_ref = store.put_json(
        {"preseed": True},
        PutOptions(kind="test.selected_output", media_type="application/json"),
        return_selected_profile=True,
    )
    replayed_ref = store.put_json(
        {"replayed": True},
        PutOptions(kind="test.selected_output", media_type="application/json"),
        return_selected_profile=True,
    )
    unselected_ref = store.put_json(
        {"unselected": True},
        PutOptions(kind="test.selected_output", media_type="application/json"),
        return_selected_profile=True,
    )
    successful = SelectedArtifactOutputNode(
        node_name="successful_sibling",
        payload={"sibling": "committed"},
    )
    replayed = SelectedArtifactOutputNode(
        node_name="successful_replayed_input",
        declared_refs=[replayed_ref],
        selected_refs={"replayed_output": replayed_ref},
    )
    unselected = SelectedArtifactOutputNode(
        node_name="unselected_intermediate",
        declared_refs=[unselected_ref],
        selected_refs={},
    )
    failed = SelectedArtifactOutputNode(
        node_name="failed_sibling",
        declared_refs=[preseed_only_ref],
        selected_refs={"failed_output": preseed_only_ref},
        status="fail",
    )
    for node in (successful, replayed, unselected, failed):
        registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="successful_output_survives_failed_sibling",
        error_policy="continue",
        nodes=[
            NodeInvocation(alias="successful", node_id=successful.spec.metadata.component_id),
            NodeInvocation(alias="replayed", node_id=replayed.spec.metadata.component_id),
            NodeInvocation(alias="unselected", node_id=unselected.spec.metadata.component_id),
            NodeInvocation(alias="failed", node_id=failed.spec.metadata.component_id),
        ],
    )
    initial_state = ExperimentState(
        run_id="R_test",
        inputs={"registry_bundle_ref": bundle.bundle_ref},
        artifacts_index={
            "preseed_only": preseed_only_ref,
            "replayed_input": replayed_ref,
        },
    )

    result = WorkflowExecutor(ctx, registry).execute(workflow, initial_state)

    assert result.report.status == "fail"
    output_identities = {artifact_ref_identity_key(ref) for ref in ctx.run.run_manifest.outputs}
    selected_ref = result.report.nodes[0].artifacts[0]
    assert artifact_ref_identity_key(selected_ref) in output_identities
    assert artifact_ref_identity_key(replayed_ref) in output_identities
    assert artifact_ref_identity_key(preseed_only_ref) not in output_identities
    assert artifact_ref_identity_key(unselected_ref) not in output_identities


def test_executor_publishes_selected_outputs_from_verified_cache_hit(tmp_path):
    store, bundle, ctx, registry = _ctx_and_registry(tmp_path, return_selected_profile=True)
    node = SelectedArtifactOutputNode(node_name="cached_output")
    registry.register(node)
    state = ExperimentState(
        run_id="R_test",
        inputs={"registry_bundle_ref": bundle.bundle_ref},
        params={"seed": "cache-output"},
    )
    produced_ref = store.put_json(
        {"cached": "producer-output"},
        PutOptions(
            kind="test.selected_output",
            media_type="application/json",
            schema=SchemaInfo(name="test.SelectedOutput", version="1.0"),
        ),
        return_selected_profile=True,
    )
    cached_state = branch_state(state, write_paths=("artifacts_index",)).state
    cached_state.artifacts_index["selected_output"] = produced_ref
    cached_outcome = NodeOutcome(
        status="ok",
        state=cached_state,
        artifacts=[produced_ref],
    )
    cache_key = compute_idempotency_key(node.spec, state, {})
    cache_entry_ref = NodeResultCache(store, run_id=state.run_id).put(
        cache_key,
        node_id=str(node.spec.metadata.component_id),
        outcome=cached_outcome,
    )

    result = WorkflowExecutor(
        ctx,
        registry,
        checkpoint_cache_seed_refs=[cache_entry_ref],
    ).execute(
        WorkflowSpec(
            workflow_id="cache_selected_output",
            nodes=[NodeInvocation(alias="cached", node_id=node.spec.metadata.component_id)],
        ),
        state,
    )

    assert result.report.status == "ok"
    assert node.calls == 0
    output_identities = [artifact_ref_identity_key(ref) for ref in ctx.run.run_manifest.outputs]
    assert output_identities.count(artifact_ref_identity_key(produced_ref)) == 1
