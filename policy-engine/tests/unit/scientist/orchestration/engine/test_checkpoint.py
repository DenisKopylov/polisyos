from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel

import polisyos.scientist.orchestration.engine.checkpoint as checkpoint_module
from polisyos.common.async_tools import run_coro_sync
from polisyos.core.artifacts import ArtifactRef
from polisyos.core.artifacts.async_store import AsyncArtifactStoreAdapter
from polisyos.core.artifacts.backends.config import ArtifactStoreConfig
from polisyos.core.artifacts.manifest import CanonInfo, SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.scientist.orchestration.engine.checkpoint import (
    CHECKPOINT_KIND,
    CHECKPOINT_SCHEMA_VERSION,
    COMPLETED_NODE_STATUS_CONTRACT,
    CASCheckpointHook,
    CheckpointCorruptedError,
    CheckpointError,
    CheckpointHistory,
    CheckpointHistoryEntry,
    CheckpointMetadataConflictError,
    CheckpointPublicationBudget,
    CheckpointResumeRequest,
    CheckpointScopeMismatchError,
    CheckpointStatusNotEstablishedError,
    RunLockError,
    _state_value_artifacts_available,
    acquire_run_lock,
    compute_workflow_fingerprint,
    create_checkpoint,
    create_checkpoint_async,
    load_checkpoint,
    load_checkpoint_head,
    load_checkpoint_history,
    materialize_checkpoint_state,
    resolve_latest_checkpoint,
    restore_checkpoint_hook_from_runtime_metadata,
    resume_from_checkpoint,
    serialize_checkpoint_hook_runtime_metadata,
    update_checkpoint_head,
    write_checkpoint_history,
)
from polisyos.scientist.orchestration.engine.protocol import (
    InputAwareNodeSpec,
    NodeInputCondition,
    NodeInputRule,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import (
    NodeCondition,
    NodeInvocation,
    WorkflowSpec,
)

if TYPE_CHECKING:
    from pathlib import Path


def _workflow(node_id: str = "scientist.node_noop@1.0.0") -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="wf_checkpoint",
        required_binds=["run_id"],
        nodes=[NodeInvocation(alias="start", node_id=node_id)],
    )


@pytest.mark.parametrize(
    ("producer_is_residual", "producer_is_conditional", "consumer_depends", "expected"),
    [
        (True, False, True, ()),
        (True, True, True, ("params.source",)),
        (True, False, False, ("params.source",)),
        (False, False, True, ("params.source",)),
    ],
    ids=["unconditional-ancestor", "conditional-ancestor", "unrelated-writer", "removed-output"],
)
def test_resume_input_preflight_requires_a_real_residual_ancestor_writer(
    tmp_path: Path,
    producer_is_residual: bool,
    producer_is_conditional: bool,
    consumer_depends: bool,
    expected: tuple[str, ...],
) -> None:
    """A declared residual ancestor may supply a future input, but no other writer can."""
    producer_id = ComponentId.parse("scientist.checkpoint_input_producer@1.0.0")
    consumer_id = ComponentId.parse("scientist.checkpoint_input_consumer@1.0.0")

    def metadata(component_id: ComponentId, name: str) -> ComponentMetadata:
        return ComponentMetadata(
            component_id=component_id,
            kind=ComponentKind.SCIENTIST_NODE,
            abi_targets={"world_abi": "1.x"},
            display_name=name,
            description=f"{name} checkpoint input test",
            tags=["test"],
            capabilities=Capability.SCIENTIST_NODE,
        )

    producer_spec = InputAwareNodeSpec(
        metadata=metadata(producer_id, "Input producer"),
        state_writes=["params.source"],
        input_rules=(),
    )
    consumer_spec = InputAwareNodeSpec(
        metadata=metadata(consumer_id, "Input consumer"),
        state_reads=["params.source"],
        input_rules=(NodeInputRule(path="params.source"),),
    )
    producer = NodeInvocation(
        alias="produce",
        node_id=producer_id,
        condition=(NodeCondition(expr="params.emit == true") if producer_is_conditional else None),
    )
    consumer = NodeInvocation(
        alias="consume",
        node_id=consumer_id,
        depends_on=["produce"] if consumer_depends else [],
    )
    workflow = WorkflowSpec(
        workflow_id="wf_checkpoint_input_contract",
        required_binds=["run_id"],
        nodes=[producer, consumer],
    )
    remaining = [producer, consumer] if producer_is_residual else [consumer]

    class Registry:
        def get(self, node_id: ComponentId) -> Any:
            from types import SimpleNamespace

            specs = {str(producer_id): producer_spec, str(consumer_id): consumer_spec}
            return SimpleNamespace(spec=specs[str(node_id)])

    missing = checkpoint_module._missing_completed_state_paths(
        workflow,
        workflow.model_copy(update={"nodes": remaining}),
        completed_nodes=[] if producer_is_residual else ["produce"],
        state=ExperimentState(run_id="R_checkpoint_input_contract"),
        registry=Registry(),  # type: ignore[arg-type]
        store=FileSystemCAS(tmp_path),
        strict=True,
    )
    assert missing == expected


def test_resume_requires_foundry_receipts_only_for_the_selected_branch(tmp_path: Path) -> None:
    """A completed binder may omit unselected branches; a selected D2 branch is strict."""
    from polisyos.scientist.nodes.builtins.data.bind_foundry_inputs import BindFoundryInputsNode
    from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import (
        RunCausalEvaluationNode,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF,
        INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF,
    )

    store = FileSystemCAS(tmp_path)
    binder = BindFoundryInputsNode()
    consumer = RunCausalEvaluationNode()
    bind_invocation = NodeInvocation(
        alias="bind_foundry_inputs", node_id=binder.spec.metadata.component_id
    )
    causal_invocation = NodeInvocation(
        alias="run_causal_evaluation",
        node_id=consumer.spec.metadata.component_id,
        depends_on=[bind_invocation.alias],
    )
    workflow = WorkflowSpec(
        workflow_id="wf_checkpoint_conditional_foundry_inputs",
        required_binds=["run_id"],
        nodes=[bind_invocation, causal_invocation],
    )

    class Registry:
        def get(self, node_id: ComponentId) -> Any:
            by_id = {
                str(binder.spec.metadata.component_id): binder,
                str(consumer.spec.metadata.component_id): consumer,
            }
            return by_id[str(node_id)]

    def artifact(kind: str) -> ArtifactRef:
        return store.put_json(
            {"kind": kind},
            PutOptions(kind=f"test.{kind}", media_type="application/json"),
            return_selected_profile=True,
        )

    receipt_ref = artifact("intake_receipt")
    bundle_ref = artifact("method_bundle")
    contract_ref = artifact("selected_contract")
    selected_params = {
        "ukraine_foundry_method_selection": {
            "contract_key": "d2_panel_observational",
            "method_fqn": "foundry.methods.causal.panel.StandardDifferenceInDifferences",
        }
    }

    def preflight(state: ExperimentState) -> tuple[str, ...]:
        return checkpoint_module._missing_completed_state_paths(
            workflow,
            workflow.model_copy(update={"nodes": [causal_invocation]}),
            completed_nodes=[bind_invocation.alias],
            state=state,
            registry=Registry(),  # type: ignore[arg-type]
            store=store,
            strict=True,
        )

    # No selected Ukraine branch: static binder state_writes do not turn possible outputs into
    # obligations, even though the causal node declares those paths as reads.
    assert preflight(ExperimentState(run_id="R_unselected_foundry")) == ()
    assert (
        preflight(
            ExperimentState(
                run_id="R_intake_without_method_selection",
                artifacts_index={"ukraine_foundry_intake_receipt_ref": receipt_ref},
                inputs={INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: bundle_ref},
            )
        )
        == ()
    )

    complete = ExperimentState(
        run_id="R_selected_d2_foundry",
        params=selected_params,
        artifacts_index={"ukraine_foundry_intake_receipt_ref": receipt_ref},
        inputs={
            INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: bundle_ref,
            INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: contract_ref,
        },
        observational_data_ref=contract_ref,
        causal_method_fqn=selected_params["ukraine_foundry_method_selection"]["method_fqn"],
    )
    assert preflight(complete) == ()

    for path in (
        f"inputs.{INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF}",
        f"inputs.{INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF}",
        "artifacts_index.ukraine_foundry_intake_receipt_ref",
        "observational_data_ref",
        "causal_method_fqn",
    ):
        incomplete = complete.model_copy(deep=True)
        if path.startswith("inputs."):
            incomplete.inputs.pop(path.removeprefix("inputs."))
        elif path.startswith("artifacts_index."):
            incomplete.artifacts_index.pop(path.removeprefix("artifacts_index."))
        elif path == "observational_data_ref":
            incomplete.observational_data_ref = None
        else:
            incomplete.causal_method_fqn = None
        assert preflight(incomplete) == (path,)


