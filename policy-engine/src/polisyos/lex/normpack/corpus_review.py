"""Reconcile a declared legal corpus against exact, fresh source relations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bytes,
)
from polisyos.data_forge.read_api.legal import (
    LegalCitationTarget,
    LegalSourceLevel,
    LegalSourceRelationReceipt,
    LegalSourceScope,
    LegalSourceTrust,
    read_legal_source_relation,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef

_PROFILE_KIND = "lex.corpus_review_profile"
_REVIEW_KIND = "lex.corpus_review"
_PRODUCER = ProducerInfo(component="polisyos.lex.normpack.corpus_review", version="1.0")
_Name = Annotated[str, Field(min_length=1, max_length=220, pattern=r"\S")]
type _RefIdentity = tuple[str, str, str, str | None]
_SourceStatus = Literal[
    "verified",
    "unavailable",
    "outside_effect_window",
    "scope_mismatch",
    "language_mismatch",
    "source_refused",
    "unresolved_dependency",
    "contested",
    "repealed",
]


class _CorpusModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class LegalCorpusDependency(_CorpusModel):
    """Identify one checked boundary required by the applicable rendition."""

    requirement_id: _Name
    kind: Literal["reference", "exception", "definition", "transition", "delegation"]
    effective_from: date | None = None
    effective_until: date | None = None

    @model_validator(mode="after")
    def _interval(self) -> LegalCorpusDependency:
        if (
            self.effective_from is not None
            and self.effective_until is not None
            and self.effective_until <= self.effective_from
        ):
            raise ValueError("legal_corpus_invalid_dependency_interval")
        return self

    def applies_on(self, day: date) -> bool:
        """Distinguish a currently required link from a transition already ended."""
        return (self.effective_from is None or self.effective_from <= day) and (
            self.effective_until is None or day < self.effective_until
        )


class LegalCorpusVersion(_CorpusModel):
    """Independently enumerate a selected rendition or withdrawal event."""

    target: LegalCitationTarget
    relation_ref: ArtifactRef
    known_at: AwareDatetime
    effective_from: date
    effective_until: date | None = None
    event_kind: Literal["text", "repeal"] = "text"
    dependencies: tuple[LegalCorpusDependency, ...] = ()

    @model_validator(mode="after")
    def _interval(self) -> LegalCorpusVersion:
        if self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("legal_corpus_invalid_effect_window")
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("legal_corpus_duplicate_dependency")
        return self


class LegalCorpusRequirement(_CorpusModel):
    """Declare the expected versions of one required position in the corpus."""

    requirement_id: _Name
    level: LegalSourceLevel
    versions: tuple[LegalCorpusVersion, ...] = ()


class LegalCorpusAction(_CorpusModel):
    """Select the roots whose legal dependencies are walked for this action."""

    action_id: _Name
    requirements: Annotated[tuple[_Name, ...], Field(min_length=1)]


class LegalCorpusProfile(_CorpusModel):
    """Independent signed denominator for one bounded legal research scope."""

    profile_id: _Name
    reviewer_id: _Name
    scope: LegalSourceScope
    actions: Annotated[tuple[LegalCorpusAction, ...], Field(min_length=1)]
    requirements: Annotated[tuple[LegalCorpusRequirement, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _denominator(self) -> LegalCorpusProfile:
        names = {x.requirement_id for x in self.requirements}
        relation_ids = [
            artifact_ref_identity_key(version.relation_ref)
            for requirement in self.requirements
            for version in requirement.versions
        ]
        if len(names) != len(self.requirements) or len(set(relation_ids)) != len(relation_ids):
            raise ValueError("legal_corpus_duplicate_denominator_identity")
        if len({x.action_id for x in self.actions}) != len(self.actions):
            raise ValueError("legal_corpus_duplicate_action")
        if any(
            len(set(x.requirements)) != len(x.requirements) or not set(x.requirements) <= names
            for x in self.actions
        ):
            raise ValueError("legal_corpus_invalid_action_roots")
        if any(
            edge.requirement_id not in names
            for requirement in self.requirements
            for version in requirement.versions
            for edge in version.dependencies
        ):
            raise ValueError("legal_corpus_dependency_inventory_missing")
        return self


class LegalCorpusTrust(_CorpusModel):
    """Configure separate corpus-inventory and rendition reviewer identities."""

    source_trust: LegalSourceTrust
    reviewer_id: _Name
    reviewer_public_key_pem: Annotated[str, Field(min_length=1, max_length=2048)]


class LegalCorpusReviewRequest(_CorpusModel):
    """Read a bounded half-open legal window as known at a separate cutoff."""

    profile_ref: ArtifactRef
    relation_refs: tuple[ArtifactRef, ...]
    start: date
    end: date
    knowledge_cutoff: AwareDatetime
    action_ids: tuple[_Name, ...] = ()

    @model_validator(mode="after")
    def _bounded(self) -> LegalCorpusReviewRequest:
        keys = {artifact_ref_identity_key(x) for x in self.relation_refs}
        if self.start >= self.end or len(set(self.action_ids)) != len(self.action_ids):
            raise ValueError("legal_corpus_invalid_window_or_actions")
        if len(keys) != len(self.relation_refs):
            raise ValueError("legal_corpus_duplicate_relation_input")
        return self


class LegalCorpusSegmentRow(_CorpusModel):
    """One expected position and its actual source or scoped limitation."""

    requirement_id: str
    level: LegalSourceLevel
    status: _SourceStatus
    relation: LegalSourceRelationReceipt | None = None
    expected_relation_refs: tuple[ArtifactRef, ...] = ()
    dependencies: tuple[LegalCorpusDependency, ...] = ()
    reason: str | None = None


class LegalCorpusSegment(_CorpusModel):
    """Expose all reachable rows and the scoped status of each requested action."""

    start: date
    end: date
    rows: tuple[LegalCorpusSegmentRow, ...]
    action_coverage: dict[str, Literal["verified_source_basis", "limited"]]
    required_by_action: dict[str, tuple[str, ...]]


class _CorpusProjection(_CorpusModel):
    request: LegalCorpusReviewRequest
    scope: LegalSourceScope
    inventory: tuple[LegalCorpusRequirement, ...]
    segments: tuple[LegalCorpusSegment, ...]
    future_versions: tuple[LegalCorpusVersion, ...]
    unexpected_relations: tuple[ArtifactRef, ...]
    refused_relations: dict[str, str]


class LegalCorpusRead(_CorpusProjection):
    """Return exact reviewed inputs and the declared source-coverage denominator."""

    review_ref: ArtifactRef
    authoritative_for: Literal["selected_legal_source_coverage"] = "selected_legal_source_coverage"
    may_not_use_for: tuple[str, ...] = (
        "current_law_outside_selected_cutoff",
        "legal_effect",
        "institutional_authority",
        "publication",
    )


def _inputs(references: list[tuple[str, ArtifactRef]]) -> list[InputRef]:
    if any(ref.manifest_profile_sha256 is None for _, ref in references):
        raise ValueError("legal_corpus_exact_profile_required")
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in references]


def _profile_inputs(profile: LegalCorpusProfile) -> list[InputRef]:
    return _inputs(
        [
            ("expected_relation", version.relation_ref)
            for requirement in profile.requirements
            for version in requirement.versions
        ]
    )


def _request_inputs(request: LegalCorpusReviewRequest) -> list[InputRef]:
    return _inputs(
        [
            ("profile", request.profile_ref),
            *[("selected_relation", r) for r in request.relation_refs],
        ]
    )


def _put(store: FileSystemCAS, kind: str, value: BaseModel, inputs: list[InputRef]) -> ArtifactRef:
    return store.put_json(
        value.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            producer=_PRODUCER,
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def _read[T: BaseModel](store: FileSystemCAS, ref: ArtifactRef, kind: str, cls: type[T]) -> T:
    if ref.kind != kind or ref.manifest_profile_sha256 is None:
        raise ValueError("legal_corpus_selected_profile_mismatch")
    manifest = store.get_manifest(ref)
    if manifest.artifact_schema != SchemaInfo(name=kind, version="1.0") or (
        manifest.producer != _PRODUCER
    ):
        raise ValueError("legal_corpus_owner_mismatch")
    return cls.model_validate_json(read_core_json_artifact_bytes(store, ref))


def persist_legal_corpus_profile(store: FileSystemCAS, profile: LegalCorpusProfile) -> ArtifactRef:
    """Prepare the exact independent inventory for its reviewer's detached signature."""
    return _put(store, _PROFILE_KIND, profile, _profile_inputs(profile))


