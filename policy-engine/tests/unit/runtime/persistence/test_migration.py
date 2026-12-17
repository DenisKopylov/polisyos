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

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    FileSystemCAS,
    ReadOnlyFileSystemCAS,
    SchemaInfo,
)
from polisyos.core.artifacts.manifest import WarningRecord
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.migration import (
    MigrationEnvironment,
    MigrationReceipt,
    MigrationRule,
    MigrationSuccess,
)
from polisyos.fabric.data_plane.replay_store import ReplayStore
from polisyos.runtime.persistence.migration import (
    RECORD_SESSION_RULE,
    migrate_record_session,
    persist_document_migration,
    read_migration_history,
    verify_document_migration,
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


DOCUMENT_RULE = MigrationRule(
    family="offline_document_fixture",
    owner="team-runtime",
    converter="polisyos.runtime.persistence.test_migration.fixture_converter",
    version="offline-document/1",
    source_version="0.9",
    target_version="1.0",
)
DOCUMENT_ACTOR = "fixture-operator"
DOCUMENT_ORIGIN = "local-rehearsal"


def _document_payloads() -> tuple[dict[str, Any], dict[str, Any]]:
    source = {
        "schema_version": "0.9",
        "dataset_name": "source-name",
        "nested": {"ratio": 0.1, "__proto__": {"constructor": [1, 2]}},
        "constructor": {"value": "source-safe"},
    }
    target = {
        "schema_version": "1.0",
        "dataset_name": "source-name",
        "nested": {"ratio": 0.1, "__proto__": {"constructor": [1, 2]}},
        "constructor": {"value": "target-safe"},
    }
    return source, target


def _persist_document(
    store: FileSystemCAS,
    source: dict[str, Any],
    target: dict[str, Any],
) -> ArtifactRef:
    return persist_document_migration(
        store,
        source=source,
        target=target,
        rule=DOCUMENT_RULE,
        environment=_environment(),
        tenant_id=TENANT,
        actor=DOCUMENT_ACTOR,
        origin=DOCUMENT_ORIGIN,
        event_time=EVENT,
        record_time=RECORDED,
    )


def _verify_document(
    store: FileSystemCAS,
    receipt_ref: ArtifactRef,
    source: dict[str, Any],
    target: dict[str, Any],
    *,
    rule: MigrationRule = DOCUMENT_RULE,
    environment: MigrationEnvironment | None = None,
    tenant_id: str = TENANT,
    actor: str = DOCUMENT_ACTOR,
    origin: str = DOCUMENT_ORIGIN,
    event_time: datetime = EVENT,
    record_time: datetime = RECORDED,
) -> MigrationReceipt:
    return verify_document_migration(
        store,
        receipt_ref,
        expected_source=source,
        expected_target=target,
        current_rule=rule,
        expected_environment=environment or _environment(),
        tenant_id=tenant_id,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
    )


def test_migration_readers_accept_only_exact_tenant_scoped_read_only_cas(
    tmp_path: Path,
) -> None:
    """Historical readers retain exact tenant selection with the read-only facade."""
    writer = _store(tmp_path)
    record_source = _put(writer, json.loads(SOURCE.read_bytes()))
    record_receipt_ref = _migrate(writer, record_source)
    document_source, document_target = _document_payloads()
    document_receipt_ref = _persist_document(writer, document_source, document_target)

    reader = FileSystemCAS.open_existing_read_only_for_tenant(
        tmp_path,
        tenant_id=TENANT,
        cell_id=None,
    )
    assert type(reader) is ReadOnlyFileSystemCAS
    assert reader.has_scoped_read_owner(tenant_id=TENANT, cell_id=None)
    assert read_migration_history(reader, record_receipt_ref, tenant_id=TENANT).rule == (
        RECORD_SESSION_RULE
    )
    assert read_migration_history(reader, document_receipt_ref, tenant_id=TENANT).rule == (
        DOCUMENT_RULE
    )
    verify_migration(
        reader,
        record_receipt_ref,
        tenant_id=TENANT,
        expected_source=record_source,
        current_rule=RECORD_SESSION_RULE,
        expected_environment=_environment(),
    )
    verify_document_migration(
        reader,
        document_receipt_ref,
        expected_source=document_source,
        expected_target=document_target,
        current_rule=DOCUMENT_RULE,
        expected_environment=_environment(),
        tenant_id=TENANT,
        actor=DOCUMENT_ACTOR,
        origin=DOCUMENT_ORIGIN,
        event_time=EVENT,
        record_time=RECORDED,
    )

    with pytest.raises(ValueError, match="expected tenant and cell"):
        read_migration_history(reader, record_receipt_ref, tenant_id="migration-fixture-b")
    with pytest.raises(ValueError, match="expected tenant and cell"):
        read_migration_history(reader, document_receipt_ref, tenant_id="migration-fixture-b")
    with pytest.raises(ValueError, match="expected tenant and cell"):
        read_migration_history(
            reader,
            record_receipt_ref,
            tenant_id=TENANT,
            cell_id="migration-fixture-cell",
        )


def test_migration_reader_refuses_non_stock_reader_even_if_it_claims_scope(
    tmp_path: Path,
) -> None:
    """A duck-typed object cannot substitute for either exact stock CAS reader."""
    writer = _store(tmp_path)
    source = _put(writer, json.loads(SOURCE.read_bytes()))
    receipt_ref = _migrate(writer, source)

    class ReaderLike:
        def has_scoped_read_owner(self, *, tenant_id: str, cell_id: str | None) -> bool:
            del tenant_id, cell_id
            return True

    with pytest.raises(ValueError, match="expected tenant and cell"):
        read_migration_history(ReaderLike(), receipt_ref, tenant_id=TENANT)  # type: ignore[arg-type]


def test_document_migration_canonical_receipt_roundtrip(tmp_path: Path) -> None:
    """A fresh reader verifies nested floats, reserved keys and exact selected profiles."""
    writer = _store(tmp_path)
    source, target = _document_payloads()
    receipt_ref = _persist_document(writer, source, target)
    reader = _store(tmp_path)

    receipt = _verify_document(reader, receipt_ref, source, target)
    source_ref = ArtifactRef.model_validate_json(receipt.source.ref.model_dump_json())
    target_ref = ArtifactRef.model_validate_json(receipt.result.target.ref.model_dump_json())
    source_bytes = reader.get_bytes(source_ref)
    target_bytes = reader.get_bytes(target_ref)
    expected_spec = CanonSpec(forbid_floats=False)
    assert source_bytes == to_canonical_bytes(source, spec=expected_spec)
    assert target_bytes == to_canonical_bytes(target, spec=expected_spec)
    assert receipt.source.payload_sha256 == "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    assert (
        receipt.result.target.payload_sha256 == "sha256:" + hashlib.sha256(target_bytes).hexdigest()
    )
    assert receipt.source.ref.kind == "runtime.migration_document.source"
    assert receipt.result.target.ref.kind == "runtime.migration_document.target"
    assert (
        receipt.source.schema_name
        == receipt.result.target.schema_name
        == ("polisyos.runtime.MigrationDocument")
    )
    assert receipt.source.schema_version == "0.9"
    assert receipt.result.target.schema_version == "1.0"
    assert receipt.source_statuses == ()
    assert receipt.may_not_use_for == ("source_admission", "publication", "execution")
    assert [edge.role for edge in reader.get_manifest(receipt_ref).inputs] == [
        "migration.source",
        "migration.target",
    ]
    history = read_migration_history(reader, receipt_ref, tenant_id=TENANT)
    assert history == receipt
    assert _persist_document(writer, source, target) == receipt_ref


