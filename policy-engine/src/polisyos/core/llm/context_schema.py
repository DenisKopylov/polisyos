"""Share the exact candidate wire shape between synthetic checks and real readers."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTEXT_CITATIONS_PER_WINDOW = 12
CONTEXT_EXPLANATION_WIRE_CHARS = 2_000
CONTEXT_LEGACY_EXPLANATION_CHARS = 500
CONTEXT_LEGACY_JSON_CHARS = 12_000


class ContextOutputProfile(BaseModel):
    """Bound one explanation by characters within the candidate wire version."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["policyos.context_output.v1", "policyos.context_output.v2"] = (
        "policyos.context_output.v1"
    )
    explanation_chars: int = Field(gt=0)

    @model_validator(mode="after")
    def _wire_edition(self) -> ContextOutputProfile:
        if not self.variable_shape and self.explanation_chars > CONTEXT_EXPLANATION_WIRE_CHARS:
            raise ValueError("context_legacy_explanation_limit")
        return self

    @property
    def variable_shape(self) -> bool:
        """Only the selected second edition allows wider input and output windows."""
        return self.schema_version == "policyos.context_output.v2"

    @property
    def candidate_json_chars(self) -> int:
        """Budget for the encoded explanation and envelope before decoding JSON.

        A supplementary code point can take two six-character JSON escapes.
        Provider byte and token limits remain independently enforced.
        """
        if not self.variable_shape:
            return CONTEXT_LEGACY_JSON_CHARS
        return CONTEXT_LEGACY_JSON_CHARS + 12 * self.explanation_chars


def explanation_limit(profile: ContextOutputProfile | Literal["concise"] | None) -> int:
    """Keep the historical reader bound for unprofiled and concise operations."""
    if profile is None or profile == "concise":
        return CONTEXT_LEGACY_EXPLANATION_CHARS
    if type(profile) is not ContextOutputProfile:
        raise ValueError("context_output_profile_invalid")
    return ContextOutputProfile.model_validate(profile.model_dump()).explanation_chars


_Difference = Annotated[str, Field(pattern=r"^-?[0-9]{1,13}(\.[0-9]{1,6})?$")]


class ConnectionProbeProfile(BaseModel):
    """Dimensions for a closed connection check, without caller text."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["policyos.connection_probe.v1"] = "policyos.connection_probe.v1"
    max_completion_tokens: int = Field(gt=0)
    padding_bytes: int = Field(ge=0)


class ContextProbeProfile(BaseModel):
    """Versioned dimensions of one synthetic context and output-limit probe.

    This is a request for a measurement, not a statement about provider
    capability. The bound operation, route tariff and observed provider usage
    are checked independently before the result can be used.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.context_probe.v1"] = "policyos.context_probe.v1"
    max_completion_tokens: int = Field(gt=0)
    padding_bytes: int = Field(ge=0)
    padding_pattern: Literal["digits", "words"] = Field(
        default="digits", exclude_if=lambda value: value == "digits"
    )
    concise: bool
    output_profile: ContextOutputProfile | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def _profile(self) -> ContextProbeProfile:
        if self.concise and self.output_profile is not None:
            raise ValueError("context_candidate_format_profile_invalid")
        return self


class _ModelOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # The structural decoder is shared. Both readers enforce the exact selected
    # format's explanation limit before accepting any text.
    explanation: str = Field(min_length=1)
    citation_ids: tuple[str, ...] = Field(min_length=1, max_length=CONTEXT_CITATIONS_PER_WINDOW)
    difference: _Difference | None = None


def context_candidate_format(
    citation_ids: tuple[str, ...],
    *,
    concise: bool = False,
    output_profile: ContextOutputProfile | None = None,
) -> dict[str, object]:
    """Build the strict response format from bounded, public positional labels."""
    if (
        not 1 <= len(citation_ids) <= CONTEXT_CITATIONS_PER_WINDOW
        or len(set(citation_ids)) != len(citation_ids)
        or not set(citation_ids)
        <= {f"span-{n}" for n in range(1, CONTEXT_CITATIONS_PER_WINDOW + 1)}
    ):
        raise ValueError("context_candidate_citation_labels_invalid")
    if type(concise) is not bool or (concise and output_profile is not None):
        raise ValueError("context_candidate_format_profile_invalid")
    # Preserve the exact schema for retained operations and grants.
    schema = _ModelOutput.model_json_schema()
    properties = schema["properties"]
    limit = (
        explanation_limit(output_profile)
        if concise or output_profile is not None
        else CONTEXT_EXPLANATION_WIRE_CHARS
    )
    properties["explanation"] = {"maxLength": limit, **properties["explanation"]}
    ids = list(citation_ids)
    schema["properties"]["citation_ids"].update(
        items={"type": "string", "enum": ids}, minItems=len(ids), maxItems=len(ids)
    )
    return {
        "type": "json_schema",
        "json_schema": {"name": "context_candidate", "strict": True, "schema": schema},
    }
