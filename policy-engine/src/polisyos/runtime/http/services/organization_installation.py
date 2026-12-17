"""Install operator-approved organization packages through the existing local ledger."""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from polisyos.core.security import (
    CellRegistry,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantNotFoundError,
)
from polisyos.fabric.ingestion import SourceRightsJournal
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import empty_tenant_collection_identity
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationMandateTrust,
    SignedOrganizationAppointment,
    SignedOrganizationDelegation,
)
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationMembershipSource,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.services.organization_document_review import (
    decide_organization_document_access,
    propose_organization_document_roles,
)
from polisyos.runtime.http.services.organization_onboarding import OrganizationOnboardingProfile

_Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
_Source = Annotated[str, StringConstraints(pattern=r"^\S+$", max_length=512)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ApprovedOrganizationPackage(_Strict):
    """Receive exact package bytes and the pin supplied by the local operator separately."""

    payload: bytes = Field(min_length=1)
    sha256: _Digest

    def read(self) -> OrganizationProfilePackage:
        """Verify the whole issued snapshot before interpreting any of its trust inputs."""
        if hashlib.sha256(self.payload).hexdigest() != self.sha256:
            raise OrganizationAuthorityDenied("organization_package_digest_mismatch")
        return OrganizationProfilePackage.model_validate_json(self.payload)


class OrganizationProfilePackage(_Strict):
    """Bind one initial directory snapshot, its owner assignment and source ceiling."""

    revision: int = Field(ge=1)
    profile: OrganizationOnboardingProfile
    membership_source: OrganizationMembershipSource
    members: tuple[SignedOrganizationMembership, ...] = Field(min_length=2)
    mandate_trust: OrganizationMandateTrust
    owner_delegation: SignedOrganizationDelegation
    delegation_document: str = Field(min_length=1)
    owner_appointment: SignedOrganizationAppointment
    appointment_document: str = Field(min_length=1)
    permitted_source_ids: tuple[_Source, ...]

    @model_validator(mode="after")
    def _scope(self) -> Self:
        source = self.membership_source
        owner = self.profile.initial_owner
        people = {member.event.principal for member in self.members}
        if (
            source.max_event_age_seconds is None
            or len(set(self.permitted_source_ids)) != len(self.permitted_source_ids)
            or len(people) != len(self.members)
            or owner not in people
            or self.profile.standby not in people
            or any(member.event.revision != 1 for member in self.members)
            or any(
                (who.tenant_id, who.cell_id, who.issuer, who.audience)
                != (source.tenant_id, source.cell_id, source.issuer, source.audience)
                for who in people
            )
            or (self.mandate_trust.tenant_id, self.mandate_trust.cell_id)
            != (owner.tenant_id, owner.cell_id)
            or self.owner_appointment.appointment.principal != owner
            or self.owner_delegation.delegation.delegate != owner
        ):
            raise ValueError("organization_package_scope_mismatch")
        return self

    def _install_owner(self, ledger: OrganizationAuthorityLedger) -> None:
        owner = self.profile.initial_owner
        standby = self.profile.standby
        if datetime.now(UTC) >= self.profile.enrollment_expires_at:
            raise OrganizationAuthorityDenied("organization_bootstrap_expired")
        for member in self.members:
            ledger.apply_membership(member)
        ledger.require_active_subject(standby.tenant_id, standby.cell_id, standby.effective_subject)
        grant = ledger.appointments.record_delegation(
            self.owner_delegation, source_document=self.delegation_document
        )
        if grant.outcome != "verified":
            raise OrganizationAuthorityDenied("organization_owner_delegation_required")
        record = ledger.appointments.record(
            self.owner_appointment, source_document=self.appointment_document
        )
        order = record.appointment
        if record.outcome != "verified" or not order.source_id or order.cancelled:
            raise OrganizationAuthorityDenied("organization_owner_appointment_required")

        permission = RuntimePermission.ORGANIZATION_ONBOARD
        create, read = (
            empty_tenant_collection_identity(
                tenant_id=owner.tenant_id,
                permission=permission.value,
                resource_kind=f"runtime.organization.onboarding.{operation}",
            )
            for operation in ("create", "read")
        )
        allowed = {
            (action.resource_kind, action.resource_id)
            for action in order.actions
            if action.permission == permission and action.effect == "allow"
        }
        if not {create, read}.issubset(allowed):
            raise OrganizationAuthorityDenied("organization_owner_scope_required")
        review = propose_organization_document_roles(
            record.source_document,
            tenant_id=owner.tenant_id,
            cell_id=owner.cell_id,
            source_id=order.source_id,
            revision=order.revision,
        )
        access = decide_organization_document_access(
            review,
            ledger,
            owner,
            required_membership_role=PolicyOSRole.ADMIN,
            permission=permission,
            resource_kind=create[0],
            resource_id=create[1],
        )
        if access.status != "allowed" or access.appointment_id != order.appointment_id:
            raise OrganizationAuthorityDenied(access.reason_code)
        ledger.create_organization(owner, successor=standby)


class OrganizationInstallation(_Strict):
    """Local startup input, kept separate from every HTTP request."""

    ledger_path: Path
    packages: tuple[ApprovedOrganizationPackage, ...] = Field(min_length=1)

    def install(
        self,
        registry: CellRegistry,
        identity: SPIFFEIdentityProvider,
        *,
        source_journals: tuple[object, ...] = (),
    ) -> tuple[OrganizationAuthorityLedger, dict[tuple[str, str], OrganizationProfilePackage]]:
        """Enroll all scopes atomically, or reopen the same installed revisions unchanged."""
        if not isinstance(registry, CellRegistry):
            raise OrganizationAuthorityDenied("organization_registry_required")
        profiles: dict[tuple[str, str], OrganizationProfilePackage] = {}
        pins: dict[tuple[str, str], str] = {}
        for approved in self.packages:
            package = approved.read()
            source = package.membership_source
            key = source.tenant_id, source.cell_id
            try:
                placement = registry.resolve(source.tenant_id)
            except TenantNotFoundError as exc:
                raise OrganizationAuthorityDenied("organization_unregistered_tenant") from exc
            verifier = getattr(identity, "_additional_issuers", {}).get(source.issuer, identity)
            if (
                key in profiles
                or placement.cell_id != source.cell_id
                or not isinstance(verifier, SPIFFEIdentityProvider)
                or (verifier._issuer, verifier._audience) != (source.issuer, source.audience)
            ):
                raise OrganizationAuthorityDenied("organization_package_profile_conflict")
            profiles[key] = package
            pins[key] = approved.sha256

        limits = {key: frozenset(p.permitted_source_ids) for key, p in profiles.items()}
        journals: dict[str, SourceRightsJournal] = {}
        for journal in source_journals:
            if not isinstance(journal, SourceRightsJournal):
                raise OrganizationAuthorityDenied("organization_source_journal_required")
            if journal.store_identity == str(self.ledger_path.resolve()):
                raise OrganizationAuthorityDenied("organization_separate_source_store_required")
            journals.setdefault(journal.store_identity, journal)

        def install_profiles(ledger: OrganizationAuthorityLedger) -> None:
            with ledger.connection(locked=True) as db:
                for (tenant, cell), package in profiles.items():
                    order = package.owner_appointment.appointment
                    receipt = {
                        "revision": package.revision,
                        "sha256": pins[tenant, cell],
                        "permitted_source_ids": list(package.permitted_source_ids),
                        "owner_appointment": order.appointment_id,
                        "source_document_sha256": order.source_document_sha256,
                        "members": len(package.members),
                    }
                    existing = db.execute(
                        "SELECT record_json FROM organization_operator_events "
                        "WHERE tenant=? AND cell=? AND kind='profile_installed'",
                        (tenant, cell),
                    ).fetchall()
                    if existing:
                        if (
                            len(existing) != 1
                            or json.loads(existing[0][0]) != receipt
                            or ledger.get_ownership(tenant, cell) is None
                        ):
                            raise OrganizationAuthorityDenied(
                                "organization_package_revision_conflict"
                            )
                        # Never replay the initial directory over a later removal or handoff.
                        continue
                    if (
                        ledger.get_ownership(tenant, cell) is not None
                        or db.execute(
                            "SELECT 1 FROM organization_members WHERE tenant=? AND cell=? LIMIT 1",
                            (tenant, cell),
                        ).fetchone()
                    ):
                        raise OrganizationAuthorityDenied("organization_already_enrolled")
                    package._install_owner(ledger)
                    db.execute(
                        "INSERT INTO organization_operator_events "
                        "(tenant,cell,kind,record_json,recorded_at) "
                        "VALUES (?,?,'profile_installed',?,?)",
                        (
                            tenant,
                            cell,
                            json.dumps(receipt, sort_keys=True),
                            datetime.now(UTC).isoformat(),
                        ),
                    )

        # Consistent ordering prevents two applications sharing multiple source
        # journals from claiming them in opposing orders during startup.
        with ExitStack() as startup:
            for identity_key in sorted(journals):
                startup.enter_context(journals[identity_key].installing_sources(limits))
            ledger = OrganizationAuthorityLedger(
                self.ledger_path,
                membership_sources=tuple(p.membership_source for p in profiles.values()),
                mandate_trust=tuple(p.mandate_trust for p in profiles.values()),
                _install_profiles=install_profiles,
            )
        return ledger, profiles
