"""Read an exact policy bundle without conferring authority on candidate output."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    artifact_ref_identity_key,
    read_core_input_manifest_profile_bounded,
    read_core_json_artifact,
    read_core_json_artifact_bounded,
    read_core_manifest_profile_bounded,
    validate_core_model_bounded_read,
)
from polisyos.core.contracts.decision_validity import (
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.security import PolicyOSRole
from polisyos.scientist.policy_design import PolicyArtifactBundle, PolicyBrief

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import (
        ArtifactManifest,
        ArtifactStore,
        CoreJsonArtifactBoundedRead,
        CoreJsonManifestBoundedRead,
        InputRef,
    )
    from polisyos.core.security import AccessScope

    from .run_index import IndexedRunRecord

POLICY_VIEW_RESOURCE = "runtime.artifact.policy_view"
_BUNDLE_EDGE = "artifact.policy_output_bundle_ref"
_LIMITS = CoreJsonReadLimits(
    max_manifest_bytes=256_000,
    max_bytes=2_000_000,
    max_depth=48,
    max_elements=100_000,
)


class PolicyBundleViewRefusedError(ValueError):
    """Indicate that the selected policy projection cannot be established."""


class PolicyBundleAudience(StrEnum):
    """Identify the allowed private view of a policy edition."""

    READER = "reader"
    REVIEWER = "reviewer"
    EXPERT = "expert"
    MACHINE = "machine"


class PolicyBundleNextAction(StrEnum):
    """Describe a read-side next step for the selected edition."""

    READ = "read_candidate"
    REVIEW = "review_basis"
    CHECK = "check_current_validity"


class PolicyEditionValidity(BaseModel):
    """Keep the recorded issue-time evaluation distinct from the current evaluation."""

    model_config = ConfigDict(extra="forbid")

    issue_status: DecisionValidityStatus | None
    issue_evaluated_at: AwareDatetime | None
    current_status: DecisionValidityStatus | None
    current_evaluated_at: AwareDatetime | None
    current_review_required: bool | None


class PolicyBundleView(BaseModel):
    """Allowlisted material and read semantics for one exact policy edition."""

    model_config = ConfigDict(extra="forbid")

    audience: PolicyBundleAudience
    selected_packet: ArtifactRef
    selected_bundle: ArtifactRef
    selected_bundle_created_at: AwareDatetime
    candidate_id: str
    title: str
    executive_summary: str
    candidate_readiness: str
    validity: PolicyEditionValidity
    next_action: PolicyBundleNextAction
    uncertainty: tuple[str, ...]
    constraint_notes: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    assumptions: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_brief: ArtifactRef | None = Field(default=None, exclude_if=lambda value: value is None)


def policy_bundle_audience(scope: AccessScope) -> PolicyBundleAudience:
    """Select a view from the effective, server-authorized principal scope."""
    if PolicyOSRole.SERVICE in scope.roles:
        return PolicyBundleAudience.MACHINE
    if PolicyOSRole.ADMIN in scope.roles:
        return PolicyBundleAudience.EXPERT
    if PolicyOSRole.ANALYST in scope.roles:
        return PolicyBundleAudience.REVIEWER
    if PolicyOSRole.VIEWER in scope.roles:
        return PolicyBundleAudience.READER
    raise PolicyBundleViewRefusedError("policy_bundle_audience_unavailable")


def read_policy_bundle_packet(
    store: ArtifactStore, selected_packet: ArtifactRef
) -> CoreJsonArtifactBoundedRead:
    """Open the owner-selected bounded decision packet for a policy-bundle reader."""
    return read_core_json_artifact_bounded(store, selected_packet, limits=_LIMITS)


def _policy_bundle_edge(payload: object, manifest: ArtifactManifest) -> InputRef:
    link = payload.get("policy_output_bundle") if isinstance(payload, dict) else None
    edges = [edge for edge in manifest.inputs if edge.role == _BUNDLE_EDGE]
    if (
        not isinstance(link, dict)
        or len(edges) != 1
        or edges[0].manifest_profile_sha256 is None
        or link.get("bundle_ref") != str(edges[0].artifact_id)
    ):
        raise PolicyBundleViewRefusedError("policy_bundle_packet_binding_invalid")
    return edges[0]


def require_local_policy_bundle_binding(
    store: ArtifactStore,
    *,
    selected_packet: ArtifactRef,
    selected_bundle: ArtifactRef,
    run_id: str,
) -> None:
    """Reopen server-enrolled identities using the exact owner's replay operations."""
    manifest = store.get_manifest(selected_packet)
    if manifest.byte_size > _LIMITS.max_bytes:
        raise PolicyBundleViewRefusedError("policy_bundle_packet_binding_invalid")
    packet = read_core_json_artifact(store, selected_packet)
    edge = _policy_bundle_edge(packet.value, manifest)
    if (
        not isinstance(packet.value, dict)
        or packet.value.get("run_id") != run_id
        or edge.artifact_id != selected_bundle.artifact_id
        or edge.manifest_profile_sha256 != selected_bundle.manifest_profile_sha256
    ):
        raise PolicyBundleViewRefusedError("policy_bundle_packet_binding_invalid")


