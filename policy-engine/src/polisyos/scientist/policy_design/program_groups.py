"""Compare complete formalized action groups and select a candidate for analysis."""

from __future__ import annotations

import json
from hashlib import sha256
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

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
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.scientist.agent.formalizer_composition import (
    CandidateRelation,
    ExactSourceSpan,
    FormalizedCandidateGroup,
    resolve_composition_source,
)
from polisyos.scientist.agent.protocols import DraftResult
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
    persist_policy_candidate_trinity_bundle,
)

_PRODUCER = ProducerInfo(component="polisyos.scientist.policy_design.program_groups", version="1.0")
_REVIEW_PRODUCER = ProducerInfo(
    component="polisyos.scientist.policy_design.program_reviews", version="1.0"
)
_DRAFT_ADAPTER = TypeAdapter(DraftResult)


class ProgramReview(BaseModel):
    """Source-bound candidate review awaiting a choice or unresolved clarification."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    ARTIFACT_KIND: ClassVar[str] = "scientist.policy_design.program_review"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.PolicyProgramReview"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_span: ExactSourceSpan
    draft: DraftResult
    status: Literal["selection_required", "conditional", "ambiguous", "membership_unresolved"]
    relation: CandidateRelation | None
    member_ids: tuple[str, ...]
    limitation: str | None
    group: FormalizedCandidateGroup | None
    candidate_only: Literal[True] = True
    authority_purpose: Literal["candidate_review_only"] = "candidate_review_only"

    def complete_options(self) -> tuple[tuple[str, ...], ...]:
        """List whole programs available for an explicit review selection."""
        if self.status != "selection_required" or self.group is None:
            return ()
        return self.group.bundle_member_ids()

    @property
    def unresolved_member_ids(self) -> tuple[str, ...]:
        """List draft actions outside the proposed group without assuming independence."""
        proposal = self.draft.composition_proposal
        if proposal is None:
            return ()
        offered = tuple(item.get("intervention_id") for item in self.draft.interventions)
        return proposal.unresolved_members(offered)

    @model_validator(mode="after")
    def _validate_review_shape(self) -> ProgramReview:
        if len(set(self.member_ids)) != len(self.member_ids) or any(
            not value or value.strip() != value for value in self.member_ids
        ):
            raise ValueError("program_review_member_ids_invalid")
        if self.status == "selection_required":
            if (
                self.relation is None
                or len(self.member_ids) < 2
                or self.limitation is not None
                or self.group is None
                or self.group.relation != self.relation
                or self.group.member_ids != self.member_ids
                or self.group.source_span != self.source_span
                or self.group.candidate_only is not True
            ):
                raise ValueError("program_review_candidate_group_mismatch")
        elif self.status == "membership_unresolved":
            proposal = self.draft.composition_proposal
            if (
                self.relation is None
                or len(self.member_ids) < 2
                or self.group is not None
                or not self.limitation
                or self.limitation.strip() != self.limitation
                or not self.unresolved_member_ids
                or proposal is None
                or proposal.status != "candidate_relation"
                or proposal.relation != self.relation
                or proposal.member_ids != self.member_ids
            ):
                raise ValueError("program_review_unresolved_membership_mismatch")
        elif (
            self.group is not None
            or not self.limitation
            or self.limitation.strip() != self.limitation
        ):
            raise ValueError("program_review_unresolved_state_mismatch")
        return self


class _ProgramGroup(BaseModel):
    """Bind the whole formalized set before any member can be selected."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    ARTIFACT_KIND: ClassVar[str] = "scientist.policy_design.program_group"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.PolicyProgramGroup"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    proposal: FormalizedCandidateGroup
    data_snapshot_ref: ArtifactRef
    registry_bundle_ref: ArtifactRef
    program_review_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    authority_purpose: Literal["candidate_comparison_only"] = "candidate_comparison_only"


