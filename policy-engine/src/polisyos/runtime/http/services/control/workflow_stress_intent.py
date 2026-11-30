"""Bind an explicit workflow stress intent to Runtime route and job custody."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    ArtifactTenantContextInfo,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.core.contracts import (
    WorkflowRunRequest,
    WorkflowStressObjectiveAdmission,
    WorkflowStressObjectiveIntent,
)
from polisyos.core.security import get_current_access_scope_or_none

from .observational_source_access import _reader_source_read_scope, _require_source_read_owner

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionScope,
        ControlJobRecord,
        ControlOutboxRecord,
    )


_STRESS_INTENT_PAYLOAD_KEY = "workflow_stress_objective_admission"
_STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY = "workflow_stress_payload_artifact_ref"
_STRESS_INTENT_LIVE_STATE_KEY = "_runtime_selected_stress_intent"
_STRESS_JOB_PAYLOAD_KIND = "runtime.control_job_payload.workflow_run"
_STRESS_JOB_PAYLOAD_SCHEMA = "polisyos.runtime.ControlJobPayload"
_STRESS_JOB_PAYLOAD_VERSION = "1.1"


class _WorkflowStressJobSelection(BaseModel):
    """The Runtime-owned portion of the selected immutable job payload."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    purpose: Literal["finite_stress_objective"]
    job_id: str
    run_id: str
    tenant_id: str
    cell_id: str
    actor_subject: str
    request_body_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    request_query_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    authorized_resource_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    intent: WorkflowStressObjectiveIntent


@dataclass(frozen=True, slots=True)
class _WorkflowLaunchAuthorization:
    tenant_id: str
    cell_id: str
    actor_subject: str
    body_sha256: str
    query_sha256: str
    resource_digest: str


def _prepare_workflow_stress_selection(
    *,
    request: WorkflowRunRequest,
    job_id: str,
    run_id: str,
    scope: ControlJobExecutionScope,
    authorization_proof: object,
    request_body: bytes,
    request_query: bytes,
) -> _WorkflowStressJobSelection:
    """Reconcile the complete typed request with the stock route permission."""
    binding = _verify_workflow_launch_request(
        request=request,
        scope=scope,
        authorization_proof=authorization_proof,
        request_body=request_body,
        request_query=request_query,
    )
    if request.stress_objective_intent is None:
        raise ValueError("workflow_stress_authorization_request_mismatch")
    return _WorkflowStressJobSelection(
        purpose="finite_stress_objective",
        job_id=job_id,
        run_id=run_id,
        tenant_id=binding.tenant_id,
        cell_id=binding.cell_id,
        actor_subject=binding.actor_subject,
        request_body_sha256=binding.body_sha256,
        request_query_sha256=binding.query_sha256,
        authorized_resource_digest=binding.resource_digest,
        intent=request.stress_objective_intent,
    )


def _verify_workflow_launch_request(
    *,
    request: WorkflowRunRequest,
    scope: ControlJobExecutionScope,
    authorization_proof: object,
    request_body: bytes,
    request_query: bytes,
) -> _WorkflowLaunchAuthorization:
    """Verify the current route permission and the exact request it authorized."""
    from polisyos.runtime.http.authorization import (
        BoundActionPermissionVerification,
        ResourceBindingSource,
    )
    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.resource_binding import (
        BindingAuthority,
        BoundAuthorizationResource,
        _canonical_json,
        _sha256,
    )

    if type(authorization_proof) is not BoundActionPermissionVerification:
        raise ValueError("workflow_launch_authorization_proof_not_established")
    verification = authorization_proof.verification
    resource = authorization_proof.bound_resource
    requirement = verification.requirement
    access = get_current_access_scope_or_none()
    if (
        type(resource) is not BoundAuthorizationResource
        or resource.requirement is not requirement
        or requirement.permission is not RuntimePermission.RUNS_LAUNCH
        or requirement.permission not in verification.granted_permissions
        or requirement.resource_binding.source is not ResourceBindingSource.TENANT_COLLECTION
        or requirement.resource_binding.resource_kind != "runtime.run_collection"
        or resource.authority is not BindingAuthority.TENANT_COLLECTION
        or resource.tenant_id != verification.tenant_id
        or resource.canonical_selectors != (("tenant_id", _canonical_json(verification.tenant_id)),)
        or resource.resolved_context is not None
        or resource.policy_targets
        or scope.status != "established"
        or scope.actor_authenticated is not True
        or scope.tenant_id != verification.tenant_id
        or scope.actor_subject != verification.subject
        or scope.actor_roles != tuple(sorted(role.value for role in verification.roles))
        or access is None
        or (access.user_sub, access.tenant_id, access.cell_id)
        != (scope.actor_subject, scope.tenant_id, scope.cell_id)
        or not scope.tenant_id
        or not scope.cell_id
        or not scope.actor_subject
    ):
        raise ValueError("workflow_launch_authorization_scope_not_established")
    if (
        resource.body_sha256 != _sha256(request_body)
        or resource.query_sha256 != _sha256(request_query)
        or resource.resource_digest
        != _workflow_launch_resource_digest(
            scope.tenant_id, resource.body_sha256, resource.query_sha256
        )
    ):
        raise ValueError("workflow_launch_authorization_body_not_established")
    if WorkflowRunRequest.model_validate_json(request_body) != request:
        raise ValueError("workflow_launch_authorization_request_mismatch")
    return _WorkflowLaunchAuthorization(
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        actor_subject=scope.actor_subject,
        body_sha256=resource.body_sha256,
        query_sha256=resource.query_sha256,
        resource_digest=resource.resource_digest,
    )