def read_policy_bundle_manifest(
    store: ArtifactStore, packet_read: CoreJsonArtifactBoundedRead
) -> CoreJsonManifestBoundedRead:
    """Resolve a packet's unique bundle edge and check its selected native kind."""
    edge = _policy_bundle_edge(packet_read.value, packet_read.manifest)
    selected = read_core_input_manifest_profile_bounded(
        store, edge, max_manifest_bytes=_LIMITS.max_manifest_bytes
    )
    bundle_ref = selected.effective_ref
    if (
        bundle_ref.kind != "scientist.policy_artifact_bundle"
        or bundle_ref.media_type != "application/json"
    ):
        raise PolicyBundleViewRefusedError("policy_bundle_packet_binding_invalid")
    return selected


def read_policy_bundle_view(
    store: ArtifactStore,
    selected_packet: ArtifactRef,
    *,
    audience: PolicyBundleAudience,
    resolve_run: Callable[[str, ArtifactRef], IndexedRunRecord],
    admit_source: Callable[[ArtifactRef], None],
) -> PolicyBundleView:
    """Read typed material from the unique exact bundle edge of a scoped run packet."""
    admit_source(selected_packet)
    packet_read = read_policy_bundle_packet(store, selected_packet)
    payload = packet_read.value
    if not isinstance(payload, dict) or not isinstance(payload.get("run_id"), str):
        raise PolicyBundleViewRefusedError("policy_bundle_packet_binding_invalid")
    run = resolve_run(payload["run_id"], selected_packet)
    bundle_manifest = read_policy_bundle_manifest(store, packet_read)
    link = payload["policy_output_bundle"]
    bundle_ref = bundle_manifest.effective_ref
    admit_source(bundle_ref)
    bundle = validate_core_model_bounded_read(
        PolicyArtifactBundle,
        read_core_json_artifact_bounded(
            store, bundle_ref, limits=_LIMITS, manifest_read=bundle_manifest
        ),
    )

    brief_ref = ArtifactRef.model_validate(bundle.policy_brief_ref.model_dump())
    if (
        brief_ref.manifest_profile_sha256 is None
        or brief_ref.kind != "scientist.policy_brief"
        or brief_ref.media_type != "application/json"
        or link.get("policy_brief_ref") != str(brief_ref.artifact_id)
    ):
        raise PolicyBundleViewRefusedError("policy_bundle_brief_binding_invalid")
    brief_manifest = read_core_manifest_profile_bounded(
        store, brief_ref, max_manifest_bytes=_LIMITS.max_manifest_bytes
    )
    if artifact_ref_identity_key(brief_manifest.effective_ref) != artifact_ref_identity_key(
        brief_ref
    ):
        raise PolicyBundleViewRefusedError("policy_bundle_brief_binding_invalid")
    admit_source(brief_ref)
    brief = validate_core_model_bounded_read(
        PolicyBrief,
        read_core_json_artifact_bounded(
            store, brief_ref, limits=_LIMITS, manifest_read=brief_manifest
        ),
    )
    raw_baseline = payload.get("decision_validity_baseline")
    issue = (
        DecisionValidityEvaluation.model_validate(raw_baseline)
        if raw_baseline is not None
        else None
    )
    details = run.details
    validity = PolicyEditionValidity(
        issue_status=issue.status if issue is not None else None,
        issue_evaluated_at=issue.evaluated_at if issue is not None else None,
        current_status=details.decision_validity_status,
        current_evaluated_at=details.decision_validity_checked_at,
        current_review_required=details.decision_review_required,
    )
    if validity.current_status is None:
        next_action = PolicyBundleNextAction.CHECK
    elif (
        validity.current_status != DecisionValidityStatus.ACTIVE
        or brief.hard_constraint_notes
        or brief.uncertainty_highlights
    ):
        next_action = PolicyBundleNextAction.REVIEW
    else:
        next_action = PolicyBundleNextAction.READ

    return PolicyBundleView(
        audience=audience,
        selected_packet=selected_packet,
        selected_bundle=bundle_ref,
        selected_bundle_created_at=bundle.created_at,
        candidate_id=bundle.candidate_id,
        title=brief.title,
        executive_summary=brief.executive_summary,
        candidate_readiness=brief.readiness_level,
        validity=validity,
        next_action=next_action,
        uncertainty=tuple(brief.uncertainty_highlights),
        constraint_notes=(
            tuple(brief.hard_constraint_notes) if audience != PolicyBundleAudience.READER else None
        ),
        assumptions=(
            tuple(brief.surfaced_assumptions) if audience == PolicyBundleAudience.EXPERT else None
        ),
        selected_brief=(
            brief_ref
            if audience in (PolicyBundleAudience.EXPERT, PolicyBundleAudience.MACHINE)
            else None
        ),
    )
