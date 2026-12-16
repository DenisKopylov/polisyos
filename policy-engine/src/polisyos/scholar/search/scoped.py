"""Source-scoped language variants and candidate citation matching."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    field_validator,
    model_validator,
)

from polisyos.core.artifacts import ArtifactRef
from polisyos.fabric.entity_resolution import EntityRecord

SCOPED_SEARCH_RULE_VERSION = "scholar.scoped_search.v1"
MAX_OWNER_NAMES = 32
MAX_CITATIONS = 128
MAX_VARIANTS = 64
_MAX_QUERY_NAME_LENGTH = 512
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*$")


class SearchVariant(BaseModel):
    """One source-owned name term proposed for candidate discovery."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    query: StrictStr = Field(min_length=1, max_length=_MAX_QUERY_NAME_LENGTH)
    locale: StrictStr = Field(min_length=1, max_length=64)
    provenance_ref: StrictStr = Field(min_length=1, max_length=2048)
    scope_id: StrictStr = Field(min_length=1, max_length=256)

    @field_validator("query", "provenance_ref", "scope_id")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("scoped_search_required_text_empty")
        return cleaned

    @field_validator("locale")
    @classmethod
    def _normalize_locale(cls, value: str) -> str:
        return _language_tag(value)

    @model_validator(mode="after")
    def _require_name_tokens(self) -> SearchVariant:
        if not _name_tokens(self.query):
            raise ValueError("scoped_search_variant_has_no_name_tokens")
        return self