def _signed_profile(
    store: FileSystemCAS, ref: ArtifactRef, trust: LegalCorpusTrust
) -> LegalCorpusProfile:
    profile = _read(store, ref, _PROFILE_KIND, LegalCorpusProfile)
    if (profile.profile_id, profile.reviewer_id) != (
        trust.source_trust.profile_id,
        trust.reviewer_id,
    ) or store.get_manifest(ref).inputs != _profile_inputs(profile):
        raise ValueError("legal_corpus_inventory_scope_or_lineage_mismatch")
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(
        trust.reviewer_public_key_pem.encode(), identity=trust.reviewer_id
    )
    source_key = verifier.load_trusted_key_pem(
        trust.source_trust.reviewer_public_key_pem.encode(), identity=trust.source_trust.reviewer_id
    )
    if key == source_key or trust.reviewer_id == trust.source_trust.reviewer_id:
        raise ValueError("legal_corpus_reviewer_must_be_independent_of_source_verifier")
    if any(
        key == "sha256:" + sha256(bytes.fromhex(holder.public_key_hex)).hexdigest()
        or trust.reviewer_id == holder.holder.issuer_id
        for holder in trust.source_trust.holders
    ):
        raise ValueError("legal_corpus_reviewer_must_be_independent_of_source_holder")
    signature = store.verify_signature(ref, verifier)
    if (
        not signature.ok
        or signature.key_id != key
        or signature.signer_identity != trust.reviewer_id
    ):
        raise ValueError("legal_corpus_independent_inventory_signature_required")
    return profile


