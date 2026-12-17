"""Install operator-approved organization packages through the existing local ledger."""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Self

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from polisyos.core.security import (
    CellRegistry,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantNotFoundError,
    TokenValidationError,
    UserIdentityClaims,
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

if TYPE_CHECKING:
    from types import ModuleType

    from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes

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


class OrganizationLocalIdentityKey(_Strict):
    """Pin one issuer-scoped local login key to an exact installed package."""

    approved_package_sha256: _Digest
    tenant_id: _Source
    cell_id: _Source
    issuer: _Source
    audience: _Source
    key_id: _Source
    public_key_pem: str = Field(min_length=1, max_length=32768)

    @field_validator("public_key_pem")
    @classmethod
    def _canonical_public_key_pem(cls, value: str) -> str:
        try:
            key = serialization.load_pem_public_key(value.encode("ascii"))
            canonical = key.public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        except (TypeError, UnicodeEncodeError, UnsupportedAlgorithm, ValueError) as exc:
            raise ValueError("organization_local_identity_public_key_invalid") from exc
        return canonical.decode("ascii")


def _load_local_public_key(profile: OrganizationLocalIdentityKey) -> PublicKeyTypes:
    """Load the canonical public key pinned by a local profile."""
    return serialization.load_pem_public_key(profile.public_key_pem.encode("ascii"))


def _local_public_key_sha256(profile: OrganizationLocalIdentityKey) -> str:
    """Fingerprint the DER SubjectPublicKeyInfo used by the local verifier."""
    public_key = _load_local_public_key(profile)
    encoded = public_key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(encoded).hexdigest()


def _local_identity_binding(
    approved: ApprovedOrganizationPackage,
    package: OrganizationProfilePackage,
    identity_key: OrganizationLocalIdentityKey,
) -> tuple[str, ...]:
    """Bind one local key to the exact approved package identity and scope."""
    source = package.membership_source
    if identity_key.approved_package_sha256 != approved.sha256 or (
        identity_key.tenant_id,
        identity_key.cell_id,
        identity_key.issuer,
        identity_key.audience,
    ) != (source.tenant_id, source.cell_id, source.issuer, source.audience):
        raise OrganizationAuthorityDenied("organization_offline_identity_profile_conflict")
    return (
        approved.sha256,
        source.tenant_id,
        source.cell_id,
        source.issuer,
        source.audience,
        identity_key.key_id,
        _local_public_key_sha256(identity_key),
    )


@dataclass(frozen=True, slots=True)
class _LocalSigningKey:
    key: PublicKeyTypes


class _OfflineOrganizationJWKSClient:
    """Resolve only the operator-pinned public key and never contact the JWKS URI."""

    def __init__(self, key_id: str, public_key: PublicKeyTypes, pyjwt_module: ModuleType) -> None:
        self._key_id = key_id
        self._public_key = public_key
        self._pyjwt = pyjwt_module

    def get_signing_key_from_jwt(self, token: str) -> _LocalSigningKey:
        header = self._pyjwt.get_unverified_header(token)
        if header.get("kid") != self._key_id:
            raise self._pyjwt.InvalidTokenError("JWT key is outside the local profile")
        return _LocalSigningKey(key=self._public_key)


class _OfflineOrganizationIdentityProvider(SPIFFEIdentityProvider):
    """Apply SPIFFE identity behavior with one profile-bound local JWT key."""

    def __init__(
        self,
        provider: SPIFFEIdentityProvider,
        identity_key: OrganizationLocalIdentityKey,
        profile_binding: tuple[str, ...],
    ) -> None:
        super().__init__(
            keycloak_issuer_url=provider._issuer,
            keycloak_jwks_uri=provider._jwks_uri,
            expected_audience=provider._audience,
            keycloak_client_id=provider._client_id,
            spiffe_endpoint_socket=provider._spiffe_socket,
            trust_domain=provider._trust_domain,
            allowed_cell_ids=provider._allowed_cells,
            trusted_peer_certificates=provider._trusted_peer_certificates,
            required_mfa_roles=provider._required_mfa_roles,
            allowed_jwt_kids=provider._allowed_jwt_kids,
            revoked_jwt_kids=provider._revoked_jwt_kids,
            jwks_cache_ttl_seconds=provider._jwks_cache_ttl_seconds,
            metrics=provider._metrics,
        )
        self._workload_client = provider._workload_client
        self._organization_profile_binding = profile_binding
        self._local_key_id = identity_key.key_id
        self._local_tenant_id = identity_key.tenant_id
        self._local_cell_id = identity_key.cell_id
        self._local_public_key = _load_local_public_key(identity_key)

    def _get_jwks_client(self, pyjwt_module: ModuleType) -> _OfflineOrganizationJWKSClient:
        return _OfflineOrganizationJWKSClient(
            self._local_key_id,
            self._local_public_key,
            pyjwt_module,
        )

    def extract_user_claims(
        self,
        jwt_token: str,
        *,
        expected_cell_id: str | None = None,
    ) -> UserIdentityClaims:
        """Verify a token and enforce the exact tenant and cell in the local profile.

        Args:
            jwt_token: Encoded OIDC access token presented by an HTTP client.
            expected_cell_id: Optional route cell used by the base identity verifier.

        Returns:
            Verified claims normalized to the one installed organization scope.

        Raises:
            TokenValidationError: If the token is invalid or its scope differs from
                the local package tenant and cell.
        """
        claims = super().extract_user_claims(
            jwt_token,
            expected_cell_id=expected_cell_id,
        )
        tenant_id = claims.tenant_id.strip()
        cell_id = (claims.cell_id or "").strip()
        if (tenant_id, cell_id) != (self._local_tenant_id, self._local_cell_id):
            self._record_identity_failure(
                reason="jwt_local_organization_scope_mismatch",
                provider="keycloak",
            )
            raise TokenValidationError("Token scope is outside the local organization profile")
        if tenant_id != claims.tenant_id or cell_id != claims.cell_id:
            claims = claims.model_copy(update={"tenant_id": tenant_id, "cell_id": cell_id})
        return claims


class OrganizationInstallation(_Strict):
    """Local startup input, kept separate from every HTTP request."""

    ledger_path: Path
    packages: tuple[ApprovedOrganizationPackage, ...] = Field(min_length=1)
    local_identity_key: OrganizationLocalIdentityKey | None = None

    def bind_identity_provider(
        self, identity_provider: SPIFFEIdentityProvider
    ) -> SPIFFEIdentityProvider:
        """Bind one installed profile to its operator supplied local JWT key.

        Args:
            identity_provider: A fresh provider configured for the profile issuer,
                audience, and sole allowed JWT key ID.

        Returns:
            A provider that verifies user tokens with only the pinned local key.

        Raises:
            OrganizationAuthorityDenied: If package, scope, issuer, audience, or
                key-rotation configuration does not match the local pin.
        """
        identity_key = self.local_identity_key
        if (
            identity_key is None
            or len(self.packages) != 1
            or type(identity_provider) is not SPIFFEIdentityProvider
        ):
            raise OrganizationAuthorityDenied("organization_offline_identity_profile_required")
        approved = self.packages[0]
        package = approved.read()
        source = package.membership_source
        binding = _local_identity_binding(approved, package, identity_key)
        if (
            (identity_provider._issuer, identity_provider._audience)
            != (source.issuer, source.audience)
            or identity_provider._allowed_jwt_kids != frozenset({identity_key.key_id})
            or identity_key.key_id in identity_provider._revoked_jwt_kids
            or identity_provider._jwks_cache
        ):
            raise OrganizationAuthorityDenied("organization_offline_identity_provider_conflict")
        return _OfflineOrganizationIdentityProvider(identity_provider, identity_key, binding)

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
        offline_identity = (
            identity if type(identity) is _OfflineOrganizationIdentityProvider else None
        )
        if (
            self.local_identity_key is not None
            and (len(self.packages) != 1 or offline_identity is None)
        ) or (self.local_identity_key is None and offline_identity is not None):
            raise OrganizationAuthorityDenied("organization_offline_identity_profile_conflict")
        profiles: dict[tuple[str, str], OrganizationProfilePackage] = {}
        pins: dict[tuple[str, str], str] = {}
        for approved in self.packages:
            package = approved.read()
            source = package.membership_source
            key = source.tenant_id, source.cell_id
            if self.local_identity_key is not None:
                if offline_identity is None:
                    raise OrganizationAuthorityDenied(
                        "organization_offline_identity_profile_conflict"
                    )
                binding = _local_identity_binding(approved, package, self.local_identity_key)
                if (
                    offline_identity._organization_profile_binding != binding
                    or (identity._issuer, identity._audience) != (source.issuer, source.audience)
                    or identity._allowed_jwt_kids != frozenset({self.local_identity_key.key_id})
                    or self.local_identity_key.key_id in identity._revoked_jwt_kids
                ):
                    raise OrganizationAuthorityDenied(
                        "organization_offline_identity_profile_conflict"
                    )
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
                    if self.local_identity_key is not None:
                        local_key = self.local_identity_key
                        receipt["local_identity"] = {
                            "approved_package_sha256": local_key.approved_package_sha256,
                            "tenant_id": local_key.tenant_id,
                            "cell_id": local_key.cell_id,
                            "issuer": local_key.issuer,
                            "audience": local_key.audience,
                            "key_id": local_key.key_id,
                            "public_key_sha256": _local_public_key_sha256(local_key),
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
