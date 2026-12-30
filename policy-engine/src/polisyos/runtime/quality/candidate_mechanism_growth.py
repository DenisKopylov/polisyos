"""Bounded, replayable exploration of selected candidate mechanism sequences.

Pages describe candidate generation, not an authoritative or globally
deduplicated N6 registry. The legacy registry remains the complete-set owner.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal, Self

from pydantic import Field, model_validator

from polisyos.core import artifacts, canon
from polisyos.core.registry import load_registry_bundle_content
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanism,
    CandidateMechanismExclusion,
    CandidateMechanismRegistryRequest,
    CandidateProviderObservation,
    _assemble,
    _candidate_set_digest,
    _classify,
    _compose_policy_sequence,
    _hash,
    _input_refs,
    _Model,
    _open_basis,
    _unique_source_refs,
)
from polisyos.runtime.quality.world_model_record import world_model_artifact_views

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from polisyos.core.artifacts import CoreJsonReadLimits
    from polisyos.ir.kernel import MechanismTypeRegistry
    from polisyos.pdc import WorldModelRecord
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.scientist.policy_design import CurrentPolicyTrust

CANDIDATE_MECHANISM_EXPANSION_KIND = "runtime.quality.candidate_mechanism_expansion_page"
_KIND = CANDIDATE_MECHANISM_EXPANSION_KIND
_VERSION = "1.0"
_PRODUCER = artifacts.ProducerInfo(component=__name__, version=_VERSION)


class CandidateMechanismExpansionRequest(CandidateMechanismRegistryRequest):
    """Choose a larger source set without changing the legacy request contract."""

    grammar_refs: tuple[artifacts.ArtifactRef, ...] = Field(min_length=1)
    composition_depth: int = Field(default=1, ge=1, strict=True)
    program_selection_refs: tuple[artifacts.ArtifactRef, ...] = Field(
        default=(), exclude_if=lambda refs: not refs
    )


class CandidateMechanismExpansionProfile(_Model):
    """Execution-owner ceilings for one candidate expansion and its replay.

    This profile limits work; its values do not establish evidence, policy
    authority, or infrastructure capacity. It is supplied separately from the
    candidate request and must be reselected for every read or continuation.
    """

    profile_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    max_grammar_refs: int = Field(ge=1, strict=True)
    max_program_selection_refs: int = Field(ge=0, strict=True)
    max_composition_depth: int = Field(ge=1, strict=True)
    max_base_inputs: int = Field(ge=1, strict=True)
    max_base_candidates: int = Field(ge=1, strict=True)
    max_registry_candidates: int = Field(ge=1, strict=True)
    max_registry_exclusions: int = Field(ge=0, strict=True)
    max_n6_programs: int = Field(default=512, ge=1, strict=True)
    max_parameter_combinations: int = Field(ge=1, strict=True)
    max_grammar_bytes: int = Field(ge=1, strict=True)
    max_grammar_depth: int = Field(ge=0, strict=True)
    max_grammar_elements: int = Field(ge=1, strict=True)
    max_grammar_manifest_bytes: int = Field(ge=1, strict=True)
    max_page_sequences: int = Field(ge=1, strict=True)
    max_replay_sequences: int = Field(ge=1, strict=True)
    max_replay_pages: int = Field(ge=1, strict=True)
    max_denominator_bits: int = Field(ge=1, strict=True)
    max_page_bytes: int = Field(ge=1, strict=True)

    @model_validator(mode="after")
    def _identity(self) -> Self:
        if any(value != value.strip() for value in (self.profile_id, self.version)):
            raise ValueError("candidate_expansion_profile_identity_invalid")
        return self


class CandidateMechanismSequence(_Model):
    """One exact ordered sequence and its candidate or semantic exclusion."""

    index: int = Field(ge=0, strict=True)
    mechanism_keys: tuple[str, ...]
    candidate: CandidateMechanism | None = None
    exclusion: CandidateMechanismExclusion | None = None

    @model_validator(mode="after")
    def _one_result(self) -> Self:
        if (self.candidate is None) == (self.exclusion is None):
            raise ValueError("candidate_expansion_sequence_outcome_invalid")
        return self


class _ExpansionPage(_Model):
    ARTIFACT_KIND: ClassVar[str] = _KIND
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "policyos.runtime.CandidateMechanismExpansionPage"

    schema_version: Literal["1.0"] = _VERSION
    purpose: Literal["candidate_search_only"] = "candidate_search_only"
    resource_profile_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    request: CandidateMechanismExpansionRequest
    work_profile: CandidateMechanismExpansionProfile
    predecessor_ref: artifacts.ArtifactRef | None = None
    space_fingerprint: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    provider: CandidateProviderObservation
    base_candidates: tuple[CandidateMechanism, ...] = ()
    base_exclusions: tuple[CandidateMechanismExclusion, ...] = ()
    start_index: int = Field(ge=0, strict=True)
    next_index: int | None = Field(default=None, ge=0, strict=True)
    total_sequences: int = Field(ge=0, strict=True)
    remaining_sequences: int = Field(ge=0, strict=True)
    coverage: Literal["open_selected_sequence_space", "complete_selected_sequence_space"]
    sequences: tuple[CandidateMechanismSequence, ...] = ()

    @model_validator(mode="after")
    def _page_boundary(self) -> Self:
        end = self.start_index + len(self.sequences)
        if (
            end > self.total_sequences
            or self.remaining_sequences != self.total_sequences - end
            or self.next_index != (end if end < self.total_sequences else None)
            or self.coverage
            != (
                "open_selected_sequence_space"
                if end < self.total_sequences
                else "complete_selected_sequence_space"
            )
            or tuple(item.index for item in self.sequences) != tuple(range(self.start_index, end))
            or len(self.sequences) > self.work_profile.max_page_sequences
            or (self.start_index > 0 and (self.base_candidates or self.base_exclusions))
        ):
            raise ValueError("candidate_expansion_page_boundary_invalid")
        return self


class CandidateMechanismExpansionRead(_ExpansionPage):
    """A page rederived from exact sources and its contiguous predecessor chain."""

    page_ref: artifacts.ArtifactRef
    verified_pages: int = Field(ge=1, strict=True)
    verified_sequences: int = Field(ge=0, strict=True)
    # A page alone is not the globally reconciled candidate denominator.
    registry_bridge: Literal["page_requires_complete_chain"] = "page_requires_complete_chain"


class CandidateMechanismExpandedRegistryRead(_Model):
    """Reconciled selected candidate denominator, without policy authority."""

    registry_ref: artifacts.ArtifactRef
    request: CandidateMechanismExpansionRequest
    rule_version: Literal["n4.bounded_mechanism_identity.v3"] = "n4.bounded_mechanism_identity.v3"
    authority_purpose: Literal["candidate_search_only"] = "candidate_search_only"
    coverage: Literal["selected_grammar_and_observed_proposals_only"] = (
        "selected_grammar_and_observed_proposals_only"
    )
    provider: CandidateProviderObservation
    candidates: tuple[CandidateMechanism, ...]
    excluded: tuple[CandidateMechanismExclusion, ...]
    candidate_count: int = Field(ge=0, strict=True)
    candidate_set_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    model_projection: None = None


@dataclass(frozen=True)
class _PreparedExpansion:
    request: CandidateMechanismExpansionRequest
    problem: DesignProblem
    world: WorldModelRecord
    registry: MechanismTypeRegistry
    base_candidates: tuple[CandidateMechanism, ...]
    base_exclusions: tuple[CandidateMechanismExclusion, ...]
    provider: CandidateProviderObservation
    atomic: tuple[CandidateMechanism, ...]
    fingerprint: str
    total_sequences: int


def _selected_profile(
    request: CandidateMechanismExpansionRequest, profile: CandidateMechanismExpansionProfile
) -> CandidateMechanismExpansionProfile:
    profile = CandidateMechanismExpansionProfile.model_validate(profile.model_dump(mode="python"))
    if (
        len(request.grammar_refs) > profile.max_grammar_refs
        or len(request.selected_sources()) > profile.max_program_selection_refs
        or request.composition_depth > profile.max_composition_depth
    ):
        raise ValueError("candidate_expansion_selected_profile_exceeded")
    if request.model_id is not None:
        # A resumed page must never repeat an unjournalled external model call.
        raise ValueError("candidate_expansion_model_attempt_bridge_not_established")
    return profile


def _prepare(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismExpansionRequest,
    profile: CandidateMechanismExpansionProfile,
    trust: CurrentPolicyTrust,
) -> _PreparedExpansion:
    _selected_profile(request, profile)
    grammar_limits = artifacts.CoreJsonReadLimits(
        max_bytes=profile.max_grammar_bytes,
        max_depth=profile.max_grammar_depth,
        max_elements=profile.max_grammar_elements,
        max_manifest_bytes=profile.max_grammar_manifest_bytes,
    )
    # Bound the selected grammar JSON before the IR owner reopens and admits it.
    # Selection, baseline and world readers have separate resource boundaries.
    for ref in request.grammar_refs:
        artifacts.read_core_json_artifact_bounded(store, ref, limits=grammar_limits)
    problem, world, context, selections = _open_basis(store, request, trust)
    base_request = request.model_copy(update={"composition_depth": 1})
    base, _ = _assemble(
        store,
        base_request,
        problem,
        world,
        context,
        None,
        selections,
        parameter_combination_limit=profile.max_parameter_combinations,
        base_input_limit=profile.max_base_inputs,
        candidate_limit=profile.max_base_candidates,
    )
    atomic = tuple(
        row
        for row in base.candidates
        if len(row.policy.interventions) == 1 and row.policy.interventions[0].enabled
    )
    radix = len(atomic)
    if request.composition_depth < 2 or radix == 0:
        total = 0
    elif radix == 1:
        total = 1
    else:
        # Bound the integer itself before constructing the sequence denominator.
        if (radix.bit_length() - 1) * request.composition_depth > profile.max_denominator_bits:
            raise ValueError("candidate_expansion_denominator_budget_exceeded")
        total = radix**request.composition_depth
        if total.bit_length() > profile.max_denominator_bits:
            raise ValueError("candidate_expansion_denominator_budget_exceeded")
    fingerprint = _hash(
        {
            "rule": "candidate_mechanism_expansion.v1",
            "request": request.model_dump(mode="json"),
            "base": base.model_dump(mode="json"),
            "atomic_keys": [row.mechanism_key for row in atomic],
        }
    )
    views = world_model_artifact_views(world)
    registry = load_registry_bundle_content(store, views.registry_bundle_ref).mechanism_registry
    return _PreparedExpansion(
        request=request,
        problem=problem,
        world=world,
        registry=registry,
        base_candidates=base.candidates,
        base_exclusions=base.excluded,
        provider=base.provider,
        atomic=atomic,
        fingerprint=fingerprint,
        total_sequences=total,
    )


def _sequence_at(prepared: _PreparedExpansion, index: int) -> tuple[CandidateMechanism, ...]:
    radix = len(prepared.atomic)
    positions = [0] * prepared.request.composition_depth
    remainder = index
    for position in range(len(positions) - 1, -1, -1):
        remainder, positions[position] = divmod(remainder, radix)
    return tuple(prepared.atomic[position] for position in positions)


def _sequence_result(prepared: _PreparedExpansion, index: int) -> CandidateMechanismSequence:
    sequence = _sequence_at(prepared, index)
    refs = _unique_source_refs(tuple(ref for row in sequence for ref in row.source_refs))
    policy_ids = tuple(sorted({item for row in sequence for item in row.source_policy_ids}))
    keys = tuple(row.mechanism_key for row in sequence)
    try:
        policy = _compose_policy_sequence(sequence)
        candidate = _classify(
            policy,
            prepared.problem,
            prepared.world,
            prepared.registry,
            "composition",
            "composition",
            refs[0],
        ).model_copy(
            update={"source_ref": refs[0], "source_refs": refs, "source_policy_ids": policy_ids}
        )
        return CandidateMechanismSequence(index=index, mechanism_keys=keys, candidate=candidate)
    except ValueError as exc:
        exclusion = CandidateMechanismExclusion(
            policy_id="compose_" + "_".join(row.candidate_id for row in sequence),
            intervention_ids=tuple(
                action.intervention_id for row in sequence for action in row.policy.interventions
            ),
            source_ref=refs[0],
            source_refs=refs,
            origin="composition",
            derivation="composition",
            reason_code=str(exc),
        )
        return CandidateMechanismSequence(index=index, mechanism_keys=keys, exclusion=exclusion)


def _encoded_size(value: object) -> int:
    return len(canon.to_canonical_bytes(value, canon.CanonSpec(forbid_floats=False)))


def _page_size_without_rows(header: dict[str, object]) -> int:
    # The header is the normalized JSON object without its sequences key. Its
    # canonical size grows by exactly this key and array when rows are empty.
    return _encoded_size(header) + len(',"sequences":[]')


def _page_size_slack(total_sequences: int) -> int:
    digits = (total_sequences.bit_length() * 30103) // 100000 + 1
    return 2 * digits + 64


def _build_page(
    prepared: _PreparedExpansion,
    profile: CandidateMechanismExpansionProfile,
    start: int,
    predecessor_ref: artifacts.ArtifactRef | None,
) -> _ExpansionPage:
    _selected_profile(prepared.request, profile)
    if start > prepared.total_sequences:
        raise ValueError("candidate_expansion_cursor_out_of_range")

    def render(sequences: tuple[CandidateMechanismSequence, ...]) -> _ExpansionPage:
        stop = start + len(sequences)
        return _ExpansionPage(
            request=prepared.request,
            work_profile=profile,
            predecessor_ref=predecessor_ref,
            space_fingerprint=prepared.fingerprint,
            provider=prepared.provider,
            base_candidates=prepared.base_candidates if predecessor_ref is None else (),
            base_exclusions=prepared.base_exclusions if predecessor_ref is None else (),
            start_index=start,
            next_index=stop if stop < prepared.total_sequences else None,
            total_sequences=prepared.total_sequences,
            remaining_sequences=prepared.total_sequences - stop,
            coverage=(
                "open_selected_sequence_space"
                if stop < prepared.total_sequences
                else "complete_selected_sequence_space"
            ),
            sequences=sequences,
        )

    empty = render(())
    empty_size = _page_size_without_rows(empty.model_dump(mode="json", exclude={"sequences"}))
    if empty_size > profile.max_page_bytes:
        raise ValueError("candidate_expansion_page_bytes_budget_exceeded")
    # Canonical row sizes can be accumulated without serializing the whole page
    # for every candidate. Allow for changing cursor/coverage metadata, then
    # check the exact final representation before persisting it.
    slack = _page_size_slack(prepared.total_sequences)
    sequences: list[CandidateMechanismSequence] = []
    sizes: list[int] = []
    rows_size = 0
    end = min(prepared.total_sequences, start + profile.max_page_sequences)
    for index in range(start, end):
        outcome = _sequence_result(prepared, index)
        size = _encoded_size(outcome.model_dump(mode="json")) + bool(sequences)
        if empty_size + rows_size + size > profile.max_page_bytes + slack:
            break
        sequences.append(outcome)
        sizes.append(size)
        rows_size += size
    while True:
        page = render(tuple(sequences))
        size = (
            _page_size_without_rows(page.model_dump(mode="json", exclude={"sequences"})) + rows_size
        )
        if size <= profile.max_page_bytes:
            break
        if not sequences:
            raise ValueError("candidate_expansion_page_bytes_budget_exceeded")
        sequences.pop()
        rows_size -= sizes.pop()
    if not sequences and start < prepared.total_sequences:
        raise ValueError("candidate_expansion_sequence_bytes_budget_exceeded")
    return page


def _verify_page(prepared: _PreparedExpansion, page: _ExpansionPage) -> None:
    profile = _selected_profile(prepared.request, page.work_profile)
    available = min(profile.max_page_sequences, prepared.total_sequences - page.start_index)
    if len(page.sequences) < available:
        # Re-derive the boundary when bytes, rather than the row count,
        # limited the original producer. A shorter saved prefix can be forged.
        if page != _build_page(prepared, profile, page.start_index, page.predecessor_ref):
            raise ValueError("candidate_expansion_page_semantic_replay_mismatch")
        return
    is_first = page.predecessor_ref is None
    if (
        page.space_fingerprint != prepared.fingerprint
        or page.provider != prepared.provider
        or page.base_candidates != (prepared.base_candidates if is_first else ())
        or page.base_exclusions != (prepared.base_exclusions if is_first else ())
    ):
        raise ValueError("candidate_expansion_page_semantic_replay_mismatch")

    # The normal producer always emits the complete normalized schema. Count
    # it row by row so omitted defaults in stored JSON cannot bypass its byte
    # envelope. Page boundary fields were checked by the typed loader.
    header = page.model_dump(mode="json", exclude={"sequences"})
    full_header_size = _page_size_without_rows(header)
    empty_remaining = page.total_sequences - page.start_index
    header.update(
        remaining_sequences=empty_remaining,
        next_index=page.start_index if empty_remaining else None,
        coverage=(
            "open_selected_sequence_space"
            if empty_remaining
            else "complete_selected_sequence_space"
        ),
    )
    empty_size = _page_size_without_rows(header)
    if empty_size > profile.max_page_bytes:
        raise ValueError("candidate_expansion_page_semantic_replay_mismatch")
    rows_size = max(0, len(page.sequences) - 1)
    for row in page.sequences:
        if row != _sequence_result(prepared, row.index):
            raise ValueError("candidate_expansion_page_semantic_replay_mismatch")
        rows_size += _encoded_size(row.model_dump(mode="json"))
    if (
        full_header_size + rows_size > profile.max_page_bytes
        or empty_size + rows_size > profile.max_page_bytes + _page_size_slack(page.total_sequences)
    ):
        raise ValueError("candidate_expansion_page_semantic_replay_mismatch")


def _inputs(page: _ExpansionPage) -> list[artifacts.InputRef]:
    inputs = _input_refs(page.request, None)
    if page.predecessor_ref is not None:
        inputs.append(
            artifacts.input_ref_from_artifact_ref(page.predecessor_ref, role="previous_page")
        )
    return inputs


def _load_page(
    store: artifacts.FileSystemCAS, ref: artifacts.ArtifactRef, limits: CoreJsonReadLimits
) -> _ExpansionPage:
    if (
        ref.kind != _KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("candidate_expansion_exact_page_required")
    loaded = artifacts.read_core_json_artifact_bounded(store, ref, limits=limits)
    page = _ExpansionPage.model_validate(loaded.value)
    if (
        loaded.manifest.producer != _PRODUCER
        or loaded.manifest.artifact_schema
        != artifacts.SchemaInfo(name=page.ARTIFACT_SCHEMA_NAME, version=_VERSION)
        or list(loaded.manifest.inputs) != _inputs(page)
    ):
        raise ValueError("candidate_expansion_page_lineage_mismatch")
    return page


def _verify_chain(
    store: artifacts.FileSystemCAS,
    ref: artifacts.ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
    profile: CandidateMechanismExpansionProfile,
    limits: CoreJsonReadLimits,
    on_verified_page: Callable[[_PreparedExpansion, _ExpansionPage], None] | None = None,
) -> tuple[_PreparedExpansion, _ExpansionPage, tuple[artifacts.ArtifactRef, ...], int, int]:
    page_refs: list[artifacts.ArtifactRef] = []
    seen: set[tuple[object, ...]] = set()
    current: artifacts.ArtifactRef | None = ref
    replayed = 0
    replay_budget = 0
    first_page: _ExpansionPage | None = None
    request: CandidateMechanismExpansionRequest | None = None
    bounded_limits = artifacts.CoreJsonReadLimits(
        max_bytes=min(limits.max_bytes, profile.max_page_bytes),
        max_depth=limits.max_depth,
        max_elements=limits.max_elements,
        max_manifest_bytes=limits.max_manifest_bytes,
    )
    while current is not None:
        key = artifacts.artifact_ref_identity_key(current)
        if key in seen:
            raise ValueError("candidate_expansion_page_chain_cycle")
        seen.add(key)
        if len(page_refs) >= profile.max_replay_pages:
            raise ValueError("candidate_expansion_replay_page_budget_exceeded")
        page = _load_page(store, current, bounded_limits)
        if request is None:
            request = page.request
            # An open chain is still checked before its public reader refuses
            # a registry. Its rows cannot contribute to a complete registry.
            if page.next_index is not None:
                on_verified_page = None
        elif page.request != request:
            raise ValueError("candidate_expansion_page_chain_scope_mismatch")
        if (
            len(page.sequences) > profile.max_page_sequences
            or page.work_profile.max_page_sequences > profile.max_page_sequences
        ):
            raise ValueError("candidate_expansion_replay_page_size_budget_exceeded")
        if page.work_profile.max_page_bytes > profile.max_page_bytes:
            raise ValueError("candidate_expansion_replay_page_bytes_budget_exceeded")
        replayed += len(page.sequences)
        replay_budget += min(
            page.work_profile.max_page_sequences, page.total_sequences - page.start_index
        )
        if replay_budget > profile.max_replay_sequences:
            raise ValueError("candidate_expansion_replay_work_budget_exceeded")
        page_refs.append(current)
        current = page.predecessor_ref
        if current is None:
            first_page = page
        del page
    if request is None or first_page is None:
        raise ValueError("candidate_expansion_exact_page_required")
    page_refs.reverse()
    prepared = _prepare(store, request, profile, trust)
    previous_ref = None
    next_index = 0
    verified_work = 0
    last_page: _ExpansionPage | None = None
    for page_ref in page_refs:
        # Read one page at a time so replay storage does not grow with the
        # cumulative amount of previously generated candidate data.
        page = first_page if first_page is not None else _load_page(store, page_ref, bounded_limits)
        first_page = None
        if page.request != request or page.predecessor_ref != previous_ref:
            raise ValueError("candidate_expansion_page_chain_scope_mismatch")
        if page.start_index != next_index or page.total_sequences != prepared.total_sequences:
            raise ValueError("candidate_expansion_page_semantic_replay_mismatch")
        verified_work += min(
            page.work_profile.max_page_sequences, prepared.total_sequences - next_index
        )
        if verified_work > profile.max_replay_sequences:
            raise ValueError("candidate_expansion_replay_work_budget_exceeded")
        _verify_page(prepared, page)
        if on_verified_page is not None:
            on_verified_page(prepared, page)
        previous_ref = page_ref
        if page.next_index is None:
            if page_ref != ref:
                raise ValueError("candidate_expansion_page_after_terminal")
        else:
            next_index = page.next_index
        if page_ref == ref:
            last_page = page
        del page
    if last_page is None:
        raise ValueError("candidate_expansion_exact_page_required")
    return prepared, last_page, tuple(page_refs), replayed, verified_work


def _prepare_expansion_continuation(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismExpansionRequest,
    *,
    trust: CurrentPolicyTrust,
    profile: CandidateMechanismExpansionProfile,
    predecessor_ref: artifacts.ArtifactRef | None,
    read_limits: CoreJsonReadLimits | None,
) -> tuple[_PreparedExpansion, artifacts.ArtifactRef | None, int, int, int]:
    """Prepare one expansion call and validate its complete prior page chain."""
    if predecessor_ref is None:
        return _prepare(store, request, profile, trust), None, 0, 0, 0
    if read_limits is None:
        raise ValueError("candidate_expansion_read_limits_required")
    prepared, previous, prior_refs, _, replay_work = _verify_chain(
        store, predecessor_ref, trust=trust, profile=profile, limits=read_limits
    )
    if prepared.request != request:
        raise ValueError("candidate_expansion_resume_request_mismatch")
    if previous.next_index is None:
        raise ValueError("candidate_expansion_already_complete")
    return prepared, predecessor_ref, len(prior_refs), replay_work, previous.next_index


def _persist_expansion_page(
    store: artifacts.FileSystemCAS, page: _ExpansionPage
) -> artifacts.ArtifactRef:
    """Persist one fully formed page through the canonical candidate CAS writer."""
    return store.put_json(
        page.model_dump(mode="json"),
        artifacts.PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=page.ARTIFACT_SCHEMA_NAME, version=_VERSION),
            producer=_PRODUCER,
            inputs=_inputs(page),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _execute_candidate_mechanism_expansion_pages(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismExpansionRequest,
    *,
    trust: CurrentPolicyTrust,
    profile: CandidateMechanismExpansionProfile,
    max_pages: int,
    predecessor_ref: artifacts.ArtifactRef | None,
    read_limits: CoreJsonReadLimits,
) -> artifacts.ArtifactRef:
    """Produce a bounded run of pages from one prepared expansion basis."""
    bounded_limits = artifacts.CoreJsonReadLimits(
        max_bytes=min(read_limits.max_bytes, profile.max_page_bytes),
        max_depth=read_limits.max_depth,
        max_elements=read_limits.max_elements,
        max_manifest_bytes=read_limits.max_manifest_bytes,
    )
    prepared, previous_ref, page_count, replay_work, start = _prepare_expansion_continuation(
        store,
        request,
        trust=trust,
        profile=profile,
        predecessor_ref=predecessor_ref,
        read_limits=read_limits,
    )

    page_allowance = min(max_pages, profile.max_replay_pages - page_count)
    if page_allowance < 1:
        raise ValueError("candidate_expansion_replay_page_budget_exceeded")
    remaining = prepared.total_sequences - start
    if remaining < 0:
        raise ValueError("candidate_expansion_cursor_out_of_range")
    planned_work = min(remaining, page_allowance * profile.max_page_sequences)
    if replay_work + planned_work > profile.max_replay_sequences:
        raise ValueError("candidate_expansion_replay_work_budget_exceeded")

    last_ref: artifacts.ArtifactRef | None = None
    produced_pages = 0
    while produced_pages < page_allowance and (
        start < prepared.total_sequences or (prepared.total_sequences == 0 and produced_pages == 0)
    ):
        page = _build_page(prepared, profile, start, previous_ref)
        page_budget = min(profile.max_page_sequences, prepared.total_sequences - start)
        if replay_work + page_budget > profile.max_replay_sequences:
            raise ValueError("candidate_expansion_replay_work_budget_exceeded")
        if prepared.total_sequences > start and not page.sequences:
            raise ValueError("candidate_expansion_sequence_bytes_budget_exceeded")
        page_ref = _persist_expansion_page(store, page)

        # Reopen each exact reference through the selected read envelope. A
        # returned batch ref is usable only after its persisted bytes and
        # manifest agree with the source-bound page derived in this operation.
        reopened = _load_page(store, page_ref, bounded_limits)
        if reopened != page:
            raise ValueError("candidate_expansion_page_persisted_content_mismatch")
        _verify_page(prepared, reopened)
        if reopened.predecessor_ref != previous_ref or reopened.start_index != start:
            raise ValueError("candidate_expansion_page_chain_scope_mismatch")

        replay_work += page_budget
        start = prepared.total_sequences if reopened.next_index is None else reopened.next_index
        previous_ref = page_ref
        last_ref = page_ref
        produced_pages += 1

    if last_ref is None:
        raise ValueError("candidate_expansion_exact_page_required")

    # Source artifacts are content addressed, but an owner head or backing CAS
    # member can still be revoked while the batch is running. Re-open the basis
    # once at the end before returning any of the newly persisted references.
    if _prepare(store, request, profile, trust) != prepared:
        raise ValueError("candidate_expansion_batch_inputs_changed")
    return last_ref


def execute_candidate_mechanism_expansion_page(
    store: artifacts.FileSystemCAS,
    request: CandidateMechanismExpansionRequest,
    *,
    trust: CurrentPolicyTrust,
    profile: CandidateMechanismExpansionProfile,
    predecessor_ref: artifacts.ArtifactRef | None = None,
    read_limits: CoreJsonReadLimits | None = None,
    max_pages: int = 1,
) -> artifacts.ArtifactRef:
    """Generate a bounded page batch and return its last exact reference.

    ``max_pages`` defaults to one for the existing call path. Larger batches
    require explicit read limits, re-open each persisted page and rederive it
    against one prepared basis. The complete predecessor chain still needs an
    independent replay before a caller may reconcile candidates.
    """
    request = CandidateMechanismExpansionRequest.model_validate(dict(request))
    profile = _selected_profile(request, profile)
    if type(max_pages) is not int or max_pages < 1:
        raise ValueError("candidate_expansion_batch_page_count_invalid")
    if max_pages > profile.max_replay_pages:
        raise ValueError("candidate_expansion_replay_page_budget_exceeded")
    if max_pages > 1:
        if read_limits is None:
            raise ValueError("candidate_expansion_batch_read_limits_required")
        return _execute_candidate_mechanism_expansion_pages(
            store,
            request,
            trust=trust,
            profile=profile,
            max_pages=max_pages,
            predecessor_ref=predecessor_ref,
            read_limits=read_limits,
        )
    prepared, previous_ref, pages, replayed, start = _prepare_expansion_continuation(
        store,
        request,
        trust=trust,
        profile=profile,
        predecessor_ref=predecessor_ref,
        read_limits=read_limits,
    )
    count = min(profile.max_page_sequences, prepared.total_sequences - start)
    if pages + 1 > profile.max_replay_pages or replayed + count > profile.max_replay_sequences:
        raise ValueError("candidate_expansion_replay_work_budget_exceeded")
    page = _build_page(prepared, profile, start, previous_ref)
    return _persist_expansion_page(store, page)


def read_candidate_mechanism_expansion_page(
    store: artifacts.FileSystemCAS,
    ref: artifacts.ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
    profile: CandidateMechanismExpansionProfile,
    read_limits: CoreJsonReadLimits,
) -> CandidateMechanismExpansionRead:
    """Recompute a selected page and its whole bounded predecessor chain."""
    profile = CandidateMechanismExpansionProfile.model_validate(profile.model_dump(mode="python"))
    _, page, page_refs, replayed, _ = _verify_chain(
        store, ref, trust=trust, profile=profile, limits=read_limits
    )
    return CandidateMechanismExpansionRead(
        **page.model_dump(),
        page_ref=ref,
        verified_pages=len(page_refs),
        verified_sequences=replayed,
    )


def read_candidate_mechanism_expansion_registry(
    store: artifacts.FileSystemCAS,
    ref: artifacts.ArtifactRef,
    *,
    trust: CurrentPolicyTrust,
    profile: CandidateMechanismExpansionProfile,
    read_limits: CoreJsonReadLimits,
) -> CandidateMechanismExpandedRegistryRead:
    """Reconcile a complete replayed page chain into the canonical N4 candidate set.

    Candidate classification and provenance are recomputed before deduplication.
    An incomplete chain or an exceeded owner-selected registry budget is refused.
    The result grants no legal, factual, scientific, or publication authority.
    """
    profile = CandidateMechanismExpansionProfile.model_validate(profile.model_dump(mode="python"))
    accepted: dict[str, CandidateMechanism] = {}
    excluded: list[CandidateMechanismExclusion] = []

    def include_page(prepared: _PreparedExpansion, page: _ExpansionPage) -> None:
        if page.predecessor_ref is None:
            if len(prepared.base_candidates) > profile.max_registry_candidates:
                raise ValueError("candidate_expansion_registry_candidate_budget_exceeded")
            if len(prepared.base_exclusions) > profile.max_registry_exclusions:
                raise ValueError("candidate_expansion_registry_exclusion_budget_exceeded")
            accepted.update((row.mechanism_key, row) for row in prepared.base_candidates)
            excluded.extend(prepared.base_exclusions)
        for outcome in page.sequences:
            candidate = outcome.candidate
            if candidate is None:
                if len(excluded) >= profile.max_registry_exclusions:
                    raise ValueError("candidate_expansion_registry_exclusion_budget_exceeded")
                if outcome.exclusion is None:
                    raise ValueError("candidate_expansion_sequence_outcome_invalid")
                excluded.append(outcome.exclusion)
                continue
            previous = accepted.get(candidate.mechanism_key)
            if previous is None:
                if len(accepted) >= profile.max_registry_candidates:
                    raise ValueError("candidate_expansion_registry_candidate_budget_exceeded")
                accepted[candidate.mechanism_key] = candidate
                continue
            if len(excluded) >= profile.max_registry_exclusions:
                raise ValueError("candidate_expansion_registry_exclusion_budget_exceeded")
            excluded.append(
                CandidateMechanismExclusion(
                    policy_id=candidate.policy.policy_id,
                    intervention_ids=tuple(
                        action.intervention_id for action in candidate.policy.interventions
                    ),
                    source_ref=candidate.source_refs[0],
                    source_refs=candidate.source_refs,
                    origin="composition",
                    derivation="composition",
                    reason_code="candidate_same_mechanism",
                    equivalent_candidate_id=previous.candidate_id,
                )
            )
            refs = _unique_source_refs((*previous.source_refs, *candidate.source_refs))
            accepted[candidate.mechanism_key] = previous.model_copy(
                update={
                    "source_ref": refs[0],
                    "source_refs": refs,
                    "source_policy_ids": tuple(
                        sorted(set(previous.source_policy_ids) | set(candidate.source_policy_ids))
                    ),
                }
            )

    prepared, terminal, _, _, _ = _verify_chain(
        store, ref, trust=trust, profile=profile, limits=read_limits, on_verified_page=include_page
    )
    if terminal.next_index is not None or terminal.remaining_sequences:
        raise ValueError("candidate_expansion_registry_incomplete")
    candidates = tuple(accepted[key] for key in sorted(accepted))
    exclusions = tuple(
        sorted(
            excluded,
            key=lambda row: (
                row.reason_code,
                row.policy_id,
                row.intervention_ids,
                tuple(
                    artifacts.artifact_ref_identity_key(source)
                    for source in (row.source_refs or (row.source_ref,))
                ),
                row.equivalent_candidate_id or "",
            ),
        )
    )
    return CandidateMechanismExpandedRegistryRead(
        registry_ref=ref,
        request=prepared.request,
        provider=prepared.provider,
        candidates=candidates,
        excluded=exclusions,
        candidate_count=len(candidates),
        candidate_set_digest=_candidate_set_digest(candidates, exclusions, prepared.provider),
    )


@dataclass(slots=True)
class _ExpansionScope:
    profile: CandidateMechanismExpansionProfile
    read_limits: CoreJsonReadLimits
    parent: _ExpansionScope | None
    active: bool = True


_SELECTED_SCOPE: ContextVar[_ExpansionScope | None] = ContextVar(
    "candidate_mechanism_expansion_scope", default=None
)


def _scope_is_live(selected: _ExpansionScope | None) -> bool:
    if selected is None:
        return False
    while selected is not None:
        if not selected.active:
            return False
        selected = selected.parent
    return True


def current_candidate_mechanism_expansion_profile() -> CandidateMechanismExpansionProfile | None:
    """Return the live owner-selected profile, or None when no scope was selected."""
    selected = _SELECTED_SCOPE.get()
    if selected is None:
        return None
    if not _scope_is_live(selected):
        raise ValueError("candidate_expansion_owner_scope_expired")
    return selected.profile


def selected_candidate_mechanism_expansion_profile() -> CandidateMechanismExpansionProfile:
    """Require a live owner-selected profile, never a candidate-supplied value."""
    profile = current_candidate_mechanism_expansion_profile()
    if profile is None:
        raise ValueError("candidate_expansion_owner_scope_required")
    return profile


def selected_candidate_mechanism_expansion_read_limits() -> CoreJsonReadLimits:
    """Require the live owner-selected bounds for a new-version artifact read."""
    selected_candidate_mechanism_expansion_profile()
    scope = _SELECTED_SCOPE.get()
    if scope is None:
        raise ValueError("candidate_expansion_owner_scope_required")
    if not _scope_is_live(scope):
        raise ValueError("candidate_expansion_owner_scope_expired")
    return scope.read_limits


@contextmanager
def candidate_mechanism_expansion_scope(
    profile: CandidateMechanismExpansionProfile, read_limits: CoreJsonReadLimits
) -> Iterator[None]:
    """Select executor-owned limits for downstream N6 reads within this operation.

    Nested scopes may narrow, but cannot expand, their caller's selected limits.
    No request or persisted candidate may choose this scope.
    """
    profile = CandidateMechanismExpansionProfile.model_validate(profile.model_dump(mode="python"))
    if type(read_limits) is not artifacts.CoreJsonReadLimits:
        raise TypeError("candidate_expansion_owner_read_limits_required")
    parent = _SELECTED_SCOPE.get()
    if parent is not None:
        if not _scope_is_live(parent):
            raise ValueError("candidate_expansion_owner_scope_expired")
        fields = tuple(
            name
            for name in CandidateMechanismExpansionProfile.model_fields
            if name.startswith("max_")
        )
        read_fields = ("max_bytes", "max_depth", "max_elements", "max_manifest_bytes")
        if any(getattr(profile, name) > getattr(parent.profile, name) for name in fields) or any(
            getattr(read_limits, name) > getattr(parent.read_limits, name) for name in read_fields
        ):
            raise ValueError("candidate_expansion_scope_cannot_expand_parent")
    lease = _ExpansionScope(profile=profile, read_limits=read_limits, parent=parent)
    token = _SELECTED_SCOPE.set(lease)
    try:
        yield
    finally:
        lease.active = False
        _SELECTED_SCOPE.reset(token)


def read_expanded_candidate_mechanism_registry_for_search(
    store: artifacts.FileSystemCAS, ref: artifacts.ArtifactRef, *, trust: CurrentPolicyTrust
) -> CandidateMechanismExpandedRegistryRead:
    """Read the complete chain under the active executor-selected N6 scope."""
    selected = _SELECTED_SCOPE.get()
    if selected is None:
        raise ValueError("candidate_expansion_owner_scope_required")
    if not _scope_is_live(selected):
        raise ValueError("candidate_expansion_owner_scope_expired")
    registry = read_candidate_mechanism_expansion_registry(
        store, ref, trust=trust, profile=selected.profile, read_limits=selected.read_limits
    )
    if not _scope_is_live(selected):
        raise ValueError("candidate_expansion_owner_scope_expired")
    return registry
