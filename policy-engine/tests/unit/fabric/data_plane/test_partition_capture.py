"""Finite partition captures bind a local transport to a persisted full witness."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.tenant_context import (
    clear_tenant_context,
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.ingestion.partition_capture import (
    capture_verified_partition_source,
    read_verified_partition_capture,
    require_current_partition_capture,
    resolve_partition_capture_access_scope,
    resolve_partition_capture_actor,
    resolve_partition_capture_scope,
    verify_partition_capture_successor,
)
from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader
from polisyos.ir.connectors import VersionStrategy
from tests._helpers.source_progress import finite_source_reader, write_source_history


def _row(event_id: str, source_version: str, amount: int) -> dict[str, object]:
    return {
        "event_id": event_id,
        "source_version": source_version,
        "amount": amount,
    }


def _jsonl(row: dict[str, object], cursor: int) -> str:
    import json

    return json.dumps({**row, "cursor": cursor}, separators=(",", ":"))


def _case(
    tmp_path: Path,
    *,
    snapshots: list[tuple[str, list[dict[str, object]]]],
) -> tuple[FileSystemCAS, FiniteSourceProgressReader, ConnectionConfig, Path]:
    root = tmp_path / "source"
    root.mkdir(parents=True)
    transport = root / "progress" / "connector.jsonl"
    transport.parent.mkdir(parents=True)
    transport.write_text(
        "\n".join(_jsonl(row, index) for index, row in enumerate(snapshots[-1][1], 1)) + "\n",
        encoding="utf-8",
    )
    reader = finite_source_reader(
        root,
        connector_id="fixture.partitioned",
        dataset_id="events",
        schema_id="fixture.partitioned.events",
        snapshots=snapshots,
        event_fields=("event_id",),
        version_fields=("source_version",),
        transport_path=transport,
        transport_fields=("cursor",),
        version_strategy=VersionStrategy.REVISION,
    )
    return (
        FileSystemCAS(tmp_path / "cas"),
        reader,
        ConnectionConfig(url=transport.as_uri()),
        transport,
    )


def _capture(
    store: FileSystemCAS,
    reader: FiniteSourceProgressReader,
    connection: ConnectionConfig,
    attempt: str,
) -> ArtifactRef:
    return capture_verified_partition_source(
        store,
        reader=reader,
        connection=connection,
        attempt_id=attempt,
    )


def test_access_scope_is_resolved_without_legacy_contextvars() -> None:
    scope = AccessScope.for_service(
        tenant_id="tenant-access",
        cell_id="cell-access",
        spiffe_id="spiffe://policyos/test",
    )

    with clear_tenant_context():
        token = set_current_access_scope(scope)
        try:
            assert resolve_partition_capture_access_scope() == (
                "tenant-access",
                "cell-access",
            )
        finally:
            reset_current_access_scope(token)


def test_current_capture_rejects_same_marker_jsonl_byte_change(tmp_path: Path) -> None:
    row = _row("one", "1", 10)
    store, reader, connection, transport = _case(tmp_path, snapshots=[("1", [row])])
    ref = _capture(store, reader, connection, "attempt-one")
    capture = read_verified_partition_capture(store, ref)

    # The source reader's finite JSONL predicate keys the whole event/version
    # universe; the currentness gate must additionally bind the exact bytes.
    changed = _row("one", "1", 11)
    transport.write_text(_jsonl(changed, 1) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="current_source_mismatch"):
        require_current_partition_capture(capture, reader=reader, connection=connection)


def test_actor_hash_is_private_and_currentness_binds_actor_not_source_scope(
    tmp_path: Path,
) -> None:
    row = _row("one", "1", 10)
    store, reader, connection, _transport = _case(tmp_path, snapshots=[("1", [row])])
    actor_a = AccessScope.for_service(
        tenant_id="tenant-a",
        cell_id="cell-a",
        spiffe_id="spiffe://policyos/source-owner-a",
    )
    actor_b = AccessScope.for_service(
        tenant_id="tenant-a",
        cell_id="cell-a",
        spiffe_id="spiffe://policyos/source-owner-b",
    )

    with clear_tenant_context():
        token_a = set_current_access_scope(actor_a)
        try:
            reserved_scope = resolve_partition_capture_scope(reader=reader, connection=connection)
            actor_a_hash = resolve_partition_capture_actor()
            ref = _capture(store, reader, connection, "attempt-actor-a")
            capture = read_verified_partition_capture(store, ref)
            assert capture.actor_sha256 == actor_a_hash
            assert actor_a_hash is not None
            assert b"spiffe://policyos/source-owner-a" not in store.get_bytes(ref)

            token_b = set_current_access_scope(actor_b)
            try:
                assert (
                    resolve_partition_capture_scope(reader=reader, connection=connection)
                    == reserved_scope
                )
                assert resolve_partition_capture_actor() != actor_a_hash
                # Archival reads remain available in the same tenant/cell.
                assert read_verified_partition_capture(store, ref) == capture
                with pytest.raises(ValueError, match="current_source_mismatch"):
                    require_current_partition_capture(capture, reader=reader, connection=connection)
            finally:
                reset_current_access_scope(token_b)
        finally:
            reset_current_access_scope(token_a)


def test_capture_binds_actual_transport_and_full_persisted_owner_cut(tmp_path: Path) -> None:
    first = _row("one", "1", 10)
    second = _row("two", "2", 20)
    store, reader, connection, _transport = _case(
        tmp_path,
        snapshots=[("1", [first]), ("2", [first, second])],
    )

    with tenant_scope(None, tenant_id="tenant-a", cell_id="cell-a"):
        reserved_scope = resolve_partition_capture_scope(reader=reader, connection=connection)
        ref = _capture(store, reader, connection, "attempt-two")
        capture = read_verified_partition_capture(store, ref)

    assert ref.manifest_profile_sha256 is not None
    assert capture.scope_sha256 == reserved_scope
    assert capture.attempt_id == "attempt-two"
    assert capture.admission_scope == "finite_source_fixture"
    assert capture.production_currentness == "not_established"
    assert capture.tenant_id == "tenant-a"
    assert capture.cell_id == "cell-a"
    assert capture.source_versions == ("1", "2")
    assert len(capture.source_cut_hashes) == 2
    assert capture.source_cursor == "2"
    assert capture.cardinality == 2
    assert capture.witness_ref.manifest_profile_sha256 is not None


def test_capture_reader_rejects_missing_or_wrong_selected_profile(tmp_path: Path) -> None:
    row = _row("one", "1", 10)
    store, reader, connection, _transport = _case(tmp_path, snapshots=[("1", [row])])
    ref = _capture(store, reader, connection, "attempt-one")

    with pytest.raises(ValueError, match="selected_profile_missing"):
        read_verified_partition_capture(
            store, ref.model_copy(update={"manifest_profile_sha256": None})
        )
    with pytest.raises(ValueError, match="selected_manifest_mismatch"):
        read_verified_partition_capture(
            store,
            ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64}),
        )


def test_successor_requires_a_strict_full_history_prefix_and_new_attempt(
    tmp_path: Path,
) -> None:
    first = _row("one", "1", 10)
    second = _row("two", "2", 20)
    third = _row("three", "3", 30)
    store, reader, connection, transport = _case(
        tmp_path,
        snapshots=[("1", [first]), ("2", [first, second])],
    )
    prior_ref = _capture(store, reader, connection, "attempt-two")
    same_cut_ref = _capture(store, reader, connection, "attempt-two-reread")
    assert not verify_partition_capture_successor(
        store, prior_ref=prior_ref, current_ref=same_cut_ref
    )

    snapshots = [("1", [first]), ("2", [first, second]), ("3", [first, second, third])]
    write_source_history(reader, snapshots)
    with transport.open("a", encoding="utf-8") as stream:
        stream.write(_jsonl(third, 3) + "\n")
    current_ref = _capture(store, reader, connection, "attempt-three")
    prior = read_verified_partition_capture(store, prior_ref)
    current = read_verified_partition_capture(store, current_ref)

    assert current.scope_sha256 == prior.scope_sha256
    assert current.source_cut_hashes[: len(prior.source_cut_hashes)] == prior.source_cut_hashes
    assert verify_partition_capture_successor(store, prior_ref=prior_ref, current_ref=current_ref)


def test_successor_rejects_a_rewritten_historical_cut(tmp_path: Path) -> None:
    first = _row("one", "1", 10)
    second = _row("two", "2", 20)
    store, reader, connection, transport = _case(
        tmp_path,
        snapshots=[("1", [first]), ("2", [first, second])],
    )
    prior_ref = _capture(store, reader, connection, "attempt-two")

    changed_first = _row("one", "1", 11)
    changed_second = _row("two", "2", 20)
    rewritten = [("1", [changed_first]), ("2", [changed_first, changed_second])]
    write_source_history(reader, rewritten)
    transport.write_text(
        _jsonl(changed_first, 1) + "\n" + _jsonl(changed_second, 2) + "\n",
        encoding="utf-8",
    )
    rewritten_ref = _capture(store, reader, connection, "attempt-rewritten")

    assert not verify_partition_capture_successor(
        store, prior_ref=prior_ref, current_ref=rewritten_ref
    )


def test_capture_rejects_old_physical_jsonl_after_owner_history_advances(
    tmp_path: Path,
) -> None:
    first = _row("one", "1", 10)
    second = _row("two", "2", 20)
    third = _row("three", "3", 30)
    store, reader, connection, _transport = _case(
        tmp_path,
        snapshots=[("1", [first]), ("2", [first, second])],
    )
    write_source_history(
        reader,
        [("1", [first]), ("2", [first, second]), ("3", [first, second, third])],
    )

    with pytest.raises(ValueError, match="actual whole JSONL source differs"):
        _capture(store, reader, connection, "attempt-three-with-old-transport")


def test_successor_rejects_a_new_physical_transport_incarnation(tmp_path: Path) -> None:
    row = _row("one", "1", 10)
    store, reader, connection, transport = _case(tmp_path, snapshots=[("1", [row])])
    prior_ref = _capture(store, reader, connection, "attempt-one")

    held = transport.with_suffix(".held")
    replacement = transport.with_suffix(".replacement")
    transport.rename(held)
    replacement.write_bytes(held.read_bytes())
    replacement.rename(transport)
    current_ref = _capture(store, reader, connection, "attempt-one-replacement")

    assert not verify_partition_capture_successor(
        store, prior_ref=prior_ref, current_ref=current_ref
    )