@dataclass(frozen=True, slots=True)
class _ReviewBasis:
    profile: LegalCorpusProfile
    verified: dict[_RefIdentity, LegalSourceRelationReceipt]
    refused: dict[_RefIdentity, str]
    by_id: dict[str, LegalCorpusRequirement]


def _applicable_version_rows(
    requirement: LegalCorpusRequirement,
    at: date,
    request: LegalCorpusReviewRequest,
) -> tuple[LegalCorpusVersion, ...]:
    candidates = tuple(
        v
        for v in requirement.versions
        if v.known_at <= request.knowledge_cutoff and v.effective_from <= at
    )
    if not candidates:
        return ()
    edition_start = max(v.effective_from for v in candidates)
    return tuple(
        v
        for v in candidates
        if v.effective_from == edition_start
        and (v.effective_until is None or at < v.effective_until)
    )


def _row(
    basis: _ReviewBasis,
    requirement: LegalCorpusRequirement,
    at: date,
    request: LegalCorpusReviewRequest,
) -> LegalCorpusSegmentRow:
    versions = _applicable_version_rows(requirement, at, request)
    subject = {"requirement_id": requirement.requirement_id, "level": requirement.level}
    if not versions:
        return LegalCorpusSegmentRow(
            **subject,
            status="outside_effect_window" if requirement.versions else "unavailable",
            reason="no_selected_version_in_legal_and_knowledge_windows",
        )
    if len(versions) != 1:
        return LegalCorpusSegmentRow(
            **subject,
            status="contested",
            expected_relation_refs=tuple(v.relation_ref for v in versions),
            dependencies=tuple(
                dict.fromkeys(
                    edge for v in versions for edge in v.dependencies if edge.applies_on(at)
                )
            ),
            reason="competing_versions_at_effective_boundary",
        )
    (version,) = versions
    selected = artifact_ref_identity_key(version.relation_ref)
    relation = basis.verified.get(selected)
    expected = {
        "expected_relation_refs": (version.relation_ref,),
        "dependencies": tuple(edge for edge in version.dependencies if edge.applies_on(at)),
    }
    if relation is None:
        if selected in basis.refused:
            return LegalCorpusSegmentRow(
                **subject,
                **expected,
                status="source_refused",
                reason=basis.refused[selected],
            )
        same_edition = tuple(
            v
            for v in basis.verified.values()
            if (v.target.act_id, v.target.version_id, v.target.provision_id)
            == (version.target.act_id, version.target.version_id, version.target.provision_id)
        )
        if any(v.target.language != version.target.language for v in same_edition):
            return LegalCorpusSegmentRow(
                **subject,
                **expected,
                status="language_mismatch",
                reason="expected_selected_rendition_language_missing",
            )
        if any(v.scope != basis.profile.scope for v in same_edition):
            return LegalCorpusSegmentRow(
                **subject,
                **expected,
                status="scope_mismatch",
                reason="expected_selected_source_scope_missing",
            )
        return LegalCorpusSegmentRow(
            **subject, **expected, status="unavailable", reason="expected_exact_relation_not_read"
        )
    if relation.scope != basis.profile.scope or relation.level != requirement.level:
        status, reason = "scope_mismatch", "relation_grounding_crosses_authorized_scope"
    elif relation.target.language != version.target.language:
        status, reason = "language_mismatch", "relation_rendition_language_changed"
    elif (
        relation.target,
        relation.effective_from,
        relation.effective_until,
        relation.known_at,
        relation.event_kind,
    ) != (
        version.target,
        version.effective_from,
        version.effective_until,
        version.known_at,
        version.event_kind,
    ):
        status, reason = "source_refused", "relation_version_or_dates_changed"
    elif relation.event_kind == "repeal":
        status, reason = "repealed", "verified_withdrawal_at_legal_date"
    else:
        status, reason = "verified", None
    return LegalCorpusSegmentRow(
        **subject,
        **expected,
        status=status,
        reason=reason,
        relation=relation if status in {"verified", "repealed"} else None,
    )


