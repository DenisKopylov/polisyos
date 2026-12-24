"""Verify reviewed Lex thresholds against retained legal sources and typed semantics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts
from polisyos.data_forge.read_api.legal import LegalCitationTarget, LegalSourceScope
from polisyos.lex.normpack.corpus_review import read_legal_corpus_review

if TYPE_CHECKING:
    from polisyos.lex.normpack.corpus_review import LegalCorpusTrust

_KIND = "lex.threshold_review"
_SCHEMA = artifacts.SchemaInfo(name=_KIND, version="1.0")
_PRODUCER = artifacts.ProducerInfo(
    component="polisyos.lex.knowledge.threshold_review", version="1.0"
)
_Name = Annotated[str, Field(min_length=1, max_length=220, pattern=r"\S")]


class LegalThresholdReviewError(ValueError):
    """A selected rule review could not substantiate a numeric condition."""


class LegalThresholdStatement(BaseModel):
    """A rule reviewer's interpretation of one exact scoped threshold.

    A source reviewer verifies the text. A separate rule reviewer checks
    subject, comparison, units, and exceptions against the reviewed corpus.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    reviewer_id: _Name
    corpus_review_ref: artifacts.ArtifactRef
    source_relation_ref: artifacts.ArtifactRef
    action_id: _Name
    requirement_id: _Name
    scope: LegalSourceScope
    target: LegalCitationTarget
    reviewed_at: AwareDatetime
    review_valid_until: AwareDatetime
    threshold_id: _Name
    fact_id: _Name
    doc_id: _Name
    metric: _Name
    operator: _Name
    values: Annotated[tuple[Decimal, ...], Field(min_length=1, max_length=32)]
    source_value_decimal: Decimal | None
    source_value_text: Annotated[str, Field(max_length=1024)]
    unit: _Name
    applies_to: _Name
    condition: Literal["applicable", "exception_applies", "unresolved"]
    excluded_populations: tuple[_Name, ...] = ()

    @model_validator(mode="after")
    def _validate_statement(self) -> LegalThresholdStatement:
        if self.review_valid_until <= self.reviewed_at:
            raise ValueError("legal_threshold_statement_validity_window_invalid")
        if self.applies_to != self.scope.population:
            raise ValueError("legal_threshold_statement_population_mismatch")
        if len(set(self.excluded_populations)) != len(self.excluded_populations):
            raise ValueError("legal_threshold_statement_duplicate_exclusion")
        return self


@dataclass(frozen=True, slots=True)
class LegalThresholdReviewAccess:
    """Trusted application configuration for one legal scope and time selection.

    The corpus profile must be selected by the application for its knowledge
    cutoff, and callers must preserve that selection for any historical replay.
    """

    cas: artifacts.FileSystemCAS
    corpus_trust: LegalCorpusTrust
    corpus_profile_ref: artifacts.ArtifactRef
    scope: LegalSourceScope
    action_id: str
    as_of: date
    knowledge_cutoff: datetime
    reviewer_id: str
    reviewer_public_key_pem: str
    # Keys identify threshold IDs. A tuple keeps the configured inputs immutable.
    statement_refs: tuple[tuple[str, artifacts.ArtifactRef], ...]
    allow_controlled_fixture: bool = False


@dataclass(frozen=True, slots=True)
class _ReviewedCondition:
    statement: LegalThresholdStatement
    statement_ref: artifacts.ArtifactRef
    source_class: Literal["official_archive", "controlled_fixture"]
    effective_from: date
    effective_until: date


def _threshold_review_inputs(statement: LegalThresholdStatement) -> list[artifacts.InputRef]:
    refs = (
        ("corpus_review", statement.corpus_review_ref),
        ("source_relation", statement.source_relation_ref),
    )
    if any(ref.manifest_profile_sha256 is None for _, ref in refs):
        raise LegalThresholdReviewError("legal_threshold_exact_input_profiles_required")
    return [artifacts.input_ref_from_artifact_ref(ref, role=role) for role, ref in refs]


def persist_legal_threshold_statement(
    cas: artifacts.FileSystemCAS, statement: LegalThresholdStatement
) -> artifacts.ArtifactRef:
    """Prepare a statement for a detached signature by the configured rule reviewer."""
    valid = LegalThresholdStatement.model_validate(statement)
    return cas.put_json(
        valid.model_dump(mode="json"),
        artifacts.PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=_SCHEMA,
            producer=_PRODUCER,
            inputs=_threshold_review_inputs(valid),
        ),
        return_selected_profile=True,
    )