def _require_canonical_program_wire(record: ProgramReview | _ProgramGroup, value: object) -> None:
    spec = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    if to_canonical_bytes(record.model_dump(mode="json"), spec) != to_canonical_bytes(value, spec):
        raise ValueError("program_group_wire_mismatch")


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
    if record.program_review_ref is not None:
        ref = record.program_review_ref
        manifest = store.get_manifest(ref)
        if (
            ref.manifest_profile_sha256 is None
            or artifact_ref_for_manifest(manifest) != ref
            or manifest.kind != ProgramReview.ARTIFACT_KIND
            or manifest.media_type != ProgramReview.ARTIFACT_MEDIA_TYPE
            or manifest.artifact_schema
            != SchemaInfo(
                name=ProgramReview.ARTIFACT_SCHEMA_NAME,
                version=ProgramReview.ARTIFACT_SCHEMA_VERSION,
            )
            or manifest.producer != _REVIEW_PRODUCER
            or not store.verify(ref).ok
        ):
            raise ValueError("program_group_review_basis_not_verified")
        edges.append(input_ref_from_artifact_ref(ref, role="program_review_basis"))
    for bundle in record.proposal.bundles:
        if str(bundle.model_spec.data_snapshot_ref) != str(
            record.data_snapshot_ref.artifact_id
        ) or str(bundle.model_spec.registry_bundle_ref) != str(
            record.registry_bundle_ref.artifact_id
        ):
            raise ValueError("program_group_world_input_mismatch")
    return edges


