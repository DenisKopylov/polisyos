"""Verify real selected migration profiles by reopening CAS from another reader."""

from __future__ import annotations

import base64
import hashlib
import json
import platform
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, FileSystemCAS, SchemaInfo
from polisyos.core.artifacts.manifest import WarningRecord
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.migration import (
    MigrationEnvironment,
    MigrationSuccess,
)
from polisyos.fabric.data_plane.replay_store import ReplayStore
from polisyos.runtime.persistence.migration import (
    RECORD_SESSION_RULE,
    migrate_record_session,
    read_migration_history,
    verify_migration,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "tests/_data/fabric/migrations/record_session_v1.json"
GOLDEN = ROOT / "tests/_golden/contract/migrations/record_session_v2.json"
TENANT = "migration-fixture-a"
EVENT = datetime(2025, 4, 18, 17, 0, tzinfo=UTC)
RECORDED = datetime(2025, 4, 18, 18, 1, tzinfo=UTC)


def _environment() -> MigrationEnvironment:
    return MigrationEnvironment(
        profile="local_rehearsal",
        project_sha256="sha256:"
        + hashlib.sha256((ROOT / "pyproject.toml").read_bytes()).hexdigest(),
        python=platform.python_version(),
        platform=platform.platform(),
        deps_lock_hash="sha256:" + hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        components=tuple(
            f"{name}=={metadata.version(name)}" for name in ("pydantic-core", "pydantic")
        ),
    )


def _store(root: Path) -> FileSystemCAS:
    return FileSystemCAS(root).for_tenant(TENANT)


def _put(
    store: FileSystemCAS, payload: dict[str, Any], version: str = "1.0", *, restricted: bool = False
) -> ArtifactRef:
    return store.put_json(
        payload,
        ArtifactWriteOptions(
            kind="fabric.record_session",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.RecordSession", version=version),
            warnings=[WarningRecord(code="expired", msg="Review required")] if restricted else None,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _migrate(store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    return migrate_record_session(
        store,
        ref,
        tenant_id=TENANT,
        environment=_environment(),
        actor="fixture-operator",
        origin="local-rehearsal",
        event_time=EVENT,
        record_time=RECORDED,
    )


def _verify(store: FileSystemCAS, receipt: ArtifactRef, source: ArtifactRef) -> ArtifactRef:
    material = verify_migration(
        store,
        receipt,
        tenant_id=TENANT,
        expected_source=source,
        current_rule=RECORD_SESSION_RULE,
        expected_environment=_environment(),
    )
    return ArtifactRef.model_validate_json(material.ref.model_dump_json())


def test_reopen_exact_session_migration_and_replay_statuses(tmp_path: Path) -> None:
    """A new reader reconciles the selected profiles, status vector and exact owner output."""
    writer = _store(tmp_path)
    payload = json.loads(SOURCE.read_bytes())
    source = _put(writer, payload)
    before = writer.get_bytes(source)
    receipt_ref = _migrate(writer, source)
    reader = _store(tmp_path)
    history = read_migration_history(reader, receipt_ref, tenant_id=TENANT)
    target = _verify(reader, receipt_ref, source)
    assert reader.get_bytes(source) == before
    assert [s.status for s in history.source_statuses] == [
        "stale",
        "partial",
        "contested",
        "revoked",
        "reissued",
        "superseded",
    ]
    assert (history.event_time, history.record_time) == (EVENT, RECORDED)
    assert history.may_not_use_for == ("source_admission", "publication", "execution")
    assert isinstance(history.result, MigrationSuccess)
    assert history.source.payload_sha256 == "sha256:" + hashlib.sha256(before).hexdigest()
    assert (
        history.result.target.payload_sha256
        == "sha256:" + hashlib.sha256(reader.get_bytes(target)).hexdigest()
    )
    current = ReplayStore(reader).load_record_session(target)
    assert current.to_dict() == json.loads(GOLDEN.read_bytes())
    links = reader.get_manifest(receipt_ref).inputs
    assert [(link.role, link.manifest_profile_sha256) for link in links] == [
        ("migration.source", source.manifest_profile_sha256),
        ("migration.target", target.manifest_profile_sha256),
    ]
    assert _migrate(writer, _put(writer, dict(reversed(list(payload.items()))))) == receipt_ref


@pytest.mark.parametrize("member", ["source", "receipt", "target"])
def test_same_id_changed_bytes_fail_closed(tmp_path: Path, member: str) -> None:
    """The certificate cannot validate a corrupted member under a stable filename."""
    writer = _store(tmp_path)
    source = _put(writer, json.loads(SOURCE.read_bytes()))
    ref = _migrate(writer, source)
    target = _verify(_store(tmp_path), ref, source)
    victim = {"source": source, "receipt": ref, "target": target}[member]
    blob, _ = writer._paths(victim.artifact_id)
    raw = blob.read_bytes()
    assert b"audit" in raw
    blob.write_bytes(raw.replace(b"audit", b"other", 1))
    with pytest.raises(ValueError):
        _verify(_store(tmp_path), ref, source)


def test_history_does_not_reauthorize_changed_rule_or_tenant(tmp_path: Path) -> None:
    """Neither identical payload digests nor history alone can select the current view."""
    writer = _store(tmp_path)
    payload = json.loads(SOURCE.read_bytes())
    other = _put(writer, payload, version="2.0")
    source = _put(writer, payload)
    assert source.artifact_id == other.artifact_id
    assert source.manifest_profile_sha256 != other.manifest_profile_sha256
    receipt = _migrate(writer, source)
    reader = _store(tmp_path)
    raw = reader.get_bytes(receipt)
    with pytest.raises(ValueError, match="different input"):
        _verify(reader, receipt, other)
    with pytest.raises(ValueError, match="tenant"):
        read_migration_history(reader, receipt, tenant_id="different")
    with pytest.raises(ValueError, match="profile"):
        read_migration_history(
            reader, receipt.model_copy(update={"manifest_profile_sha256": None}), tenant_id=TENANT
        )
    with pytest.raises(ValueError, match="schema"):
        _migrate(writer, other)
    with pytest.raises(ValueError, match="no longer applicable"):
        verify_migration(
            reader,
            receipt,
            tenant_id=TENANT,
            expected_source=source,
            current_rule=RECORD_SESSION_RULE.model_copy(update={"version": "withdrawn"}),
            expected_environment=_environment(),
        )
    assert read_migration_history(reader, receipt, tenant_id=TENANT).rule == RECORD_SESSION_RULE
    assert reader.get_bytes(receipt) == raw


@pytest.mark.parametrize(
    "field", ["tenant", "rule", "target_version", "status", "extra", "target", "links"]
)
def test_fresh_cas_digest_does_not_certify_changed_meaning(tmp_path: Path, field: str) -> None:
    """Even a new, internally consistent CAS object must satisfy the registered transformation."""
    writer = _store(tmp_path)
    source = _put(writer, json.loads(SOURCE.read_bytes()))
    ref = _migrate(writer, source)
    manifest = writer.get_manifest(ref)
    candidate = json.loads(writer.get_bytes(ref))
    links = list(manifest.inputs)
    if field == "tenant":
        candidate["tenant_id"] = "another-tenant"
    elif field == "rule":
        candidate["rule"]["version"] = "other"
    elif field == "target_version":
        candidate["result"]["target"]["schema_version"] = "3.0"
        candidate["rule"]["target_version"] = "3.0"
    elif field == "status":
        candidate["source_statuses"][0]["status"] = "active"
    elif field == "extra":
        candidate["publishable"] = True
    elif field == "links":
        links[0] = links[0].model_copy(update={"role": "migration.target"})
    else:
        data = json.loads(GOLDEN.read_bytes())
        data["recorded_at"] = "2025-04-19T16:30:00Z"
        substitute = _put(writer, data, "2.0")
        candidate["result"]["target"]["ref"] = substitute.model_dump(mode="json")
        candidate["result"]["target"]["payload_sha256"] = substitute.artifact_id.root
        links[1] = links[1].model_copy(
            update={
                "artifact_id": substitute.artifact_id,
                "manifest_profile_sha256": substitute.manifest_profile_sha256,
            }
        )
    forged = writer.put_json(
        candidate,
        ArtifactWriteOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            env=manifest.env,
            tenant_context=manifest.tenant_context,
            inputs=links,
        ),
        return_selected_profile=True,
    )
    message = {
        "tenant": "scope mismatch",
        "rule": "manifest mismatch",
        "target_version": "unrecognized",
        "status": "statuses changed",
        "links": "manifest mismatch",
        "target": "output differs from owner replay",
        "extra": "extra_forbidden",
    }[field]
    with pytest.raises(ValueError, match=message):
        _verify(_store(tmp_path), forged, source)
    _verify(_store(tmp_path), ref, source)


def test_unreconstructable_request_retains_only_a_blocked_receipt(tmp_path: Path) -> None:
    """A legacy hash cannot supply an unknown request body."""
    writer = _store(tmp_path)
    payload = json.loads(SOURCE.read_bytes())
    payload["fixtures"][0]["request_hash"] = "a" * 64
    source = _put(writer, payload)
    ref = _migrate(writer, source)
    reader = _store(tmp_path)
    blocked = read_migration_history(reader, ref, tenant_id=TENANT)
    assert blocked.result.outcome == "blocked"
    assert not hasattr(blocked.result, "target")
    assert [edge.role for edge in reader.get_manifest(ref).inputs] == ["migration.source"]
    with pytest.raises(ValueError, match="did not produce"):
        _verify(reader, ref, source)


def test_unknown_semantic_status_cannot_create_success(tmp_path: Path) -> None:
    """Read the observation from the actual captured response body."""
    writer = _store(tmp_path)
    payload = json.loads(SOURCE.read_bytes())
    fixture = payload["fixtures"][0]
    raw = base64.b64decode(fixture["body"], validate=True)
    assert b'"stale"' in raw
    fixture["body"] = base64.b64encode(raw.replace(b'"stale"', b'"new-state"')).decode()
    source = _put(writer, payload)
    before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        _migrate(writer, source)
    assert {p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"migration-fixture-a", b"migration-fixture-b"),
        (b'"target_version":"2.0"', b'"target_version":"3.0"'),
        (b"request-identity/1", b"request-identity/2"),
    ],
)
def test_mutated_receipt_under_unchanged_identity(tmp_path: Path, old: bytes, new: bytes) -> None:
    """Tenant, schema and rule bytes must bind even without a change in payload length."""
    writer = _store(tmp_path)
    source = _put(writer, json.loads(SOURCE.read_bytes()))
    ref = _migrate(writer, source)
    blob, _ = writer._paths(ref.artifact_id)
    raw = blob.read_bytes()
    assert old in raw and len(old) == len(new)
    blob.write_bytes(raw.replace(old, new, 1))
    with pytest.raises(ValueError):
        read_migration_history(_store(tmp_path), ref, tenant_id=TENANT)


def test_refuse_to_discard_manifest_restrictions(tmp_path: Path) -> None:
    """A new format cannot erase an owner's conditions."""
    writer = _store(tmp_path)
    source = _put(writer, json.loads(SOURCE.read_bytes()), restricted=True)
    ref = _migrate(writer, source)
    receipt = read_migration_history(_store(tmp_path), ref, tenant_id=TENANT)
    assert receipt.result.outcome == "blocked"
    assert receipt.result.reason == "record_session_owner_reissue_required"
    with pytest.raises(ValueError, match="did not produce"):
        _verify(_store(tmp_path), ref, source)


def test_output_io_failure_has_no_result_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writable audit store can report a failed target save without fabricating a target."""
    writer = _store(tmp_path)
    source = _put(writer, json.loads(SOURCE.read_bytes()))

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("output unavailable")

    monkeypatch.setattr(ReplayStore, "save_record_session", fail)
    ref = _migrate(writer, source)
    receipt = read_migration_history(_store(tmp_path), ref, tenant_id=TENANT)
    assert receipt.result.outcome == "error"
    assert receipt.result.reason == "record_session_output_io_error"
    assert [edge.role for edge in writer.get_manifest(ref).inputs] == ["migration.source"]
    with pytest.raises(ValueError, match="did not produce"):
        _verify(_store(tmp_path), ref, source)