def _read_workflow_stress_admission(
    store: ArtifactStore,
    *,
    job: ControlJobRecord,
    scope: ControlJobExecutionScope,
    created: ControlOutboxRecord,
) -> WorkflowStressObjectiveAdmission:
    """Reopen the exact payload selected by the reconciled creation envelope."""
    if (
        job.kind != "workflow_run"
        or not job.run_id
        or not job.payload_ref
        or not job.started_at
        or scope.status != "established"
        or scope.actor_authenticated is not True
        or not scope.tenant_id
        or not scope.cell_id
        or not scope.actor_subject
        or scope.actor_subject != job.submitted_by
        or (created.job_id, created.run_id) != (job.job_id, job.run_id)
        or created.topic != "control.job.created"
        or created.created_at > job.started_at
    ):
        raise ValueError("workflow_stress_admission_scope_not_established")
    read_scope = _reader_source_read_scope(scope.tenant_id, scope.cell_id)
    _require_source_read_owner(store, read_scope)
    ref = ArtifactRef.model_validate(created.payload.get(_STRESS_INTENT_SELECTED_PAYLOAD_REF_KEY))
    if (
        ref.manifest_profile_sha256 is None
        or str(ref.artifact_id) != job.payload_ref
        or ref.kind != _STRESS_JOB_PAYLOAD_KIND
        or ref.media_type != "application/json"
    ):
        raise ValueError("workflow_stress_admission_payload_not_selected")
    manifest = read_core_manifest_profile(store, ref)[0]
    payload = load_core_json_artifact(store, ref)
    if not isinstance(payload, Mapping):
        raise ValueError("workflow_stress_admission_payload_not_established")
    selection = _WorkflowStressJobSelection.model_validate(payload.get(_STRESS_INTENT_PAYLOAD_KEY))
    state = payload.get("state_payload")
    params = state.get("params") if isinstance(state, Mapping) else None
    inputs = state.get("inputs") if isinstance(state, Mapping) else None
    if (
        (manifest.kind, manifest.media_type) != (_STRESS_JOB_PAYLOAD_KIND, "application/json")
        or manifest.artifact_schema
        != SchemaInfo(name=_STRESS_JOB_PAYLOAD_SCHEMA, version=_STRESS_JOB_PAYLOAD_VERSION)
        or manifest.tenant_context
        != ArtifactTenantContextInfo(tenant_id=scope.tenant_id, cell_id=scope.cell_id)
        or tuple(manifest.inputs or ()) != _workflow_stress_selection_inputs(selection.intent)
        or (selection.job_id, selection.run_id, selection.tenant_id, selection.cell_id)
        != (job.job_id, job.run_id, scope.tenant_id, scope.cell_id)
        or selection.actor_subject != scope.actor_subject
        or selection.authorized_resource_digest
        != _workflow_launch_resource_digest(
            scope.tenant_id, selection.request_body_sha256, selection.request_query_sha256
        )
        or (payload.get("run_id"), payload.get("tenant_id"), payload.get("cell_id"))
        != (job.run_id, scope.tenant_id, scope.cell_id)
        or not isinstance(inputs, Mapping)
        or not isinstance(params, Mapping)
        or params.get("policy_candidate_ref")
        != selection.intent.candidate_ref.model_dump(mode="json")
    ):
        raise ValueError("workflow_stress_admission_payload_mismatch")
    _verify_workflow_stress_intent_sources(
        store, selection.intent, inputs, tenant_id=scope.tenant_id, cell_id=scope.cell_id
    )
    return WorkflowStressObjectiveAdmission(
        run_id=job.run_id,
        job_id=job.job_id,
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        actor_subject=scope.actor_subject,
        created_event_id=created.event_id,
        created_at=created.created_at,
        intent=selection.intent,
        intent_ref=ref,
    )