class ScopedCitation(BaseModel):
    """One source-bound snippet with its source-specific entity and declared scope."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_id: StrictStr = Field(min_length=1, max_length=512)
    snippet_id: StrictStr = Field(min_length=1, max_length=512)
    entity: EntityRecord
    population_scope: StrictStr | None = Field(default=None, max_length=512)
    negated: StrictBool | None = None
    quote_locale: StrictStr | None = Field(default=None, max_length=64)

    @field_validator("source_id", "snippet_id")
    @classmethod
    def _strip_required_identifier(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("scoped_citation_identifier_empty")
        return cleaned

    @field_validator("population_scope")
    @classmethod
    def _normalize_population_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("quote_locale")
    @classmethod
    def _normalize_quote_locale(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _language_tag(value)


class ScopedSearchRequest(BaseModel):
    """Candidate-only discovery request bound to one owner record and corpus."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    rule_version: Literal["scholar.scoped_search.v1"] = SCOPED_SEARCH_RULE_VERSION
    original_question: StrictStr = Field(min_length=1, max_length=4096)
    claim_id: StrictStr = Field(default="claim.1", min_length=1, max_length=512)
    gap: StrictStr = Field(min_length=1, max_length=2048)
    source: StrictStr = Field(min_length=1, max_length=512)
    namespace: StrictStr = Field(min_length=1, max_length=512)
    entity_id: StrictStr = Field(min_length=1, max_length=512)
    jurisdiction: StrictStr = Field(min_length=1, max_length=256)
    population_scope: StrictStr = Field(min_length=1, max_length=512)
    negated: StrictBool
    as_of: date
    owner_names: tuple[EntityRecord, ...] = Field(default=(), max_length=MAX_OWNER_NAMES)
    corpus_ref: ArtifactRef
    citations: tuple[ScopedCitation, ...] = Field(default=(), max_length=MAX_CITATIONS)

    @field_validator("original_question")
    @classmethod
    def _preserve_original_question(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("scoped_search_required_text_empty")
        return value

    @field_validator("claim_id", "gap")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("scoped_search_required_text_empty")
        return cleaned

    @field_validator("source", "namespace", "entity_id", "jurisdiction")
    @classmethod
    def _require_exact_identity_text(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("scoped_search_identity_must_be_nonempty_and_trimmed")
        return value

    @field_validator("population_scope")
    @classmethod
    def _strip_population_scope(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("scoped_search_population_scope_empty")
        return cleaned

    @field_validator("as_of", mode="before")
    @classmethod
    def _accept_iso_calendar_date(cls, value: object) -> date:
        if type(value) is date:
            return value
        if isinstance(value, str):
            try:
                parsed = date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("scoped_search_as_of_invalid") from exc
            if parsed.isoformat() != value:
                raise ValueError("scoped_search_as_of_must_be_iso_calendar_date")
            return parsed
        raise ValueError("scoped_search_as_of_invalid")

    @field_validator("owner_names", "citations", mode="before")
    @classmethod
    def _accept_cas_serialized_collections(cls, value: object) -> tuple[object, ...]:
        if isinstance(value, tuple | list):
            return tuple(value)
        raise ValueError("scoped_search_collection_must_be_list_or_tuple")

    @model_validator(mode="after")
    def _require_unique_citations(self) -> ScopedSearchRequest:
        keys = [(item.source_id, item.snippet_id) for item in self.citations]
        if len(keys) != len(set(keys)):
            raise ValueError("scoped_search_citations_not_unique")
        return self

    def variants(self) -> tuple[SearchVariant, ...]:
        """Select bounded, source-owned names for this exact entity and date."""
        variants: list[SearchVariant] = []
        seen: set[tuple[tuple[str, ...], str, str, str]] = set()

        for record in self.owner_names:
            if not self._record_has_requested_scope(record):
                continue
            if (
                record.valid_from is None
                or record.valid_until is None
                or record.valid_from > self.as_of
                or record.valid_until < self.as_of
            ):
                continue
            provenance_ref = _optional_clean_text(record.provenance_ref)
            if provenance_ref is None:
                raise ValueError("scoped_search_owner_name_provenance_missing")

            canonical_locale = (
                _language_tag(record.name_locale) if record.name_locale is not None else "und"
            )
            names = [(record.canonical_name, canonical_locale)]
            # EntityRecord aliases have no per-alias language owner. Mark them undetermined.
            names.extend((alias, "und") for alias in record.aliases)
            for raw_name, locale in names:
                query = _optional_clean_text(raw_name)
                if query is None:
                    continue
                if len(query) > _MAX_QUERY_NAME_LENGTH:
                    raise ValueError("scoped_search_owner_name_too_long")
                tokens = _name_tokens(query)
                if not tokens:
                    continue
                identity = (tokens, locale, provenance_ref, record.scope_id)
                if identity in seen:
                    continue
                seen.add(identity)
                variants.append(
                    SearchVariant(
                        query=query,
                        locale=locale,
                        provenance_ref=provenance_ref,
                        scope_id=record.scope_id,
                    )
                )
                if len(variants) > MAX_VARIANTS:
                    raise ValueError("scoped_search_variant_limit_exceeded")

        return tuple(variants)

    def match(
        self,
        citation: ScopedCitation,
        *,
        text: str,
        variant: SearchVariant,
    ) -> tuple[str, ...]:
        """Return every reason this citation is not an exact scoped name match.

        An empty tuple means only that the supplied candidate satisfies these local
        identity, scope, polarity, provenance, and quoted-name checks. It does not
        establish evidentiary support or any policy authority.
        """
        reasons: list[str] = []
        if citation not in self.citations:
            reasons.append("citation_not_in_request")

        try:
            selected_variants = self.variants()
        except ValueError:
            selected_variants = ()
            reasons.append("variant_selection_unavailable")
        if variant not in selected_variants:
            reasons.append("variant_not_owned")

        entity = citation.entity
        if entity.source != self.source:
            reasons.append("source_mismatch")
        if not _optional_clean_text(entity.namespace):
            reasons.append("namespace_unknown")
        elif entity.namespace != self.namespace:
            reasons.append("namespace_mismatch")
        if entity.entity_id != self.entity_id:
            reasons.append("entity_id_mismatch")
        if not _optional_clean_text(entity.territory):
            reasons.append("jurisdiction_unknown")
        elif entity.territory != self.jurisdiction:
            reasons.append("jurisdiction_mismatch")

        if entity.valid_from is None or entity.valid_until is None:
            reasons.append("validity_unknown")
        elif entity.valid_from > self.as_of or entity.valid_until < self.as_of:
            reasons.append("date_out_of_scope")
        if entity.scope_id != variant.scope_id:
            reasons.append("scope_id_mismatch")

        if citation.population_scope is None:
            reasons.append("population_scope_unknown")
        elif citation.population_scope != self.population_scope:
            reasons.append("population_scope_mismatch")
        if citation.negated is None:
            reasons.append("polarity_unknown")
        elif citation.negated != self.negated:
            reasons.append("polarity_mismatch")

        provenance_ref = _optional_clean_text(entity.provenance_ref)
        if provenance_ref is None:
            reasons.append("provenance_unknown")

        variant_tokens = _name_tokens(variant.query)
        quote_tokens = _name_tokens(text)
        if not variant_tokens or not _contains_token_sequence(quote_tokens, variant_tokens):
            reasons.append("name_not_in_quote")

        return tuple(dict.fromkeys(reasons))

    def _record_has_requested_scope(self, record: EntityRecord) -> bool:
        return (
            record.source == self.source
            and record.namespace == self.namespace
            and record.entity_id == self.entity_id
            and record.territory == self.jurisdiction
        )


def _language_tag(value: str) -> str:
    """Validate and normalize a structurally valid BCP 47-style language tag."""
    cleaned = value.strip()
    if not _LANGUAGE_TAG.fullmatch(cleaned):
        raise ValueError("scoped_search_language_tag_invalid")
    parts = cleaned.split("-")
    normalized = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            normalized.append(part.title())
        elif (len(part) == 2 and part.isalpha()) or (len(part) == 3 and part.isdigit()):
            normalized.append(part.upper())
        else:
            normalized.append(part.lower())
    return "-".join(normalized)


def _optional_clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _name_tokens(value: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFC", value.casefold())
    tokens: list[str] = []
    current: list[str] = []

    def retain_current() -> None:
        if current:
            tokens.append("".join(current))
            current.clear()

    for character in normalized:
        category = unicodedata.category(character)
        if category[0] in {"L", "N"} or (category[0] == "M" and current):
            current.append(character)
        else:
            retain_current()
    retain_current()
    return tuple(tokens)


def _contains_token_sequence(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    width = len(needle)
    return any(
        haystack[index : index + width] == needle for index in range(len(haystack) - width + 1)
    )


__all__ = [
    "MAX_CITATIONS",
    "MAX_OWNER_NAMES",
    "MAX_VARIANTS",
    "SCOPED_SEARCH_RULE_VERSION",
    "ScopedCitation",
    "ScopedSearchRequest",
    "SearchVariant",
]
