from __future__ import annotations

from decimal import Decimal

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store, input_ref_from_artifact_ref
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
from polisyos.core.contracts.foundry import StateSnapshotRef
from polisyos.core.registry import build_default_registry_bundle
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute.executor import put_state_snapshot
from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.scientist.adapters.foundry_bridge import DefaultFoundryPort
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_SIMULATION_RESULT_REF,
    INPUT_INPUT_BINDINGS_REF,
)
from polisyos.scientist.orchestration.engine.checkpoint import (
    CheckpointError,
    iter_verified_checkpoint_history,
    load_checkpoint,
    resolve_latest_checkpoint,
    resume_from_checkpoint,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.builder import run_default_workflow
from polisyos.scientist.orchestration.workflows.default import default_workflow_spec


def _put_data_snapshot(
    store: FileSystemCAS, state_snapshot_ref: StateSnapshotRef
) -> DataSnapshotRef:
    snapshot = DataSnapshot(data_ref=state_snapshot_ref)
    ref = store.put_json(
        snapshot,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(state_snapshot_ref, role="data_ref")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return DataSnapshotRef.model_validate(ref.model_dump(mode="python"))


def test_engine_default_workflow_p8_wires_bindings_and_pre_sim_gate(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True)

    base_state = GlobalState.empty(n_agents=6, n_firms=2)
    state_snapshot_ref = put_state_snapshot(
        store, state=base_state, step=0, return_selected_profile=True
    )
    data_snapshot_ref = _put_data_snapshot(store, state_snapshot_ref)

    trinity_bundle = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="problem_p8", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(
            policy_id="policy_p8",
            interventions=[
                InterventionSpec(
                    intervention_id="tax_cut",
                    kind="income_tax",
                    target={
                        "kind": "predicate",
                        "field": "id",
                        "operator": SelectorOperator.EQUALS,
                        "value": "all",
                    },
                    schedule={"start_step": 0, "duration_steps": 1},
                    params={"rate": Decimal("0.1")},
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id="model_p8",
            data_snapshot_ref=str(data_snapshot_ref.artifact_id),
            registry_bundle_ref=str(registry_bundle.bundle_ref.artifact_id),
        ),
    )
    trinity_ref_payload = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity_bundle).model_dump(
            mode="python"
        )
    )

    state = ExperimentState(
        run_id="R_p8_default",
        inputs={
            "trinity_bundle_ref": trinity_ref_payload,
            "registry_bundle_ref": registry_bundle.bundle_ref,
            "data_snapshot_ref": data_snapshot_ref,
        },
    )

    result = run_default_workflow(state, store=store, foundry=DefaultFoundryPort())

    assert INPUT_INPUT_BINDINGS_REF in result.state.inputs, repr(result.report)
    assert result.state.inputs[INPUT_INPUT_BINDINGS_REF].kind == "foundry.input_bindings"
    assert result.state.params.get("data_plane_gate_profile") is not None

    workflow_nodes = {record.alias: record.status for record in result.report.nodes}
    assert workflow_nodes.get("bind_foundry_inputs") == "ok"
    assert workflow_nodes.get("run_data_plane_gate") == "ok"

    sim_ref = result.state.artifacts_index.get(ARTIFACT_SIMULATION_RESULT_REF)
    assert sim_ref is not None
    sim_manifest = store.get_manifest(sim_ref.artifact_id)
    roles = {item.role for item in sim_manifest.inputs}
    assert "input.input_bindings_ref" in roles
    resolved = resolve_latest_checkpoint(store, state.run_id)
    assert resolved is not None
    head, checkpoint = resolved
    expected_inputs = {
        key: ArtifactRef.model_validate(value.model_dump(mode="python"))
        for key, value in state.inputs.items()
    }
    assert checkpoint.metadata.selected_input_refs == expected_inputs

    history = list(
        iter_verified_checkpoint_history(
            tmp_path / "runs" / state.run_id,
            head=head,
            verify_store=store,
        )
    )
    first_two_saves = list(reversed(history))[:2]
    assert len(first_two_saves) == 2
    first_saved, next_saved = (
        load_checkpoint(store, entry.checkpoint_ref) for entry in first_two_saves
    )
    assert first_saved.metadata.sequence_number < next_saved.metadata.sequence_number
    assert first_saved.metadata.selected_input_refs == expected_inputs
    assert next_saved.metadata.selected_input_refs == expected_inputs

    resumed = resume_from_checkpoint(
        store,
        state.run_id,
        workflow=default_workflow_spec(),
    )
    assert resumed.report.status == "ok"
    assert resumed.report.nodes == []
    assert resumed.state.inputs == result.state.inputs

    with pytest.raises(CheckpointError, match="checkpoint resume registry bundle ref mismatch"):
        resume_from_checkpoint(
            store,
            state.run_id,
            workflow=default_workflow_spec(),
            registry_bundle_ref=trinity_ref_payload,
        )