@pytest.mark.parametrize(
    ("family", "owner", "converter", "source_version", "target_version"),
    [
        (
            "dataset_manifest",
            "team-fabric",
            "polisyos.fabric.identity.migrations.migrate_manifest_0_9_to_1_0",
            "0.9",
            "1.0",
        ),
        (
            "run_manifest",
            "team-runtime",
            "polisyos.runtime.manifest_migrations.migrate_run_manifest_paths",
            "1.0",
            "1.0",
        ),
        (
            "policy_ir",
            "team-ir",
            "polisyos.ir.migrations.migrate_policy_ir",
            "1.0",
            "1.0",
        ),
    ],
)
def test_historical_document_reader_accepts_selected_dataset_run_and_ir_receipts(
    tmp_path: Path,
    family: str,
    owner: str,
    converter: str,
    source_version: str,
    target_version: str,
) -> None:
    """The shared receipt reader inspects these carrier families without current promotion."""
    writer = _store(tmp_path)
    source, target = _document_payloads()
    source["schema_version"] = source_version
    target["schema_version"] = target_version
    rule = MigrationRule(
        family=family,
        owner=owner,
        converter=converter,
        version="1.0",
        source_version=source_version,
        target_version=target_version,
    )
    receipt_ref = persist_document_migration(
        writer,
        source=source,
        target=target,
        rule=rule,
        environment=_environment(),
        tenant_id=TENANT,
        actor=DOCUMENT_ACTOR,
        origin=DOCUMENT_ORIGIN,
        event_time=EVENT,
        record_time=RECORDED,
    )

    history = read_migration_history(_store(tmp_path), receipt_ref, tenant_id=TENANT)
    assert history.rule == rule
    assert history.source.schema_version == source_version
    assert history.result.target.schema_version == target_version


