"""Behavioral tests for the owned finite JSONL source mutation boundary."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.contracts.cursor import PartitionCursorState, PartitionSourceProgress
from polisyos.core.security import AccessScope, reset_current_access_scope, set_current_access_scope
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.cursor_store import CursorStore, CursorStoreConflict
from polisyos.fabric.ingestion.finite_source_owner import (
    FiniteJsonlSourceOwner,
    FiniteSourceOwnerError,
)
from polisyos.fabric.ingestion.partition_capture import (
    capture_verified_partition_source,
    verify_partition_capture_successor,
)
from polisyos.fabric.ingestion.source_progress import (
    FiniteSourceProgressReader,
    SourceProgressResourceProfile,
)
from polisyos.ir.connectors import DataVersion, VersionStrategy
from tests._helpers.source_progress import SOURCE_TIME, finite_source_reader

if TYPE_CHECKING:
    from collections.abc import Iterator
    from multiprocessing.connection import Connection


TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
CELL_ID = "018f47a0-0000-7000-8000-000000000001"
PUBLISHER_SPIFFE_ID = "spiffe://policyos.test/source/publisher"
CAPTURE_SPIFFE_ID = "spiffe://policyos.test/source/capture"


@contextmanager
def _actor(spiffe_id: str) -> Iterator[None]:
    token = set_current_access_scope(
        AccessScope.for_service(
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
            spiffe_id=spiffe_id,
        )
    )
    try:
        yield
    finally:
        reset_current_access_scope(token)


def _source_owner(root: Path) -> tuple[FiniteSourceProgressReader, ConnectionConfig]:
    """Bind a synthetic contract to a fresh, initially empty controlled root."""
    root = root.resolve()
    root.mkdir(parents=True)
    template_root = root.parent / "contract-template"
    initial = finite_source_reader(
        template_root,
        connector_id="owner.finite_jsonl",
        dataset_id="events",
        schema_id="owner.finite_jsonl.events",
        snapshots=[("0", [_row("template", 0)])],
        event_fields=("event_id",),
        version_fields=("source_version",),
        transport_path=template_root / "events.jsonl",
        version_strategy=VersionStrategy.REVISION,
    )
    contract = initial.source_contract.model_copy(
        update={
            "source": initial.source_contract.source.model_copy(
                update={"profile_id": "owned_finite_jsonl"}
            ),
            "replay": initial.source_contract.replay.model_copy(
                update={"fixture_ref": "history.json"}
            ),
        }
    )
    extension = initial.extension.model_copy(
        update={
            "source_contract_content_hash": contract.content_hash,
            "transport_fixture_ref": "events.jsonl",
        }
    )
    reader = FiniteSourceProgressReader(root, contract, extension)
    assert reader.source_contract.source.profile_id == "owned_finite_jsonl"
    assert not (root / "history.json").exists()
    assert not (root / "events.jsonl").exists()
    return reader, ConnectionConfig(url=(root / "events.jsonl").as_uri())


def _owner(reader: FiniteSourceProgressReader) -> FiniteJsonlSourceOwner:
    return FiniteJsonlSourceOwner(
        reader,
        tenant_id=TENANT_ID,
        cell_id=CELL_ID,
        publisher_spiffe_id=PUBLISHER_SPIFFE_ID,
        capture_spiffe_id=CAPTURE_SPIFFE_ID,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _version(revision: int) -> DataVersion:
    return DataVersion(
        strategy=VersionStrategy.REVISION,
        value=str(revision),
        timestamp=SOURCE_TIME + timedelta(seconds=revision),
    )


def _row(event_id: str, revision: int, material: str | None = None) -> dict[str, str]:
    return {
        "event_id": event_id,
        "source_version": str(revision),
        "material": material if material is not None else f"material-{revision}",
    }


def _partition_state(revision: int, cardinality: int) -> PartitionCursorState:
    return PartitionCursorState(
        plan_id="owned-jsonl-plan",
        partition_id="all-events",
        connector_id="owner.finite_jsonl",
        dataset_id="events",
        partition_key="default",
        source_cursor=str(revision),
        expected_cardinality=cardinality,
        status="succeeded",
        updated_at=datetime(2026, 12, 4, tzinfo=UTC),
    )


def _progress(state: PartitionCursorState) -> PartitionSourceProgress:
    assert state.source_cursor is not None
    assert state.expected_cardinality is not None
    return PartitionSourceProgress(
        plan_id=state.plan_id,
        partition_id=state.partition_id,
        connector_id=state.connector_id,
        dataset_id=state.dataset_id,
        partition_key=state.partition_key,
        source_cursor=state.source_cursor,
        cardinality=state.expected_cardinality,
        recorded_at=state.updated_at,
    )


def _capture_and_commit(
    *,
    owner: FiniteJsonlSourceOwner,
    reader: FiniteSourceProgressReader,
    connection: ConnectionConfig,
    cursors: CursorStore,
    store: FileSystemCAS,
    revision: int,
    cardinality: int,
    expected_prior_ref: ArtifactRef | None,
    expected_history_sha256: str,
) -> tuple[ArtifactRef, ArtifactRef, str, str]:
    state = _partition_state(revision, cardinality)
    with _actor(CAPTURE_SPIFFE_ID):
        with owner.hold_current_generation(
            expected_history_sha256=expected_history_sha256,
            connection=connection,
        ) as frame:
            assert frame.current.version.value == str(revision)
            attempt = cursors.begin_partition_attempt(
                state,
                expected_prior_ref=expected_prior_ref,
                source_reader=reader,
                connection=connection,
            )
            capture_ref = capture_verified_partition_source(
                store,
                reader=reader,
                connection=connection,
                attempt_id=attempt.attempt_id,
            )
            commit_ref = cursors.compare_and_commit_partition_state(
                _progress(state),
                expected_prior_ref=expected_prior_ref,
                attempt_fence=attempt,
                verified_receipt=capture_ref,
                source_reader=reader,
                connection=connection,
            )
            assert commit_ref.manifest_profile_sha256 is not None
            receipt = cursors.load_partition_commit(commit_ref)
            assert receipt.capture_ref == capture_ref
            return capture_ref, commit_ref, attempt.capture_scope_sha256, receipt.attempt.attempt_id


def test_managed_owner_uses_selected_profile_for_large_history_and_transport(
    tmp_path: Path,
) -> None:
    reader, connection = _source_owner(tmp_path / "owned-source")
    profile = SourceProgressResourceProfile(
        profile_id="owned_finite_large_test",
        version="test-1",
        max_fixture_bytes=12 * 1024 * 1024,
        max_working_memory_bytes=256 * 1024 * 1024,
    )
    reader = replace(reader, resource_profile=profile)
    owner = _owner(reader)
    row = _row("large", 1, "x" * (9 * 1024 * 1024))

    with _actor(PUBLISHER_SPIFFE_ID):
        marker = owner.publish_event(
            expected_history_sha256=None,
            version=_version(1),
            row=row,
        )
    assert reader.fixture_path.stat().st_size > 8 * 1024 * 1024

    with _actor(CAPTURE_SPIFFE_ID):
        with owner.hold_current_generation(
            expected_history_sha256=marker,
            connection=connection,
        ) as frame:
            assert frame.resource_profile == profile
            assert frame.current.rows[0]["material"] == row["material"]
            assert frame.transport_payload_verified


def _spawn_publish(
    reader: FiniteSourceProgressReader,
    expected_history_sha256: str,
    channel: Connection,
) -> None:
    """Attempt one real cross-process append while the capture side holds a cut."""
    channel.send("attempting")
    try:
        import fcntl

        lock_path = reader.source_root / ".finite-owner.lock"
        with lock_path.open("r+b") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                channel.send("blocked_on_native_owner_lock")
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                channel.send("owner_lock_was_free")
        with _actor(PUBLISHER_SPIFFE_ID):
            digest = _owner(reader).publish_event(
                expected_history_sha256=expected_history_sha256,
                version=_version(2),
                row=_row("two", 2),
            )
        channel.send(("published", digest))
    except BaseException as exc:  # surfaced in the parent test process
        channel.send(("error", type(exc).__name__, str(exc)))
    finally:
        channel.close()


def test_two_cap_commits_hold_exact_generation_and_exclude_a_spawned_writer(
    tmp_path: Path,
) -> None:
    reader, connection = _source_owner(tmp_path / "owned-source")
    owner = _owner(reader)
    from polisyos.fabric.storage.tenant_cas import tenant_scoped_cas_root

    store = FileSystemCAS(tenant_scoped_cas_root(tmp_path / "cas", TENANT_ID))
    cursors = CursorStore(store)
    transport = reader.source_root / "events.jsonl"

    with _actor(PUBLISHER_SPIFFE_ID):
        first_marker = owner.publish_event(
            expected_history_sha256=None,
            version=_version(1),
            row=_row("one", 1),
        )
    assert first_marker == _sha256(reader.fixture_path)
    original_inode = transport.stat().st_ino
    first_bytes = transport.read_bytes()
    with (
        _actor(PUBLISHER_SPIFFE_ID),
        pytest.raises(FiniteSourceOwnerError, match="row version differs from its generation"),
    ):
        owner.publish_event(
            expected_history_sha256=first_marker, version=_version(2), row=_row("mismatch", 3)
        )
    assert _sha256(reader.fixture_path) == first_marker and transport.read_bytes() == first_bytes

    first_capture, first_commit, capture_scope, _ = _capture_and_commit(
        owner=owner,
        reader=reader,
        connection=connection,
        cursors=cursors,
        store=store,
        revision=1,
        cardinality=1,
        expected_prior_ref=None,
        expected_history_sha256=first_marker,
    )

    context = multiprocessing.get_context("spawn")
    parent_pipe, child_pipe = context.Pipe(duplex=True)
    writer = context.Process(
        target=_spawn_publish,
        args=(reader, first_marker, child_pipe),
    )
    writer_started = False
    try:
        with _actor(CAPTURE_SPIFFE_ID):
            with owner.hold_current_generation(
                expected_history_sha256=first_marker,
                connection=connection,
            ) as frame:
                assert frame.current.version.value == "1"
                writer.start()
                writer_started = True
                child_pipe.close()
                assert parent_pipe.poll(10), "spawned publisher did not reach its lock probe"
                assert parent_pipe.recv() == "attempting"
                assert parent_pipe.poll(10), "spawned publisher did not report lock contention"
                assert parent_pipe.recv() == "blocked_on_native_owner_lock"
                assert writer.is_alive(), "publisher should block behind the held source generation"
                assert not parent_pipe.poll(0.2), (
                    "blocked publisher must not publish inside the hold"
                )
        writer.join(timeout=10)
        if writer.is_alive():
            writer.terminate()
            writer.join(timeout=5)
            pytest.fail("spawned publisher did not resume after the generation hold was released")
        assert parent_pipe.poll(10), "spawned publisher did not report its publication result"
        publish_result = parent_pipe.recv()
    finally:
        child_pipe.close()
        if writer_started and writer.is_alive():
            writer.terminate()
            writer.join(timeout=5)
        parent_pipe.close()
    assert publish_result[0] == "published", publish_result
    second_marker = publish_result[1]
    assert second_marker == _sha256(reader.fixture_path)
    assert transport.stat().st_ino == original_inode

    second_capture, second_commit, second_scope, _ = _capture_and_commit(
        owner=owner,
        reader=reader,
        connection=connection,
        cursors=cursors,
        store=store,
        revision=2,
        cardinality=2,
        expected_prior_ref=first_commit,
        expected_history_sha256=second_marker,
    )
    assert first_capture != second_capture
    assert first_commit != second_commit
    assert first_commit.manifest_profile_sha256 is not None
    assert second_commit.manifest_profile_sha256 is not None
    assert capture_scope == second_scope
    assert transport.stat().st_ino == original_inode

    with _actor(CAPTURE_SPIFFE_ID):
        assert cursors.load_partition_commit(first_commit).capture_ref == first_capture
        assert verify_partition_capture_successor(
            store, prior_ref=first_capture, current_ref=second_capture
        )
        with pytest.raises(FiniteSourceOwnerError):
            with owner.hold_current_generation(
                expected_history_sha256=first_marker,
                connection=connection,
            ):
                pytest.fail("stale exact history marker must not yield a generation")
        with pytest.raises(CursorStoreConflict):
            with cursors.hold_committed_partition_frontier(
                plan_id="owned-jsonl-plan",
                partition_id="all-events",
                expected_ref=first_commit,
                expected_scope_sha256=capture_scope,
            ):
                pytest.fail("older exact CAP ref must not remain the committed frontier")

    with _actor(PUBLISHER_SPIFFE_ID):
        with pytest.raises(FiniteSourceOwnerError):
            with owner.hold_current_generation(
                expected_history_sha256=second_marker,
                connection=connection,
            ):
                pytest.fail("publisher identity must not enter the capture hold")


def test_partial_fsync_requires_exact_recovery_and_refuses_a_decoy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.fabric.ingestion.finite_source_owner as owner_module

    reader, connection = _source_owner(tmp_path / "owned-source")
    owner = _owner(reader)
    transport = reader.source_root / "events.jsonl"

    with _actor(PUBLISHER_SPIFFE_ID):
        prefix_marker = owner.publish_event(
            expected_history_sha256=None,
            version=_version(1),
            row=_row("one", 1),
        )
    original_inode = transport.stat().st_ino
    older_prefix = transport.read_bytes()
    assert older_prefix
    assert transport.stat().st_ino == original_inode

    real_append_fsync = owner_module._append_fsync
    injected_fault: dict[str, str] = {}

    def append_partial_then_fail(path: Path, suffix: bytes) -> None:
        partial = suffix[: max(1, len(suffix) // 2)]
        with Path(path).open("ab") as stream:
            stream.write(partial)
            stream.flush()
            os.fsync(stream.fileno())
        injected_fault.update(
            {
                "expected_history_sha256": prefix_marker,
                "suffix_sha256": hashlib.sha256(suffix).hexdigest(),
                "partial_sha256": hashlib.sha256(partial).hexdigest(),
            }
        )
        raise OSError("injected after durable partial JSONL suffix")

    monkeypatch.setattr(owner_module, "_append_fsync", append_partial_then_fail)
    with _actor(PUBLISHER_SPIFFE_ID):
        with pytest.raises(OSError, match="injected after durable partial JSONL suffix"):
            owner.publish_event(
                expected_history_sha256=prefix_marker,
                version=_version(2),
                row=_row("two", 2),
            )
    assert injected_fault["expected_history_sha256"] == prefix_marker
    assert len(injected_fault["suffix_sha256"]) == 64
    assert len(injected_fault["partial_sha256"]) == 64
    assert transport.read_bytes().startswith(older_prefix)
    assert _sha256(reader.fixture_path) == prefix_marker

    with _actor(CAPTURE_SPIFFE_ID), pytest.raises(FiniteSourceOwnerError):
        with owner.hold_current_generation(
            expected_history_sha256=prefix_marker,
            connection=connection,
        ):
            pytest.fail("a matching history marker cannot bless partial physical transport")

    with _actor(PUBLISHER_SPIFFE_ID), pytest.raises(FiniteSourceOwnerError):
        owner.publish_event(
            expected_history_sha256=prefix_marker,
            version=_version(2),
            row=_row("two", 2, material="decoy"),
        )

    monkeypatch.setattr(owner_module, "_append_fsync", real_append_fsync)
    with _actor(PUBLISHER_SPIFFE_ID):
        recovered_marker = owner.publish_event(
            expected_history_sha256=prefix_marker,
            version=_version(2),
            row=_row("two", 2),
        )
    assert recovered_marker == _sha256(reader.fixture_path)
    assert transport.read_bytes().startswith(older_prefix)
    actual_lines = [json.loads(line) for line in transport.read_bytes().splitlines()]
    assert actual_lines == [_row("one", 1), _row("two", 2)]
    assert transport.stat().st_ino == original_inode
    recovered_length = len(transport.read_bytes())
    with _actor(PUBLISHER_SPIFFE_ID):
        retry_marker = owner.publish_event(
            expected_history_sha256=prefix_marker,
            version=_version(2),
            row=_row("two", 2),
        )
    assert retry_marker == recovered_marker
    assert len(transport.read_bytes()) == recovered_length

    with _actor(CAPTURE_SPIFFE_ID):
        with owner.hold_current_generation(
            expected_history_sha256=recovered_marker,
            connection=connection,
        ) as frame:
            assert frame.current.rows == (_row("one", 1), _row("two", 2))
            assert frame.transport_bytes == transport.read_bytes()

    # Preserve event identity and revision while changing material bytes.
    tampered = transport.read_bytes().replace(b"material-2", b"material-x", 1)
    assert tampered != transport.read_bytes()
    transport.write_bytes(tampered)
    assert _sha256(reader.fixture_path) == recovered_marker
    with _actor(CAPTURE_SPIFFE_ID), pytest.raises(FiniteSourceOwnerError):
        with owner.hold_current_generation(
            expected_history_sha256=recovered_marker,
            connection=connection,
        ):
            pytest.fail("the unchanged history marker must not bless altered same-key bytes")
