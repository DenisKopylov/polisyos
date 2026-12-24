"""Entity-resolution record models and explainable match candidates."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class EntityNameVariant(BaseModel):
    """One source-owned spelling and language label for an entity name."""

    model_config = ConfigDict(extra="forbid")

    raw_name: str = Field(..., min_length=1)
    language: str | None = None
    provenance_ref: str | None = None


class EntityRecord(BaseModel):
    """One source-specific entity representation participating in matching."""

    model_config = ConfigDict(extra="forbid")

    entity_id: str = Field(..., min_length=1)
    canonical_name: str = Field(..., min_length=1)
    source: str = Field(..., min_length=1)
    aliases: list[str] = Field(default_factory=list)
    identifiers: dict[str, str] = Field(default_factory=dict)
    attributes: dict[str, str] = Field(default_factory=dict)
    name_variants: list[EntityNameVariant] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    provenance_ref: str | None = None
    namespace: str | None = None
    name_locale: str | None = None
    territory: str | None = None
    valid_from: date | None = None
    valid_until: date | None = None

    @model_validator(mode="after")
    def validate_validity_interval(self) -> Self:
        """Require closed validity intervals to be ordered."""
        if (
            self.valid_from is not None
            and self.valid_until is not None
            and self.valid_from > self.valid_until
        ):
            raise ValueError("valid_from must not be after valid_until")
        return self

    @property
    def scope_id(self) -> str:
        """Return a stable v2 hash of the exact source and declared scope."""
        structured_scope = [
            self.source,
            self.namespace,
            self.entity_id,
            self.territory,
            self.valid_from.isoformat() if self.valid_from is not None else None,
            self.valid_until.isoformat() if self.valid_until is not None else None,
        ]
        canonical_bytes = json.dumps(
            structured_scope,
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")
        return f"entity_scope_v2_{hashlib.sha256(canonical_bytes).hexdigest()}"


class EntityMatchEvidence(BaseModel):
    """One explainable evidence item contributing to a probabilistic match."""

    model_config = ConfigDict(extra="forbid")

    evidence_type: str = Field(..., min_length=1)
    detail: str = Field(..., min_length=1)
    score: float = Field(default=0.0, ge=0.0, le=1.0)


class EntityNameNormalization(BaseModel):
    """Versioned normalization evidence kept separate from source spellings."""

    model_config = ConfigDict(extra="forbid")

    raw_name: str = Field(..., min_length=1)
    language: str | None = None
    source: str = Field(..., min_length=1)
    provenance_ref: str | None = None
    normalized_value: str = Field(..., min_length=1)
    normalizer_version: Literal["unicode_nfc_casefold_v1", "cyrillic_latn_v1"]


class EntityMatchCandidate(BaseModel):
    """Persistable and reversible candidate entity match."""

    model_config = ConfigDict(extra="forbid")

    match_id: str = Field(..., min_length=1)
    left_entity_id: str = Field(..., min_length=1)
    right_entity_id: str = Field(..., min_length=1)
    left_source: str = Field(..., min_length=1)
    right_source: str = Field(..., min_length=1)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    method: str = Field(default="probabilistic_name_identifier_v1", min_length=1)
    evidence: list[EntityMatchEvidence] = Field(default_factory=list)
    resolution_status: Literal["candidate", "conflict"] = Field(
        default="candidate", exclude_if=lambda value: value == "candidate"
    )
    left_name_normalizations: list[EntityNameNormalization] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    right_name_normalizations: list[EntityNameNormalization] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    override_provenance_ref: str | None = None
    merge_governance_ref: str | None = None
    override_status: Literal["candidate", "accepted", "rejected"] = "candidate"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    left_record: EntityRecord | None = None
    right_record: EntityRecord | None = None

    @staticmethod
    def build_match_id(left_entity_id: str, right_entity_id: str, *, method: str) -> str:
        """Build the historical v1 identifier from entity IDs."""
        ordered = sorted([left_entity_id, right_entity_id])
        digest = hashlib.sha256(f"{ordered[0]}|{ordered[1]}|{method}".encode()).hexdigest()[:20]
        return f"entity_match_{digest}"

    @staticmethod
    def build_scoped_match_id(
        left_scope_id: str,
        right_scope_id: str,
        *,
        method: str,
    ) -> str:
        """Build a v2 identifier bound to an unordered pair of scoped records."""
        ordered_scopes = sorted([left_scope_id, right_scope_id])
        structured_identity = json.dumps(
            [ordered_scopes[0], ordered_scopes[1], method],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")
        digest = hashlib.sha256(structured_identity).hexdigest()
        return f"entity_match_v2_{digest}"


class EntityMatchBatch(BaseModel):
    """Batch wrapper for CAS persistence and replay."""

    model_config = ConfigDict(extra="forbid")

    candidates: list[EntityMatchCandidate] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    method: str = Field(default="probabilistic_name_identifier_v1", min_length=1)
    metadata: dict[str, str] = Field(default_factory=dict)


class EntityOverrideAuditRecord(BaseModel):
    """Append-only governance evidence for an entity-match override."""

    model_config = ConfigDict(extra="forbid")

    override_id: str = Field(..., min_length=1)
    match_id: str = Field(..., min_length=1)
    status: Literal["accepted", "rejected"]
    actor: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1)
    provenance_ref: str | None = None
    merge_governance_ref: str | None = None
    canonical_write: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    previous_status: Literal["candidate", "accepted", "rejected"] = "candidate"


class EntityOverrideEnvelope(BaseModel):
    """Persisted override payload with candidate and audit evidence."""

    model_config = ConfigDict(extra="forbid")

    candidate: EntityMatchCandidate
    audit: EntityOverrideAuditRecord


__all__ = [
    "EntityMatchBatch",
    "EntityMatchCandidate",
    "EntityMatchEvidence",
    "EntityNameNormalization",
    "EntityNameVariant",
    "EntityOverrideAuditRecord",
    "EntityOverrideEnvelope",
    "EntityRecord",
]