def test_document_history_keeps_withdrawn_rule_as_audit_without_current_promotion(
    tmp_path: Path,
) -> None:
    """History survives withdrawal while current-rule verification remains closed."""
    writer = _store(tmp_path)
    source, target = _document_payloads()
    withdrawn_rule = DOCUMENT_RULE.model_copy(update={"version": "withdrawn/document-0"})
    receipt_ref = persist_document_migration(
        writer,
        source=source,
        target=target,
        rule=withdrawn_rule,
        environment=_environment(),
        tenant_id=TENANT,
        actor=DOCUMENT_ACTOR,
        origin=DOCUMENT_ORIGIN,
        event_time=EVENT,
        record_time=RECORDED,
    )

    history = read_migration_history(_store(tmp_path), receipt_ref, tenant_id=TENANT)
    assert history.rule == withdrawn_rule
    assert history.may_not_use_for == ("source_admission", "publication", "execution")
    with pytest.raises(ValueError, match="receipt facts"):
        _verify_document(_store(tmp_path), receipt_ref, source, target)


def test_document_same_bytes_keep_distinct_selected_source_and_target_roles(
    tmp_path: Path,
) -> None:
    """A no-op versioned document still has distinct selected CAS views by role."""
    writer = _store(tmp_path)
    document = {"schema_version": "1.0", "nested": {"__proto__": 0.1}}
    rule = DOCUMENT_RULE.model_copy(update={"source_version": "1.0", "target_version": "1.0"})
    receipt_ref = persist_document_migration(
        writer,
        source=document,
        target=document,
        rule=rule,
        environment=_environment(),
        tenant_id=TENANT,
        actor=DOCUMENT_ACTOR,
        origin=DOCUMENT_ORIGIN,
        event_time=EVENT,
        record_time=RECORDED,
    )
    receipt = MigrationReceipt.model_validate_json(writer.get_bytes(receipt_ref))
    source_ref = receipt.source.ref
    target_ref = receipt.result.target.ref
    assert source_ref.artifact_id == target_ref.artifact_id
    assert source_ref.kind != target_ref.kind
    assert source_ref.manifest_profile_sha256 != target_ref.manifest_profile_sha256
    assert (
        verify_document_migration(
            _store(tmp_path),
            receipt_ref,
            expected_source=document,
            expected_target=document,
            current_rule=rule,
            expected_environment=_environment(),
            tenant_id=TENANT,
            actor=DOCUMENT_ACTOR,
            origin=DOCUMENT_ORIGIN,
            event_time=EVENT,
            record_time=RECORDED,
        )
        == receipt
    )


def test_document_migration_refuses_missing_or_guessed_versions_before_writing(
    tmp_path: Path,
) -> None:
    """Path-only and database-shaped payloads cannot acquire invented schema versions."""
    writer = _store(tmp_path)
    source, target = _document_payloads()
    del source["schema_version"]
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(ValueError, match="source document schema version mismatch"):
        _persist_document(writer, source, target)
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()} == before

    versioned = {"schema_version": "1.0", "document": {"value": 1}}
    for family, source_version, target_version in (
        ("run_manifest", "1.0", "1.0"),
        ("duckdb_to_postgresql", "duckdb", "postgresql"),
    ):
        special_rule = MigrationRule(
            family=family,
            owner="team-runtime",
            converter="polisyos.runtime.persistence.test_migration.special_converter",
            version="offline-document/1",
            source_version=source_version,
            target_version=target_version,
        )
        special_source = {**versioned, "schema_version": source_version}
        special_target = {**versioned, "schema_version": target_version}
        with pytest.raises(ValueError, match="path-only and database-copy"):
            persist_document_migration(
                writer,
                source=special_source,
                target=special_target,
                rule=special_rule,
                environment=_environment(),
                tenant_id=TENANT,
                actor=DOCUMENT_ACTOR,
                origin=DOCUMENT_ORIGIN,
                event_time=EVENT,
                record_time=RECORDED,
            )
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()} == before


