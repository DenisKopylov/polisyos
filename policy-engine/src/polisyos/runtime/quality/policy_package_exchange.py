"""Resolve a policy package's scoped resource ceiling through Fabric holder compute."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import artifact_ref_identity_key
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.fabric import (
    HolderComputeMeasure,
    HolderComputeQuery,
    HolderComputeReceiver,
    SourceAccessRefusal,
)
from polisyos.fabric.docs import SourceHolder, SourceRecipient
from polisyos.fabric.ingestion import SourceRightsJournal

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
else:
    from pathlib import Path

_PublicKey = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_CapacityUnit = "service-slots"


class PackageHolderCapacityProfile(BaseModel):
    """Pin a holder, its distinct rights and receipt keys, and its approved measurement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    holder: SourceHolder
    authority_public_key: _PublicKey
    receipt_public_key: _PublicKey
    measure: HolderComputeMeasure
    query: HolderComputeQuery
    minimum_units: int = Field(ge=3, strict=True)

    @model_validator(mode="after")
    def _exact_service_slot_profile(self) -> Self:
        if (
            self.authority_public_key == self.receipt_public_key
            or self.measure.unit != _CapacityUnit
            or self.measure.definition is None
            or self.measure.definition.metric_revision != "authorized-service-slots-v1"
            or self.measure.source_id != self.query.use.source_id
            or self.measure.source_sha256 != self.query.use.source_sha256
            or self.query.execution_profile != self.measure.jurisdiction_profile_id()
        ):
            raise ValueError("package_holder_capacity_profile_mismatch")
        return self


class PackageHolderExchangeTrust(BaseModel):
    """Local operator configuration for the exact receiving Fabric contour."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rights_journal_path: Path
    recipient: SourceRecipient


def package_holder_capacity_purpose(package_ref: ArtifactRef) -> str:
    """Scope an approved resource exchange to the selected package manifest, not just its name."""
    if package_ref.manifest_profile_sha256 is None:
        raise ValueError("package_holder_capacity_requires_exact_selected_package")
    digest = sha256(to_canonical_bytes(artifact_ref_identity_key(package_ref))).hexdigest()
    return f"policy-package-capacity:{digest}"


class PackageHolderCapacityReader:
    """Reopen holder receipts in the same configured contour used for normal HTTP intake."""

    def __init__(
        self,
        store: FileSystemCAS,
        trust: PackageHolderExchangeTrust,
        profiles: Iterable[PackageHolderCapacityProfile],
    ) -> None:
        if not trust.rights_journal_path.is_file():
            raise ValueError("package_holder_capacity_rights_journal_unavailable")
        recipient = trust.recipient
        self._scope = AccessScope(
            tenant_id=recipient.tenant_id,
            cell_id=recipient.cell_id,
            principal_type="user",
            user_sub=recipient.subject,
            roles=frozenset({PolicyOSRole.VIEWER}),
            max_pii_tier=PIIAccessLevel.LOW,
            mfa_verified=False,
        )
        self._store = store.for_tenant(recipient.tenant_id, recipient.cell_id)
        self._rights = SourceRightsJournal(
            trust.rights_journal_path,
            holder_keys={row.holder: bytes.fromhex(row.authority_public_key) for row in profiles},
        )

    def read(
        self,
        profile: PackageHolderCapacityProfile,
        package_ref: ArtifactRef,
        receipt_ref: ArtifactRef,
    ) -> int:
        """Return only current nonnegative slots from the independently admitted holder sum."""
        if profile.query.use.purpose != package_holder_capacity_purpose(package_ref):
            raise SourceAccessRefusal("package_holder_capacity_wrong_package")
        receiver = HolderComputeReceiver(
            rights=self._rights,
            holder=profile.holder,
            execution_profile=profile.query.execution_profile,
            signer_public_key=bytes.fromhex(profile.receipt_public_key),
            minimum_units=profile.minimum_units,
            comparison_measure=profile.measure,
        )
        result = receiver.read_for_comparison(
            self._scope, profile.query, receipt_ref, unit=_CapacityUnit, store=self._store
        )
        if result.state != "complete" or result.total is None or result.total < 0:
            raise SourceAccessRefusal("package_holder_capacity_slots_not_established")
        return result.total