def _closure(rows: dict[str, LegalCorpusSegmentRow], roots: tuple[str, ...]) -> set[str]:
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        key = pending.pop()
        if key not in seen:
            seen.add(key)
            if key in rows:
                pending.extend(edge.requirement_id for edge in rows[key].dependencies)
    return seen


def _segment(
    basis: _ReviewBasis,
    request: LegalCorpusReviewRequest,
    actions: tuple[LegalCorpusAction, ...],
    start: date,
    end: date,
) -> LegalCorpusSegment:
    native_rows = {
        key: _row(basis, requirement, start, request) for key, requirement in basis.by_id.items()
    }
    scopes = {a.action_id: tuple(sorted(_closure(native_rows, a.requirements))) for a in actions}
    needed = set().union(*scopes.values())
    rows: dict[str, LegalCorpusSegmentRow] = {}
    for key in sorted(needed & native_rows.keys()):
        row = native_rows[key]
        if row.status == "verified":
            blocked = sorted(
                dep
                for dep in _closure(native_rows, (key,)) - {key}
                if dep not in native_rows or native_rows[dep].status != "verified"
            )
            if blocked:
                row = row.model_copy(
                    update={
                        "status": "unresolved_dependency",
                        "reason": "required_relations_unresolved:" + ",".join(blocked),
                    }
                )
        rows[key] = row
    coverage = {
        a.action_id: (
            "verified_source_basis"
            if all(key in rows and rows[key].status == "verified" for key in scopes[a.action_id])
            else "limited"
        )
        for a in actions
    }
    return LegalCorpusSegment(
        start=start,
        end=end,
        rows=tuple(rows.values()),
        action_coverage=coverage,
        required_by_action=scopes,
    )


def _reconcile(
    store: FileSystemCAS, request: LegalCorpusReviewRequest, trust: LegalCorpusTrust
) -> _CorpusProjection:
    profile = _signed_profile(store, request.profile_ref, trust)
    requested = set(request.action_ids) or {a.action_id for a in profile.actions}
    actions = tuple(a for a in profile.actions if a.action_id in requested)
    if requested != {a.action_id for a in actions}:
        raise ValueError("legal_corpus_unknown_action")
    verified, refused = {}, {}
    for ref in request.relation_refs:
        identity = artifact_ref_identity_key(ref)
        try:
            verified[identity] = read_legal_source_relation(store, ref, trust=trust.source_trust)
        except (ValueError, OSError) as exc:
            refused[identity] = (str(exc).splitlines() or ["legal_source_unavailable"])[0]
    known = tuple(
        v
        for requirement in profile.requirements
        for v in requirement.versions
        if v.known_at <= request.knowledge_cutoff
    )
    boundaries = {request.start, request.end}
    boundaries.update(
        bound
        for v in known
        for window in (v, *v.dependencies)
        for bound in (window.effective_from, window.effective_until)
        if bound is not None and request.start < bound < request.end
    )
    basis = _ReviewBasis(
        profile, verified, refused, {r.requirement_id: r for r in profile.requirements}
    )
    expected = {
        artifact_ref_identity_key(v.relation_ref)
        for requirement in profile.requirements
        for v in requirement.versions
    }
    return _CorpusProjection(
        request=request,
        scope=profile.scope,
        inventory=profile.requirements,
        segments=tuple(
            _segment(basis, request, actions, a, b) for a, b in pairwise(sorted(boundaries))
        ),
        future_versions=tuple(v for v in known if v.effective_from >= request.end),
        unexpected_relations=tuple(
            r for r in request.relation_refs if artifact_ref_identity_key(r) not in expected
        ),
        refused_relations={
            f"{kind}/{artifact};{media_type}@{profile}": reason
            for (artifact, kind, media_type, profile), reason in refused.items()
        },
    )


def execute_legal_corpus_review(
    store: FileSystemCAS, request: LegalCorpusReviewRequest, *, trust: LegalCorpusTrust
) -> ArtifactRef:
    """Persist the declared denominator reconciled against the actual selected reader."""
    return _put(store, _REVIEW_KIND, _reconcile(store, request, trust), _request_inputs(request))


def read_legal_corpus_review(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: LegalCorpusTrust
) -> LegalCorpusRead:
    """Repeat source verification, time selection and dependency traversal before release."""
    review = _read(store, ref, _REVIEW_KIND, _CorpusProjection)
    if store.get_manifest(ref).inputs != _request_inputs(review.request) or (
        _reconcile(store, review.request, trust) != review
    ):
        raise ValueError("legal_corpus_replay_mismatch")
    return LegalCorpusRead(**review.model_dump(), review_ref=ref)