def test_document_receipt_checks_rule_environment_scope_and_owner_payloads(
    tmp_path: Path,
) -> None:
    writer = _store(tmp_path)
    source, target = _document_payloads()
    receipt_ref = _persist_document(writer, source, target)
    reader = _store(tmp_path)

    with pytest.raises(ValueError, match="receipt facts"):
        _verify_document(
            reader,
            receipt_ref,
            source,
            target,
            rule=DOCUMENT_RULE.model_copy(update={"version": "changed/2"}),
        )
    with pytest.raises(ValueError, match="receipt facts"):
        _verify_document(
            reader,
            receipt_ref,
            source,
            target,
            environment=_environment().model_copy(update={"profile": "migrations"}),
        )
    with pytest.raises(ValueError, match="expected tenant and cell"):
        _verify_document(reader, receipt_ref, source, target, tenant_id="another-tenant")
    wrong_target = {**target, "constructor": {"value": "different"}}
    with pytest.raises(ValueError, match="owner payloads"):
        _verify_document(reader, receipt_ref, source, wrong_target)


@pytest.mark.parametrize("member", ["source", "receipt", "target"])
def test_document_migration_refuses_damaged_selected_bytes(tmp_path: Path, member: str) -> None:
    writer = _store(tmp_path)
    source, target = _document_payloads()
    receipt_ref = _persist_document(writer, source, target)
    receipt = MigrationReceipt.model_validate_json(writer.get_bytes(receipt_ref))
    target_ref = ArtifactRef.model_validate_json(receipt.result.target.ref.model_dump_json())
    victim = {
        "source": ArtifactRef.model_validate_json(receipt.source.ref.model_dump_json()),
        "receipt": receipt_ref,
        "target": target_ref,
    }[member]
    blob, _ = writer._paths(victim.artifact_id)
    raw = blob.read_bytes()
    marker = (
        b"source-safe"
        if member == "source"
        else b"target-safe"
        if member == "target"
        else b"fixture-operator"
    )
    assert marker in raw
    blob.write_bytes(raw.replace(marker, b"tampered-data", 1))
    with pytest.raises(ValueError):
        read_migration_history(_store(tmp_path), receipt_ref, tenant_id=TENANT)
    with pytest.raises(ValueError):
        _verify_document(_store(tmp_path), receipt_ref, source, target)


@pytest.mark.parametrize(
    ("facade", "owner", "names"),
    [
        (
            "polisyos.core.contracts",
            "polisyos.core.contracts.migration",
            [
                "MIGRATION_RECEIPT_KIND",
                "MIGRATION_RECEIPT_SCHEMA",
                "MigrationEnvironment",
                "MigrationMaterial",
                "MigrationReceipt",
                "MigrationRefusal",
                "MigrationRule",
                "MigrationStatus",
                "MigrationSuccess",
            ],
        ),
        ("polisyos.core.contracts", "polisyos.core.contracts.runtime", ["MigrationHistoryView"]),
        (
            "polisyos.fabric",
            "polisyos.fabric.identity.manifest",
            ["DatasetManifest", "MANIFEST_CURRENT_VERSION"],
        ),
        (
            "polisyos.fabric.data_plane",
            "polisyos.fabric.data_plane.replay_store",
            ["RecordSession", "ReplayStore"],
        ),
        (
            "polisyos.fabric.data_plane",
            "polisyos.fabric.data_plane.record_session_migration",
            ["migrate_record_session_1_to_2", "record_session_statuses"],
        ),
        (
            "polisyos.fabric.data_plane",
            "polisyos.fabric.data_plane.schema_rows",
            ["row_schema_violations"],
        ),
        ("polisyos.ir.analytics", "polisyos.ir.analytics.causal", ["load_data_readiness_report"]),
        ("polisyos.ir.loading", "polisyos.ir.loading.loaders", ["load_trinity"]),
        ("polisyos.ir", "polisyos.ir.migrations", ["IR_CURRENT_VERSION"]),
    ],
)
def test_migration_and_reissue_use_the_canonical_boundary(
    facade: str, owner: str, names: list[str]
) -> None:
    """Readers and converters must agree on nominal types and exact implementations."""
    from importlib import import_module

    public, source = import_module(facade), import_module(owner)
    for name in names:
        assert name in public.__all__
        assert getattr(public, name) is getattr(source, name)
