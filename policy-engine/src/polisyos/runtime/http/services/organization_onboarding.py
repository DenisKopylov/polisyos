"""Development onboarding over the durable organization authority owner."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator

from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationPrincipal,
)
from polisyos.runtime.quality.operator_comprehension import CandidateDesign, ComprehensionCorpus

if TYPE_CHECKING:
    from polisyos.runtime.http.services.organization_authority import (
        OrganizationAuthorityLedger,
        OrganizationOwnership,
    )


class OrganizationOnboardingProfile(BaseModel):
    """Bound enrollment and standby selected in the operator's deployment configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    initial_owner: OrganizationPrincipal
    standby: OrganizationPrincipal
    enrollment_expires_at: AwareDatetime
    corpus: ComprehensionCorpus
    trial_design: CandidateDesign

    @model_validator(mode="after")
    def _validate_scope(self) -> OrganizationOnboardingProfile:
        if (
            self.initial_owner == self.standby
            or self.initial_owner.tenant_id != self.standby.tenant_id
            or self.initial_owner.cell_id != self.standby.cell_id
        ):
            raise ValueError("organization_onboarding_requires_distinct_scoped_operators")
        return self


class OrganizationOnboardingRefusalError(ValueError):
    """Deny an onboarding operation before a protected effect."""


class OrganizationOnboardingService:
    """Check deployment invitations and use one authority store for membership changes."""

    def __init__(
        self,
        profile: OrganizationOnboardingProfile,
        authority: OrganizationAuthorityLedger,
    ) -> None:
        self.profile = profile
        self.authority = authority

    def open_workspace(self, actor: OrganizationPrincipal) -> OrganizationOwnership:
        """Activate the exact invited workspace and seed its preappointed standby."""
        if actor != self.profile.initial_owner:
            raise OrganizationOnboardingRefusalError("organization_bootstrap_subject_mismatch")
        if datetime.now(UTC) >= self.profile.enrollment_expires_at:
            raise OrganizationOnboardingRefusalError("organization_bootstrap_expired")
        try:
            return self.authority.create_organization(actor, successor=self.profile.standby)
        except OrganizationAuthorityDenied as exc:
            if str(exc) != "organization_already_enrolled":
                raise
            current = self.authority.get_ownership(actor.tenant_id, actor.cell_id)
            if (
                current is None
                or current.revision != 1
                or current.owner != actor
                or current.standby_successor != self.profile.standby
            ):
                raise
            return current

    def require_owner(self, actor: OrganizationPrincipal) -> OrganizationOwnership:
        """Resolve current ownership without exposing another scope's state."""
        self._require_profile_scope(actor)
        ownership = self.authority.get_ownership(actor.tenant_id, actor.cell_id)
        if ownership is None or ownership.owner != actor:
            raise OrganizationOnboardingRefusalError("organization_owner_not_current")
        return ownership

    def accept_handoff(
        self, actor: OrganizationPrincipal, expected_revision: int
    ) -> OrganizationOwnership:
        """Let the exact standby take over and disable the old owner in one transaction."""
        if actor != self.profile.standby:
            raise OrganizationOnboardingRefusalError("organization_standby_subject_mismatch")
        previous = self.authority.get_ownership(actor.tenant_id, actor.cell_id)
        if previous is None or previous.owner != self.profile.initial_owner:
            raise OrganizationOnboardingRefusalError("organization_handoff_origin_not_current")
        if previous.revision != expected_revision:
            raise OrganizationOnboardingRefusalError("organization_handoff_revision_not_current")
        return self.authority.transfer_owner(
            previous.owner, actor, expected_revision, accepted_by=actor
        )

    def revoke_member(
        self,
        actor: OrganizationPrincipal,
        target: OrganizationPrincipal,
        expected_revision: int,
    ) -> None:
        """Apply tenant-local emergency revocation conditional on the current revision."""
        self.require_owner(actor)
        self._require_profile_scope(target)
        self.authority.revoke_member(actor, target, expected_revision)

    def _require_profile_scope(self, principal: OrganizationPrincipal) -> None:
        owner = self.profile.initial_owner
        if (principal.tenant_id, principal.cell_id) != (owner.tenant_id, owner.cell_id):
            raise OrganizationOnboardingRefusalError("organization_onboarding_scope_mismatch")
