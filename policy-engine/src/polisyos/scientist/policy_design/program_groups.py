"""Compare complete formalized action groups and select a candidate for analysis."""

from __future__ import annotations

import json
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactStore,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.scientist.agent.formalizer_composition import (
    CandidateRelation,
    ExactSourceSpan,
    FormalizedCandidateGroup,
)
from polisyos.scientist.agent.protocols import DraftResult
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)

_PRODUCER = ProducerInfo(component="polisyos.scientist.policy_design.program_groups", version="1.0")


class _ProgramGroup(BaseModel):
    """Bind the whole formalized set before any member can be selected."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    ARTIFACT_KIND: ClassVar[str] = "scientist.policy_design.program_group"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.PolicyProgramGroup"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    proposal: FormalizedCandidateGroup
    data_snapshot_ref: ArtifactRef
    registry_bundle_ref: ArtifactRef
    authority_purpose: Literal["candidate_comparison_only"] = "candidate_comparison_only"


def _world_inputs(store: ArtifactStore, record: _ProgramGroup) -> list[InputRef]:
    edges: list[InputRef] = []
    for ref, role, kind in (
        (record.data_snapshot_ref, "world_model_data_snapshot", "fabric.data_snapshot"),
        (record.registry_bundle_ref, "world_model_registry", "core.registry_bundle"),
    ):
        if (
            ref.kind != kind
            or ref.manifest_profile_sha256 is None
            or artifact_ref_for_manifest(store.get_manifest(ref)) != ref
            or not store.verify(ref).ok
        ):
            raise ValueError("program_group_world_input_not_verified")
        edges.append(input_ref_from_artifact_ref(ref, role=role))
    for bundle in record.proposal.bundles:
        if str(bundle.model_spec.data_snapshot_ref) != str(
            record.data_snapshot_ref.artifact_id
        ) or str(bundle.model_spec.registry_bundle_ref) != str(
            record.registry_bundle_ref.artifact_id
        ):
            raise ValueError("program_group_world_input_mismatch")
    return edges


class ProgramOption(BaseModel):
    """One admissible group membership for analysis, with no execution authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    member_ids: tuple[str, ...]
    candidate: PolicyCandidateSchema


def persist_program_group(
    store: ArtifactStore,
    proposal: FormalizedCandidateGroup,
    *,
    original_source: str,
    draft: DraftResult,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> ArtifactRef:
    """Verify against the authored request and persist the complete comparison basis."""
    proposal = FormalizedCandidateGroup.model_validate_json(proposal.model_dump_json())
    proposal.verify_against(original_source, draft)
    record = _ProgramGroup(
        proposal=proposal,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
    )
    return store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=record.ARTIFACT_KIND,
            media_type=record.ARTIFACT_MEDIA_TYPE,
            producer=_PRODUCER,
            inputs=_world_inputs(store, record),
            schema=SchemaInfo(
                name=record.ARTIFACT_SCHEMA_NAME, version=record.ARTIFACT_SCHEMA_VERSION
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def read_program_options(
    store: ArtifactStore,
    group_ref: ArtifactRef,
    *,
    original_source: str,
    draft: DraftResult,
    source_span: ExactSourceSpan,
    relation: CandidateRelation,
    member_ids: tuple[str, ...],
) -> tuple[ProgramOption, ...]:
    """Reconcile source, membership and every program before exposing any option."""
    if group_ref.manifest_profile_sha256 is None:
        raise ValueError("program_group_selected_profile_required")
    manifest = store.get_manifest(group_ref)
    if (
        artifact_ref_for_manifest(manifest) != group_ref
        or manifest.kind != _ProgramGroup.ARTIFACT_KIND
        or manifest.media_type != _ProgramGroup.ARTIFACT_MEDIA_TYPE
        or manifest.artifact_schema
        != SchemaInfo(
            name=_ProgramGroup.ARTIFACT_SCHEMA_NAME, version=_ProgramGroup.ARTIFACT_SCHEMA_VERSION
        )
        or manifest.producer != _PRODUCER
    ):
        raise ValueError("program_group_origin_mismatch")
    # Core first admits and decodes its tagged scalars. The embedded strict
    # DraftResult accepts a JSON object, not an untyped Python mapping.
    value = load_core_json_artifact(store, group_ref)
    record = _ProgramGroup.model_validate_json(json.dumps(value, allow_nan=False), strict=True)
    if manifest.inputs != _world_inputs(store, record):
        raise ValueError("program_group_world_inputs_mismatch")
    group = record.proposal
    group.verify_against(original_source, draft)
    if (
        group.source_span != source_span
        or group.member_ids != member_ids
        or group.relation != relation
    ):
        raise ValueError("program_group_declaration_mismatch")
    sets = group.bundle_member_ids()
    return tuple(
        ProgramOption(
            member_ids=members,
            candidate=PolicyCandidateSchema.from_trinity_bundle(
                bundle,
                candidate_id=f"group_{group_ref.artifact_id.hex}_{index}",
                metadata={
                    "source_program_group": group_ref.model_dump(mode="json"),
                    "member_ids": list(members),
                    "relation": relation,
                    "authority_purpose": record.authority_purpose,
                },
            ),
        )
        for index, (members, bundle) in enumerate(zip(sets, group.bundles, strict=True))
    )


def select_program_for_analysis(
    store: ArtifactStore,
    group_ref: ArtifactRef,
    *,
    original_source: str,
    draft: DraftResult,
    source_span: ExactSourceSpan,
    relation: CandidateRelation,
    member_ids: tuple[str, ...],
    selected_members: tuple[str, ...],
) -> ArtifactRef:
    """Resolve an explicit choice into the ordinary persisted candidate interface.

    No client-provided bundle, candidate or score can replace a proposed option.
    Selection authorizes neither deployment nor a claim about the chosen program.
    """
    options = read_program_options(
        store,
        group_ref,
        original_source=original_source,
        draft=draft,
        source_span=source_span,
        relation=relation,
        member_ids=member_ids,
    )
    matches = [option for option in options if option.member_ids == selected_members]
    if len(matches) != 1:
        raise ValueError("program_group_selection_not_a_complete_option")
    return persist_policy_candidate_schema(
        store,
        matches[0].candidate,
        inputs=[
            input_ref_from_artifact_ref(group_ref, role="formalized_program_group"),
            *store.get_manifest(group_ref).inputs,
        ],
        return_selected_profile=True,
    )
