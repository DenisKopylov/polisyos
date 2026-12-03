"""Independent local compute account receipts for the paid MethodJob profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.canon import fingerprint, to_canonical_bytes
from polisyos.core.contracts import SelectedArtifactRef

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from polisyos.scientist.compute.job_spec import JobSpec

_RECEIPT_SIGNATURE_DOMAIN = b"polisyos.local-methodjob-provider.receipt.v1\x00"


class LocalMethodJobProviderProfile(BaseModel):
    """Pin one local provider account and its independent receipt verification key."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["scientist.local_methodjob_provider.v1"] = (
        "scientist.local_methodjob_provider.v1"
    )
    provider_id: str = Field(min_length=1, max_length=128)
    account_id: str = Field(min_length=1, max_length=128)
    verification_key: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def sha256(self) -> str:
        """Bind the receipt key and stable account identity to the original dispatch."""
        return fingerprint(self.model_dump(mode="json"))


class MethodJobProviderCall(BaseModel):
    """Identify the charged operation before dispatch, including its original attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    event_id: str = Field(min_length=1, max_length=256)
    request_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    method_job_key: str = Field(min_length=1, max_length=256)
    control_job_attempt: int = Field(ge=1)
    charge_usd: Decimal = Field(gt=0, allow_inf_nan=False)


class MethodJobProviderCharge(BaseModel):
    """Receipt payload issued after the calculator records one durable account charge."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["scientist.local_methodjob_provider.charge.v1"] = (
        "scientist.local_methodjob_provider.charge.v1"
    )
    call: MethodJobProviderCall
    transaction_id: str = Field(min_length=1, max_length=256)
    method_result_ref: SelectedArtifactRef
    method_evidence_ref: SelectedArtifactRef
    warnings: tuple[str, ...] = ()

    def signature_payload(self) -> bytes:
        """Return the domain-bound canonical bytes signed by the calculator."""
        return _RECEIPT_SIGNATURE_DOMAIN + to_canonical_bytes(self.model_dump(mode="json"))


class SignedMethodJobProviderCharge(BaseModel):
    """Verify the independent local provider's receipt against exact pre-admitted work."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    charge: MethodJobProviderCharge
    signature: str = Field(pattern=r"^[a-f0-9]{128}$")

    def require_verified(
        self, profile: LocalMethodJobProviderProfile, expected: MethodJobProviderCall
    ) -> None:
        """Require both the pinned profile's signature and byte-equivalent call identity."""
        if (
            expected.profile_sha256 != profile.sha256
            or self.charge.call.model_dump(mode="json") != expected.model_dump(mode="json")
        ):
            raise ValueError("methodjob_provider_charge_call_mismatch")
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(profile.verification_key))
        try:
            public_key.verify(bytes.fromhex(self.signature), self.charge.signature_payload())
        except InvalidSignature as exc:
            raise ValueError("methodjob_provider_charge_signature_invalid") from exc


@dataclass(frozen=True, slots=True)
class LocalMethodJobProvider:
    """Owner-configured local dispatch and independent, read-only receipt ports."""

    profile: LocalMethodJobProviderProfile
    execute: Callable[
        [MethodJobProviderCall, JobSpec, Mapping[str, object]], SignedMethodJobProviderCharge
    ]
    receipt_for: Callable[[MethodJobProviderCall], SignedMethodJobProviderCharge | None]

    def __post_init__(self) -> None:
        if type(self.profile) is not LocalMethodJobProviderProfile:
            raise TypeError("methodjob_provider_profile_must_be_typed")
        if not callable(self.execute) or not callable(self.receipt_for):
            raise TypeError("methodjob_provider_requires_dispatch_and_readback")
