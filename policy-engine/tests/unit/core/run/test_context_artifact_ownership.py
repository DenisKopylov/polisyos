"""Check the scope of artifacts recorded by a tenant run."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactOwnershipError, FileSystemCAS, PutOptions
from polisyos.core.run.context import RunContext, recover_pending_run_finalize
from polisyos.core.security import tenant_scope
from polisyos.core.trace.record import TraceRecord
from polisyos.runtime.http.resilience import guard_runtime_cas

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "has_foreign_default", [False, True], ids=["no-default", "foreign-default"]
)
def test_output_does_not_widen_selected_manifest_ownership(
    tmp_path: Path, has_foreign_default: bool
) -> None:
    payload = b"a shared result"
    target = FileSystemCAS(tmp_path / "target")
    writer = target.for_tenant("tenant-a", "cell-a")
    other = target.for_tenant("tenant-a", "cell-b")
    options = PutOptions(kind="test.selected", media_type="text/plain")
    foreign = None
    if has_foreign_default:
        foreign = other.put_bytes(
            payload,
            PutOptions(kind="test.foreign", media_type="text/plain"),
            return_selected_profile=True,
        )
        ref = writer.put_bytes(payload, options, return_selected_profile=True)
        assert foreign.artifact_id == ref.artifact_id
    else:
        source = FileSystemCAS(tmp_path / "source").for_tenant("tenant-a", "cell-a")
        ref = source.put_bytes(payload, options, return_selected_profile=True)
        transfer = source.export_subgraph([ref], tmp_path / "transfer", compress=False)
        writer.import_subgraph(transfer.output_path, verify_integrity=True)
    assert writer.get_bytes(ref) == payload
    with pytest.raises(ArtifactOwnershipError):
        writer.get_manifest(ref.artifact_id)

    registry = writer.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    run = RunContext.start(writer, registry, tenant_id="tenant-a", cell_id="cell-a")
    try:
        run.add_output(ref)
        assert run.run_manifest.outputs == [ref]
        assert run.trace_path is not None
        trace_after = run.trace_path.read_bytes()
        event = TraceRecord.model_validate_json(trace_after.splitlines()[-1])
        assert event.event == "RUN_OUTPUT_ADDED"
        assert event.refs.outputs == [ref]
        assert writer.get_bytes(ref) == payload
        with pytest.raises(ArtifactOwnershipError):
            writer.get_manifest(ref.artifact_id)

        assert ref.manifest_profile_sha256 is not None
        missing = ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
        default = ref.model_copy(update={"manifest_profile_sha256": None})
        refused = [missing, default] if foreign is None else [missing, default, foreign]
        for unavailable in refused:
            with pytest.raises((ArtifactOwnershipError, FileNotFoundError)):
                run.add_output(unavailable)
            with pytest.raises((ArtifactOwnershipError, FileNotFoundError)):
                writer.get_manifest(unavailable)
        if foreign is not None:
            assert other.get_manifest(foreign.artifact_id).kind == "test.foreign"
        assert run.run_manifest.outputs == [ref]
        assert run.trace_path.read_bytes() == trace_after
    finally:
        run.suspend_for_resume()


def test_unscoped_run_store_does_not_admit_foreign_view(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = store.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    foreign = store.for_tenant("tenant-a", "cell-b").put_bytes(
        b"another cell's result",
        PutOptions(kind="test.foreign", media_type="text/plain"),
        return_selected_profile=True,
    )
    run = RunContext.start(store, registry, tenant_id="tenant-a", cell_id="cell-a")
    try:
        assert run.trace_path is not None
        before = run.trace_path.read_bytes()
        with pytest.raises(ArtifactOwnershipError):
            run.add_output(foreign)
        assert run.run_manifest.outputs == []
        assert run.trace_path.read_bytes() == before
    finally:
        run.suspend_for_resume()


def test_run_start_refuses_a_store_bound_to_another_cell(tmp_path: Path) -> None:
    other = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", "cell-b")
    registry = other.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    run_dir = tmp_path / "refused"
    with pytest.raises(ArtifactOwnershipError):
        RunContext.start(other, registry, run_dir=run_dir, tenant_id="tenant-a", cell_id="cell-a")
    assert not run_dir.exists()


@pytest.mark.parametrize("completion", ["finalize", "recover", "unrelated-snapshot"])
def test_run_writes_its_terminal_view_as_owner_when_the_registry_is_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completion: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = store.for_tenant("tenant-a", "cell-a")
    registry = owner.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    run_dir = tmp_path / "run"
    run = RunContext.start(store, registry, run_dir=run_dir, tenant_id="tenant-a", cell_id="cell-a")
    run.update_manifest(execution_profile="owned-run")
    if completion != "finalize":

        def interrupt_before_manifest(*args: object, **kwargs: object) -> None:
            raise OSError("interrupted before terminal manifest write")

        with monkeypatch.context() as patch:
            patch.setattr(FileSystemCAS, "put_json", interrupt_before_manifest)
            with pytest.raises(OSError, match="interrupted before terminal manifest write"):
                run.finalize()
        journal = run_dir / ".finalize-journal.json"
        assert journal.is_file()
        if completion == "unrelated-snapshot":
            unrelated = RunContext.start(owner, registry, tenant_id="tenant-a", cell_id="cell-a")
            try:
                assert unrelated.trace_path is not None
                other_start = TraceRecord.model_validate_json(unrelated.trace_path.read_bytes())
            finally:
                unrelated.suspend_for_resume()
            trace_path = run_dir / "trace.jsonl"
            lines = trace_path.read_text().splitlines(keepends=True)
            started = TraceRecord.model_validate_json(lines[0])
            wrong_start = started.model_copy(
                update={"ts": other_start.ts, "refs": other_start.refs}
            )
            lines[0] = wrong_start.model_dump_json(exclude_none=True) + "\n"
            trace_path.write_text("".join(lines))
            before = journal.read_bytes()
            with pytest.raises(ValueError, match="run_resume_owner_snapshot_scope_mismatch"):
                recover_pending_run_finalize(store, run_dir)
            assert journal.read_bytes() == before
            assert trace_path.read_text() == "".join(lines)
            return
        ref = recover_pending_run_finalize(store, run_dir)
        assert ref is not None
    else:
        ref = run.finalize()

    assert run.store is store
    assert ref.manifest_profile_sha256 is not None
    assert owner.verify(ref).ok
    assert (
        owner.get_manifest(ref).inputs[0].manifest_profile_sha256
        == registry.manifest_profile_sha256
    )
    with pytest.raises(ArtifactOwnershipError):
        store.for_tenant("tenant-a", "cell-b").get_manifest(ref)
    assert not (run_dir / ".finalize-journal.json").exists()


def test_legacy_output_records_default_claim_in_run_scope(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = store.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    ref = store.put_bytes(
        b"a legacy result", PutOptions(kind="test.legacy", media_type="text/plain")
    )
    assert ref.manifest_profile_sha256 is None
    reader = store.for_tenant("tenant-a", "cell-a")
    with pytest.raises(ArtifactOwnershipError):
        reader.get_manifest(ref.artifact_id)

    run = RunContext.start(store, registry, tenant_id="tenant-a", cell_id="cell-a")
    try:
        run.add_output(ref)
        assert run.run_manifest.outputs == [ref]
        assert reader.get_bytes(ref.artifact_id) == b"a legacy result"
        terminal = run.finalize()
    finally:
        if run._active_lease is not None:
            run.suspend_for_resume()
    assert store.verify(terminal).ok
    with pytest.raises(ArtifactOwnershipError):
        reader.get_manifest(terminal)
    with pytest.raises(ArtifactOwnershipError):
        reader.get_manifest(terminal.artifact_id)


def test_guarded_run_uses_its_artifact_owner_without_broadening_scope(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = store.for_tenant("tenant-a", "cell-a")
    other = store.for_tenant("tenant-a", "cell-b")
    registry = owner.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    payload = b"shared result"
    sibling = other.put_bytes(payload, PutOptions(kind="test.sibling", media_type="text/plain"))
    selected = owner.put_bytes(
        payload,
        PutOptions(kind="test.selected", media_type="text/plain"),
        return_selected_profile=True,
    )
    assert sibling.artifact_id == selected.artifact_id

    guarded = guard_runtime_cas(store.with_ambient_ownership_enforcement())
    try:
        with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
            run = RunContext.start(guarded, registry, tenant_id="tenant-a", cell_id="cell-a")
            try:
                run.add_output(selected)
                with pytest.raises(ArtifactOwnershipError):
                    run.add_output(sibling)
                assert run.run_manifest.outputs == [selected]
                with pytest.raises(ArtifactOwnershipError):
                    owner.get_manifest(sibling)
                terminal = run.finalize()
            finally:
                if run._active_lease is not None:
                    run.suspend_for_resume()
            with pytest.raises(ArtifactOwnershipError):
                RunContext.start(guarded, registry, tenant_id="tenant-a", cell_id="cell-b")
        assert run.store is guarded
        assert owner.verify(terminal).ok
        assert other.get_bytes(sibling) == payload
    finally:
        guarded.close()
