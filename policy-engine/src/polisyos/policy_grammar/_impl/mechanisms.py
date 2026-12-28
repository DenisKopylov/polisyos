"""Versioned candidate vocabulary for extending the policy grammar.

An entry records an author's proposed projection, not a validated mechanism or
an authority to act. The compiler preserves it as an unverified candidate.
"""

from __future__ import annotations

import json
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from polisyos.core.contracts import UniversalPolicyDeliveryChannel, UniversalPolicyInstrumentType

if TYPE_CHECKING:
    from collections.abc import Mapping


class MechanismParameterCandidates(BaseModel):
    """Declared parameter values and their source, with no completeness claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    parameter_id: str = Field(min_length=1)
    allowed_values: tuple[JsonValue, ...] = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    unit_ref: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_values(self) -> MechanismParameterCandidates:
        if (
            self.parameter_id != self.parameter_id.strip()
            or self.source_ref != self.source_ref.strip()
        ):
            raise ValueError("parameter identity and source must be trimmed")
        if self.unit_ref is not None and self.unit_ref != self.unit_ref.strip():
            raise ValueError("parameter unit must be trimmed")
        try:
            encoded = [
                json.dumps(item, sort_keys=True, allow_nan=False) for item in self.allowed_values
            ]
        except (ValueError, TypeError) as exc:
            raise ValueError("parameter candidate values must be finite JSON") from exc
        if len(set(encoded)) != len(encoded):
            raise ValueError("parameter candidate values must be distinct")
        return self


class MechanismFacetCandidate(BaseModel):
    """A source-declared facet value outside the closed compatibility vocabulary.

    The references preserve a proposed dimension, value, meaning, and sources;
    they do not establish a mapping to a built-in facet or grant authority.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    facet_ref: str = Field(min_length=1, strict=True)
    value_ref: str = Field(min_length=1, strict=True)
    source_refs: tuple[str, ...] = Field(min_length=1)
    meaning_ref: str | None = Field(default=None, min_length=1, strict=True)
    status: Literal["candidate_unverified"] = "candidate_unverified"

    @model_validator(mode="after")
    def _validate_references(self) -> MechanismFacetCandidate:
        references = (self.facet_ref, self.value_ref, *self.source_refs)
        if self.meaning_ref is not None:
            references += (self.meaning_ref,)
        if any(not ref.strip() or ref != ref.strip() for ref in references):
            raise ValueError("facet candidate references must be nonempty and trimmed")
        if len(set(self.source_refs)) != len(self.source_refs):
            raise ValueError("facet candidate source references must be unique")
        return self


class MechanismCandidate(BaseModel):
    """One declared mechanism and its proposed compatible facet projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mechanism_id: str = Field(min_length=1)
    aliases: tuple[str, ...] = ()
    operator_ref: str = Field(min_length=1)
    target_slot_ref: str = Field(min_length=1)
    direct_effect_refs: tuple[str, ...] = Field(min_length=1)
    intended_effect_ref: str = Field(min_length=1)
    constraint_refs: tuple[str, ...] = ()
    provenance_ref: str = Field(min_length=1)
    instrument_type: UniversalPolicyInstrumentType | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    delivery_channel: UniversalPolicyDeliveryChannel | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    facet_extensions: tuple[MechanismFacetCandidate, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    parameters: tuple[MechanismParameterCandidates, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _validate_terms(self) -> MechanismCandidate:
        terms = (self.mechanism_id, *self.aliases)
        if any(not term.strip() or term != term.strip() for term in terms):
            raise ValueError("mechanism terms must be nonempty and trimmed")
        if len({term.casefold() for term in terms}) != len(terms):
            raise ValueError("mechanism terms must be distinct")
        refs = (
            self.operator_ref,
            self.target_slot_ref,
            *self.direct_effect_refs,
            self.intended_effect_ref,
            *self.constraint_refs,
            self.provenance_ref,
        )
        if any(not ref.strip() or ref != ref.strip() for ref in refs):
            raise ValueError("mechanism references must be nonempty and trimmed")
        parameter_ids = [parameter.parameter_id for parameter in self.parameters]
        if len(set(parameter_ids)) != len(parameter_ids):
            raise ValueError("mechanism parameter ids must be unique")
        facet_values = [(facet.facet_ref, facet.value_ref) for facet in self.facet_extensions]
        if len(set(facet_values)) != len(facet_values):
            raise ValueError("mechanism facet candidates must be distinct")
        return self


class MechanismCandidateRegistry(BaseModel):
    """An immutable registry snapshot with exact, unambiguous term lookup."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    registry_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    entries: tuple[MechanismCandidate, ...] = ()

    @model_validator(mode="after")
    def _validate_unique_terms(self) -> MechanismCandidateRegistry:
        if not self.registry_id.strip() or self.registry_id != self.registry_id.strip():
            raise ValueError("mechanism registry id must be nonempty and trimmed")
        if not self.version.strip() or self.version != self.version.strip():
            raise ValueError("mechanism registry version must be nonempty and trimmed")
        terms: set[str] = set()
        for entry in self.entries:
            MechanismCandidate.model_validate(entry.model_dump(mode="python"))
            for term in (entry.mechanism_id, *entry.aliases):
                key = term.casefold()
                if key in terms:
                    raise ValueError("mechanism registry terms must be globally distinct")
                terms.add(key)
        return self

    @cached_property
    def _index(self) -> tuple[tuple[MechanismCandidate, ...], Mapping[str, MechanismCandidate]]:
        self._validate_unique_terms()
        return (
            self.entries,
            MappingProxyType(
                {
                    term.casefold(): entry
                    for entry in self.entries
                    for term in (entry.mechanism_id, *entry.aliases)
                }
            ),
        )

    def resolve(self, term: str) -> MechanismCandidate | None:
        """Find an exact declared term without inferring meaning from a substring."""
        if (
            not self.registry_id.strip()
            or self.registry_id != self.registry_id.strip()
            or not self.version.strip()
            or self.version != self.version.strip()
        ):
            raise ValueError("mechanism registry identity is invalid")
        indexed_entries, index = self._index
        if indexed_entries is not self.entries:
            raise ValueError("mechanism registry entries changed without revalidation")
        return index.get(term.casefold())


__all__ = [
    "MechanismCandidate",
    "MechanismCandidateRegistry",
    "MechanismFacetCandidate",
    "MechanismParameterCandidates",
]
