"""Exercise the one-run record-session migration bridge."""

from __future__ import annotations

import hashlib
import json
import platform
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.contracts.migration import (
    MigrationEnvironment,
    MigrationReceipt,
    MigrationSuccess,
)
from polisyos.fabric.data_plane.replay_store import ReplayStore
from polisyos.runtime.persistence.migration import RECORD_SESSION_RULE
from tools.ops_runners.migrations.session import migrate_session

pytestmark = pytest.mark.unit
PRODUCT_ROOT = Path(__file__).resolve().parents[3]
SOURCE = PRODUCT_ROOT / "tests/_data/fabric/migrations/record_session_v1.json"
GOLDEN = PRODUCT_ROOT / "tests/_golden/contract/migrations/record_session_v2.json"
TENANT = "migration-session-fixture"
EVENT = datetime(2025, 4, 18, 17, 0, tzinfo=UTC)
RECORDED = datetime(2025, 4, 18, 18, 1, tzinfo=UTC)


def _environment() -> MigrationEnvironment:
    """Build a local rehearsal profile bound to this checkout and lock."""
    return MigrationEnvironment(
        profile="local_rehearsal",
        project_sha256="sha256:"
        + hashlib.sha256((PRODUCT_ROOT / "pyproject.toml").read_bytes()).hexdigest(),
        python=platform.python_version(),
        platform=platform.platform(),
        deps_lock_hash="sha256:"
        + hashlib.sha256((PRODUCT_ROOT / "uv.lock").read_bytes()).hexdigest(),
        components=tuple(
            sorted(f"{name}=={metadata.version(name)}" for name in ("pydantic-core", "pydantic"))
        ),
    )


def _documents() -> tuple[dict[str, Any], dict[str, Any]]:
    """Load the local migration input and its independently stored expected output."""
    return json.loads(SOURCE.read_bytes()), json.loads(GOLDEN.read_bytes())


def _store(root: Path) -> FileSystemCAS:
    """Open the fixture CAS under one explicit tenant scope."""
    return FileSystemCAS(root).for_tenant(TENANT)


def _snapshot(root: Path) -> dict[Path, bytes]:
    """Capture files in the small temporary CAS for read-only assertions."""
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _run(
    store: FileSystemCAS,
    source: dict[str, Any],
    target: dict[str, Any],
    *,
    receipt_ref: ArtifactRef | None = None,
    actor: str = "fixture-operator",
    origin: str = "local-rehearsal",
    event_time: datetime = EVENT,
    record_time: datetime = RECORDED,
    environment: MigrationEnvironment | None = None,
) -> tuple[ArtifactRef, MigrationReceipt]:
    """Call the bridge with one complete, explicit audit context."""
    return migrate_session(
        store,
        source=source,
        target=target,
        environment=environment or _environment(),
        tenant_id=TENANT,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
        receipt_ref=receipt_ref,
    )


def test_create_and_reconcile_registered_migration(tmp_path: Path) -> None:
    """The owner output, statuses, and selected receipt form one verified path."""
    source, target = _documents()
    before_source, before_target = json.loads(json.dumps(source)), json.loads(json.dumps(target))
    store = _store(tmp_path / "cas")

    receipt_ref, receipt = _run(store, source, target)

    assert source == before_source
    assert target == before_target
    assert receipt.rule == RECORD_SESSION_RULE
    assert receipt.actor == "fixture-operator"
    assert receipt.origin == "local-rehearsal"
    assert (receipt.event_time, receipt.record_time) == (EVENT, RECORDED)
    assert receipt.tenant_id == TENANT
    assert receipt.source.schema_version == "1.0"
    assert isinstance(receipt.result, MigrationSuccess)
    assert receipt.result.target.schema_version == "2.0"
    assert receipt.result.target.ref.manifest_profile_sha256 is not None
    assert ReplayStore(store).load_record_session(receipt.result.target.ref).to_dict() == target

    repeated_ref, repeated_receipt = _run(store, source, target, receipt_ref=receipt_ref)
    assert repeated_ref == receipt_ref
    assert repeated_receipt == receipt


def test_bad_target_fails_before_any_cas_artifact_is_written(tmp_path: Path) -> None:
    """An incompatible supplied output is rejected before persistence."""
    source, target = _documents()
    bad_target = {**target, "recorded_at": "2025-04-19T00:00:00Z"}
    store = _store(tmp_path / "cas")
    before = _snapshot(store.root)

    with pytest.raises(ValueError, match="target_does_not_match"):
        _run(store, source, bad_target)

    assert _snapshot(store.root) == before


def test_existing_receipt_reopens_without_writes_and_binds_metadata(tmp_path: Path) -> None:
    """The receipt path only reads, and caller audit metadata must match exactly."""
    source, target = _documents()
    store = _store(tmp_path / "cas")
    receipt_ref, receipt = _run(store, source, target)
    before = _snapshot(store.root)

    reopened_ref, reopened = _run(store, source, target, receipt_ref=receipt_ref)
    assert reopened_ref == receipt_ref
    assert reopened == receipt
    assert _snapshot(store.root) == before

    with pytest.raises(ValueError, match="audit_metadata"):
        _run(store, source, target, receipt_ref=receipt_ref, actor="different-operator")
    assert _snapshot(store.root) == before

    with pytest.raises(ValueError, match="audit_metadata"):
        _run(
            store,
            source,
            target,
            receipt_ref=receipt_ref,
            event_time=datetime(2025, 4, 18, 17, 1, tzinfo=UTC),
        )
    assert _snapshot(store.root) == before


def test_existing_receipt_rejects_changed_source_even_with_matching_owner_output(
    tmp_path: Path,
) -> None:
    """A substituted source fails even when paired with its matching owner output."""
    from polisyos.fabric.data_plane.record_session_migration import (
        migrate_record_session_1_to_2,
    )

    source, target = _documents()
    store = _store(tmp_path / "cas")
    receipt_ref, _ = _run(store, source, target)
    before = _snapshot(store.root)

    changed_source = {**source, "recorded_at": "2025-04-19T00:00:00Z"}
    changed_target = migrate_record_session_1_to_2(changed_source).to_dict()
    with pytest.raises(ValueError, match="source_bytes_mismatch"):
        _run(store, changed_source, changed_target, receipt_ref=receipt_ref)

    assert _snapshot(store.root) == before
