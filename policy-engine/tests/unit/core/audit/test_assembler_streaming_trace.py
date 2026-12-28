"""Audit fallback reads the complete trace without retaining its whole body."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactIntegrityError, FileSystemCAS, InputRef, PutOptions
from polisyos.core.audit._assembler_core import AuditPackageAssembler
from polisyos.core.audit._assembler_errors import IncompleteAuditError
from polisyos.core.audit.models import ExportOptions
from polisyos.core.run.manifest import RunManifest
from polisyos.core.trace.record import TraceRecord, TraceRefs


def test_trace_fallback_streams_roots_and_refuses_a_missing_or_corrupted_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    refs = [
        store.put_bytes(
            f"artifact-{index}".encode(),
            PutOptions(kind="test.audit", media_type="text/plain"),
        )
        for index in range(8)
    ]
    run_dir = tmp_path / "runs" / "run"
    run_dir.mkdir(parents=True)
    manifest = RunManifest(
        run_id="run",
        registry_bundle=refs[0],
        status="completed",
        finished_at=datetime.now(UTC),
    )
    (run_dir / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    events = [
        TraceRecord(run_id="run", phase="test", event="NODE_OK", refs=TraceRefs(outputs=[ref]))
        for ref in refs
    ]
    # Repeated outputs represent repeated trace events, not additional roots.
    events.extend(events[:2])
    trace = run_dir / "trace.jsonl"
    trace.write_text("".join(event.model_dump_json() + "\n" for event in events), encoding="utf-8")
    original_read_text = Path.read_text

    def prohibit_full_trace(path: Path, *args: object, **kwargs: object) -> str:
        if path == trace:
            raise AssertionError("trace must be read as a stream")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", prohibit_full_trace)
    assembler = AuditPackageAssembler(cas=store, runs_dir=run_dir.parent)
    selected = assembler._load_run_data("run").roots
    assert selected == sorted((ref.artifact_id for ref in refs), key=lambda item: item.hex)
    closure, _, _ = assembler._resolve_transitive_closure(selected)
    assert closure == selected

    with trace.open("a", encoding="utf-8") as stream:
        stream.write("{corrupted record}\n")
    with pytest.raises(IncompleteAuditError, match="Invalid run trace record at line 11"):
        assembler._load_run_data("run")

    foreign = events[-1].model_copy(update={"run_id": "other"})
    trace.write_text(foreign.model_dump_json() + "\n", encoding="utf-8")
    with pytest.raises(IncompleteAuditError, match="Run trace owner mismatch at line 1"):
        assembler._load_run_data("run")

    trace.write_bytes(b"\xff\n")
    with pytest.raises(IncompleteAuditError, match="Run trace is not valid UTF-8"):
        assembler._load_run_data("run")

    trace.write_text("".join(event.model_dump_json() + "\n" for event in events), encoding="utf-8")
    store._member_path(refs[-1].artifact_id, "blob", None).unlink()
    with pytest.raises(IncompleteAuditError, match="Missing/corrupted artifacts"):
        assembler._resolve_transitive_closure(assembler._load_run_data("run").roots)


def test_transitive_closure_uses_verified_inventory_and_deduplicates_a_diamond(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    shared = store.put_bytes(
        b"shared",
        PutOptions(kind="test.audit", media_type="text/plain"),
    )
    left = store.put_bytes(
        b"left",
        PutOptions(
            kind="test.audit",
            media_type="text/plain",
            inputs=[InputRef(artifact_id=shared.artifact_id, role="shared")],
        ),
    )
    right = store.put_bytes(
        b"right",
        PutOptions(
            kind="test.audit",
            media_type="text/plain",
            inputs=[InputRef(artifact_id=shared.artifact_id, role="shared")],
        ),
    )
    root_left = store.put_bytes(
        b"root-left",
        PutOptions(
            kind="test.audit",
            media_type="text/plain",
            inputs=[
                InputRef(artifact_id=left.artifact_id, role="left"),
                InputRef(artifact_id=shared.artifact_id, role="shared"),
            ],
        ),
    )
    root_right = store.put_bytes(
        b"root-right",
        PutOptions(
            kind="test.audit",
            media_type="text/plain",
            inputs=[
                InputRef(artifact_id=right.artifact_id, role="right"),
                InputRef(artifact_id=shared.artifact_id, role="shared"),
            ],
        ),
    )

    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=tmp_path / "runs",
        options=ExportOptions(max_nodes=5),
    )
    closure, manifests, warnings = assembler._resolve_transitive_closure(
        [root_left.artifact_id, root_right.artifact_id]
    )

    expected = sorted(
        (
            shared.artifact_id,
            left.artifact_id,
            right.artifact_id,
            root_left.artifact_id,
            root_right.artifact_id,
        ),
        key=lambda item: item.hex,
    )
    assert closure == expected
    assert set(manifests) == {item.hex for item in expected}
    assert warnings == []


def test_transitive_closure_budget_is_global_across_roots(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    left_leaf = store.put_bytes(
        b"left-leaf",
        PutOptions(kind="test.audit", media_type="text/plain"),
    )
    right_leaf = store.put_bytes(
        b"right-leaf",
        PutOptions(kind="test.audit", media_type="text/plain"),
    )
    left_root = store.put_bytes(
        b"left-root",
        PutOptions(
            kind="test.audit",
            media_type="text/plain",
            inputs=[InputRef(artifact_id=left_leaf.artifact_id, role="leaf")],
        ),
    )
    right_root = store.put_bytes(
        b"right-root",
        PutOptions(
            kind="test.audit",
            media_type="text/plain",
            inputs=[InputRef(artifact_id=right_leaf.artifact_id, role="leaf")],
        ),
    )
    assembler = AuditPackageAssembler(
        cas=store,
        runs_dir=tmp_path / "runs",
        options=ExportOptions(max_nodes=3),
    )

    with pytest.raises(IncompleteAuditError, match="exceeded max_nodes=3"):
        assembler._resolve_transitive_closure([left_root.artifact_id, right_root.artifact_id])


@pytest.mark.parametrize("inventory_result", ["missing", "stale", "duplicate"])
def test_transitive_closure_does_not_promote_missing_or_stale_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inventory_result: str,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    root = store.put_bytes(
        b"root",
        PutOptions(kind="test.audit", media_type="text/plain"),
    )
    assembler = AuditPackageAssembler(cas=store, runs_dir=tmp_path / "runs")
    monkeypatch.setattr(store, "_can_use_verified_inventory_cursor", lambda: True)

    if inventory_result == "missing":
        monkeypatch.setattr(store, "_iter_verified_artifact_ids", lambda: iter(()))
        message = "omitted dependency closure members"
    elif inventory_result == "duplicate":
        monkeypatch.setattr(
            store,
            "_iter_verified_artifact_ids",
            lambda: iter((root.artifact_id, root.artifact_id)),
        )
        message = "repeated closure member"
    else:

        def stale_inventory():
            yield root.artifact_id
            raise ArtifactIntegrityError("cas_verified_inventory_changed_during_iteration")

        monkeypatch.setattr(store, "_iter_verified_artifact_ids", stale_inventory)
        message = "changed; closure is not established"

    with pytest.raises(IncompleteAuditError, match=message):
        assembler._resolve_transitive_closure([root.artifact_id])
