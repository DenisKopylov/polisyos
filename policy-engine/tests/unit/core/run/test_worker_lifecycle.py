"""Core-owned worker dispatch and lifecycle boundary tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from polisyos.core.artifacts.environment import EnvironmentManifestRef
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import (
    RunContext,
    _FinalizeRecoveryError,
    _run_manifest_write_options,
    _validate_run_owner_snapshot_ref,
    _validate_terminal_run_manifest_ref,
)
from polisyos.core.run.custody import (
    RunOwnerMismatchError,
    read_active_run_refs,
    require_active_run_owner,
    workflow_execution_scope,
)
from polisyos.core.run.worker_lifecycle import (
    WorkerDispatchBinding,
    WorkerLifecycleCapability,
    WorkerRunView,
)
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.core.trace.record import TraceRecord


class _PermissiveString(str):
    """Test a wire value whose equality cannot establish canonical identity."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str)

    __hash__ = str.__hash__


class _MemoryTrace:
    """Collect typed trace records without touching the parent's durable sink."""

    def __init__(self) -> None:
        self.records: list[TraceRecord] = []

    def emit(self, record: TraceRecord) -> None:
        self.records.append(record.model_copy(deep=True))

    def emit_many(self, records: list[TraceRecord]) -> None:
        self.records.extend(record.model_copy(deep=True) for record in records)