@pytest.mark.parametrize(
    ("selector", "expected"),
    [(True, ()), (1, ("inputs.selected",))],
    ids=["bool-is-not-integer-one", "integer-one-matches"],
)
def test_resume_conditional_equals_requires_exact_json_scalar_type(
    tmp_path: Path,
    selector: bool | int,
    expected: tuple[str, ...],
) -> None:
    node_id = ComponentId.parse("scientist.checkpoint_conditional_equals@1.0.0")
    metadata = ComponentMetadata(
        component_id=node_id,
        kind=ComponentKind.SCIENTIST_NODE,
        abi_targets={"world_abi": "1.x"},
        display_name="Conditional equality input",
        description="Checkpoint equality preserves JSON scalar types",
        tags=["test"],
        capabilities=Capability.SCIENTIST_NODE,
    )
    spec = InputAwareNodeSpec(
        metadata=metadata,
        state_reads=["params.selection", "inputs.selected"],
        input_rules=(
            NodeInputRule(path="params.selection", availability="optional", allow_null=True),
            NodeInputRule(
                path="inputs.selected",
                availability="optional",
                allow_null=True,
                required_when=(
                    NodeInputCondition(
                        path="params.selection",
                        operator="equals",
                        value=1,
                    ),
                ),
            ),
        ),
    )
    invocation = NodeInvocation(alias="consume", node_id=node_id)
    workflow = WorkflowSpec(
        workflow_id="wf_checkpoint_conditional_equals",
        required_binds=["run_id"],
        nodes=[invocation],
    )

    class Registry:
        def get(self, requested: ComponentId) -> Any:
            assert requested == node_id
            return type("Node", (), {"spec": spec})()

    missing = checkpoint_module._missing_completed_state_paths(
        workflow,
        workflow,
        completed_nodes=[],
        state=ExperimentState(
            run_id="R_checkpoint_conditional_equals",
            params={"selection": selector},
        ),
        registry=Registry(),  # type: ignore[arg-type]
        store=FileSystemCAS(tmp_path),
        strict=True,
    )
    assert missing == expected


def test_required_model_value_verifies_nested_selected_artifact(tmp_path: Path) -> None:
    class Payload(BaseModel):
        nested: ArtifactRef

        @property
        def must_not_be_evaluated(self) -> str:
            raise AssertionError("properties are not declared state")

    store = FileSystemCAS(tmp_path)
    ref = store.put_json(
        {"value": 1},
        PutOptions(kind="test.payload", media_type="application/json"),
        return_selected_profile=True,
    )
    assert _state_value_artifacts_available(Payload(nested=ref), store)
    missing = ref.model_copy(update={"artifact_id": "sha256:" + "f" * 64})
    assert not _state_value_artifacts_available(Payload(nested=missing), store)


def test_compute_workflow_fingerprint_changes_on_spec_change() -> None:
    w_a = _workflow("scientist.node_noop@1.0.0")
    w_b = _workflow("scientist.node_noop@1.0.1")

    fp_a = compute_workflow_fingerprint(w_a)
    fp_b = compute_workflow_fingerprint(w_b)

    assert len(fp_a) == 64
    assert len(fp_b) == 64
    assert fp_a != fp_b