def _draft_payload(draft: DraftResult) -> dict[str, object]:
    """Return canonical JSON values for the dataclass-backed draft contract."""
    if not isinstance(draft, DraftResult):
        raise ValueError("program_review_draft_type_invalid")
    try:
        payload = _DRAFT_ADAPTER.dump_python(draft, mode="json")
    except (TypeError, ValueError) as exc:
        raise ValueError("program_review_draft_not_canonical") from exc
    if not isinstance(payload, dict):
        raise ValueError("program_review_draft_not_canonical")
    return payload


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
    program_review_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Verify against the authored request and persist the complete comparison basis."""
    proposal = FormalizedCandidateGroup.model_validate_json(proposal.model_dump_json())
    proposal.verify_against(original_source, draft)
    record = _ProgramGroup(
        proposal=proposal,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
        program_review_ref=program_review_ref,
    )
    if getattr(draft, "composition_proposal", None) is not None and program_review_ref is None:
        raise ValueError("program_group_review_basis_required")
    if program_review_ref is not None:
        review = read_program_review(store, program_review_ref, original_source=original_source)
        if review.status != "selection_required" or _draft_payload(review.draft) != _draft_payload(
            draft
        ):
            raise ValueError("program_group_review_basis_mismatch")
        _verify_reviewed_group_binding(
            review,
            proposal,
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


def _review_from_draft(
    original_source: str,
    draft: DraftResult,
    group: FormalizedCandidateGroup | None,
) -> ProgramReview:
    proposal, source_span = resolve_composition_source(original_source, draft)
    status, relation = proposal.status, proposal.relation
    member_ids, limitation = proposal.member_ids, proposal.limitation
    if status == "candidate_relation":
        offered_ids = tuple(item.get("intervention_id") for item in draft.interventions)
        unresolved_members = proposal.unresolved_members(offered_ids)
        if unresolved_members:
            if group is not None:
                raise ValueError("program_review_unresolved_group_forbidden")
            review_status: Literal[
                "selection_required", "conditional", "ambiguous", "membership_unresolved"
            ] = "membership_unresolved"
            limitation = "The remaining draft actions have no established relation to this group."
        else:
            if group is None:
                raise ValueError("program_review_candidate_group_required")
            group = FormalizedCandidateGroup.model_validate_json(group.model_dump_json())
            group.verify_against(original_source, draft)
            if (
                group.relation != relation
                or group.member_ids != member_ids
                or group.source_span != source_span
            ):
                raise ValueError("program_review_candidate_group_mismatch")
            review_status = "selection_required"
    else:
        if group is not None:
            raise ValueError("program_review_unresolved_group_forbidden")
        review_status = status
    return ProgramReview(
        source_sha256=sha256(original_source.encode("utf-8")).hexdigest(),
        source_span=source_span,
        draft=draft,
        status=review_status,
        relation=relation,
        member_ids=member_ids,
        limitation=limitation,
        group=group,
    )


def persist_program_review(
    store: ArtifactStore,
    *,
    original_source: str,
    draft: DraftResult,
    group: FormalizedCandidateGroup | None,
) -> ArtifactRef:
    """Persist a candidate-only choice or unresolved condition for later review."""
    review = _review_from_draft(original_source, draft, group)
    return store.put_json(
        review.model_dump(mode="json"),
        PutOptions(
            kind=ProgramReview.ARTIFACT_KIND,
            media_type=ProgramReview.ARTIFACT_MEDIA_TYPE,
            producer=_REVIEW_PRODUCER,
            schema=SchemaInfo(
                name=ProgramReview.ARTIFACT_SCHEMA_NAME,
                version=ProgramReview.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def read_program_review(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    original_source: str,
) -> ProgramReview:
    """Reopen a selected review and reconcile it with the exact supplied source."""
    if not isinstance(ref, ArtifactRef) or ref.manifest_profile_sha256 is None:
        raise ValueError("program_review_selected_profile_required")
    manifest = store.get_manifest(ref)
    if (
        artifact_ref_for_manifest(manifest) != ref
        or manifest.kind != ProgramReview.ARTIFACT_KIND
        or manifest.media_type != ProgramReview.ARTIFACT_MEDIA_TYPE
        or manifest.artifact_schema
        != SchemaInfo(
            name=ProgramReview.ARTIFACT_SCHEMA_NAME,
            version=ProgramReview.ARTIFACT_SCHEMA_VERSION,
        )
        or manifest.producer != _REVIEW_PRODUCER
        or manifest.inputs
        or not store.verify(ref).ok
    ):
        raise ValueError("program_review_origin_mismatch")
    value = load_core_json_artifact(store, ref)
    # Let each nested IR contract decode its own decimal JSON strings. Compare
    # the complete wire below to refuse coercions and omitted semantic fields.
    review = ProgramReview.model_validate_json(json.dumps(value, allow_nan=False))
    _require_canonical_program_wire(review, value)
    replayed = _review_from_draft(original_source, review.draft, review.group)
    if replayed != review:
        raise ValueError("program_review_content_mismatch")
    return review


def _bind_reviewed_group_world(
    review: ProgramReview,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> FormalizedCandidateGroup:
    """Fill only unbound ModelSpec references while preserving every other field."""
    if review.status != "selection_required" or review.group is None:
        raise ValueError("program_review_not_bindable")
    from polisyos.scientist.agent.formalizer import ZERO_ARTIFACT_REF

    data_id = str(data_snapshot_ref.artifact_id)
    registry_id = str(registry_bundle_ref.artifact_id)
    bundles = []
    for bundle in review.group.bundles:
        model_spec = bundle.model_spec
        existing_data = model_spec.data_snapshot_ref
        existing_registry = model_spec.registry_bundle_ref
        if existing_data not in {ZERO_ARTIFACT_REF, data_id}:
            raise ValueError("program_review_world_data_binding_conflict")
        if existing_registry not in {None, registry_id}:
            raise ValueError("program_review_world_registry_binding_conflict")
        selected_model = model_spec.model_copy(
            update={"data_snapshot_ref": data_id, "registry_bundle_ref": registry_id}
        )
        bundles.append(bundle.model_copy(update={"model_spec": selected_model}))
    bound = review.group.model_copy(update={"bundles": tuple(bundles)})
    return FormalizedCandidateGroup.model_validate_json(bound.model_dump_json())


def _verify_reviewed_group_binding(
    review: ProgramReview,
    bound_group: FormalizedCandidateGroup,
    *,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> None:
    """Recompute the only permitted world binding from the retained review."""
    expected = _bind_reviewed_group_world(review, data_snapshot_ref, registry_bundle_ref)
    if expected.model_dump(mode="json") != bound_group.model_dump(mode="json"):
        raise ValueError("program_group_review_basis_mismatch")


def bind_reviewed_program_group(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    original_source: str,
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> ArtifactRef:
    """Bind verified world refs to a reviewed group and retain its exact lineage."""
    review = read_program_review(store, ref, original_source=original_source)
    if review.status != "selection_required" or review.group is None:
        raise ValueError("program_review_not_bindable")
    bound_group = _bind_reviewed_group_world(review, data_snapshot_ref, registry_bundle_ref)
    persisted = persist_program_group(
        store,
        bound_group,
        original_source=original_source,
        draft=review.draft,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
        program_review_ref=ref,
    )
    return persisted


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
    record = _ProgramGroup.model_validate_json(json.dumps(value, allow_nan=False))
    _require_canonical_program_wire(record, value)
    if manifest.inputs != _world_inputs(store, record):
        raise ValueError("program_group_world_inputs_mismatch")
    group = record.proposal
    group.verify_against(original_source, draft)
    if (
        getattr(draft, "composition_proposal", None) is not None
        and record.program_review_ref is None
    ):
        raise ValueError("program_group_review_basis_missing")
    if record.program_review_ref is not None:
        review = read_program_review(
            store,
            record.program_review_ref,
            original_source=original_source,
        )
        if (
            _draft_payload(review.draft) != _draft_payload(draft)
            or review.status != "selection_required"
        ):
            raise ValueError("program_group_review_basis_mismatch")
        _verify_reviewed_group_binding(
            review,
            group,
            data_snapshot_ref=record.data_snapshot_ref,
            registry_bundle_ref=record.registry_bundle_ref,
        )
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


class ReviewedProgramSelection(BaseModel):
    """Exact review, complete selection and candidate inputs for ordinary analysis."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    review_ref: ArtifactRef
    group_ref: ArtifactRef
    selected_members: tuple[str, ...]
    candidate_ref: ArtifactRef
    trinity_ref: ArtifactRef
    authority_purpose: Literal["candidate_comparison_only"] = "candidate_comparison_only"


