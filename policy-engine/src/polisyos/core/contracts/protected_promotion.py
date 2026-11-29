"""Cross-layer contract for one N9-authorized internal policy promotion."""

from __future__ import annotations

from typing import Annotated, Literal, Protocol, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.canon import fingerprint
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef

type ProtectedPromotionPurpose = Literal[
    "internal_policy_status_promotion", "sandbox_internal_policy_status_promotion"
]
type PromotionDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
type PromotionIdentifier = Annotated[str, Field(min_length=1, max_length=256)]


class _PromotionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ProtectedPromotionScope(_PromotionModel):
    """Identify a single tenant/cell policy status and the protected action purpose."""

    tenant_id: PromotionIdentifier
    cell_id: PromotionIdentifier
    subject_id: PromotionIdentifier
    purpose: ProtectedPromotionPurpose = "internal_policy_status_promotion"

    @property
    def scope_ref(self) -> str:
        """Return the stable identity of the serialized authority/effect head."""
        return fingerprint(self.model_dump(mode="json"), prefix=True)


class ProtectedPromotionRequest(_PromotionModel):
    """Bind one prepared action to its actor, predecessor and selected evidence."""

    scope: ProtectedPromotionScope
    requester_identity: PromotionIdentifier
    attempt_id: PromotionIdentifier
    expected_predecessor_ref: PromotionDigest | None
    candidate_ref: SelectedArtifactRef
    selected_source_ref: SelectedArtifactRef


class ProtectedPromotionEffectReceipt(_PromotionModel):
    """Durable record of one protected internal policy status transition."""

    schema_version: Literal["polisyos.runtime.protected_promotion_effect.v1"] = (
        "polisyos.runtime.protected_promotion_effect.v1"
    )
    request: ProtectedPromotionRequest
    permit_ref: PromotionDigest
    issuer_identity: PromotionIdentifier
    authority_generation: int = Field(ge=1)
    committed_at: AwareDatetime
    status: Literal["internally_promoted"] = "internally_promoted"

    @property
    def receipt_ref(self) -> str:
        """Return the content identity also installed as the scoped effect head."""
        return fingerprint(self.model_dump(mode="json"), prefix=True)


class ProtectedPromotionResult(_PromotionModel):
    """Expose the authorized durable outcome or a concrete refusal reason."""

    status: Literal["committed", "replayed", "blocked"]
    reason: PromotionIdentifier
    receipt: ProtectedPromotionEffectReceipt | None = None

    @model_validator(mode="after")
    def _receipt_matches_status(self) -> Self:
        if (self.receipt is None) != (self.status == "blocked"):
            raise ValueError("protected_promotion_receipt_status_mismatch")
        return self


class ProtectedPromotionPort(Protocol):
    """Injected boundary for a prepared L6 action and the Runtime writer."""

    def __call__(self, request: ProtectedPromotionRequest) -> ProtectedPromotionResult:
        """Submit the exact owner-derived request to N9 and the protected writer."""
        ...


class ProtectedPromotionRunPort(ProtectedPromotionPort, Protocol):
    """Run-bound promotion preparation and dispatch owned by Runtime."""

    def prepare(self, *, candidate_ref: SelectedArtifactRef) -> ProtectedPromotionRequest | None:
        """Prepare the exact selected candidate without a protected write."""
        ...
