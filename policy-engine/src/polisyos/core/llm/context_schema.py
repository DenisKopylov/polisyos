"""Share the exact candidate wire shape between synthetic checks and real readers."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

_Difference = Annotated[str, Field(pattern=r"^-?[0-9]{1,13}(\.[0-9]{1,6})?$")]


class _ModelOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    explanation: str = Field(min_length=1, max_length=2_000)
    citation_ids: tuple[str, ...] = Field(min_length=1, max_length=12)
    difference: _Difference | None = None


def context_candidate_format(
    citation_ids: tuple[str, ...], *, concise: bool = False
) -> dict[str, object]:
    """Build the strict response format from bounded, public positional labels."""
    if (
        not 1 <= len(citation_ids) <= 12
        or len(set(citation_ids)) != len(citation_ids)
        or not set(citation_ids) <= {f"span-{n}" for n in range(1, 13)}
    ):
        raise ValueError("context_candidate_citation_labels_invalid")
    if type(concise) is not bool:
        raise ValueError("context_candidate_format_profile_invalid")
    # Preserve the exact schema for retained operations and grants.
    schema = _ModelOutput.model_json_schema()
    if concise:
        schema["properties"]["explanation"]["maxLength"] = 500
    ids = list(citation_ids)
    schema["properties"]["citation_ids"].update(
        items={"type": "string", "enum": ids}, minItems=len(ids), maxItems=len(ids)
    )
    return {
        "type": "json_schema",
        "json_schema": {"name": "context_candidate", "strict": True, "schema": schema},
    }