def _workflow_launch_resource_digest(tenant_id: str, body_sha256: str, query_sha256: str) -> str:
    """Recompute the canonical launch binding saved in the job payload."""
    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.resource_binding import (
        BindingAuthority,
        _canonical_json,
        _digest_payload,
        authorization_resource_digest_inputs,
    )

    return _digest_payload(
        authorization_resource_digest_inputs(
            permission=RuntimePermission.RUNS_LAUNCH.value,
            resource_kind="runtime.run_collection",
            authority=BindingAuthority.TENANT_COLLECTION.value,
            tenant_id=tenant_id,
            body_sha256=body_sha256,
            query_sha256=query_sha256,
            selectors=(("tenant_id", _canonical_json(tenant_id)),),
            resolved_context=None,
        )
    )


def _verify_workflow_stress_intent_sources(
    store: ArtifactStore,
    intent: WorkflowStressObjectiveIntent,
    inputs: Mapping[str, object],
    *,
    tenant_id: str,
    cell_id: str,
) -> None:
    """Reopen the owned candidate and bounded plan through their existing producers."""
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.core.contracts import DataSnapshot
    from polisyos.core.registry import load_registry_bundle_payload
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scientist.policy_design import (
        PolicyCandidateSchema,
        validate_selected_workflow_stress_intent,
    )

    _require_source_read_owner(store, _reader_source_read_scope(tenant_id, cell_id))
    if intent.candidate_ref.kind != PolicyCandidateSchema.ARTIFACT_KIND:
        raise ValueError("workflow_stress_candidate_kind_mismatch")
    candidate = validate_core_model_json_artifact(
        PolicyCandidateSchema, store, intent.candidate_ref
    )
    trinity_ref = ArtifactRef.model_validate(inputs.get("trinity_bundle_ref"))
    snapshot_ref = ArtifactRef.model_validate(inputs.get("data_snapshot_ref"))
    registry_ref = ArtifactRef.model_validate(inputs.get("registry_bundle_ref"))
    if (
        trinity_ref.manifest_profile_sha256 is None
        or trinity_ref.kind != TrinityBundle.ARTIFACT_KIND
        or snapshot_ref.manifest_profile_sha256 is None
        or snapshot_ref.kind != DataSnapshot.ARTIFACT_KIND
        or registry_ref.manifest_profile_sha256 is None
        or registry_ref.kind != "core.registry_bundle"
        or str(snapshot_ref.artifact_id) != candidate.trinity_bundle.model_spec.data_snapshot_ref
    ):
        raise ValueError("workflow_stress_candidate_world_selection_mismatch")
    candidate_manifest = read_core_manifest_profile(store, intent.candidate_ref)[0]
    _require_exact_stress_source_edge(
        candidate_manifest, snapshot_ref, role="world_model_data_snapshot"
    )
    _require_exact_stress_source_edge(candidate_manifest, registry_ref, role="world_model_registry")
    trinity_manifest = read_core_manifest_profile(store, trinity_ref)[0]
    _require_exact_stress_source_edge(
        trinity_manifest, intent.candidate_ref, role="policy_candidate"
    )
    trinity = validate_core_model_json_artifact(TrinityBundle, store, trinity_ref)
    canon_spec = CanonSpec(forbid_floats=False)
    if to_canonical_bytes(trinity.model_dump(mode="json"), canon_spec) != (
        to_canonical_bytes(candidate.trinity_bundle.model_dump(mode="json"), canon_spec)
    ):
        raise ValueError("workflow_stress_candidate_world_selection_mismatch")
    validate_core_model_json_artifact(DataSnapshot, store, snapshot_ref)
    load_registry_bundle_payload(store, registry_ref)
    validate_selected_workflow_stress_intent(store, candidate=candidate, intent=intent)


def _require_exact_stress_source_edge(
    manifest: ArtifactManifest,
    ref: ArtifactRef,
    *,
    role: str,
) -> None:
    """Match the producer's one profiled input for this relationship."""
    selected = tuple(edge for edge in manifest.inputs or () if edge.role == role)
    if selected != (input_ref_from_artifact_ref(ref, role=role),):
        raise ValueError(f"workflow_stress_{role}_edge_not_selected")


def _workflow_stress_selection_inputs(
    intent: WorkflowStressObjectiveIntent,
) -> tuple[InputRef, InputRef]:
    """Return the exact candidate and finite-plan lineage for the selected job."""
    return (
        input_ref_from_artifact_ref(intent.candidate_ref, role="stress_candidate"),
        input_ref_from_artifact_ref(intent.plan_ref, role="stress_plan"),
    )
