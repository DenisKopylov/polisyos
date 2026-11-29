"""Lossless HTTP projection of Lex owner search results."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import contracts as core_contracts  # Pydantic runtime type
from polisyos.core.contracts import LexSourceRelationRefusal
from polisyos.lex.knowledge import LegalFactResult


class LexSearchResultItem(LegalFactResult):
    """Expose every owner truth field without promoting search hits to authority."""


class LexSearchResponse(BaseModel):
    """Report whether Lex returned a ranked candidate result and how it was retrieved."""

    model_config = ConfigDict(extra="forbid")

    meta: core_contracts.ApiMeta
    query: str
    results: list[LexSearchResultItem]
    total: int | None = Field(ge=0)
    search_status: Literal[
        "executed", "graph_missing", "search_failed", "relation_verification_missing"
    ]
    search_mode: Literal["text", "vector"] | None = Field(...)
    vector_refusal_code: str | None = Field(...)
    legal_relation_refusal: LexSourceRelationRefusal | None = None

    @model_validator(mode="after")
    def _validate_search_outcome(self) -> Self:
        if self.search_status == "executed":
            if self.search_mode is None or self.total != len(self.results):
                raise ValueError("lex_executed_search_requires_mode_and_returned_count")
        elif self.search_mode is not None or self.total is not None or self.results:
            raise ValueError("lex_unexecuted_search_cannot_report_results")
        return self


__all__ = ["LexSearchResponse", "LexSearchResultItem"]
