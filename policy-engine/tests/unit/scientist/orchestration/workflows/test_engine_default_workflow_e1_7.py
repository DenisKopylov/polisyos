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
from polisyos.scientist.orchestration.engine.checkpoint import (
    CASCheckpointHook,
    CheckpointError,
    iter_verified_checkpoint_history,
    load_checkpoint,
    materialize_checkpoint_state,
    resolve_latest_checkpoint,
    resume_from_checkpoint,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows import builder as workflow_builder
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


def test_engine_default_workflow_e1_7(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLISYOS_RUNNER_BACKEND", "local")

    class _StopAfterSecondSave(BaseException):
        pass

    class _InterruptingCheckpointHook(CASCheckpointHook):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_count = 0

        def on_node_complete(self, **kwargs):
            result = super().on_node_complete(**kwargs)
            if result is not None:
                self._saved_count += 1
                if self._saved_count == 2:
                    raise _StopAfterSecondSave
            return result

    monkeypatch.setattr(workflow_builder, "CASCheckpointHook", _InterruptingCheckpointHook)
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True)

    base_state = GlobalState.empty(n_agents=5, n_firms=2)
    state_snapshot_ref = put_state_snapshot(
        store, state=base_state, step=0, return_selected_profile=True
    )

    data_snapshot_ref = _put_data_snapshot(store, state_snapshot_ref)

    problem_frame = ProblemFrame(problem_id="problem_1", domain=ProblemDomain.FISCAL)
    policy_spec = PolicySpec(
        policy_id="policy_1",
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
    )
    model_spec = ModelSpec(
        model_id="model_1",
        data_snapshot_ref=str(data_snapshot_ref.artifact_id),
        registry_bundle_ref=str(registry_bundle.bundle_ref.artifact_id),
    )
    trinity_bundle = TrinityBundle(
        problem_frame=problem_frame,
        policy_spec=policy_spec,
        model_spec=model_spec,
    )

    trinity_ref_payload = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity_bundle).model_dump(
            mode="python"
        )
    )

    state = ExperimentState(
        run_id="R_test",
        inputs={
            "trinity_bundle_ref": trinity_ref_payload,
            "registry_bundle_ref": registry_bundle.bundle_ref,
            "data_snapshot_ref": data_snapshot_ref,
        },
    )

    with pytest.raises(_StopAfterSecondSave):
        run_default_workflow(state, store=store, foundry=DefaultFoundryPort())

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
    assert first_saved.metadata.completed_node_alias == "start"
    assert next_saved.metadata.completed_node_alias == "build_data_snapshot"
    assert first_saved.metadata.selected_input_refs == expected_inputs
    assert next_saved.metadata.selected_input_refs == expected_inputs
    saved_state = ExperimentState.model_validate(
        materialize_checkpoint_state(store, first_two_saves[1].checkpoint_ref)
    )
    assert {key: saved_state.inputs[key] for key in expected_inputs} == expected_inputs
    assert "pii_scan_results" not in saved_state.params

    with pytest.raises(CheckpointError, match="checkpoint resume registry bundle ref mismatch"):
        resume_from_checkpoint(
            store,
            state.run_id,
            workflow=default_workflow_spec(),
            registry_bundle_ref=trinity_ref_payload,
        )

    resumed = resume_from_checkpoint(
        store,
        state.run_id,
        workflow=default_workflow_spec(),
        foundry=DefaultFoundryPort(),
    )
    assert resumed.report.status == "ok", [
        (record.alias, record.status, record.error)
        for record in resumed.report.nodes
        if record.status != "ok"
    ]
    resumed_aliases = {record.alias for record in resumed.report.nodes}
    assert "start" not in resumed_aliases
    assert "build_data_snapshot" not in resumed_aliases
    assert "run_simulation" in resumed_aliases
    assert {key: resumed.state.inputs[key] for key in expected_inputs} == expected_inputs
    assert resumed.state.artifacts_index["exec_plan_ref"].kind == "foundry.exec_plan"
    assert (
        resumed.state.artifacts_index["simulation_result_ref"].kind == "foundry.simulation_result"
    )
    assert "workflow_report" in resumed.state.reports_index
    assert resumed.run_ref is not None


def test_default_workflow_refuses_unprofiled_trinity_before_artifact_writes(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    unprofiled_ref = store.put_json(
        {"candidate": "unselected"},
        PutOptions(kind="ir.trinity_bundle", media_type="application/json"),
    )
    assert unprofiled_ref.manifest_profile_sha256 is None
    before = tuple(sorted(map(str, store.iter_artifact_ids())))

    with pytest.raises(ValueError, match="default_workflow_trinity_selected_profile_missing"):
        run_default_workflow(
            ExperimentState(
                run_id="R_unprofiled_trinity",
                inputs={"trinity_bundle_ref": unprofiled_ref},
            ),
            store=store,
        )

    assert tuple(sorted(map(str, store.iter_artifact_ids()))) == before
    assert not (tmp_path / "runs" / "R_unprofiled_trinity").exists()


def test_default_workflow_refuses_mismatched_trinity_profile_before_artifact_writes(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    selected_ref = store.put_json(
        {"candidate": "selected"},
        PutOptions(kind="ir.trinity_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    mismatched_ref = selected_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    assert not store.verify(mismatched_ref).ok
    before = tuple(sorted(map(str, store.iter_artifact_ids())))

    with pytest.raises(ValueError, match="default_workflow_trinity_selected_profile_invalid"):
        run_default_workflow(
            ExperimentState(
                run_id="R_mismatched_trinity_profile",
                inputs={"trinity_bundle_ref": mismatched_ref},
            ),
            store=store,
        )

    assert tuple(sorted(map(str, store.iter_artifact_ids()))) == before
    assert not (tmp_path / "runs" / "R_mismatched_trinity_profile").exists()
