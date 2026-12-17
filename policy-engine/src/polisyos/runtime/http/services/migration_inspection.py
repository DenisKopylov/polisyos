"""Verify selected migration metadata before exposing a restricted audit view."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    ArtifactOwnershipError,
    FileSystemCAS,
    ReadOnlyFileSystemCAS,
    artifact_ref_for_manifest,
)
from polisyos.core.contracts.migration import (
    MIGRATION_RECEIPT_KIND,
    MIGRATION_RECEIPT_SCHEMA,
    MigrationSuccess,
)
from polisyos.core.contracts.runtime import MigrationHistoryView
from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import get_current_access_scope_or_none
from polisyos.fabric.data_plane.replay_store import ReplayStore
from polisyos.runtime.http.resilience import (
    _require_runtime_filesystem_guard,
    run_guarded_dependency_operation,
)
from polisyos.runtime.persistence.migration import (
    MIGRATION_DOCUMENT_SCHEMA,
    MIGRATION_DOCUMENT_SOURCE_KIND,
    MIGRATION_DOCUMENT_TARGET_KIND,
    read_migration_history,
    read_migration_view,
    requires_migration_reissue,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest
    from polisyos.core.artifacts.protocol import ArtifactStore


class MigrationInspectionRefusedError(ValueError):
    """A historical or unverified root cannot serve as a current selection."""


def migration_surface(manifest: ArtifactManifest) -> bool:
    """Match either identity field so a changed kind cannot disable schema checks."""
    schema = manifest.artifact_schema
    return manifest.kind in {
        MIGRATION_RECEIPT_KIND,
        MIGRATION_DOCUMENT_SOURCE_KIND,
        MIGRATION_DOCUMENT_TARGET_KIND,
        "fabric.record_session",
    } or (
        schema is not None
        and schema.name
        in {
            MIGRATION_DOCUMENT_SCHEMA,
            MIGRATION_RECEIPT_SCHEMA,
            "polisyos.fabric.RecordSession",
        }
    )


def _require_current_document(payload: dict[str, Any], version: str) -> None:
    """Validate the typed document only. A carrier cannot certify its own conversion."""
    from polisyos.fabric.identity.manifest import DatasetManifest
    from polisyos.fabric.identity.migrations import MANIFEST_CURRENT_VERSION
    from polisyos.ir.loading.loaders import load_trinity
    from polisyos.ir.migrations import IR_CURRENT_VERSION
    from polisyos.runtime.manifest import RunManifest

    if payload.get("schema_version") != version:
        raise ValueError("migration_document_version_mismatch")
    if "dataset_name" in payload:
        DatasetManifest.model_validate(payload)
        current = MANIFEST_CURRENT_VERSION
    elif "run_id" in payload:
        RunManifest.model_validate(payload)
        current = RunManifest.model_fields["schema_version"].default
    else:
        load_trinity(payload)
        current = IR_CURRENT_VERSION
    if version != current:
        raise ValueError("migration_document_not_current")


def inspect_selected_migration(
    store: ArtifactStore,
    manifest: ArtifactManifest,
) -> MigrationHistoryView | None:
    """Resolve the selected current schema or a restricted historical receipt.

    A carrier alone never implies a verified conversion. Only the receipt owns
    the migration links. The recipient must already have artifact read access.
    """
    scope = get_current_access_scope_or_none()
    if scope is None or PolicyOSRole.ADMIN not in scope.roles:
        raise MigrationInspectionRefusedError("migration_audit_scope_required")
    ref = artifact_ref_for_manifest(manifest)

    def inspect() -> MigrationHistoryView | None:
        backend = (
            store
            if type(store) in (FileSystemCAS, ReadOnlyFileSystemCAS)
            else _require_runtime_filesystem_guard(store).backend
        )
        if requires_migration_reissue(manifest):
            raise ValueError("migration_reissue_required")
        if manifest.kind == MIGRATION_RECEIPT_KIND:
            receipt = read_migration_history(
                backend, ref, tenant_id=scope.tenant_id, cell_id=scope.cell_id
            )
            result = receipt.result
            return MigrationHistoryView(
                family=receipt.rule.family,
                rule_version=receipt.rule.version,
                source_version=receipt.rule.source_version,
                target_version=receipt.rule.target_version,
                outcome=result.outcome,
                source_ref=receipt.source.ref,
                target_ref=result.target.ref if isinstance(result, MigrationSuccess) else None,
                reason=None if isinstance(result, MigrationSuccess) else result.reason,
                event_time=receipt.event_time,
                record_time=receipt.record_time,
                purpose=receipt.purpose,
                current_authority="not_established",
            )
        view = read_migration_view(backend, ref, tenant_id=scope.tenant_id, cell_id=scope.cell_id)
        if view.manifest != manifest:
            raise ValueError("migration_selection_changed")
        if manifest.kind == "fabric.record_session":
            ReplayStore(backend).load_record_session(ref)
        elif (
            manifest.kind == MIGRATION_DOCUMENT_TARGET_KIND
            and view.material.schema_name == MIGRATION_DOCUMENT_SCHEMA
        ):
            _require_current_document(view.value, view.material.schema_version)
        else:
            raise ValueError("migration_unsupported_current_kind")
        return None

    try:
        return run_guarded_dependency_operation(store, inspect)
    except (
        ArtifactIntegrityError,
        ArtifactOwnershipError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ) as exc:
        raise MigrationInspectionRefusedError("migration_selection_unverified") from exc