def prepare_reviewed_program_for_analysis(
    store: ArtifactStore,
    review_ref: ArtifactRef,
    *,
    original_source: str,
    selected_members: tuple[str, ...],
    data_snapshot_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
) -> ReviewedProgramSelection:
    """Resume a persisted review with one explicit whole option and selected world.

    Callers may inspect the review's complete options first. A conditional,
    unbound or partial choice cannot reach compilation. No model call,
    comparison, approval, or implicit preference is performed here.
    """
    review = read_program_review(store, review_ref, original_source=original_source)
    if (
        review.relation is None
        or type(selected_members) is not tuple
        or selected_members not in review.complete_options()
    ):
        raise ValueError("program_group_selection_not_a_complete_option")
    group_ref = bind_reviewed_program_group(
        store,
        review_ref,
        original_source=original_source,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
    )
    candidate_ref = select_program_for_analysis(
        store,
        group_ref,
        original_source=original_source,
        draft=review.draft,
        source_span=review.source_span,
        relation=review.relation,
        member_ids=review.member_ids,
        selected_members=selected_members,
    )
    trinity_ref = persist_policy_candidate_trinity_bundle(store, candidate_ref)
    return ReviewedProgramSelection(
        review_ref=review_ref,
        group_ref=group_ref,
        selected_members=selected_members,
        candidate_ref=candidate_ref,
        trinity_ref=trinity_ref,
    )
