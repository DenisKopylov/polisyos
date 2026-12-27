"""Build source-bound candidate groups through the existing formalizer."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    TypeAdapter,
    model_validator,
)

from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.ir.trinity import TRINITY_BUNDLE_SCHEMA_VERSION, TrinityBundle
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    _check_draft_interventions,
    _draft_mechanism,
    _draft_program_relations,
)
from polisyos.scientist.agent.protocols import (
    DraftCompositionProposal,
    DraftResult,
    FormalizerAgent,
)

CandidateRelation = Literal["one_of", "all_of"]

_DRAFT_ADAPTER = TypeAdapter(DraftResult)
_SHA256_PATTERN = r"^[0-9a-f]{64}$"
_GROUP_ID_PATTERN = r"^sha256:[0-9a-f]{64}$"


class ExactSourceSpan(BaseModel):
    """An exact, uniquely located Python-string slice of the source request."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    start: StrictInt = Field(ge=0)
    end: StrictInt = Field(gt=0)
    text: StrictStr = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_offsets(self) -> ExactSourceSpan:
        if self.end <= self.start or self.end - self.start != len(self.text):
            raise ValueError("source_span_offsets_do_not_match_exact_text")
        return self


class FormalizedCandidateGroup(BaseModel):
    """Persistable candidate-only relation with independently checkable bindings.

    ``member_ids`` and ``canonical_member_ids`` are aligned in the order in
    which the draft declared its actions. ``bundles`` follow the alignment
    returned by :meth:`bundle_member_ids`.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        arbitrary_types_allowed=True,
    )

    group_id: StrictStr = Field(pattern=_GROUP_ID_PATTERN)
    source_sha256: StrictStr = Field(pattern=_SHA256_PATTERN)
    source_span: ExactSourceSpan
    relation: CandidateRelation
    member_ids: tuple[StrictStr, ...] = Field(min_length=2)
    canonical_member_ids: tuple[StrictStr, ...] = Field(min_length=2)
    draft_sha256: StrictStr = Field(pattern=_SHA256_PATTERN)
    original_draft: DraftResult
    source_meaning_status: Literal["caller_supplied_candidate"] = "caller_supplied_candidate"
    relation_status: Literal["caller_supplied_candidate"] = "caller_supplied_candidate"
    group_id_semantics: Literal["declaration_only"] = "declaration_only"
    candidate_only: Literal[True] = True
    bundles: tuple[TrinityBundle, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_group(self) -> FormalizedCandidateGroup:
        _verify_proposal(self.original_draft, self.source_span, self.relation, self.member_ids)
        if len(set(self.member_ids)) != len(self.member_ids):
            raise ValueError("candidate_group_member_ids_are_not_unique")
        if len(set(self.canonical_member_ids)) != len(self.canonical_member_ids):
            raise ValueError("candidate_group_canonical_ids_are_not_unique")
        if self.draft_sha256 != _draft_sha256(self.original_draft):
            raise ValueError("candidate_group_original_draft_digest_mismatch")
        if self.group_id != _candidate_group_id(
            source_sha256=self.source_sha256,
            source_span=self.source_span,
            relation=self.relation,
            member_ids=self.member_ids,
            canonical_member_ids=self.canonical_member_ids,
            draft_sha256=self.draft_sha256,
        ):
            raise ValueError("candidate_group_id_mismatch")
        _verify_bundle_meaning(
            relation=self.relation,
            member_ids=self.member_ids,
            canonical_member_ids=self.canonical_member_ids,
            draft=self.original_draft,
            bundles=self.bundles,
        )
        return self

    def bundle_member_ids(self) -> tuple[tuple[str, ...], ...]:
        """Return source member IDs aligned with each exact returned bundle."""
        if self.relation == "one_of":
            return tuple((member_id,) for member_id in self.member_ids)
        return (self.member_ids,)

    def verify_against(self, original_source: str, draft: DraftResult) -> bool:
        """Verify source, span, original draft, and each bundle's member meaning.

        Raises:
            ValueError: If either supplied input or any stored bundle differs
                from the content-bound group.
        """
        _verify_source_span(original_source, self.source_span)
        _verify_proposal(draft, self.source_span, self.relation, self.member_ids)
        if _source_sha256(original_source) != self.source_sha256:
            raise ValueError("candidate_group_source_digest_mismatch")
        if _draft_sha256(draft) != self.draft_sha256:
            raise ValueError("candidate_group_original_draft_digest_mismatch")
        if _draft_sha256(self.original_draft) != self.draft_sha256:
            raise ValueError("candidate_group_stored_draft_digest_mismatch")
        if self.candidate_only is not True:
            raise ValueError("candidate_group_authority_status_changed")
        if self.source_meaning_status != "caller_supplied_candidate":
            raise ValueError("candidate_group_source_meaning_status_changed")
        if self.relation_status != "caller_supplied_candidate":
            raise ValueError("candidate_group_relation_status_changed")
        if self.group_id_semantics != "declaration_only":
            raise ValueError("candidate_group_id_semantics_changed")
        if self.group_id != _candidate_group_id(
            source_sha256=self.source_sha256,
            source_span=self.source_span,
            relation=self.relation,
            member_ids=self.member_ids,
            canonical_member_ids=self.canonical_member_ids,
            draft_sha256=self.draft_sha256,
        ):
            raise ValueError("candidate_group_id_mismatch")
        _verify_bundle_meaning(
            relation=self.relation,
            member_ids=self.member_ids,
            canonical_member_ids=self.canonical_member_ids,
            draft=draft,
            bundles=self.bundles,
        )
        return True


def _verify_proposal(
    draft: DraftResult,
    span: ExactSourceSpan,
    relation: CandidateRelation,
    member_ids: tuple[str, ...],
) -> None:
    proposal = draft.composition_proposal
    if proposal is None:
        # Prior versions and explicit declarations at the caller boundary.
        return
    if (
        proposal.status != "candidate_relation"
        or proposal.source_quote != span.text
        or proposal.relation != relation
        or proposal.member_ids != member_ids
    ):
        raise _composition_error(
            draft.draft_id, "composition_proposal", "candidate_group_proposal_mismatch"
        )


def _source_sha256(original_source: str) -> str:
    return sha256(original_source.encode("utf-8")).hexdigest()


def _draft_sha256(draft: DraftResult) -> str:
    if not isinstance(draft, DraftResult):
        raise ValueError("candidate_group_draft_type_invalid")
    try:
        payload = _DRAFT_ADAPTER.dump_python(draft, mode="json")
        return sha256(to_canonical_bytes(payload, CanonSpec(forbid_floats=False))).hexdigest()
    except (TypeError, ValueError) as exc:
        raise ValueError("candidate_group_draft_is_not_canonical_json") from exc


def _candidate_group_id(
    *,
    source_sha256: str,
    source_span: ExactSourceSpan,
    relation: CandidateRelation,
    member_ids: tuple[str, ...],
    canonical_member_ids: tuple[str, ...],
    draft_sha256: str,
) -> str:
    identity = {
        "source_sha256": source_sha256,
        "source_span": source_span.model_dump(mode="json"),
        "relation": relation,
        "member_ids": member_ids,
        "canonical_member_ids": canonical_member_ids,
        "draft_sha256": draft_sha256,
    }
    return (
        "sha256:" + sha256(to_canonical_bytes(identity, CanonSpec(forbid_floats=False))).hexdigest()
    )


def _composition_error(draft_id: str, path: str, error: str) -> FormalizerSchemaValidationError:
    return FormalizerSchemaValidationError(
        "The draft does not declare one closed, executable candidate group.",
        phase="draft_candidate_composition",
        field_errors=[{"path": path, "error": error}],
        draft_id=draft_id,
    )


def _verify_source_span(original_source: str, source_span: ExactSourceSpan) -> None:
    if not isinstance(original_source, str) or not original_source:
        raise ValueError("candidate_group_original_source_required")
    if source_span.end > len(original_source):
        raise ValueError("candidate_group_source_span_out_of_bounds")
    if original_source[source_span.start : source_span.end] != source_span.text:
        raise ValueError("candidate_group_source_span_mismatch")
    starts: list[int] = []
    search_from = 0
    while (match := original_source.find(source_span.text, search_from)) >= 0:
        starts.append(match)
        search_from = match + 1
    if starts != [source_span.start]:
        raise ValueError("candidate_group_source_span_ambiguous")


def _closed_member_mapping(
    draft: DraftResult,
    member_ids: tuple[str, ...],
) -> tuple[list[dict[str, Any]], tuple[str, ...], tuple[str, ...], list[list[str]]]:
    """Resolve exact raw and executable IDs before any formalizer call."""
    if not isinstance(draft, DraftResult) or not isinstance(draft.draft_id, str):
        raise ValueError("candidate_group_draft_type_invalid")
    if not isinstance(member_ids, tuple) or len(member_ids) < 2:
        raise _composition_error(draft.draft_id, "member_ids", "group_requires_two_members")
    if any(not isinstance(item, str) or not item or item != item.strip() for item in member_ids):
        raise _composition_error(draft.draft_id, "member_ids", "explicit_member_ids_required")
    if len(set(member_ids)) != len(member_ids):
        raise _composition_error(draft.draft_id, "member_ids", "duplicate_member_id")
    if not draft.interventions or any(not isinstance(row, dict) for row in draft.interventions):
        raise _composition_error(draft.draft_id, "interventions", "closed_action_set_required")

    raw_ids: list[str] = []
    for index, row in enumerate(draft.interventions):
        raw_id = row.get("intervention_id")
        if not isinstance(raw_id, str) or not raw_id or raw_id != raw_id.strip():
            raise _composition_error(
                draft.draft_id,
                f"interventions[{index}].intervention_id",
                "explicit_intervention_id_required",
            )
        raw_ids.append(raw_id)
    if len(set(raw_ids)) != len(raw_ids):
        raise _composition_error(draft.draft_id, "interventions", "duplicate_intervention_id")
    if member_ids != tuple(raw_ids):
        raise _composition_error(draft.draft_id, "member_ids", "closed_membership_mismatch")

    items, canonical_ids, prerequisites = _draft_program_relations(draft)
    if len(items) != len(raw_ids):
        raise _composition_error(draft.draft_id, "interventions", "closed_action_set_required")
    return items, tuple(raw_ids), tuple(canonical_ids), prerequisites


def _single_member_draft(
    draft: DraftResult,
    action: dict[str, Any],
    canonical_id: str,
    ordinal: int,
) -> DraftResult:
    selected = deepcopy(action)
    selected["intervention_id"] = canonical_id
    subdraft = deepcopy(draft)
    subdraft.interventions = [selected]
    suffix = sha256(canonical_id.encode("utf-8")).hexdigest()[:10]
    subdraft.draft_id = f"{draft.draft_id}_candidate_{ordinal}_{suffix}"
    return subdraft


def _verify_bundle_meaning(
    *,
    relation: CandidateRelation,
    member_ids: tuple[str, ...],
    canonical_member_ids: tuple[str, ...],
    draft: DraftResult,
    bundles: tuple[TrinityBundle, ...],
) -> None:
    items, resolved_ids, resolved_canonical_ids, prerequisites = _closed_member_mapping(
        draft,
        member_ids,
    )
    if resolved_ids != member_ids or resolved_canonical_ids != canonical_member_ids:
        raise ValueError("candidate_group_member_mapping_mismatch")
    if relation == "one_of":
        if any(prerequisites):
            raise ValueError("candidate_group_one_of_cross_member_prerequisite")
        if len(bundles) != len(member_ids):
            raise ValueError("candidate_group_one_of_bundle_count_mismatch")
        views = tuple(
            _single_member_draft(draft, action, canonical_id, index + 1)
            for index, (action, canonical_id) in enumerate(
                zip(items, canonical_member_ids, strict=True)
            )
        )
    elif relation == "all_of":
        if len(bundles) != 1:
            raise ValueError("candidate_group_all_of_requires_one_bundle")
        views = (draft,)
    else:
        raise ValueError("candidate_group_relation_invalid")

    for index, (view, bundle) in enumerate(zip(views, bundles, strict=True)):
        _check_draft_interventions(view, bundle)
        _check_exact_declared_params(view, bundle)
        expected = (canonical_member_ids[index],) if relation == "one_of" else canonical_member_ids
        observed = tuple(row.intervention_id for row in bundle.policy_spec.interventions)
        if observed != expected:
            raise ValueError("candidate_group_bundle_member_identity_mismatch")
    if relation == "one_of" and len(bundles) > 1:
        expected_context = _one_of_shared_context(bundles[0])
        if any(_one_of_shared_context(bundle) != expected_context for bundle in bundles[1:]):
            raise ValueError("candidate_group_one_of_shared_context_mismatch")


def _check_exact_declared_params(draft: DraftResult, bundle: TrinityBundle) -> None:
    """Require each emitted action to contain exactly its declared parameters."""
    items, _, _ = _draft_program_relations(draft)
    if len(items) != len(bundle.policy_spec.interventions):
        raise ValueError("candidate_group_parameter_action_count_mismatch")
    for index, (item, action) in enumerate(
        zip(items, bundle.policy_spec.interventions, strict=True)
    ):
        _, expected_params = _draft_mechanism(item, index, draft.draft_id)
        actual_params = action.params
        if set(actual_params) != set(expected_params) or any(
            to_canonical_bytes(actual_params[key], CanonSpec(forbid_floats=False))
            != to_canonical_bytes(expected_params[key], CanonSpec(forbid_floats=False))
            for key in expected_params
        ):
            raise ValueError("candidate_group_unbound_or_changed_action_parameter")


def _one_of_shared_context(bundle: TrinityBundle) -> bytes:
    """Canonical shared policy/model context, excluding action and identity fields."""
    policy_context = bundle.policy_spec.model_dump(mode="json")
    for field in ("policy_id", "interventions", "parameters", "mechanism_bindings"):
        policy_context.pop(field, None)
    model_context = bundle.model_spec.model_dump(mode="json")
    model_context.pop("model_id", None)
    return to_canonical_bytes(
        {
            "bundle_schema_version": bundle.schema_version,
            "problem_frame": bundle.problem_frame.model_dump(mode="json"),
            "policy_context": policy_context,
            "model_context": model_context,
        },
        CanonSpec(forbid_floats=False),
    )


def resolve_composition_source(
    original_source: str, draft: DraftResult
) -> tuple[DraftCompositionProposal, ExactSourceSpan]:
    """Recheck the typed proposal, source span, and ordered offered-action membership."""
    if not isinstance(original_source, str) or not original_source:
        raise ValueError("candidate_group_original_source_required")
    if (
        not isinstance(draft, DraftResult)
        or type(draft.composition_proposal) is not DraftCompositionProposal
    ):
        raise ValueError("candidate_group_proposal_required")
    proposal = DraftCompositionProposal.model_validate(
        draft.composition_proposal.model_dump(mode="python")
    )
    if any(not isinstance(item, dict) for item in draft.interventions):
        raise ValueError("candidate_group_proposed_member_unresolved")
    offered_ids = tuple(item.get("intervention_id") for item in draft.interventions)
    proposal.unresolved_members(offered_ids)
    start, end = proposal.bind_source_quote(original_source)
    span = ExactSourceSpan(start=start, end=end, text=proposal.source_quote)
    return proposal, span


async def formalize_draft_composition(
    original_source: str, draft: DraftResult, agent: FormalizerAgent
) -> FormalizedCandidateGroup | None:
    """Bind a complete proposed relation without selecting or filling its remainder."""
    proposal, span = resolve_composition_source(original_source, draft)
    if proposal.status in {"ambiguous", "conditional"}:
        return None
    if proposal.status != "candidate_relation" or proposal.relation is None:
        raise ValueError("candidate_group_proposal_invalid")
    offered_ids = tuple(item.get("intervention_id") for item in draft.interventions)
    if proposal.unresolved_members(offered_ids):
        return None
    return await formalize_candidate_group(
        original_source, span, proposal.relation, proposal.member_ids, draft, agent
    )


async def formalize_candidate_group(
    original_source: str,
    source_span: ExactSourceSpan,
    relation: CandidateRelation,
    member_ids: tuple[str, ...],
    draft: DraftResult,
    agent: FormalizerAgent,
) -> FormalizedCandidateGroup:
    """Formalize one explicit, closed candidate group with the existing agent.

    The supplied relation is candidate metadata. This function does not parse
    or infer operators from prose. A one-of group yields one independently
    formalized bundle per member. An all-of group yields one bundle containing
    the complete member set, including its declared ordered prerequisites.

    Raises:
        FormalizerSchemaValidationError: If source membership, identifiers,
            prerequisites, or unsupported structured composition is ambiguous.
        ValueError: If the source span does not bind to the supplied source.
    """
    if relation not in ("one_of", "all_of"):
        raise ValueError("candidate_group_relation_invalid")
    if not isinstance(source_span, ExactSourceSpan):
        raise ValueError("candidate_group_exact_source_span_required")
    _verify_source_span(original_source, source_span)
    if not isinstance(draft, DraftResult):
        raise ValueError("candidate_group_draft_type_invalid")
    _verify_proposal(draft, source_span, relation, member_ids)
    if not callable(getattr(agent, "formalize", None)):
        raise TypeError("candidate_group_formalizer_agent_required")

    items, resolved_ids, canonical_ids, prerequisites = _closed_member_mapping(
        draft,
        member_ids,
    )
    if relation == "one_of" and any(prerequisites):
        raise _composition_error(
            draft.draft_id,
            "interventions.execution_prerequisites",
            "one_of_members_cannot_reference_sibling_candidates",
        )

    if relation == "all_of":
        views = (deepcopy(draft),)
        expected_ids = (canonical_ids,)
    else:
        views = tuple(
            _single_member_draft(draft, action, canonical_id, index + 1)
            for index, (action, canonical_id) in enumerate(zip(items, canonical_ids, strict=True))
        )
        expected_ids = tuple((canonical_id,) for canonical_id in canonical_ids)

    bundles: list[TrinityBundle] = []
    for view, expected in zip(views, expected_ids, strict=True):
        # Only a validated, complete option may enter the single-program agent.
        # Preserve the proposal on the original, content-bound comparison draft.
        view.composition_proposal = None
        bundle = await agent.formalize(view, schema_version=TRINITY_BUNDLE_SCHEMA_VERSION)
        _check_draft_interventions(view, bundle)
        _check_exact_declared_params(view, bundle)
        observed = tuple(row.intervention_id for row in bundle.policy_spec.interventions)
        if observed != expected:
            raise FormalizerSchemaValidationError(
                "Formalizer changed the canonical candidate member identity.",
                phase="draft_candidate_composition",
                field_errors=[
                    {"path": "policy_spec.interventions", "error": "member_identity_changed"}
                ],
                draft_id=draft.draft_id,
            )
        bundles.append(bundle)

    source_digest = _source_sha256(original_source)
    draft_digest = _draft_sha256(draft)
    group_id = _candidate_group_id(
        source_sha256=source_digest,
        source_span=source_span,
        relation=relation,
        member_ids=resolved_ids,
        canonical_member_ids=canonical_ids,
        draft_sha256=draft_digest,
    )
    return FormalizedCandidateGroup(
        group_id=group_id,
        source_sha256=source_digest,
        source_span=source_span,
        relation=relation,
        member_ids=resolved_ids,
        canonical_member_ids=canonical_ids,
        draft_sha256=draft_digest,
        original_draft=deepcopy(draft),
        source_meaning_status="caller_supplied_candidate",
        relation_status="caller_supplied_candidate",
        group_id_semantics="declaration_only",
        candidate_only=True,
        bundles=tuple(bundles),
    )


__all__ = [
    "CandidateRelation",
    "ExactSourceSpan",
    "FormalizedCandidateGroup",
    "formalize_candidate_group",
    "formalize_draft_composition",
    "resolve_composition_source",
]