def test_checkpoint_head_roundtrip(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    state = ExperimentState(run_id="R_head")
    created = create_checkpoint(
        store,
        run_id=state.run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_noop@1.0.0",
        completed_nodes=["start"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="a" * 64,
        fsm_phase="INTAKE",
        cache_entry_refs=[],
    )

    run_dir = tmp_path / "runs" / "R_head"
    update_checkpoint_head(
        run_dir,
        run_id="R_head",
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )

    head = load_checkpoint_head(run_dir)
    assert head is not None
    assert head.run_id == "R_head"
    assert head.sequence_number == 0
    assert head.checkpoint_ref.artifact_id == created.checkpoint_ref.artifact_id


def test_create_checkpoint_async_repeated_soak_smoke(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    async_store = AsyncArtifactStoreAdapter(store)
    state = ExperimentState(run_id="R_async_checkpoint", params={"phase": "INTAKE"})

    async def _exercise() -> list[str]:
        refs: list[str] = []
        previous_ref = None
        previous_state = None
        previous_chain_depth = 0
        for sequence in range(24):
            created = await create_checkpoint_async(
                async_store,
                run_id=state.run_id,
                state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
                sequence_number=sequence,
                completed_node_alias=f"step_{sequence}",
                completed_node_id=f"scientist.node_step_{sequence}@1.0.0",
                completed_nodes=[f"step_{index}" for index in range(sequence + 1)],
                workflow_id="wf_checkpoint",
                workflow_fingerprint="a" * 64,
                fsm_phase="INTAKE",
                cache_entry_refs=[],
                previous_state=previous_state,
                previous_checkpoint_ref=previous_ref,
                previous_chain_depth=previous_chain_depth,
            )
            refs.append(str(created.checkpoint_ref.artifact_id))
            previous_ref = created.checkpoint_ref
            previous_state = state.model_dump(mode="python", by_alias=True, exclude_none=False)
            previous_chain_depth = created.chain_depth
        return refs

    refs = run_coro_sync(_exercise())
    assert len(refs) == 24
    assert len(set(refs)) == 24


@pytest.mark.parametrize("use_async_producer", [False, True])
def test_checkpoint_producers_reject_caller_asserted_scope(
    tmp_path: Path,
    use_async_producer: bool,
) -> None:
    store = FileSystemCAS(tmp_path)
    state = ExperimentState(run_id="R_scope_intake")
    kwargs = {
        "run_id": state.run_id,
        "state": state.model_dump(mode="python", by_alias=True, exclude_none=False),
        "sequence_number": 0,
        "completed_node_alias": "start",
        "completed_node_id": "scientist.node_noop@1.0.0",
        "completed_nodes": ["start"],
        "workflow_id": "wf_checkpoint",
        "workflow_fingerprint": "a" * 64,
        "fsm_phase": "INTAKE",
        "cache_entry_refs": [],
        "tenant_id": "tenant-b",
        "cell_id": "cell-b",
    }

    def _produce() -> None:
        if use_async_producer:
            run_coro_sync(create_checkpoint_async(AsyncArtifactStoreAdapter(store), **kwargs))
        else:
            create_checkpoint(store, **kwargs)

    with (
        tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"),
        pytest.raises(CheckpointScopeMismatchError, match="scope mismatch"),
    ):
        _produce()


def test_checkpoint_producer_captures_active_scope_when_omitted(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    state = ExperimentState(run_id="R_scope_capture")

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        created = create_checkpoint(
            store,
            run_id=state.run_id,
            state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
            sequence_number=0,
            completed_node_alias="start",
            completed_node_id="scientist.node_noop@1.0.0",
            completed_nodes=["start"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="a" * 64,
            fsm_phase="INTAKE",
            cache_entry_refs=[],
        )

    checkpoint = load_checkpoint(store, created.checkpoint_ref)
    assert checkpoint.metadata.tenant_id == "tenant-a"
    assert checkpoint.metadata.cell_id == "cell-a"


def test_checkpoint_hook_async_repeated_writes_soak_smoke(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_dir = tmp_path / "runs" / "R_hook_async"
    hook = CASCheckpointHook(store=store, run_dir=run_dir)
    state = ExperimentState(run_id="R_hook_async", params={"phase": "EXECUTE", "step": 0})

    async def _exercise() -> list[int]:
        sequence_numbers: list[int] = []
        for index in range(20):
            state.params["step"] = index
            result = await hook.on_node_complete_async(
                state=state,
                alias=f"step_{index}",
                node_id=f"scientist.node_step_{index}@1.0.0",
                completed_nodes=[f"step_{item}" for item in range(index + 1)],
                workflow_id="wf_checkpoint",
                workflow_fingerprint="b" * 64,
                cache_entry_ref=None,
            )
            assert result is not None
            sequence_numbers.append(result.sequence_number)
        return sequence_numbers

    sequence_numbers = run_coro_sync(_exercise())
    assert sequence_numbers == list(range(20))
    head = load_checkpoint_head(run_dir)
    assert head is not None
    assert head.sequence_number == 19


def test_checkpoint_head_invalid_json_raises_typed_error(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "R_head_bad_json"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "checkpoint_head.json").write_text("{not-json", encoding="utf-8")

    with pytest.raises(CheckpointCorruptedError, match="checkpoint head"):
        load_checkpoint_head(run_dir)


def test_checkpoint_history_invalid_json_raises_typed_error(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "R_history_bad_json"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "checkpoint_history.json").write_text("{not-json", encoding="utf-8")

    with pytest.raises(CheckpointCorruptedError, match="checkpoint history"):
        load_checkpoint_history(run_dir)


def test_resolve_latest_checkpoint_success(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    state = ExperimentState(run_id="R_resolve", params={"phase": "EXECUTE"})
    created = create_checkpoint(
        store,
        run_id=state.run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=2,
        completed_node_alias="compile",
        completed_node_id="scientist.node_compile_foundry@1.0.0",
        completed_nodes=["start", "compile"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="b" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )

    run_dir = tmp_path / "runs" / "R_resolve"
    update_checkpoint_head(
        run_dir,
        run_id="R_resolve",
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=2,
        node_alias="compile",
        writer_pid=111,
        writer_hostname="localhost",
    )

    head, checkpoint = resolve_latest_checkpoint(store, "R_resolve") or (None, None)
    assert head is not None
    assert checkpoint is not None
    assert head.sequence_number == 2
    assert checkpoint.metadata.completed_nodes == ["start", "compile"]


def test_resolve_latest_checkpoint_repairs_history_when_head_is_newer(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_reconcile_history"

    state_v0 = ExperimentState(run_id=run_id, params={"phase": "PLAN"})
    created_v0 = create_checkpoint(
        store,
        run_id=run_id,
        state=state_v0.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_noop@1.0.0",
        completed_nodes=["start"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="c" * 64,
        fsm_phase="PLAN",
        cache_entry_refs=[],
    )
    state_v1 = ExperimentState(run_id=run_id, params={"phase": "EXECUTE", "step2": 1})
    created_v1 = create_checkpoint(
        store,
        run_id=run_id,
        state=state_v1.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=1,
        completed_node_alias="step2",
        completed_node_id="scientist.node_step_two@1.0.0",
        completed_nodes=["start", "step2"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="c" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )

    run_dir = tmp_path / "runs" / run_id
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=created_v1.checkpoint_ref,
        sequence_number=1,
        node_alias="step2",
        writer_pid=321,
        writer_hostname="localhost",
    )
    write_checkpoint_history(
        run_dir,
        CheckpointHistory(
            entries=[
                CheckpointHistoryEntry(
                    run_id=run_id,
                    checkpoint_ref=created_v0.checkpoint_ref,
                    sequence_number=0,
                    node_alias="start",
                    writer_pid=123,
                    writer_hostname="localhost",
                    updated_at=load_checkpoint_head(run_dir).updated_at,
                )
            ]
        ),
    )

    resolved = resolve_latest_checkpoint(store, run_id)

    assert resolved is not None
    head, checkpoint = resolved
    assert head.sequence_number == 1
    assert checkpoint.metadata.sequence_number == 1
    repaired_history = load_checkpoint_history(run_dir)
    assert repaired_history is not None
    assert max(entry.sequence_number for entry in repaired_history.entries) == 1
    assert any(
        str(entry.checkpoint_ref.artifact_id) == str(created_v1.checkpoint_ref.artifact_id)
        for entry in repaired_history.entries
    )


def test_resolve_latest_checkpoint_rejects_head_history_conflict(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_head_history_conflict"
    state = ExperimentState(run_id=run_id, params={"phase": "EXECUTE"})
    checkpoint_a = create_checkpoint(
        store,
        run_id=run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="step_a",
        completed_node_id="scientist.node_step_a@1.0.0",
        completed_nodes=["step_a"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="d" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    checkpoint_b = create_checkpoint(
        store,
        run_id=run_id,
        state=ExperimentState(
            run_id=run_id,
            params={"phase": "EXECUTE", "branch": "b"},
        ).model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="step_b",
        completed_node_id="scientist.node_step_b@1.0.0",
        completed_nodes=["step_b"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="d" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )

    run_dir = tmp_path / "runs" / run_id
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=checkpoint_a.checkpoint_ref,
        sequence_number=0,
        node_alias="step_a",
        writer_pid=111,
        writer_hostname="localhost",
    )
    head = load_checkpoint_head(run_dir)
    assert head is not None
    write_checkpoint_history(
        run_dir,
        CheckpointHistory(
            entries=[
                CheckpointHistoryEntry(
                    run_id=run_id,
                    checkpoint_ref=checkpoint_b.checkpoint_ref,
                    sequence_number=0,
                    node_alias="step_b",
                    writer_pid=222,
                    writer_hostname="localhost",
                    updated_at=head.updated_at,
                )
            ]
        ),
    )

    with pytest.raises(CheckpointMetadataConflictError, match="head/history"):
        resolve_latest_checkpoint(store, run_id)


def test_resolve_latest_checkpoint_rejects_divergent_latest_history_entries(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_history_divergent_latest"
    checkpoint_a = create_checkpoint(
        store,
        run_id=run_id,
        state=ExperimentState(run_id=run_id, params={"branch": "a"}).model_dump(
            mode="python",
            by_alias=True,
            exclude_none=False,
        ),
        sequence_number=1,
        completed_node_alias="step_a",
        completed_node_id="scientist.node_step_a@1.0.0",
        completed_nodes=["step_a"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="e" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    checkpoint_b = create_checkpoint(
        store,
        run_id=run_id,
        state=ExperimentState(run_id=run_id, params={"branch": "b"}).model_dump(
            mode="python",
            by_alias=True,
            exclude_none=False,
        ),
        sequence_number=1,
        completed_node_alias="step_b",
        completed_node_id="scientist.node_step_b@1.0.0",
        completed_nodes=["step_b"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="e" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )

    run_dir = tmp_path / "runs" / run_id
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=checkpoint_a.checkpoint_ref,
        sequence_number=1,
        node_alias="step_a",
        writer_pid=111,
        writer_hostname="localhost",
    )
    head = load_checkpoint_head(run_dir)
    assert head is not None
    write_checkpoint_history(
        run_dir,
        CheckpointHistory(
            entries=[
                CheckpointHistoryEntry(
                    run_id=run_id,
                    checkpoint_ref=checkpoint_a.checkpoint_ref,
                    sequence_number=1,
                    node_alias="step_a",
                    writer_pid=111,
                    writer_hostname="localhost",
                    updated_at=head.updated_at,
                ),
                CheckpointHistoryEntry(
                    run_id=run_id,
                    checkpoint_ref=checkpoint_b.checkpoint_ref,
                    sequence_number=1,
                    node_alias="step_b",
                    writer_pid=222,
                    writer_hostname="localhost",
                    updated_at=head.updated_at,
                ),
            ]
        ),
    )

    with pytest.raises(
        CheckpointMetadataConflictError,
        match="multiple conflicting latest entries",
    ):
        resolve_latest_checkpoint(store, run_id)


def test_resolve_latest_checkpoint_rejects_head_artifact_metadata_mismatch(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_head_artifact_mismatch"
    created = create_checkpoint(
        store,
        run_id=run_id,
        state=ExperimentState(run_id=run_id, params={"phase": "EXECUTE"}).model_dump(
            mode="python",
            by_alias=True,
            exclude_none=False,
        ),
        sequence_number=0,
        completed_node_alias="step_a",
        completed_node_id="scientist.node_step_a@1.0.0",
        completed_nodes=["step_a"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="f" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )

    run_dir = tmp_path / "runs" / run_id
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="step_b",
        writer_pid=111,
        writer_hostname="localhost",
    )

    with pytest.raises(
        CheckpointCorruptedError,
        match=r"metadata mismatch.*node_alias",
    ):
        resolve_latest_checkpoint(store, run_id)


def test_resolve_latest_checkpoint_detects_corruption(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_dir = tmp_path / "runs" / "R_bad"
    run_dir.mkdir(parents=True, exist_ok=True)

    bogus = store.put_json(
        {"hello": "world"},
        PutOptions(kind="test.payload", media_type="application/json"),
    )
    update_checkpoint_head(
        run_dir,
        run_id="R_bad",
        checkpoint_ref=bogus,
        sequence_number=0,
        node_alias="start",
        writer_pid=999,
        writer_hostname="localhost",
    )

    with pytest.raises(CheckpointCorruptedError):
        resolve_latest_checkpoint(store, "R_bad")


def test_run_lock_conflict(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "R_lock"
    lock_a = acquire_run_lock(run_dir, run_id="R_lock", mode="run")
    try:
        with pytest.raises(RunLockError):
            acquire_run_lock(run_dir, run_id="R_lock", mode="resume")
    finally:
        lock_a.release()


def test_checkpoint_hook_disabled_by_policy(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / "R_off",
        checkpoint_policy="off",
    )
    result = hook.on_node_complete(
        state=ExperimentState(run_id="R_off"),
        alias="start",
        node_id="scientist.node_noop@1.0.0",
        completed_nodes=["start"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="c" * 64,
        cache_entry_ref=None,
    )
    assert result is None


def test_checkpoint_hook_gc_failure_does_not_rollback_commit_bookkeeping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_gc_failure"
    run_dir = tmp_path / "runs" / run_id
    hook = CASCheckpointHook(
        store=store,
        run_dir=run_dir,
        checkpoint_policy="strict",
    )

    def _raise_gc(*args, **kwargs):
        raise OSError("gc unavailable")

    monkeypatch.setattr(
        "polisyos.scientist.orchestration.engine.checkpoint.gc_checkpoints",
        _raise_gc,
    )

    first = hook.on_node_complete(
        state=ExperimentState(run_id=run_id, params={"phase": "PLAN", "step": 1}),
        alias="step1",
        node_id="scientist.node_step_one@1.0.0",
        completed_nodes=["step1"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="e" * 64,
        cache_entry_ref=None,
    )
    second = hook.on_node_complete(
        state=ExperimentState(run_id=run_id, params={"phase": "EXECUTE", "step": 2}),
        alias="step2",
        node_id="scientist.node_step_two@1.0.0",
        completed_nodes=["step1", "step2"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="e" * 64,
        cache_entry_ref=None,
    )

    assert first is not None
    assert second is not None
    assert first.sequence_number == 0
    assert second.sequence_number == 1
    head = load_checkpoint_head(run_dir)
    assert head is not None
    assert head.sequence_number == 1
    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    assert resolved[0].sequence_number == 1


def test_checkpoint_hook_runtime_metadata_roundtrip_preserves_sequence(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_checkpoint_roundtrip"
    run_dir = tmp_path / "runs" / run_id
    selected_ref = store.put_json(
        {"basis": "original"},
        PutOptions(kind="test.checkpoint_input", media_type="application/json"),
        return_selected_profile=True,
    )
    initial_inputs = {"source_result_ref": selected_ref}
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        hook = CASCheckpointHook(
            store=store,
            run_dir=run_dir,
            checkpoint_policy="strict",
            initial_selected_input_refs=initial_inputs,
        )

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        first = hook.on_node_complete(
            state=ExperimentState(
                run_id=run_id,
                inputs=initial_inputs,
                params={"phase": "PLAN", "step": 1},
            ),
            alias="step1",
            node_id="scientist.node_step_one@1.0.0",
            completed_nodes=["step1"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="f" * 64,
            cache_entry_ref=None,
        )
    metadata = serialize_checkpoint_hook_runtime_metadata(hook)

    assert metadata is not None
    assert metadata["tenant_id"] == "tenant-a"
    assert metadata["cell_id"] == "cell-a"
    assert metadata["selected_input_refs"] == {
        key: ref.model_dump(mode="json") for key, ref in initial_inputs.items()
    }
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        restored = restore_checkpoint_hook_from_runtime_metadata(metadata)
    assert restored is not None

    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell-a"):
        with pytest.raises(CheckpointError, match="scope mismatch"):
            restore_checkpoint_hook_from_runtime_metadata(metadata)

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        second = restored.on_node_complete(
            state=ExperimentState(
                run_id=run_id,
                inputs=initial_inputs,
                params={"phase": "EXECUTE", "step": 2},
            ),
            alias="step2",
            node_id="scientist.node_step_two@1.0.0",
            completed_nodes=["step1", "step2"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="f" * 64,
            cache_entry_ref=None,
        )

    assert first is not None
    assert second is not None
    assert first.sequence_number == 0
    assert second.sequence_number == 1
    fresh_store = FileSystemCAS(tmp_path)
    resolved = resolve_latest_checkpoint(fresh_store, run_id)
    assert resolved is not None
    assert resolved[0].sequence_number == 1
    assert resolved[1].metadata.tenant_id == "tenant-a"
    assert resolved[1].metadata.cell_id == "cell-a"
    assert resolved[1].metadata.snapshot_mode == "incremental"
    assert resolved[1].base_checkpoint_ref == first.checkpoint_ref
    assert resolved[1].metadata.selected_input_refs == initial_inputs
    assert resolved[1].metadata.state_input_refs == initial_inputs
    recovered = materialize_checkpoint_state(fresh_store, resolved[0].checkpoint_ref)
    assert recovered["params"] == {"phase": "EXECUTE", "step": 2}


def test_checkpoint_hook_runtime_metadata_serializes_store_config(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    run_dir = tmp_path / "runs" / "R_checkpoint_config"
    hook = CASCheckpointHook(
        store=store,
        store_config=ArtifactStoreConfig(backend="filesystem", root=str(tmp_path / "cas")),
        run_dir=run_dir,
        checkpoint_policy="strict",
    )

    metadata = serialize_checkpoint_hook_runtime_metadata(hook)
    restored = restore_checkpoint_hook_from_runtime_metadata(metadata)

    assert metadata is not None
    assert metadata["store_config"] == {
        "backend": "filesystem",
        "root": str(tmp_path / "cas"),
        "bucket": None,
        "prefix": "polisyos-cas",
        "region": "us-east-1",
        "local_cache_dir": None,
    }
    assert restored is not None
    restored_metadata = restored.export_runtime_metadata()
    assert restored_metadata is not None
    assert restored_metadata["store_config"] == metadata["store_config"]


def test_restore_checkpoint_hook_from_runtime_metadata_rejects_invalid_store_config() -> None:
    restored = restore_checkpoint_hook_from_runtime_metadata(
        {
            "run_dir": "_build/.tmp/polisyos-invalid-checkpoint",
            "store_config": {"backend": 17},
        }
    )

    assert restored is None


def test_checkpoint_hook_async_path_uses_async_artifact_store_adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    hook = CASCheckpointHook(
        store=store,
        run_dir=tmp_path / "runs" / "R_async_hook",
        checkpoint_policy="strict",
    )
    state = ExperimentState(run_id="R_async_hook", params={"phase": "EXECUTE"})
    selected_profile_requests: list[bool] = []
    original_put_json = AsyncArtifactStoreAdapter.put_json

    async def _tracked_put_json(
        self,
        obj,
        opts,
        canon_spec=None,
        *,
        return_selected_profile=False,
    ):
        selected_profile_requests.append(return_selected_profile)
        return await original_put_json(
            self,
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    monkeypatch.setattr(AsyncArtifactStoreAdapter, "put_json", _tracked_put_json)

    result = asyncio.run(
        hook.on_node_complete_async(
            state=state,
            alias="start",
            node_id="scientist.node_noop@1.0.0",
            completed_nodes=["start"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="f" * 64,
            cache_entry_ref=None,
        )
    )

    assert result is not None
    assert selected_profile_requests == [True]
    head = load_checkpoint_head(tmp_path / "runs" / "R_async_hook")
    assert head is not None


def test_resume_allows_valid_state_without_cache_refs(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_resume_missing_cache"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id)
    created = create_checkpoint(
        store,
        run_id=state.run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        completed_node_status_contract=COMPLETED_NODE_STATUS_CONTRACT,
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    update_checkpoint_head(
        tmp_path / "runs" / run_id,
        run_id=run_id,
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )

    resumed = resume_from_checkpoint(store, run_id, workflow=workflow)

    assert resumed.report.status == "ok"
    assert resumed.report.nodes == []
    assert not (tmp_path / "runs" / run_id / "trace.jsonl").exists()


def test_resume_selected_workflow_ref_verifies_profile_and_fingerprint(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_selected_workflow_input"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    workflow.nodes[0] = NodeInvocation.model_validate(
        {**workflow.nodes[0].model_dump(mode="python"), "params": {"weight": 0.25}}
    )
    state = ExperimentState(run_id=run_id)
    created = create_checkpoint(
        store,
        run_id=run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        completed_node_status_contract=COMPLETED_NODE_STATUS_CONTRACT,
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    update_checkpoint_head(
        tmp_path / "runs" / run_id,
        run_id=run_id,
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )
    options = PutOptions(
        kind="scientist.workflow_spec",
        media_type="application/json",
        schema=SchemaInfo(
            name="polisyos.scientist.orchestration.engine.WorkflowSpec", version="1.0"
        ),
    )
    selected = store.put_json(
        workflow.model_dump(mode="python"),
        options,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert selected.manifest_profile_sha256 is not None
    fresh = FileSystemCAS(tmp_path)
    result = resume_from_checkpoint(fresh, run_id, workflow_ref=selected)
    assert result.report.status == "ok" and result.report.nodes == []

    bare = selected.model_copy(update={"manifest_profile_sha256": None})
    wrong_profile = selected.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64})
    with pytest.raises((CheckpointError, ValueError)):
        resume_from_checkpoint(fresh, run_id, workflow_ref=bare)
    with pytest.raises((CheckpointError, ValueError)):
        resume_from_checkpoint(fresh, run_id, workflow_ref=wrong_profile)
    with pytest.raises((CheckpointError, ValueError)):
        resume_from_checkpoint(fresh, run_id, workflow=workflow, workflow_ref=selected)
    changed = workflow.model_copy(update={"workflow_id": "changed_functional_workflow"})
    changed_ref = store.put_json(
        changed.model_dump(mode="python"),
        options,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(CheckpointError, match="fingerprint"):
        resume_from_checkpoint(fresh, run_id, workflow_ref=changed_ref)


def test_resume_request_preserves_legacy_positional_order() -> None:
    workflow = _workflow()
    registry = object()
    request = CheckpointResumeRequest("R_positional", workflow, registry)  # type: ignore[arg-type]
    assert request.workflow is workflow
    assert request.registry is registry
    assert request.workflow_ref is None
    assert request.require_reconciled_attempts is False


@pytest.mark.parametrize("input_case", ["valid", "missing", "corrupt"])
def test_resume_checks_actual_link_consumer_external_inputs_before_dispatch(
    tmp_path: Path, input_case: str
) -> None:
    import logging

    from polisyos.core.artifacts import ArtifactRef, ensure_ir_artifact_store
    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.ir.governance.policy_spec import PolicySpec
    from polisyos.ir.governance.problem_frame import ProblemFrame
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
    from polisyos.scientist.nodes.builtins.compile.link_trinity import LinkTrinityNode
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry

    class StopAfterPrior(BaseException):
        pass

    class StopHook(CASCheckpointHook):
        def on_node_complete(self, **kwargs: Any) -> Any:
            result = super().on_node_complete(**kwargs)
            if kwargs["alias"] == "prior":
                raise StopAfterPrior
            return result

    class Prior:
        spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse("scientist.res01_prior@1.0.0"),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                display_name="Prior",
                description="Successful prior for native resume input test",
                capabilities=Capability.SCIENTIST_NODE,
            ),
            state_reads=[],
            state_writes=["params.prior"],
        )

        def execute(self, _ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            state.params["prior"] = True
            return NodeOutcome(status="ok", state=state)

    class ObservedLink:
        def __init__(self) -> None:
            self.node = LinkTrinityNode(strict=False)
            self.spec = self.node.spec
            self.calls = 0

        def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            self.calls += 1
            return self.node.execute(ctx, state)

    store = FileSystemCAS(tmp_path / "cas")
    bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run_id = f"R_external_required_{input_case}"
    run = RunContext.start(store, bundle, run_id=run_id)
    context = ExecutionContext(store=store, run=run, logger=logging.getLogger("res01.external"))
    trinity = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="link_test", domain="social"),
        policy_spec=PolicySpec(policy_id="link_test"),
        model_spec=ModelSpec(model_id="link_test", data_snapshot_ref="sha256:" + "c" * 64),
    )
    trinity_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity).model_dump(
            mode="python"
        )
    )
    inputs = {"registry_bundle_ref": bundle}
    if input_case != "missing":
        inputs["trinity_bundle_ref"] = trinity_ref
    state = ExperimentState(run_id=run_id, inputs=inputs)
    link = ObservedLink()
    registry = NodeRegistry()
    registry.register(Prior())
    registry.register(link)
    workflow = WorkflowSpec(
        workflow_id="res01_external_required",
        nodes=[
            NodeInvocation(alias="prior", node_id=Prior.spec.metadata.component_id),
            NodeInvocation(
                alias="link", node_id=link.spec.metadata.component_id, depends_on=["prior"]
            ),
        ],
    )
    with pytest.raises(StopAfterPrior):
        WorkflowExecutor(
            context,
            registry,
            checkpoint_hook=StopHook(store=store, run_dir=tmp_path / "cas" / "runs" / run_id),
        ).execute(workflow, state)
    run.suspend_for_resume()
    assert link.calls == 0
    if input_case == "corrupt":
        blob, _manifest = store._paths(trinity_ref.artifact_id)
        blob.write_bytes(b"corrupted external input")
    if input_case == "valid":
        result = resume_from_checkpoint(
            FileSystemCAS(store.root),
            run_id,
            workflow=workflow,
            registry=registry,
            registry_bundle_ref=bundle,
        )
        assert result.report.status == "ok"
        assert link.calls == 1
        assert "link_report_ref" in result.state.reports_index
    else:
        with pytest.raises(CheckpointCorruptedError, match="trinity_bundle_ref"):
            resume_from_checkpoint(
                FileSystemCAS(store.root),
                run_id,
                workflow=workflow,
                registry=registry,
                registry_bundle_ref=bundle,
            )
        assert link.calls == 0


def test_checkpoint_hook_persists_original_execution_budget(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_execution_budget"
    state = ExperimentState(run_id=run_id)
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    budget = CheckpointPublicationBudget(
        deadline_monotonic=None,
        owner_is_current=lambda: True,
        caller_cancelled=lambda: False,
        execution_budget_contract="admitted_workflow_budget_v1",
        execution_deadline_at=deadline,
    )
    hook = CASCheckpointHook(store=store, run_dir=tmp_path / "runs" / run_id)
    run_coro_sync(
        hook.on_node_complete_with_budget_async(
            publication_budget=budget,
            state=state,
            alias="start",
            node_id="scientist.node_noop@1.0.0",
            completed_nodes=["start"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="a" * 64,
            cache_entry_ref=None,
        )
    )
    _, checkpoint = resolve_latest_checkpoint(FileSystemCAS(tmp_path), run_id)
    assert checkpoint.metadata.execution_budget_contract == "admitted_workflow_budget_v1"
    assert checkpoint.metadata.execution_deadline_at == deadline


@pytest.mark.parametrize("async_writer", [False, True], ids=["sync", "async"])
def test_checkpoint_writer_and_resume_preserve_selected_profile(
    tmp_path: Path,
    async_writer: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = f"R_selected_profile_{async_writer}"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id)
    checkpoint_args = {
        "run_id": run_id,
        "state": state.model_dump(mode="python", by_alias=True, exclude_none=False),
        "sequence_number": 0,
        "completed_node_alias": "start",
        "completed_node_id": "scientist.node_cached_counter@1.0.0",
        "completed_nodes": ["start"],
        "completed_node_status_contract": COMPLETED_NODE_STATUS_CONTRACT,
        "workflow_id": workflow.workflow_id,
        "workflow_fingerprint": compute_workflow_fingerprint(workflow),
        "fsm_phase": "EXECUTE",
        "cache_entry_refs": [],
    }

    if async_writer:
        created = run_coro_sync(
            create_checkpoint_async(AsyncArtifactStoreAdapter(store), **checkpoint_args)
        )
    else:
        created = create_checkpoint(store, **checkpoint_args)

    selected_profile = created.checkpoint_ref.manifest_profile_sha256
    assert selected_profile is not None

    owned_refs: list[ArtifactRef] = []
    original_read = checkpoint_module._load_checkpoint_read

    def capture_owned_ref(store_arg: Any, ref_arg: ArtifactRef) -> Any:
        read = original_read(store_arg, ref_arg)
        owned_refs.append(read.artifact_ref)
        return read

    monkeypatch.setattr(checkpoint_module, "_load_checkpoint_read", capture_owned_ref)
    run_dir = tmp_path / "runs" / run_id
    bare_legacy_ref = created.checkpoint_ref.model_copy(update={"manifest_profile_sha256": None})
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=bare_legacy_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )

    resolved = resolve_latest_checkpoint(store, run_id, run_dir=run_dir)
    assert resolved is not None
    resolved_head, checkpoint = resolved
    assert owned_refs
    assert resolved_head.checkpoint_ref is owned_refs[0]
    assert resolved_head.checkpoint_ref.manifest_profile_sha256 == selected_profile
    assert checkpoint.metadata.run_id == run_id
    assert checkpoint.state is not None
    assert load_checkpoint_head(run_dir).checkpoint_ref.manifest_profile_sha256 is None

    resumed = resume_from_checkpoint(store, run_id, workflow=workflow)
    assert resumed.report.status == "ok"
    assert resumed.report.nodes == []


def test_profiled_checkpoint_resume_requires_exact_resource_binding(tmp_path: Path) -> None:
    import logging
    import time

    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.resources import WorkResourceProfile
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry

    class Noop:
        spec = NodeSpec(
            metadata=ComponentMetadata(
                component_id=ComponentId.parse("scientist.resource_checkpoint_noop@1.0.0"),
                kind=ComponentKind.SCIENTIST_NODE,
                abi_targets={"world_abi": "1.x"},
                capabilities=Capability.SCIENTIST_NODE,
                display_name="Resource checkpoint no-op",
                description="Completes a node so the resource binding reaches a real checkpoint.",
                tags=["test"],
            ),
            state_reads=[],
            state_writes=[],
        )

        def execute(self, _ctx: Any, state: ExperimentState) -> NodeOutcome:
            return NodeOutcome(status="ok", state=state)

    store = FileSystemCAS(tmp_path / "cas")
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run_id = "R_profiled_checkpoint_binding"
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    context = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    run_dir = tmp_path / "cas" / "runs" / run_id
    lock = acquire_run_lock(run_dir, run_id=run_id, mode="execute")
    registry_dir = tmp_path / "resource_registry"
    profile = WorkResourceProfile(
        owner="test.scientist.checkpoint",
        work_unit="node",
        memory_bytes_per_unit=1,
        memory_capacity_bytes=1,
        memory_estimate_source="test.measurement",
        capacity_source="test.capacity",
    )
    deadline_ns = time.time_ns() + 120_000_000_000
    workflow = WorkflowSpec(
        workflow_id="checkpoint_resource_binding",
        nodes=[NodeInvocation(alias="start", node_id=Noop.spec.metadata.component_id)],
    )
    node_registry = NodeRegistry()
    node_registry.register(Noop())
    try:
        executor = AsyncWorkflowExecutor(
            context,
            node_registry,
            checkpoint_hook=CASCheckpointHook(
                store=store,
                run_dir=run_dir,
                run_lock_generation=lock.generation,
                unbounded_io=True,
            ),
            max_parallelism=1,
            resource_profile=profile,
            reservation_dir=registry_dir,
            operation_timeout_s=60,
            resource_deadline_ns=deadline_ns,
        )
        result = run_coro_sync(
            executor.execute(
                workflow,
                ExperimentState(
                    run_id=run_id,
                    inputs={"registry_bundle_ref": registry_bundle},
                ),
            ),
            timeout_seconds=60,
        )
        assert result.report.status == "ok"
    finally:
        lock.release()

    resolved = resolve_latest_checkpoint(store, run_id, run_dir=run_dir)
    assert resolved is not None
    _head, checkpoint = resolved
    binding = checkpoint.metadata.resource_execution_binding
    assert binding is not None
    assert binding.registry_identity == str(registry_dir.resolve())
    assert binding.absolute_deadline_ns == deadline_ns

    with pytest.raises(CheckpointError, match="checkpoint_resource_profile_required"):
        resume_from_checkpoint(store, run_id, workflow=workflow)
    with pytest.raises(CheckpointError, match="checkpoint_resource_binding_mismatch"):
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            resource_profile=profile,
            reservation_dir=registry_dir,
            resource_execution_timeout_s=30,
            resource_deadline_ns=deadline_ns + 1,
        )
    with pytest.raises(ValueError, match="resource_absolute_deadline_required"):
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            resource_profile=profile,
            reservation_dir=registry_dir,
            resource_execution_timeout_s=30,
        )
    with pytest.raises(CheckpointError, match="checkpoint_resource_binding_mismatch"):
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            resource_profile=profile,
            reservation_dir=tmp_path / "other_registry",
            resource_execution_timeout_s=30,
            resource_deadline_ns=deadline_ns,
        )
    with pytest.raises(CheckpointError, match="checkpoint_resource_binding_mismatch"):
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            resource_profile=profile.model_copy(update={"memory_capacity_bytes": 2}),
            reservation_dir=registry_dir,
            resource_execution_timeout_s=30,
            resource_deadline_ns=deadline_ns,
        )

    resumed = resume_from_checkpoint(
        store,
        run_id,
        workflow=workflow,
        resource_profile=profile,
        reservation_dir=registry_dir,
        resource_execution_timeout_s=30,
        resource_deadline_ns=deadline_ns,
        require_reconciled_attempts=True,
    )
    assert resumed.report.status == "ok"
    assert resumed.report.nodes == []


def test_legacy_checkpoint_remains_nonprofile_only(tmp_path: Path) -> None:
    import time

    from polisyos.core.resources import WorkResourceProfile

    store = FileSystemCAS(tmp_path)
    run_id = "R_legacy_checkpoint_resource_profile"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id)
    created = create_checkpoint(
        store,
        run_id=run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        completed_node_status_contract=COMPLETED_NODE_STATUS_CONTRACT,
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    update_checkpoint_head(
        tmp_path / "runs" / run_id,
        run_id=run_id,
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )
    profile = WorkResourceProfile(
        owner="test.scientist.checkpoint",
        work_unit="node",
        memory_bytes_per_unit=1,
        memory_capacity_bytes=1,
        memory_estimate_source="test.measurement",
        capacity_source="test.capacity",
    )
    with pytest.raises(CheckpointError, match="checkpoint_resource_binding_not_established"):
        resume_from_checkpoint(
            store,
            run_id,
            workflow=workflow,
            resource_profile=profile,
            reservation_dir=tmp_path / "resource_registry",
            resource_execution_timeout_s=30,
            resource_deadline_ns=time.time_ns() + 120_000_000_000,
        )
    resumed = resume_from_checkpoint(store, run_id, workflow=workflow)
    assert resumed.report.status == "ok"


def test_checkpoint_binds_selected_input_profiles_and_rejects_substitution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.scientist.orchestration.workflows import builder as workflow_builder

    store = FileSystemCAS(tmp_path)
    basis_a = store.put_json(
        {"revision": "a"},
        PutOptions(kind="test.source_revision", media_type="application/json"),
        return_selected_profile=True,
    )
    basis_b = store.put_json(
        {"revision": "b"},
        PutOptions(kind="test.source_revision", media_type="application/json"),
        return_selected_profile=True,
    )
    common_schema = SchemaInfo(name="test.EventStreamResult", version="1.0")
    selected_a = store.put_json(
        {"rows": [{"id": "a"}]},
        ArtifactWriteOptions(
            kind="test.event_stream_result",
            media_type="application/json",
            schema=common_schema,
            inputs=[input_ref_from_artifact_ref(basis_a, role="source_revision")],
        ),
        return_selected_profile=True,
    )
    selected_b = store.put_json(
        {"rows": [{"id": "a"}]},
        ArtifactWriteOptions(
            kind="test.event_stream_result",
            media_type="application/json",
            schema=common_schema,
            inputs=[input_ref_from_artifact_ref(basis_b, role="source_revision")],
        ),
        return_selected_profile=True,
    )
    assert selected_a.artifact_id == selected_b.artifact_id
    assert selected_a.manifest_profile_sha256 != selected_b.manifest_profile_sha256

    run_id = "R_checkpoint_selected_input_profile"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id, inputs={"registry_bundle_ref": selected_a})
    created = create_checkpoint(
        store,
        run_id=run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        completed_node_status_contract=COMPLETED_NODE_STATUS_CONTRACT,
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    checkpoint = load_checkpoint(store, created.checkpoint_ref)
    assert checkpoint.metadata.selected_input_refs == state.inputs
    manifest = store.get_manifest(created.checkpoint_ref)
    assert manifest.inputs == [
        input_ref_from_artifact_ref(
            selected_a,
            role="checkpoint_selected_input:registry_bundle_ref",
        ),
        input_ref_from_artifact_ref(
            selected_a,
            role="checkpoint_state_input:registry_bundle_ref",
        ),
    ]

    tampered = checkpoint.model_copy(
        update={
            "state": {
                **checkpoint.state,
                "inputs": {"registry_bundle_ref": selected_b},
            }
        }
    )
    tampered_ref = store.put_json(
        tampered.model_dump(mode="python", by_alias=True, exclude_none=False),
        checkpoint_module._checkpoint_write_options(tampered),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(CheckpointCorruptedError, match="state input refs mismatch"):
        load_checkpoint(store, tampered_ref)

    run_dir = tmp_path / "runs" / run_id
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )
    execution_context_calls: list[object] = []

    def _unexpected_execution_context(*args: Any, **kwargs: Any) -> Any:
        execution_context_calls.append((args, kwargs))
        raise AssertionError("resume dispatched after selected profile substitution")

    monkeypatch.setattr(
        workflow_builder,
        "build_execution_context",
        _unexpected_execution_context,
    )
    with pytest.raises(CheckpointError, match="registry bundle ref mismatch"):
        resume_from_checkpoint(
            FileSystemCAS(tmp_path),
            run_id,
            workflow=workflow,
            registry_bundle_ref=selected_b,
        )
    assert execution_context_calls == []


def test_checkpoint_hook_preserves_initial_inputs_and_tracks_produced_refs(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    selected_a = store.put_json(
        {"source": "a"},
        PutOptions(kind="test.selected_input", media_type="application/json"),
        return_selected_profile=True,
    )
    selected_b = store.put_json(
        {"source": "b"},
        PutOptions(kind="test.selected_input", media_type="application/json"),
        return_selected_profile=True,
    )
    run_id = "R_checkpoint_input_change"
    run_dir = tmp_path / "runs" / run_id
    hook = CASCheckpointHook(
        store=store,
        run_dir=run_dir,
        initial_selected_input_refs={"source_result_ref": selected_a},
    )
    first = hook.on_node_complete(
        state=ExperimentState(run_id=run_id, inputs={"source_result_ref": selected_a}),
        alias="first",
        node_id="scientist.node_noop@1.0.0",
        completed_nodes=["first"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="c" * 64,
        cache_entry_ref=None,
    )
    second = hook.on_node_complete(
        state=ExperimentState(
            run_id=run_id,
            inputs={
                "source_result_ref": selected_a,
                "derived_result_ref": selected_b,
            },
        ),
        alias="second",
        node_id="scientist.node_noop@1.0.0",
        completed_nodes=["first", "second"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="c" * 64,
        cache_entry_ref=None,
    )
    assert first is not None and second is not None
    resolved = resolve_latest_checkpoint(store, run_id)
    assert resolved is not None
    assert resolved[0].sequence_number == 1
    assert resolved[1].metadata.selected_input_refs == {"source_result_ref": selected_a}
    assert resolved[1].metadata.state_input_refs == {
        "source_result_ref": selected_a,
        "derived_result_ref": selected_b,
    }


def test_checkpoint_hook_canonicalizes_typed_selected_refs_and_rejects_substitution(
    tmp_path: Path,
) -> None:
    from polisyos.core.contracts.fabric import DataSnapshotRef

    store = FileSystemCAS(tmp_path)
    selected_a = store.put_json(
        {"snapshot": "selected"},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
        return_selected_profile=True,
    )
    selected_b = store.put_json(
        {"snapshot": "other"},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
        return_selected_profile=True,
    )
    typed_selected = DataSnapshotRef.model_validate(selected_a.model_dump(mode="python"))
    changed_profile = typed_selected.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "f" * 64}
    )

    for suffix, replacement in (
        ("profile", changed_profile),
        ("artifact", selected_b),
    ):
        run_id = f"R_checkpoint_typed_selection_{suffix}"
        hook = CASCheckpointHook(
            store=store,
            run_dir=tmp_path / "runs" / run_id,
            initial_selected_input_refs={"data_snapshot_ref": typed_selected},
        )
        first = hook.on_node_complete(
            state=ExperimentState(run_id=run_id, inputs={"data_snapshot_ref": selected_a}),
            alias="start",
            node_id="scientist.node_noop@1.0.0",
            completed_nodes=["start"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="d" * 64,
            cache_entry_ref=None,
        )
        assert first is not None
        checkpoint = load_checkpoint(store, first.checkpoint_ref)
        assert checkpoint.metadata.selected_input_refs == {"data_snapshot_ref": selected_a}
        assert (
            checkpoint.metadata.selected_input_refs["data_snapshot_ref"].manifest_profile_sha256
            == selected_a.manifest_profile_sha256
        )

        with pytest.raises(CheckpointError, match="selected input refs conflict"):
            hook.on_node_complete(
                state=ExperimentState(run_id=run_id, inputs={"data_snapshot_ref": replacement}),
                alias="substitution",
                node_id="scientist.node_noop@1.0.0",
                completed_nodes=["start", "substitution"],
                workflow_id="wf_checkpoint",
                workflow_fingerprint="d" * 64,
                cache_entry_ref=None,
            )


def test_resume_accepts_legacy_nested_checkpoint_schema_under_current_manifest(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_legacy_checkpoint_payload_schema"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id)
    created = create_checkpoint(
        store,
        run_id=run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        completed_node_status_contract=COMPLETED_NODE_STATUS_CONTRACT,
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    current = load_checkpoint(store, created.checkpoint_ref)
    legacy_payload = current.model_copy(
        update={
            "metadata": current.metadata.model_copy(
                update={
                    "schema_version": "1.0",
                    "selected_input_refs": None,
                    "state_input_refs": None,
                }
            ),
        }
    )
    legacy_ref = store.put_json(
        legacy_payload.model_dump(mode="python", by_alias=True, exclude_none=False),
        PutOptions(
            kind=CHECKPOINT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.checkpoint.CheckpointArtifact",
                version=CHECKPOINT_SCHEMA_VERSION,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    run_dir = tmp_path / "runs" / run_id
    update_checkpoint_head(
        run_dir,
        run_id=run_id,
        checkpoint_ref=legacy_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )

    resumed = resume_from_checkpoint(store, run_id, workflow=workflow)

    assert load_checkpoint(store, legacy_ref).metadata.schema_version == "1.0"
    assert resumed.report.status == "ok"
    assert resumed.report.nodes == []


@pytest.mark.parametrize(
    ("wrong_kind", "wrong_media_type", "wrong_schema"),
    [
        (
            "other.checkpoint",
            "application/json",
            SchemaInfo(
                name="polisyos.scientist.checkpoint.CheckpointArtifact",
                version="1.3",
            ),
        ),
        (
            "scientist.checkpoint",
            "application/vnd.other+json",
            SchemaInfo(
                name="polisyos.scientist.checkpoint.CheckpointArtifact",
                version="1.3",
            ),
        ),
        (
            "scientist.checkpoint",
            "application/json",
            SchemaInfo(name="other.CheckpointArtifact", version="1.3"),
        ),
        (
            "scientist.checkpoint",
            "application/json",
            SchemaInfo(
                name="polisyos.scientist.checkpoint.CheckpointArtifact",
                version="9.0",
            ),
        ),
        ("scientist.checkpoint", "application/json", None),
    ],
    ids=["kind", "media-type", "schema-name", "schema-version", "missing-schema"],
)
def test_resume_rejects_same_checkpoint_bytes_with_wrong_owner_before_state_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrong_kind: str,
    wrong_media_type: str,
    wrong_schema: SchemaInfo | None,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_wrong_checkpoint_owner"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id)
    created = create_checkpoint(
        store,
        run_id=run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        completed_node_status_contract=COMPLETED_NODE_STATUS_CONTRACT,
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    checkpoint_bytes = store.get_bytes(created.checkpoint_ref)
    wrong_ref = store.put_bytes(
        checkpoint_bytes,
        PutOptions(
            kind=wrong_kind,
            media_type=wrong_media_type,
            schema=wrong_schema,
            canon=CanonInfo(forbid_floats=False),
        ),
        return_selected_profile=True,
    )
    assert wrong_ref.artifact_id == created.checkpoint_ref.artifact_id
    assert store.get_bytes(wrong_ref) == checkpoint_bytes
    assert wrong_ref.manifest_profile_sha256 is not None
    update_checkpoint_head(
        tmp_path / "runs" / run_id,
        run_id=run_id,
        checkpoint_ref=wrong_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )

    state_restore_attempts: list[object] = []
    original_model_validate = ExperimentState.model_validate

    def _track_state_restore(
        cls: type[ExperimentState],
        value: Any,
        **kwargs: Any,
    ) -> ExperimentState:
        state_restore_attempts.append(value)
        return original_model_validate(value, **kwargs)

    monkeypatch.setattr(
        ExperimentState,
        "model_validate",
        classmethod(_track_state_restore),
    )

    with pytest.raises(CheckpointCorruptedError, match="checkpoint artifact payload is invalid"):
        resume_from_checkpoint(store, run_id, workflow=workflow)

    assert state_restore_attempts == []


def test_resume_refuses_status_blind_checkpoint_completed_nodes(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_resume_status_not_established"
    workflow = _workflow("scientist.node_cached_counter@1.0.0")
    state = ExperimentState(run_id=run_id)
    created = create_checkpoint(
        store,
        run_id=state.run_id,
        state=state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="start",
        completed_node_id="scientist.node_cached_counter@1.0.0",
        completed_nodes=["start"],
        workflow_id=workflow.workflow_id,
        workflow_fingerprint=compute_workflow_fingerprint(workflow),
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
    )
    update_checkpoint_head(
        tmp_path / "runs" / run_id,
        run_id=run_id,
        checkpoint_ref=created.checkpoint_ref,
        sequence_number=0,
        node_alias="start",
        writer_pid=123,
        writer_hostname="localhost",
    )

    with pytest.raises(
        CheckpointStatusNotEstablishedError,
        match="checkpoint_completed_node_status_not_established",
    ):
        resume_from_checkpoint(store, run_id, workflow=workflow)


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_incremental_checkpoint_materializes_full_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_async: bool
) -> None:
    store = FileSystemCAS(tmp_path)

    def write(args):
        if use_async:
            return run_coro_sync(create_checkpoint_async(AsyncArtifactStoreAdapter(store), **args))
        return create_checkpoint(store, **args)

    base_state = ExperimentState(run_id="R_incremental", params={"phase": "PLAN", "step1": 1})
    base = create_checkpoint(
        store,
        run_id=base_state.run_id,
        state=base_state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=0,
        completed_node_alias="step1",
        completed_node_id="scientist.node_step_one@1.0.0",
        completed_nodes=["step1"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="d" * 64,
        fsm_phase="PLAN",
        cache_entry_refs=[],
    )
    next_state = base_state.model_copy(deep=True)
    next_state.params["step2"] = 2
    args = dict(
        run_id=next_state.run_id,
        state=next_state.model_dump(mode="python", by_alias=True, exclude_none=False),
        sequence_number=1,
        completed_node_alias="step2",
        completed_node_id="scientist.node_step_two@1.0.0",
        completed_nodes=["step1", "step2"],
        workflow_id="wf_checkpoint",
        workflow_fingerprint="d" * 64,
        fsm_phase="EXECUTE",
        cache_entry_refs=[],
        previous_state=base_state.model_dump(mode="python", by_alias=True, exclude_none=False),
        previous_checkpoint_ref=base.checkpoint_ref,
        previous_chain_depth=base.chain_depth,
    )
    incremental = write(args)

    fresh_store = FileSystemCAS(tmp_path)
    raw_incremental = load_checkpoint(fresh_store, incremental.checkpoint_ref)
    assert raw_incremental.metadata.snapshot_mode == "incremental"
    assert raw_incremental.state is None
    assert raw_incremental.base_checkpoint_ref == base.checkpoint_ref
    manifest = fresh_store.get_manifest(incremental.checkpoint_ref)
    assert manifest.inputs == [
        input_ref_from_artifact_ref(base.checkpoint_ref, role="checkpoint_base")
    ]
    assert materialize_checkpoint_state(fresh_store, incremental.checkpoint_ref)["params"] == {
        "phase": "PLAN",
        "step1": 1,
        "step2": 2,
    }

    stale_args = args | {"previous_state": args["state"]}
    with pytest.raises(CheckpointCorruptedError, match="previous state differs"):
        write(stale_args)
    assert len(fresh_store.iter_artifact_ids()) == 2

    type_change = next_state.model_copy(deep=True)
    type_change.params["step1"] = True
    typed_state = type_change.model_dump(mode="python", by_alias=True, exclude_none=False)
    full = write(args | {"sequence_number": 2, "state": typed_state})
    assert full.snapshot_mode == "full"
    recovered = materialize_checkpoint_state(fresh_store, full.checkpoint_ref)
    assert recovered["params"]["step1"] is True
    assert recovered["params"]["step2"] == 2

    with monkeypatch.context() as legacy_store:
        legacy_store.setattr(store, "get_raw_manifest_bytes", None)
        fallback = write(args | {"sequence_number": 3})
    assert fallback.snapshot_mode == "full"
    assert fresh_store.get_manifest(fallback.checkpoint_ref).inputs == []
    assert (
        materialize_checkpoint_state(fresh_store, fallback.checkpoint_ref)["params"]["step2"] == 2
    )


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_incremental_and_rolled_over_checkpoints_keep_selected_input_basis(
    tmp_path: Path, use_async: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path)

    def write(args: dict[str, Any]) -> Any:
        if use_async:
            return run_coro_sync(create_checkpoint_async(AsyncArtifactStoreAdapter(store), **args))
        return create_checkpoint(store, **args)

    def state_dump(state: ExperimentState) -> dict[str, Any]:
        return state.model_dump(mode="python", by_alias=True, exclude_none=False)

    selected_a = store.put_json(
        {"source": "queue-time"},
        PutOptions(kind="test.checkpoint_input", media_type="application/json"),
        return_selected_profile=True,
    )
    selected_b = store.put_json(
        {"source": "replacement"},
        PutOptions(kind="test.checkpoint_input", media_type="application/json"),
        return_selected_profile=True,
    )
    produced_b = store.put_json(
        {"derived": "first"},
        PutOptions(kind="test.checkpoint_input", media_type="application/json"),
        return_selected_profile=True,
    )
    produced_c = store.put_json(
        {"derived": "second"},
        PutOptions(kind="test.checkpoint_input", media_type="application/json"),
        return_selected_profile=True,
    )
    run_id = "R_incremental_selected_input_basis"
    workflow_fingerprint = "e" * 64

    def write_at(
        state: ExperimentState,
        *,
        sequence: int,
        alias: str,
        previous_state: dict[str, Any] | None = None,
        previous_ref: ArtifactRef | None = None,
        previous_depth: int = 0,
        selected: dict[str, ArtifactRef] | None = None,
    ) -> Any:
        args: dict[str, Any] = {
            "run_id": run_id,
            "state": state_dump(state),
            "sequence_number": sequence,
            "completed_node_alias": alias,
            "completed_node_id": f"scientist.node_{alias}@1.0.0",
            "completed_nodes": [
                "start",
                *(["derived"] if sequence >= 1 else []),
                *(["later"] if sequence >= 2 else []),
            ],
            "workflow_id": "wf_checkpoint",
            "workflow_fingerprint": workflow_fingerprint,
            "fsm_phase": "EXECUTE",
            "cache_entry_refs": [],
            "max_incremental_chain": 1,
        }
        if previous_state is not None:
            args["previous_state"] = previous_state
        if previous_ref is not None:
            args["previous_checkpoint_ref"] = previous_ref
            args["previous_chain_depth"] = previous_depth
        if selected is not None:
            args["selected_input_refs"] = selected
        return write(args)

    first_state = ExperimentState(run_id=run_id, inputs={"source_result_ref": selected_a})
    first = write_at(first_state, sequence=0, alias="start")
    with monkeypatch.context() as legacy_store:
        legacy_store.setattr(store, "get_raw_manifest_bytes", None)
        before = sorted(map(str, store.iter_artifact_ids()))
        for inputs in ({"source_result_ref": selected_b}, {}):
            with pytest.raises(CheckpointError, match="input basis requires"):
                write_at(
                    ExperimentState(run_id=run_id, inputs=inputs),
                    sequence=1,
                    alias="derived",
                    previous_state=state_dump(first_state),
                    previous_ref=first.checkpoint_ref,
                )
        assert sorted(map(str, store.iter_artifact_ids())) == before
    second_state = first_state.model_copy(deep=True)
    second_state.inputs["derived_result_ref"] = produced_b
    second = write_at(
        second_state,
        sequence=1,
        alias="derived",
        previous_state=state_dump(first_state),
        previous_ref=first.checkpoint_ref,
        previous_depth=first.chain_depth,
    )
    second_artifact = load_checkpoint(store, second.checkpoint_ref)
    assert second.snapshot_mode == "incremental"
    assert second_artifact.metadata.selected_input_refs == {"source_result_ref": selected_a}
    assert second_artifact.metadata.state_input_refs == {
        "source_result_ref": selected_a,
        "derived_result_ref": produced_b,
    }

    tampered_intermediate = second_artifact.model_copy(
        update={
            "metadata": second_artifact.metadata.model_copy(
                update={
                    "state_input_refs": {
                        "source_result_ref": selected_a,
                        "derived_result_ref": produced_c,
                    }
                }
            )
        }
    )
    tampered_intermediate_ref = store.put_json(
        tampered_intermediate.model_dump(mode="python", by_alias=True, exclude_none=False),
        checkpoint_module._checkpoint_write_options(tampered_intermediate),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(CheckpointCorruptedError, match="state input refs mismatch"):
        materialize_checkpoint_state(store, tampered_intermediate_ref)

    rebound_state = second_state.model_copy(deep=True)
    rebound_state.inputs["source_result_ref"] = selected_b
    with pytest.raises(CheckpointError, match="selected input refs conflict"):
        write_at(
            rebound_state,
            sequence=2,
            alias="rebound",
            previous_state=state_dump(second_state),
            previous_ref=second.checkpoint_ref,
            previous_depth=second.chain_depth,
        )

    deleted_state = second_state.model_copy(deep=True)
    del deleted_state.inputs["source_result_ref"]
    with pytest.raises(CheckpointError, match="selected input refs conflict"):
        write_at(
            deleted_state,
            sequence=2,
            alias="deleted",
            previous_state=state_dump(second_state),
            previous_ref=second.checkpoint_ref,
            previous_depth=second.chain_depth,
        )

    third_state = second_state.model_copy(deep=True)
    third_state.inputs["later_result_ref"] = produced_c
    with pytest.raises(CheckpointError, match="selected input refs conflict"):
        write_at(
            third_state,
            sequence=2,
            alias="later",
            previous_state=state_dump(second_state),
            previous_ref=second.checkpoint_ref,
            previous_depth=second.chain_depth,
            selected={"source_result_ref": selected_b},
        )

    rolled_over = write_at(
        third_state,
        sequence=2,
        alias="later",
        previous_state=state_dump(second_state),
        previous_ref=second.checkpoint_ref,
        previous_depth=second.chain_depth,
    )
    full_artifact = load_checkpoint(store, rolled_over.checkpoint_ref)
    assert rolled_over.snapshot_mode == "full"
    assert rolled_over.chain_depth == 0
    assert full_artifact.metadata.selected_input_refs == {"source_result_ref": selected_a}
    assert full_artifact.metadata.state_input_refs == {
        "source_result_ref": selected_a,
        "derived_result_ref": produced_b,
        "later_result_ref": produced_c,
    }
    assert materialize_checkpoint_state(store, rolled_over.checkpoint_ref) == state_dump(
        third_state
    )


def test_incremental_checkpoint_rejects_cross_tenant_base(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    base_state = ExperimentState(run_id="R_incremental_scope", params={"step": 1})
    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        base = create_checkpoint(
            store,
            run_id=base_state.run_id,
            state=base_state.model_dump(mode="python", by_alias=True, exclude_none=False),
            sequence_number=0,
            completed_node_alias="step1",
            completed_node_id="scientist.node_step_one@1.0.0",
            completed_nodes=["step1"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="d" * 64,
            fsm_phase="PLAN",
            cache_entry_refs=[],
            tenant_id="tenant-a",
            cell_id="cell-a",
        )
    next_state = base_state.model_copy(deep=True)
    next_state.params["step"] = 2
    with (
        tenant_scope(None, tenant_id="tenant-b", cell_id="cell-a"),
        pytest.raises(CheckpointCorruptedError, match="chain scope mismatch"),
    ):
        create_checkpoint(
            store,
            run_id=next_state.run_id,
            state=next_state.model_dump(mode="python", by_alias=True, exclude_none=False),
            sequence_number=1,
            completed_node_alias="step2",
            completed_node_id="scientist.node_step_two@1.0.0",
            completed_nodes=["step1", "step2"],
            workflow_id="wf_checkpoint",
            workflow_fingerprint="d" * 64,
            fsm_phase="EXECUTE",
            cache_entry_refs=[],
            tenant_id="tenant-b",
            cell_id="cell-a",
            previous_state=base_state.model_dump(mode="python", by_alias=True, exclude_none=False),
            previous_checkpoint_ref=base.checkpoint_ref,
            previous_chain_depth=base.chain_depth,
        )


def test_compute_workflow_fingerprint_accepts_finite_nested_workflow_numbers() -> None:
    workflow = WorkflowSpec(
        workflow_id="wf_nested_numeric_params",
        nodes=[
            NodeInvocation(
                alias="start",
                node_id="scientist.node_noop@1.0.0",
                params={
                    "conditional_transport_request": {
                        "resource_policy": {
                            "limits": {"max_fraction": 0.75},
                            "budget": {"max_elapsed_seconds": 90.25},
                        }
                    }
                },
            )
        ],
    )
    before = workflow.model_dump(mode="python", by_alias=True, exclude_none=False)
    fingerprint = compute_workflow_fingerprint(workflow)

    assert isinstance(  # noqa: S101
        workflow.nodes[0].params["conditional_transport_request"]["resource_policy"]["limits"][
            "max_fraction"
        ],
        float,
    )
    assert len(fingerprint) == 64  # noqa: S101
    assert compute_workflow_fingerprint(workflow.model_copy(deep=True)) == fingerprint  # noqa: S101
    assert workflow.model_dump(mode="python", by_alias=True, exclude_none=False) == before  # noqa: S101

    changed = WorkflowSpec.model_validate(before)
    changed.nodes[0].params["conditional_transport_request"]["resource_policy"]["budget"][
        "max_elapsed_seconds"
    ] = 90.5
    assert compute_workflow_fingerprint(changed) != fingerprint  # noqa: S101


def test_compute_workflow_fingerprint_preserves_existing_float_free_bytes() -> None:
    workflow = WorkflowSpec(
        workflow_id="wf_checkpoint",
        required_binds=["run_id"],
        nodes=[NodeInvocation(alias="start", node_id="scientist.node_noop@1.0.0")],
    )

    assert (  # noqa: S101
        compute_workflow_fingerprint(workflow)
        == "9b03fb7cbd50f192ee7108f7b6e7882ca9dd737112473060191d258a396ccf98"
    )


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), object()],
    ids=["nan", "positive-infinity", "negative-infinity", "unsupported-object"],
)
def test_compute_workflow_fingerprint_refuses_nonfinite_or_malformed_nested_values_without_mutation(
    bad_value: object,
) -> None:
    workflow = WorkflowSpec(
        workflow_id="wf_malformed_nested_value",
        nodes=[
            NodeInvocation(
                alias="start",
                node_id="scientist.node_noop@1.0.0",
                params={"resource_budget": {"limit": bad_value}},
            )
        ],
    )
    before = workflow.model_dump(mode="python", by_alias=True, exclude_none=False)

    with pytest.raises(ValueError, match=r"NaN/Inf forbidden|Unsupported type for canonical JSON"):
        compute_workflow_fingerprint(workflow)

    assert workflow.model_dump(mode="python", by_alias=True, exclude_none=False) == before  # noqa: S101
