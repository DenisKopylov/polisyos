"""Reconcile one record-session migration through the registered owner."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, FileSystemCAS, SchemaInfo
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.migration import (
    MigrationEnvironment,
    MigrationReceipt,
    MigrationStatus,
    MigrationSuccess,
)
from polisyos.fabric.data_plane.record_session_migration import (
    migrate_record_session_1_to_2,
    record_session_statuses,
)
from polisyos.runtime.persistence.migration import (
    RECORD_SESSION_RULE,
    migrate_record_session,
    read_migration_history,
    verify_migration,
)

_RECORD_SESSION_CANON = CanonSpec(forbid_floats=False)


def _canonical_document(value: object, *, label: str) -> tuple[dict[str, Any], bytes]:
    """Validate and freeze one JSON object as a canonical CAS payload."""
    if type(value) is not dict:
        raise TypeError(f"{label}_must_be_object")
    try:
        raw = to_canonical_bytes(value, spec=_RECORD_SESSION_CANON)
        document = json.loads(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}_must_be_json") from exc
    if type(document) is not dict:
        raise TypeError(f"{label}_must_be_object")
    return document, raw


def _validate_call(
    store: FileSystemCAS,
    *,
    environment: MigrationEnvironment,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
) -> None:
    """Reject incomplete scope or audit inputs before any CAS write."""
    if type(environment) is not MigrationEnvironment:
        raise TypeError("migration_environment_required")
    for label, value in (("tenant_id", tenant_id), ("actor", actor), ("origin", origin)):
        if type(value) is not str or not value.strip():
            raise ValueError(f"migration_{label}_invalid")
    for label, value in (("event_time", event_time), ("record_time", record_time)):
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"migration_{label}_must_be_aware")
    if record_time < event_time:
        raise ValueError("migration_record_time_precedes_event")
    if not FileSystemCAS.has_scoped_read_owner(store, tenant_id=tenant_id, cell_id=None):
        raise ValueError("migration_requires_tenant_scoped_cas")


def _check_audit_metadata(
    receipt: MigrationReceipt,
    *,
    environment: MigrationEnvironment,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
) -> None:
    """Bind a reopened receipt to the exact invocation and migration-only purpose."""
    if (
        receipt.environment != environment
        or receipt.tenant_id != tenant_id
        or receipt.cell_id is not None
    ):
        raise ValueError("migration_receipt_scope_or_environment_mismatch")
    if (
        receipt.actor != actor
        or receipt.origin != origin
        or receipt.event_time != event_time
        or receipt.record_time != record_time
    ):
        raise ValueError("migration_receipt_audit_metadata_mismatch")
    if (
        receipt.audience != "migration_auditor"
        or receipt.purpose != "migration_verification"
        or receipt.may_not_use_for != ("source_admission", "publication", "execution")
    ):
        raise ValueError("migration_receipt_use_restrictions_mismatch")


def _reconcile(
    store: FileSystemCAS,
    receipt_ref: ArtifactRef,
    *,
    source_bytes: bytes,
    target_bytes: bytes,
    source_statuses: tuple[MigrationStatus, ...],
    target_statuses: tuple[MigrationStatus, ...],
    environment: MigrationEnvironment,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
) -> tuple[ArtifactRef, MigrationReceipt]:
    """Reopen the receipt and compare selected source and target bytes exactly."""
    receipt = read_migration_history(store, receipt_ref, tenant_id=tenant_id)
    _check_audit_metadata(
        receipt,
        environment=environment,
        tenant_id=tenant_id,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
    )
    if receipt.rule != RECORD_SESSION_RULE:
        raise ValueError("migration_receipt_rule_mismatch")
    if receipt.source_statuses != source_statuses or receipt.source_statuses != target_statuses:
        raise ValueError("migration_receipt_statuses_mismatch")
    if not isinstance(receipt.result, MigrationSuccess):
        raise ValueError("migration_did_not_produce_a_verified_target")

    verified_target = verify_migration(
        store,
        receipt_ref,
        tenant_id=tenant_id,
        expected_source=ArtifactRef.model_validate(receipt.source.ref.model_dump(mode="json")),
        current_rule=RECORD_SESSION_RULE,
        expected_environment=environment,
    )
    if verified_target != receipt.result.target:
        raise ValueError("migration_verified_target_mismatch")
    if store.get_bytes(receipt.source.ref) != source_bytes:
        raise ValueError("migration_source_bytes_mismatch")
    if store.get_bytes(verified_target.ref) != target_bytes:
        raise ValueError("migration_target_bytes_mismatch")
    return receipt_ref, receipt


def migrate_session(
    store: FileSystemCAS,
    *,
    source: dict[str, Any],
    target: dict[str, Any],
    environment: MigrationEnvironment,
    tenant_id: str,
    actor: str,
    origin: str,
    event_time: datetime,
    record_time: datetime,
    receipt_ref: ArtifactRef | None = None,
    source_ref: ArtifactRef | None = None,
) -> tuple[ArtifactRef, MigrationReceipt]:
    """Create or reopen one verified Fabric record-session migration.

    Source and output objects are bound through canonical JSON bytes. Without
    a receipt reference, the source is persisted and the registered owner
    creates the target and receipt. With a reference, this function only
    reopens and verifies selected profiles; it does not write. The receipt is
    historical migration evidence and cannot admit, publish, or execute data.

    Args:
        store: Tenant-scoped CAS for this migration.
        source: Preflighted v1 record-session object.
        target: Actual v2 output object to reconcile with the registered owner.
        environment: Selected execution environment recorded by the caller.
        tenant_id: Tenant scope enforced by the CAS.
        actor: Exact operator identity for the audit event.
        origin: Exact invocation origin for the audit event.
        event_time: Aware time at which the migration event occurred.
        record_time: Aware time at which the receipt was recorded.
        source_ref: Exact selected source imported into the generation, if present.
        receipt_ref: Existing selected receipt to reopen without writing.

    Returns:
        The selected receipt reference and its fully reopened receipt.

    Raises:
        TypeError: If a document, environment, or reference has the wrong type.
        ValueError: If scope, schema, bytes, rule, statuses, audit fields, or
            owner replay do not reconcile.
    """
    _validate_call(
        store,
        environment=environment,
        tenant_id=tenant_id,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
    )
    source_document, source_bytes = _canonical_document(source, label="migration_source")
    target_document, target_bytes = _canonical_document(target, label="migration_target")

    # Reject a bad supplied result before CAS writes. The persistence owner
    # still performs the actual migration.
    owner_target = migrate_record_session_1_to_2(source_document).to_dict()
    if to_canonical_bytes(owner_target, spec=_RECORD_SESSION_CANON) != target_bytes:
        raise ValueError("migration_target_does_not_match_registered_owner")
    source_statuses = record_session_statuses(source_document)
    target_statuses = record_session_statuses(target_document)
    if source_statuses != target_statuses:
        raise ValueError("migration_statuses_not_preserved")

    if receipt_ref is None:
        if source_ref is not None:
            if (
                source_ref.manifest_profile_sha256 is None
                or store.get_bytes(source_ref) != source_bytes
            ):
                raise ValueError("selected_session_bytes_mismatch")
        else:
            source_ref = store.put_json(
                source_document,
                ArtifactWriteOptions(
                    kind="fabric.record_session",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.fabric.RecordSession",
                        version=RECORD_SESSION_RULE.source_version,
                    ),
                ),
                canon_spec=_RECORD_SESSION_CANON,
                return_selected_profile=True,
            )
        receipt_ref = migrate_record_session(
            store,
            source_ref,
            tenant_id=tenant_id,
            environment=environment,
            actor=actor,
            origin=origin,
            event_time=event_time,
            record_time=record_time,
        )
    elif not isinstance(receipt_ref, ArtifactRef):
        raise TypeError("migration_receipt_reference_invalid")

    return _reconcile(
        store,
        receipt_ref,
        source_bytes=source_bytes,
        target_bytes=target_bytes,
        source_statuses=source_statuses,
        target_statuses=target_statuses,
        environment=environment,
        tenant_id=tenant_id,
        actor=actor,
        origin=origin,
        event_time=event_time,
        record_time=record_time,
    )


__all__ = ["migrate_session"]