def _signed_statement(
    access: LegalThresholdReviewAccess, ref: artifacts.ArtifactRef
) -> LegalThresholdStatement:
    if ref.kind != _KIND or ref.manifest_profile_sha256 is None:
        raise LegalThresholdReviewError("legal_threshold_exact_statement_profile_required")
    manifest = access.cas.get_manifest(ref)
    statement = LegalThresholdStatement.model_validate_json(
        artifacts.read_core_json_artifact_bytes(access.cas, ref)
    )
    if manifest.artifact_schema != _SCHEMA or manifest.producer != _PRODUCER:
        raise LegalThresholdReviewError("legal_threshold_statement_owner_mismatch")
    if (
        manifest.inputs != _threshold_review_inputs(statement)
        or statement.reviewer_id != access.reviewer_id
        or statement.scope != access.scope
        or statement.action_id != access.action_id
    ):
        raise LegalThresholdReviewError("legal_threshold_statement_lineage_or_scope_mismatch")
    checked_at = datetime.now(UTC)
    if (
        access.knowledge_cutoff.utcoffset() is None
        or access.knowledge_cutoff > checked_at
        or statement.reviewed_at > access.knowledge_cutoff
    ):
        raise LegalThresholdReviewError("legal_threshold_knowledge_cutoff_mismatch")
    if checked_at >= statement.review_valid_until:
        raise LegalThresholdReviewError("legal_threshold_statement_expired")
    verifier = artifacts.Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(
        access.reviewer_public_key_pem.encode(), identity=access.reviewer_id
    )
    trust = access.corpus_trust
    for reviewer_id, key in (
        (trust.reviewer_id, trust.reviewer_public_key_pem),
        (trust.source_trust.reviewer_id, trust.source_trust.reviewer_public_key_pem),
    ):
        if access.reviewer_id == reviewer_id or key_id == verifier.load_trusted_key_pem(
            key.encode(), identity=reviewer_id
        ):
            raise LegalThresholdReviewError("legal_threshold_rule_reviewer_not_independent")
    if any(
        access.reviewer_id == item.holder.issuer_id
        or key_id == "sha256:" + sha256(bytes.fromhex(item.public_key_hex)).hexdigest()
        for item in trust.source_trust.holders
    ):
        raise LegalThresholdReviewError("legal_threshold_rule_reviewer_not_independent")
    signature = access.cas.verify_signature(ref, verifier)
    if (
        not signature.ok
        or signature.key_id != key_id
        or signature.signer_identity != access.reviewer_id
    ):
        raise LegalThresholdReviewError("legal_threshold_review_signature_required")
    return statement


def _read_reviewed_condition(
    access: LegalThresholdReviewAccess, threshold_id: str, *, as_of: date
) -> _ReviewedCondition:
    refs = [ref for key, ref in access.statement_refs if key == threshold_id]
    if len(refs) != 1 or as_of != access.as_of:
        raise LegalThresholdReviewError("legal_threshold_review_selection_not_established")
    (ref,) = refs
    statement = _signed_statement(access, ref)
    if statement.threshold_id != threshold_id:
        raise LegalThresholdReviewError("legal_threshold_review_threshold_mismatch")
    corpus = read_legal_corpus_review(
        access.cas, statement.corpus_review_ref, trust=access.corpus_trust
    )
    if (
        corpus.request.profile_ref != access.corpus_profile_ref
        or corpus.scope != access.scope
        or corpus.request.knowledge_cutoff != access.knowledge_cutoff
    ):
        raise LegalThresholdReviewError("legal_threshold_corpus_selection_mismatch")
    segment = next((s for s in corpus.segments if s.start <= as_of < s.end), None)
    if segment is None or segment.action_coverage.get(access.action_id) != "verified_source_basis":
        raise LegalThresholdReviewError("legal_threshold_corpus_action_basis_unresolved")
    requirements = segment.required_by_action[access.action_id]
    selected_rows = {row.requirement_id: row.relation for row in segment.rows}
    relation = selected_rows.get(statement.requirement_id)
    if (
        statement.requirement_id not in requirements
        or relation is None
        or relation.relation_ref != statement.source_relation_ref
        or relation.target != statement.target
        or relation.known_at > statement.reviewed_at
    ):
        raise LegalThresholdReviewError("legal_threshold_source_relation_mismatch")
    # A fixture anywhere in the action basis qualifies the whole result as a fixture.
    source_class: Literal["official_archive", "controlled_fixture"] = "official_archive"
    for name in requirements:
        required = selected_rows.get(name)
        if (
            required is None
            or required.known_at > statement.reviewed_at
            or not required.source_use.window.start <= as_of <= required.source_use.window.end
        ):
            raise LegalThresholdReviewError("legal_threshold_rule_dependencies_unresolved")
        if required.source_class == "controlled_fixture":
            source_class = "controlled_fixture"
    if source_class == "controlled_fixture" and not access.allow_controlled_fixture:
        raise LegalThresholdReviewError("legal_threshold_controlled_fixture_not_admitted")
    if (
        statement.condition != "applicable"
        or access.scope.population in statement.excluded_populations
    ):
        raise LegalThresholdReviewError("legal_threshold_condition_not_applicable")
    return _ReviewedCondition(statement, ref, source_class, segment.start, segment.end)