def test_run_manifest_and_owner_snapshot_keep_selected_registry_profile(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    registry_profile = registry.bundle_ref.manifest_profile_sha256
    assert registry_profile is not None
    run = RunContext.start(store=store, registry_bundle=registry.bundle_ref)
    try:
        run_options = _run_manifest_write_options(run.run_manifest)
        assert run_options.inputs[0].role == "registry_bundle"
        assert run_options.inputs[0].manifest_profile_sha256 == registry_profile

        owner_ref = run._owner_snapshot_ref
        assert owner_ref is not None
        owner_manifest = store.get_manifest(owner_ref)
        assert len(owner_manifest.inputs) == 1
        assert owner_manifest.inputs[0].manifest_profile_sha256 == registry_profile

        terminal_ref = run.finalize(status="ok")
        terminal_manifest = store.get_manifest(terminal_ref)
        assert len(terminal_manifest.inputs) == 1
        assert terminal_manifest.inputs[0].manifest_profile_sha256 == registry_profile
    finally:
        if run._active_lease is not None:
            run.suspend_for_resume()


def test_terminal_manifest_replays_legacy_registry_input_profileless_edge(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    run = RunContext.start(store=store, registry_bundle=registry.bundle_ref)
    try:
        options = _run_manifest_write_options(run.run_manifest)
        legacy_options = replace(
            options,
            inputs=[
                InputRef(
                    artifact_id=run.run_manifest.registry_bundle.artifact_id,
                    role="registry_bundle",
                )
            ],
        )
        legacy_ref = store.put_json(
            run.run_manifest,
            legacy_options,
            return_selected_profile=True,
        )

        _validate_terminal_run_manifest_ref(
            store,
            run_manifest=run.run_manifest,
            run_ref=legacy_ref,
            require_selected_profile=True,
        )
        assert store.get_manifest(legacy_ref).inputs[0].manifest_profile_sha256 is None
        assert run.run_manifest.registry_bundle.manifest_profile_sha256 is not None
    finally:
        run.suspend_for_resume()


def test_profileless_registry_compatibility_keeps_profile_unestablished(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store)
    assert registry.bundle_ref.manifest_profile_sha256 is None
    original_manifest = store.get_manifest(registry.bundle_ref)
    replacement_ref = store.put_bytes(
        store.get_bytes(registry.bundle_ref),
        PutOptions(
            kind=original_manifest.kind,
            media_type=original_manifest.media_type,
            schema=original_manifest.artifact_schema,
            producer=ProducerInfo(component="tests.changed_registry_default", version="1"),
            env=original_manifest.env,
            inputs=original_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    assert replacement_ref.artifact_id == registry.bundle_ref.artifact_id
    assert replacement_ref.manifest_profile_sha256 is not None
    run = RunContext.start(store=store, registry_bundle=registry.bundle_ref)
    try:
        owner_ref = run._owner_snapshot_ref
        assert owner_ref is not None
        snapshot = _validate_run_owner_snapshot_ref(
            store,
            owner_ref,
            require_registry_profile=False,
        )
        assert snapshot.run_manifest.registry_bundle.manifest_profile_sha256 is None
        owner_manifest = store.get_manifest(owner_ref)
        assert owner_manifest.inputs[0].manifest_profile_sha256 is None
    finally:
        run.suspend_for_resume()


def test_worker_view_stages_then_parent_capability_merges_once(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    run_id = "R_core_worker_lifecycle"
    run_dir = store.root / "runs" / run_id
    parent_run = RunContext.start(
        store=store,
        registry_bundle=registry.bundle_ref,
        run_id=run_id,
        run_dir=run_dir,
    )
    parent_capability = WorkerLifecycleCapability.for_parent(parent_run)
    parent_snapshot = parent_capability.snapshot()
    invocation_id = "a" * 64
    dispatch_sha256 = "b" * 64
    parent_binding = parent_capability.bind_dispatch(
        invocation_id=invocation_id,
        dispatch_sha256=dispatch_sha256,
    )
    staged = _MemoryTrace()
    with pytest.raises(_FinalizeRecoveryError, match="worker_trace_parent_process_refused"):
        parent_capability.worker_view(trace=staged, binding=parent_binding)
    worker_capability = WorkerLifecycleCapability.for_worker_context(
        store=store,
        trace=staged,
        run_manifest=parent_snapshot.run_manifest,
        trace_path=parent_snapshot.trace_path,
        owner_snapshot_ref=parent_snapshot.owner_snapshot_ref,
        access_scope=parent_snapshot.access_scope,
        tenant_id=parent_snapshot.tenant_id,
        cell_id=parent_snapshot.cell_id,
        invocation_id=invocation_id,
        dispatch_sha256=dispatch_sha256,
    )
    worker_binding = worker_capability.binding
    assert worker_binding == parent_binding
    mutable_owner_ref = worker_binding.owner_snapshot_ref
    mutable_owner_ref.kind = "tampered.worker.owner"
    assert worker_binding.owner_snapshot_ref == parent_binding.owner_snapshot_ref
    worker_view = worker_capability.worker_view()
    assert isinstance(worker_view, WorkerRunView)

    output_ref = store.put_json(
        {"worker": "candidate"},
        PutOptions(
            kind="core.worker_candidate",
            media_type="application/json",
            schema=SchemaInfo(name="core.WorkerCandidate", version="1.0"),
        ),
        return_selected_profile=True,
    )
    trace_before = (run_dir / "trace.jsonl").read_bytes()
    worker_view.emit(
        "worker",
        "NODE_OUTPUT_CANDIDATE",
        outputs=[output_ref],
    )
    assert (run_dir / "trace.jsonl").read_bytes() == trace_before
    assert len(staged.records) == 1
    assert staged.records[0].refs.outputs == [output_ref]

    blob_path, _default_manifest_path = store._paths(output_ref.artifact_id)
    original_blob = blob_path.read_bytes()
    blob_path.write_bytes(b"corrupted candidate bytes")
    with pytest.raises(_FinalizeRecoveryError, match="worker_merge_artifact_verification_failed"):
        parent_capability.admit_worker_events(parent_binding, staged.records)
    assert (run_dir / "trace.jsonl").read_bytes() == trace_before
    blob_path.write_bytes(original_blob)

    parent_capability.admit_worker_events(parent_binding, staged.records)
    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record.event for record in records[-3:]] == [
        "WORKER_INVOCATION_STARTED",
        "NODE_OUTPUT_CANDIDATE",
        "WORKER_INVOCATION_COMPLETED",
    ]
    assert all(record.worker_invocation_id == invocation_id for record in records[-3:])
    assert store.verify(output_ref).ok
    with pytest.raises(ValueError, match="worker_lifecycle_dispatch_binding_unissued"):
        parent_capability.admit_worker_events(parent_binding, staged.records)

    stale_binding = parent_capability.bind_dispatch(
        invocation_id="c" * 64,
        dispatch_sha256="d" * 64,
    )
    parent_run.update_manifest(execution_profile="owner-advanced")
    with pytest.raises(_FinalizeRecoveryError, match="worker_merge_owner_snapshot_stale"):
        parent_capability.admit_worker_events(stale_binding, [])
    parent_run.finalize(status="ok")


def test_worker_view_refuses_lifecycle_aliases_and_detaches_mutable_manifest(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    run_id = "R_core_worker_lifecycle_refusal"
    run_dir = store.root / "runs" / run_id
    parent_run = RunContext.start(
        store=store,
        registry_bundle=registry.bundle_ref,
        run_id=run_id,
        run_dir=run_dir,
    )
    parent_capability = WorkerLifecycleCapability.for_parent(parent_run)
    snapshot = parent_capability.snapshot()
    staged = _MemoryTrace()
    worker_capability = WorkerLifecycleCapability.for_worker_context(
        store=store,
        trace=staged,
        run_manifest=snapshot.run_manifest,
        trace_path=snapshot.trace_path,
        owner_snapshot_ref=snapshot.owner_snapshot_ref,
        access_scope=snapshot.access_scope,
        tenant_id=snapshot.tenant_id,
        cell_id=snapshot.cell_id,
    )
    view = worker_capability.worker_view()

    require_active_run_owner(parent_run, store)
    with workflow_execution_scope(parent_run, store):
        assert read_active_run_refs(parent_run, store, run_id=run_id) == ((), ())
    with pytest.raises(RunOwnerMismatchError, match="run_custody_owner_mismatch"):
        require_active_run_owner(view, store)
    with pytest.raises(RunOwnerMismatchError, match="run_custody_owner_mismatch"):
        read_active_run_refs(view, store, run_id=run_id)
    with pytest.raises(RunOwnerMismatchError, match="run_custody_owner_mismatch"):
        workflow_execution_scope(view, store)
    reopened = FileSystemCAS.open_existing_read_only(store.root)
    with pytest.raises(RunOwnerMismatchError, match="run_custody_owner_mismatch"):
        read_active_run_refs(parent_run, reopened, run_id=run_id)
    with pytest.raises(RunOwnerMismatchError, match="run_custody_owner_mismatch"):
        read_active_run_refs(parent_run, store, run_id="another-run")

    for operation in (view.finalize, view.suspend_for_resume):
        with pytest.raises(_FinalizeRecoveryError, match="timeout_worker_run_lifecycle_not_owned"):
            operation()
    for operation in (RunContext.finalize, RunContext.suspend_for_resume):
        with pytest.raises(_FinalizeRecoveryError, match="timeout_worker_run_lifecycle_not_owned"):
            operation(view)
    with pytest.raises(_FinalizeRecoveryError, match="timeout_worker_run_lifecycle_not_owned"):
        RunContext.merge_worker_events(
            view,
            invocation_id="e" * 64,
            dispatch_sha256="f" * 64,
            owner_snapshot_ref=snapshot.owner_snapshot_ref,
            records=[],
        )

    for field in (
        "_target",
        "_active_lease",
        "_owner_snapshot_ref",
        "_closed",
        "_suspended",
        "_trace_path",
        "_audit_sink",
    ):
        with pytest.raises(AttributeError):
            getattr(view, field)
    for field, value in (
        ("_active_lease", object()),
        ("_owner_snapshot_ref", snapshot.owner_snapshot_ref),
        ("_closed", True),
        ("_suspended", True),
        ("trace_path", Path("/outside/parent")),
        ("run_manifest", snapshot.run_manifest),
    ):
        with pytest.raises(AttributeError):
            setattr(view, field, value)
    assert view.trace_path == snapshot.trace_path
    with pytest.raises(ValueError, match="worker_lifecycle_core_run_required"):
        WorkerLifecycleCapability.for_parent(view)

    view_manifest = view.run_manifest
    view_manifest.execution_profile = "worker-local-edit"
    assert view_manifest.execution_profile == "worker-local-edit"
    assert worker_capability.snapshot().run_manifest.execution_profile is None
    assert parent_capability.snapshot().run_manifest.execution_profile is None
    assert parent_capability.snapshot().owner_snapshot_ref == snapshot.owner_snapshot_ref
    parent_run.suspend_for_resume()


def test_parent_and_worker_snapshots_detach_nested_mutable_projections(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    parent_run = RunContext.start(
        store=store,
        registry_bundle=registry.bundle_ref,
        run_id="R_core_worker_snapshot_projection",
        run_dir=store.root / "runs" / "R_core_worker_snapshot_projection",
    )
    manifest_output_ref = store.put_json(
        {"snapshot": "projection"},
        PutOptions(
            kind="core.worker_snapshot_fixture",
            media_type="application/json",
            schema=SchemaInfo(name="core.WorkerSnapshotFixture", version="1.0"),
        ),
        return_selected_profile=True,
    )
    parent_run.run_manifest.outputs.append(manifest_output_ref)
    parent_capability = WorkerLifecycleCapability.for_parent(parent_run)
    live_parent_owner_ref = parent_run._owner_snapshot_ref
    assert live_parent_owner_ref is not None
    expected_owner_ref = live_parent_owner_ref.model_copy(deep=True)
    expected_parent_manifest = parent_run.run_manifest.model_copy(deep=True)

    parent_snapshot = parent_capability.snapshot()
    assert parent_snapshot.owner_snapshot_ref is not live_parent_owner_ref
    assert parent_snapshot.owner_snapshot_ref.artifact_id is not live_parent_owner_ref.artifact_id
    assert parent_snapshot.run_manifest is not parent_run.run_manifest
    assert parent_snapshot.run_manifest.outputs is not parent_run.run_manifest.outputs
    assert parent_snapshot.run_manifest.outputs[0] is not parent_run.run_manifest.outputs[0]
    assert (
        parent_snapshot.run_manifest.outputs[0].artifact_id
        is not parent_run.run_manifest.outputs[0].artifact_id
    )

    parent_snapshot.owner_snapshot_ref.kind = "tampered.parent.snapshot"
    parent_snapshot.owner_snapshot_ref.artifact_id.root = "sha256:" + "0" * 64
    parent_snapshot.run_manifest.outputs[0].kind = "tampered.parent.manifest"
    parent_snapshot.run_manifest.outputs[0].artifact_id.root = "sha256:" + "1" * 64
    assert live_parent_owner_ref == expected_owner_ref
    assert parent_run.run_manifest == expected_parent_manifest
    fresh_parent_snapshot = parent_capability.snapshot()
    assert fresh_parent_snapshot.owner_snapshot_ref == expected_owner_ref
    assert fresh_parent_snapshot.run_manifest == expected_parent_manifest

    worker_owner_ref = fresh_parent_snapshot.owner_snapshot_ref
    worker_manifest = fresh_parent_snapshot.run_manifest
    assert fresh_parent_snapshot.trace_path is not None
    worker_capability = WorkerLifecycleCapability.for_worker_context(
        store=store,
        trace=_MemoryTrace(),
        run_manifest=worker_manifest,
        trace_path=fresh_parent_snapshot.trace_path,
        owner_snapshot_ref=worker_owner_ref,
        access_scope=fresh_parent_snapshot.access_scope,
        tenant_id=fresh_parent_snapshot.tenant_id,
        cell_id=fresh_parent_snapshot.cell_id,
    )
    expected_worker_owner_ref = worker_owner_ref.model_copy(deep=True)
    expected_worker_manifest = worker_manifest.model_copy(deep=True)
    worker_snapshot = worker_capability.snapshot()
    assert worker_snapshot.owner_snapshot_ref is not worker_owner_ref
    assert worker_snapshot.owner_snapshot_ref.artifact_id is not worker_owner_ref.artifact_id
    assert worker_snapshot.run_manifest is not worker_manifest
    assert worker_snapshot.run_manifest.outputs is not worker_manifest.outputs
    assert worker_snapshot.run_manifest.outputs[0] is not worker_manifest.outputs[0]
    assert (
        worker_snapshot.run_manifest.outputs[0].artifact_id
        is not worker_manifest.outputs[0].artifact_id
    )

    worker_snapshot.owner_snapshot_ref.kind = "tampered.worker.snapshot"
    worker_snapshot.owner_snapshot_ref.artifact_id.root = "sha256:" + "2" * 64
    worker_snapshot.run_manifest.outputs[0].kind = "tampered.worker.manifest"
    worker_snapshot.run_manifest.outputs[0].artifact_id.root = "sha256:" + "3" * 64
    assert worker_owner_ref == expected_worker_owner_ref
    assert worker_manifest == expected_worker_manifest
    fresh_worker_snapshot = worker_capability.snapshot()
    assert fresh_worker_snapshot.owner_snapshot_ref == expected_worker_owner_ref
    assert fresh_worker_snapshot.run_manifest == expected_worker_manifest
    assert parent_run._owner_snapshot_ref == expected_owner_ref
    assert parent_run.run_manifest == expected_parent_manifest
    parent_run.suspend_for_resume()


def test_worker_capability_rejects_fake_or_incomplete_dispatch_bindings(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    run = RunContext.start(store=store, registry_bundle=registry.bundle_ref)
    capability = WorkerLifecycleCapability.for_parent(run)
    with pytest.raises(ValueError, match="worker_lifecycle_invocation_id_invalid"):
        capability.bind_dispatch(invocation_id="not-a-digest", dispatch_sha256="1" * 64)
    issued = capability.bind_dispatch(
        invocation_id="1" * 64,
        dispatch_sha256="2" * 64,
    )
    forged = WorkerDispatchBinding(
        run_id=issued.run_id,
        invocation_id="3" * 64,
        dispatch_sha256=issued.dispatch_sha256,
        owner_snapshot_ref=issued.owner_snapshot_ref,
    )
    with pytest.raises(ValueError, match="worker_lifecycle_dispatch_binding_unissued"):
        capability.admit_worker_events(forged, [])
    run.suspend_for_resume()


def test_run_owner_replay_compares_typed_artifact_refs_by_exact_wire_identity(
    tmp_path: Path,
) -> None:
    tenant_id = "tenant-owner-typed-ref"
    cell_id = "cell-owner-typed-ref"
    access_scope = AccessScope.for_service(
        tenant_id=tenant_id,
        cell_id=cell_id,
        spiffe_id="spiffe://policyos/run-owner-typed-ref",
    )
    store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id)
    run_id = "R_core_owner_typed_ref_replay"

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(
            store=store,
            registry_bundle=registry.bundle_ref,
            run_id=run_id,
            run_dir=store.root / "runs" / run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=access_scope,
        )
        environment_base_ref = store.put_json(
            {"platform": "fixture"},
            PutOptions(
                kind="foundry.environment_manifest",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.core.artifacts.environment.EnvironmentManifest",
                    version="1.0",
                ),
            ),
            return_selected_profile=True,
        )
        environment_ref = EnvironmentManifestRef.model_validate(
            environment_base_ref.model_dump(mode="python")
        )

        try:
            run.update_manifest(environment_manifest_ref=environment_ref)
            assert type(run.run_manifest.environment_manifest_ref) is EnvironmentManifestRef
            owner_ref = run._owner_snapshot_ref
            assert owner_ref is not None
            persisted = _validate_run_owner_snapshot_ref(
                store,
                owner_ref,
                require_registry_profile=False,
            )
            assert type(persisted.run_manifest.environment_manifest_ref) is ArtifactRef
            assert run.artifact_tenant_context() is not None

            original_profile = environment_ref.manifest_profile_sha256
            assert original_profile is not None
            alternate_profile = "sha256:" + "0" * 64
            if original_profile == alternate_profile:
                alternate_profile = "sha256:" + "1" * 64
            forged_profile = _PermissiveString(alternate_profile)
            assert forged_profile == original_profile
            profile_forgery = environment_ref.model_copy(
                update={"manifest_profile_sha256": forged_profile}
            )
            assert type(profile_forgery.manifest_profile_sha256) is _PermissiveString
            run.run_manifest.environment_manifest_ref = profile_forgery
            with pytest.raises(
                _FinalizeRecoveryError,
                match="timeout_worker_owner_inputs_mismatch",
            ):
                run.artifact_tenant_context()

            class ProfileAccessorRef(EnvironmentManifestRef):
                def __getattribute__(self, name: str) -> object:
                    if name == "manifest_profile_sha256":
                        return original_profile
                    return super().__getattribute__(name)

            forged_accessor = ProfileAccessorRef.model_construct(
                **{**vars(environment_ref), "manifest_profile_sha256": alternate_profile}
            )
            assert forged_accessor.manifest_profile_sha256 == original_profile
            run.run_manifest.environment_manifest_ref = forged_accessor
            with pytest.raises(
                _FinalizeRecoveryError,
                match="timeout_worker_owner_inputs_mismatch",
            ):
                run.artifact_tenant_context()

            extra_field_ref = environment_ref.model_copy(
                update={"unmodeled_wire_field": "must-not-be-ignored"}
            )
            assert extra_field_ref.model_extra is None
            assert "unmodeled_wire_field" in extra_field_ref.__dict__
            run.run_manifest.environment_manifest_ref = extra_field_ref
            with pytest.raises(
                _FinalizeRecoveryError,
                match="timeout_worker_owner_inputs_mismatch",
            ):
                run.artifact_tenant_context()

            # Reopening the trace decodes an ArtifactRef even when the live
            # writer supplied a typed view with the exact same wire fields.
            run.run_manifest.environment_manifest_ref = environment_ref
            run.add_input(environment_ref)
            run.add_output(registry.bundle_ref)
            run.add_output(environment_ref)
            expected = (registry.bundle_ref, environment_base_ref)
            assert run.read_runtime_owner_output_refs() == expected
            assert read_active_run_refs(run, store) == ((environment_base_ref,), expected)
            for field, changed in (
                ("inputs", [profile_forgery]),
                ("inputs", []),
                ("outputs", [environment_ref, registry.bundle_ref]),
                ("outputs", [registry.bundle_ref, forged_accessor]),
                ("outputs", [registry.bundle_ref, extra_field_ref]),
                ("outputs", [*expected, environment_ref]),
            ):
                live = getattr(run.run_manifest, field)
                original = list(live)
                try:
                    live[:] = changed
                    with pytest.raises(
                        _FinalizeRecoveryError, match="run_owner_refs_trace_manifest_mismatch"
                    ):
                        run.read_runtime_owner_output_refs()
                    with pytest.raises(
                        _FinalizeRecoveryError, match="run_owner_refs_trace_manifest_mismatch"
                    ):
                        read_active_run_refs(run, store)
                finally:
                    live[:] = original
        finally:
            run.run_manifest.environment_manifest_ref = environment_ref
            run.finalize(status="ok")
