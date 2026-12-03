"""Admit signed decision-history assignments for an explicitly configured dev profile."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.common.timestamps import utc_now
from polisyos.core.artifacts import read_core_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.signing import Ed25519Verifier
from polisyos.core.canon import content_hash, to_canonical_bytes

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore

LOCAL_DECISION_CUSTODY_PROFILE_ENV = "POLISYOS_LOCAL_DECISION_CUSTODY_PROFILE"
LOCAL_DECISION_CUSTODY_ASSIGNMENT_KIND = "scientist.decision_custody_assignment"
LOCAL_DECISION_CUSTODY_ASSIGNMENT_SCHEMA = "polisyos.scientist.LocalDecisionCustodyAssignment"

_IDENTIFIER = Annotated[str, Field(min_length=1, max_length=256)]
_MAX_PROFILE_BYTES = 65_536


class LocalDecisionCustodyAssignment(BaseModel):
    """Name a revision for a local custody subject with its exact predecessor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    authority_purpose: Literal["decision_history"] = "decision_history"
    assigning_system: _IDENTIFIER
    local_subject_id: _IDENTIFIER
    tenant_id: _IDENTIFIER
    cell_id: _IDENTIFIER
    run_id: _IDENTIFIER
    rule_version: _IDENTIFIER
    revision: int = Field(ge=1, strict=True)
    predecessor_packet_ref: ArtifactRef | None = None
    issued_at: AwareDatetime
    effective_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def _check_predecessor(self) -> LocalDecisionCustodyAssignment:
        ref = self.predecessor_packet_ref
        if (self.revision == 1) != (ref is None):
            raise ValueError("decision_custody_predecessor_required_for_revision")
        if ref is not None and (
            ref.kind != "scientist.decision_packet"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("decision_custody_predecessor_profile_required")
        if self.issued_at > self.effective_at:
            raise ValueError("decision_custody_effect_precedes_issue")
        return self

    def lineage_key(self) -> str:
        """Derive the key from the qualified opaque identity."""
        return content_hash(
            to_canonical_bytes(
                {
                    "scheme": "local-decision-custody.v1",
                    "assigning_system": self.assigning_system,
                    "tenant_id": self.tenant_id,
                    "cell_id": self.cell_id,
                    "local_subject_id": self.local_subject_id,
                }
            )
        )


class _LocalDecisionCustodyTrust(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"]
    execution_profile: Literal["dev"]
    assigning_system: _IDENTIFIER
    trusted_public_key_pem: str
    allowed_scopes: tuple[tuple[_IDENTIFIER, _IDENTIFIER], ...] = Field(min_length=1)
    rule_version: _IDENTIFIER


def read_local_decision_custody_assignment(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
) -> LocalDecisionCustodyAssignment:
    """Resolve and verify the exact configured run-scoped assignment.

    Args:
        store: CAS view enforcing the actual tenant and cell.
        ref: Selected profile of the assigning system's signed evidence.
        run_id: Core run whose revision is being issued.
        tenant_id: Tenant established by the run and scoped store.
        cell_id: Cell established by the run and scoped store.

    Returns:
        Assignment established for the development decision-history reader.

    Raises:
        ValueError: Configuration, scope, evidence, or signature is unavailable.
    """
    profile_path = os.environ.get(LOCAL_DECISION_CUSTODY_PROFILE_ENV)
    if not profile_path:
        raise ValueError("local_decision_custody_profile_not_configured")
    try:
        with Path(profile_path).open("rb") as profile:
            raw_trust = profile.read(_MAX_PROFILE_BYTES + 1)
        if len(raw_trust) > _MAX_PROFILE_BYTES:
            raise ValueError("local_decision_custody_profile_too_large")
        trust = _LocalDecisionCustodyTrust.model_validate_json(raw_trust)
        verifier = Ed25519Verifier(strict_identity=True)
        verifier.load_trusted_key_pem(
            trust.trusted_public_key_pem.encode("ascii"), identity=trust.assigning_system
        )
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError("local_decision_custody_profile_invalid") from exc

    has_scoped_owner = getattr(store, "has_scoped_read_owner", None)
    if (
        (tenant_id, cell_id) not in trust.allowed_scopes
        or not callable(has_scoped_owner)
        or not has_scoped_owner(tenant_id=tenant_id, cell_id=cell_id)
    ):
        raise ValueError("local_decision_custody_scope_mismatch")
    if (
        ref.kind != LOCAL_DECISION_CUSTODY_ASSIGNMENT_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("local_decision_custody_selected_profile_required")
    verify_signature = getattr(store, "verify_signature", None)
    if not callable(verify_signature) or not verify_signature(ref, verifier).ok:
        raise ValueError("local_decision_custody_signature_unverified")
    if store.get_manifest(ref).artifact_schema != SchemaInfo(
        name=LOCAL_DECISION_CUSTODY_ASSIGNMENT_SCHEMA, version="1.0"
    ):
        raise ValueError("local_decision_custody_schema_mismatch")
    assignment = LocalDecisionCustodyAssignment.model_validate(
        read_core_json_artifact(store, ref).value
    )
    if (
        (assignment.run_id, assignment.tenant_id, assignment.cell_id)
        != (run_id, tenant_id, cell_id)
        or assignment.assigning_system != trust.assigning_system
        or assignment.rule_version != trust.rule_version
        or assignment.effective_at > utc_now()
    ):
        raise ValueError("local_decision_custody_assignment_mismatch")
    return assignment
