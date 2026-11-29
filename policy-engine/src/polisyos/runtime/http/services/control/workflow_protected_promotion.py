"""Bind L6's internal promotion port to one admitted Runtime workflow job."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core.artifacts import load_core_json_artifact, read_core_manifest_profile
from polisyos.core.contracts.protected_promotion import (
    ProtectedPromotionResult,
    ProtectedPromotionScope,
)
from polisyos.core.security import get_current_cell_id, get_current_tenant_id_or_none
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobExecutionAdmissionError,
    ControlJobLeaseLostError,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
    from polisyos.core.contracts.protected_promotion import (
        ProtectedPromotionPurpose,
        ProtectedPromotionRequest,
        ProtectedPromotionRunPort,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionAdmission,
        ControlJobRecord,
        ControlPlaneStore,
    )
    from polisyos.runtime.quality.promotion_permit import RuntimeProtectedPromotion


def bind_workflow_protected_promotion(
    *,
    control_store: ControlPlaneStore,
    artifact_store: ArtifactStore,
    runtime: RuntimeProtectedPromotion,
    job: ControlJobRecord,
    purpose: ProtectedPromotionPurpose,
) -> ProtectedPromotionRunPort | None:
    """Install a port only for the same admitted, authenticated and live job."""
    try:
        current = control_store.current_execution_job_admission()
    except (ControlJobExecutionAdmissionError, ControlJobLeaseLostError):
        return None

    scope = current.scope
    if (
        not runtime.uses_control_store(control_store)
        or not current.matches_job_record(job)
        or current.job.kind != "workflow_run"
        or scope.status != "established"
        or scope.actor_authenticated is not True
        or not scope.actor_subject
        or not scope.tenant_id
        or not scope.cell_id
    ):
        return None
    return _WorkflowProtectedPromotion(
        control_store=control_store,
        artifact_store=artifact_store,
        runtime=runtime,
        admission=current,
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        requester_identity=scope.actor_subject,
        attempt_id=f"{current.job.job_id}:{current.attempt}",
        purpose=purpose,
    )


@dataclass(frozen=True)
class _WorkflowProtectedPromotion:
    control_store: ControlPlaneStore
    artifact_store: ArtifactStore
    runtime: RuntimeProtectedPromotion
    admission: ControlJobExecutionAdmission
    tenant_id: str
    cell_id: str
    requester_identity: str
    attempt_id: str
    purpose: ProtectedPromotionPurpose

    def _has_current_owner(self) -> bool:
        if (get_current_tenant_id_or_none(), get_current_cell_id()) != (
            self.tenant_id,
            self.cell_id,
        ):
            return False
        try:
            fresh = self.control_store.current_execution_job_admission()
        except (ControlJobExecutionAdmissionError, ControlJobLeaseLostError):
            return False
        return fresh.same_execution_identity(self.admission)

    def _candidate_scope(self, candidate_ref: SelectedArtifactRef) -> ProtectedPromotionScope:
        from polisyos.scientist.policy_design import PolicyCandidateSchema

        manifest, _ = read_core_manifest_profile(self.artifact_store, candidate_ref)
        schema = manifest.artifact_schema
        if (
            manifest.kind != PolicyCandidateSchema.ARTIFACT_KIND
            or manifest.media_type != PolicyCandidateSchema.ARTIFACT_MEDIA_TYPE
            or schema is None
            or schema.name != PolicyCandidateSchema.ARTIFACT_SCHEMA_NAME
            or schema.version != PolicyCandidateSchema.ARTIFACT_SCHEMA_VERSION
        ):
            raise ValueError("protected_promotion_candidate_contract_invalid")
        candidate = PolicyCandidateSchema.model_validate(
            load_core_json_artifact(self.artifact_store, candidate_ref)
        )
        if candidate.schema_version != schema.version:
            raise ValueError("protected_promotion_candidate_version_mismatch")
        return ProtectedPromotionScope(
            tenant_id=self.tenant_id,
            cell_id=self.cell_id,
            subject_id=candidate.trinity_bundle.problem_frame.problem_id,
            purpose=self.purpose,
        )

    def prepare(self, *, candidate_ref: SelectedArtifactRef) -> ProtectedPromotionRequest | None:
        """Open the prior effect and selected source under the exact admitted scope."""
        if not self._has_current_owner():
            return None
        try:
            scope = self._candidate_scope(candidate_ref)
            return self.runtime.prepare(
                scope=scope,
                requester_identity=self.requester_identity,
                attempt_id=self.attempt_id,
                candidate_ref=candidate_ref,
            )
        except (KeyError, OSError, TypeError, ValueError):
            return None

    def __call__(self, request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        """Send the selected request to the writer while the bound job remains current."""
        if not self._has_current_owner():
            return ProtectedPromotionResult(
                status="blocked", reason="protected_promotion_workflow_scope_not_current"
            )
        if (
            request.scope.tenant_id != self.tenant_id
            or request.scope.cell_id != self.cell_id
            or request.scope.purpose != self.purpose
            or request.requester_identity != self.requester_identity
            or request.attempt_id != self.attempt_id
        ):
            return ProtectedPromotionResult(
                status="blocked", reason="protected_promotion_workflow_binding_mismatch"
            )
        try:
            scope = self._candidate_scope(request.candidate_ref)
        except (KeyError, OSError, TypeError, ValueError):
            return ProtectedPromotionResult(
                status="blocked", reason="protected_promotion_workflow_candidate_unavailable"
            )
        if request.scope != scope:
            return ProtectedPromotionResult(
                status="blocked", reason="protected_promotion_workflow_subject_mismatch"
            )
        return self.runtime(request)
