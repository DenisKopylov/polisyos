"""Read one exact tenant-owned RecordSession v1 candidate from an existing CAS."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    FileSystemCAS,
    artifact_ref_for_manifest,
    read_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.canon import content_hash
from polisyos.core.contracts.migration import MigrationMaterial
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.runtime.persistence.migration import requires_migration_reissue

_RECORD_SESSION_KIND = "fabric.record_session"
_RECORD_SESSION_MEDIA_TYPE = "application/json"
_RECORD_SESSION_SCHEMA = "polisyos.fabric.RecordSession"
_RECORD_SESSION_VERSION = "1.0"


@dataclass(frozen=True)
class SelectedSession:
    """Verified bytes and exact manifest view held only for this operation."""

    value: dict[str, Any]
    material: dict[str, Any]
    raw: bytes
    manifest: bytes
    signature: bytes | None

    def evidence(self, root: Path) -> dict[str, Any]:
        """Bind the source view, including non-profile fields and optional signature."""
        return {
            "root": str(root),
            "material": self.material,
            "manifest_sha256": "sha256:" + content_hash(self.manifest),
            "signature_sha256": None
            if self.signature is None
            else "sha256:" + content_hash(self.signature),
        }


def read_selected_session(root: Path, ref: ArtifactRef, *, tenant_id: str) -> SelectedSession:
    """Read and pin one selected v1 session from an existing tenant-owned CAS.

    The function validates the CAS owner, selected manifest profile, source
    schema, restrictions, absence of lineage that a JSON copy would lose, and
    canonical content bytes. The returned document remains candidate input;
    the caller must run the registered v1 owner converter before migration.
    No store state is created or changed.

    Args:
        root: Existing filesystem CAS root.
        ref: The exact selected source artifact view.
        tenant_id: Tenant independently selected for this read.

    Returns:
        The decoded source, migration material and original selected bytes.

    Raises:
        TypeError: If the caller supplies a non-artifact reference.
        ValueError: If scope, selection, schema, rights, or content do not match.
    """
    if not isinstance(ref, ArtifactRef):
        raise TypeError("selected_session_artifact_ref_required")
    selector = ArtifactRef.model_validate(ref.model_dump(mode="json"))
    if selector.manifest_profile_sha256 is None:
        raise ValueError("selected_session_manifest_profile_required")
    if selector.kind != _RECORD_SESSION_KIND or selector.media_type != _RECORD_SESSION_MEDIA_TYPE:
        raise ValueError("selected_session_ref_type_mismatch")

    reader = FileSystemCAS.open_existing_read_only_for_tenant(root, tenant_id=tenant_id)
    if not reader.has_scoped_read_owner(tenant_id=tenant_id, cell_id=None):
        raise ValueError("selected_session_tenant_scope_unavailable")
    manifest, _declaration = read_core_manifest_profile(reader, selector)
    if artifact_ref_for_manifest(manifest) != selector or manifest.artifact_schema is None:
        raise ValueError("selected_session_manifest_identity_or_schema_mismatch")
    if (
        manifest.kind != _RECORD_SESSION_KIND
        or manifest.media_type != _RECORD_SESSION_MEDIA_TYPE
        or manifest.artifact_schema.name != _RECORD_SESSION_SCHEMA
        or manifest.artifact_schema.version != _RECORD_SESSION_VERSION
    ):
        raise ValueError("selected_session_schema_unsupported")
    if requires_migration_reissue(manifest):
        raise ValueError("selected_session_source_requires_owner_reissue")
    if manifest.inputs:
        raise ValueError("selected_session_source_lineage_requires_owner_reissue")
    if manifest.tenant_context is not None and manifest.tenant_context != ArtifactTenantContextInfo(
        tenant_id=tenant_id, cell_id=None
    ):
        raise ValueError("selected_session_manifest_scope_mismatch")

    raw = reader.get_bytes(selector)
    value = read_core_json_artifact(reader, selector, raw_payload_bytes=raw).value
    if type(value) is not dict:
        raise ValueError("selected_session_payload_must_be_object")
    material = MigrationMaterial(
        ref=SelectedArtifactRef.model_validate_json(selector.model_dump_json()),
        schema_name=manifest.artifact_schema.name,
        schema_version=manifest.artifact_schema.version,
        payload_sha256="sha256:" + content_hash(raw),
    )
    manifest_bytes = reader.get_raw_manifest_bytes(selector)
    if type(manifest).model_validate_json(manifest_bytes) != manifest:
        raise ValueError("selected_session_manifest_changed")
    signature = None
    try:
        with reader.open_member(selector, "signature") as stream:
            signature = b"".join(iter(stream.read, b""))
    except FileNotFoundError:
        pass
    return SelectedSession(value, material.model_dump(mode="json"), raw, manifest_bytes, signature)
