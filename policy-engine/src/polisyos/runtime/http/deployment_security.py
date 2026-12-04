"""Deployment-owned identity, policy, and step-up verifier composition.

This module is the single Runtime HTTP bootstrap path for production security
collaborators.  It deliberately contains no bearer token or signing secret:
operators inject the short-lived caller token separately, while this contract
resolves only verification endpoints, public key policy, provenance, cell
placement, OPA, and exact service-principal action grants.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Self, TypeVar

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core import artifacts, contracts
from polisyos.runtime.http.authorization import (
    CANONICAL_ROLE_AUTHORIZATION_SOURCE,
    DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE,
    DeploymentPrincipalGrantResolver,
)
from polisyos.runtime.http.authz_middleware import AuthzInput, OPAClient
from polisyos.runtime.http.cell_router_middleware import CellRegistry, TenantNotFoundError
from polisyos.runtime.http.deployment_security_attestation import (
    DeploymentSecurityAttestationError,
    register_deployment_security_attestation,
    require_attested_deployment_component,
    require_registered_deployment_component,
    require_registered_deployment_security,
)
from polisyos.runtime.http.deployment_security_attestation import (
    require_installed_deployment_security as _require_installed_deployment_security,
)
from polisyos.runtime.http.jwt_auth_middleware import (
    SPIFFEIdentityProvider,
    TokenValidationError,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.acquisition_authority_configuration import (
    AcquisitionAuthorityConfig,
    DeploymentAcquisitionAuthority,
    build_acquisition_authority,
)
from polisyos.runtime.http.services.human_decision_contracts import (
    HumanDecisionTrustedProducer,
    HumanDecisionTrustPolicy,
)
from polisyos.runtime.http.services.registered_sql_service_config import RegisteredSQLSourceSlot
from polisyos.runtime.http.step_up import JWTStepUpAssertionVerifier
from polisyos.runtime.quality.acquisition_world_growth import (
    AcquisitionWorldGrowthConfig,  # Pydantic resolves deployment DTO annotations
)
from polisyos.runtime.quality.epoch_deployment import (
    EpochDeployment,
    EpochDeploymentConfig,
    build_epoch_deployment,
)

if TYPE_CHECKING:
    from typing import Any

    from polisyos.runtime.http.security import UserIdentityClaims
    from polisyos.runtime.quality.epoch_certificate_issuance import (
        EpochCertificateIssuanceInputResolver,
    )
    from polisyos.runtime.quality.epoch_transition_inputs import EpochOwnerDispositionEvidenceReader
    from polisyos.runtime.quality.epoch_validity_cascade import (
        EpochPerturbationAdjudicationProvider,
    )

_CONFIG_PATH_ENV = "POLISYOS_RUNTIME_SERVICE_PRINCIPAL_GRANTS_PATH"
_TRUSTED_JWT_ALGORITHMS = frozenset({"RS256", "ES256", "EdDSA"})
_STEP_UP_JWKS_CACHE_TTL_SECONDS = 300
_T = TypeVar("_T")


def _non_empty(value: str, *, field_name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must be non-empty")
    return normalized


class VerifierProvenance(BaseModel):
    """Name the deployment source of verifier trust without retaining secrets."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source: str = Field(min_length=1)
    reference: str = Field(min_length=1)

    @field_validator("source", "reference")
    @classmethod
    def _validate_provenance_text(cls, value: str) -> str:
        return _non_empty(value, field_name="verifier provenance")


class HumanDecisionTrustedProducerConfig(BaseModel):
    """Bind one exact decision artifact schema to an institutional signer key."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    artifact_kind: str = Field(min_length=1)
    schema_name: str = Field(min_length=1)
    schema_version: str = Field(min_length=1)
    signer_identity: str = Field(min_length=1)
    public_key_path: Path

    @property
    def manifest_key(self) -> tuple[str, str, str]:
        """Return the exact manifest tuple governed by this trust row."""

        return self.artifact_kind, self.schema_name, self.schema_version


class HumanDecisionCustodyConfig(BaseModel):
    """Deployment-owned signer and exact producer trust for decision custody."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    signer_identity: str = Field(min_length=1)
    private_key_path: Path
    public_key_path: Path
    verifier_epoch: str = Field(min_length=1)
    provenance: VerifierProvenance
    revoked_key_ids: frozenset[str] = frozenset()
    trusted_producers: tuple[HumanDecisionTrustedProducerConfig, ...] = ()

    @field_validator("signer_identity", "verifier_epoch")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        return _non_empty(value, field_name="human-decision custody field")

    @field_validator("revoked_key_ids")
    @classmethod
    def _validate_revoked_key_ids(cls, value: frozenset[str]) -> frozenset[str]:
        normalized = frozenset(item.strip() for item in value if item.strip())
        if len(normalized) != len(value):
            raise ValueError("human-decision revoked key ids must be non-empty")
        return normalized

    @model_validator(mode="after")
    def _validate_unique_trust_rows(self) -> Self:
        keys = tuple(row.manifest_key for row in self.trusted_producers)
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate human-decision trusted producer manifest")
        return self


class _VerifierTrustConfig(BaseModel):
    """Shared public-key verifier trust policy."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    issuer: str = Field(min_length=1)
    audience: str = Field(min_length=1)
    algorithms: tuple[str, ...]
    jwks_uri: str = Field(min_length=1)
    allowed_key_ids: frozenset[str]
    revoked_key_ids: frozenset[str] = frozenset()
    provenance: VerifierProvenance

    @field_validator("issuer", "audience", "jwks_uri")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        return _non_empty(value, field_name="verifier field")

    @field_validator("algorithms")
    @classmethod
    def _validate_algorithms(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(dict.fromkeys(item.strip() for item in value if item.strip()))
        if not normalized:
            raise ValueError("verifier algorithms must be an explicit trusted set")
        unknown = set(normalized) - _TRUSTED_JWT_ALGORITHMS
        if unknown:
            raise ValueError(f"untrusted verifier algorithms: {sorted(unknown)}")
        return normalized

    @field_validator("allowed_key_ids", "revoked_key_ids")
    @classmethod
    def _validate_key_ids(cls, value: frozenset[str]) -> frozenset[str]:
        normalized = frozenset(item.strip() for item in value if item.strip())
        if len(normalized) != len(value):
            raise ValueError("verifier key ids must be non-empty trimmed strings")
        return normalized

    @model_validator(mode="after")
    def _validate_rotation_policy(self) -> Self:
        if not self.allowed_key_ids:
            raise ValueError("verifier allowed_key_ids must declare the active key set")
        overlap = self.allowed_key_ids & self.revoked_key_ids
        if overlap:
            raise ValueError(f"verifier key ids cannot be active and revoked: {sorted(overlap)}")
        return self


class IdentityVerifierConfig(_VerifierTrustConfig):
    """OIDC/JWKS verification policy for genuine runtime bearer identity."""

    keycloak_client_id: str = "polisyos-runtime"
    jwks_cache_ttl_seconds: int = Field(default=300, ge=1, le=86_400)


class StepUpVerifierConfig(_VerifierTrustConfig):
    """Fresh one-use step-up assertion verification policy."""

    maximum_age_seconds: int = Field(gt=0, le=3_600)
    clock_skew_seconds: int = Field(default=30, ge=0, le=300)


class OPADeploymentConfig(BaseModel):
    """Deployment endpoint and timeout for the canonical OPA decision."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    url: str = Field(min_length=1)
    policy_path: str = Field(default="polisyos/authz/decision", min_length=1)
    timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    @field_validator("url", "policy_path")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        return _non_empty(value, field_name="OPA deployment field")


class ServicePrincipalGrant(BaseModel):
    """Bind one external principal identity to an exact canonical action set."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    issuer: str = Field(min_length=1)
    audience: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    permissions: frozenset[RuntimePermission] = Field(min_length=1)

    @field_validator("issuer", "audience", "subject", "tenant_id", "cell_id")
    @classmethod
    def _validate_binding_text(cls, value: str) -> str:
        return _non_empty(value, field_name="service-principal binding")

    @property
    def identity_key(self) -> tuple[str, str, str, str, str]:
        """Return the exact issuer/audience/subject/tenant/cell identity tuple."""
        return (
            self.issuer.rstrip("/"),
            self.audience,
            self.subject,
            self.tenant_id,
            self.cell_id,
        )


class DeploymentSecurityConfig(BaseModel):
    """Strict authored deployment contract for the Runtime security chain."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    identity_verifier: IdentityVerifierConfig
    additional_identity_verifiers: tuple[IdentityVerifierConfig, ...] = ()
    step_up_verifier: StepUpVerifierConfig
    cell_registry_path: Path
    opa: OPADeploymentConfig
    service_principals: tuple[ServicePrincipalGrant, ...] = ()
    registered_sql_sources: tuple[RegisteredSQLSourceSlot, ...] = ()
    human_decision_custody: HumanDecisionCustodyConfig | None = None
    epoch_deployment: EpochDeploymentConfig | None = None
    acquisition_authority: AcquisitionAuthorityConfig | None = None
    acquisition_world_growth: AcquisitionWorldGrowthConfig | None = None

    @model_validator(mode="after")
    def _validate_unique_principals(self) -> Self:
        issuers = [
            item.issuer.rstrip("/")
            for item in (self.identity_verifier, *self.additional_identity_verifiers)
        ]
        if len(issuers) != len(set(issuers)):
            raise ValueError("duplicate deployment identity issuer")
        keys = [grant.identity_key for grant in self.service_principals]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate exact service principal binding")
        slot_ids = [slot.slot_id for slot in self.registered_sql_sources]
        if len(slot_ids) != len(set(slot_ids)):
            raise ValueError("duplicate registered SQL source slot")
        grants = {grant.identity_key: grant for grant in self.service_principals}
        for slot in self.registered_sql_sources:
            grant = grants.get(slot.identity_key)
            if grant is None or not grant.permissions.intersection(
                {
                    RuntimePermission.REGISTERED_SQL_ADMIT,
                    RuntimePermission.REGISTERED_SQL_REGISTER,
                    RuntimePermission.REGISTERED_SQL_WITHDRAW,
                }
            ):
                raise ValueError("registered SQL slot requires an exact source-service grant")
        return self

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> DeploymentSecurityConfig:
        """Validate an already-resolved deployment configuration mapping."""
        if not isinstance(raw, Mapping):
            raise TypeError("deployment security configuration must be a mapping")
        return cls.model_validate(dict(raw))

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
    ) -> DeploymentSecurityConfig:
        """Load the strict deployment document from its configured filesystem path.

        The historical environment name is retained for compatibility with the
        ratified ops contract. The referenced JSON contains the whole public
        verification/grant document, not a bearer or signing secret.
        """
        resolved = os.environ if env is None else env
        raw_path = str(resolved.get(_CONFIG_PATH_ENV, "")).strip()
        if not raw_path:
            raise ValueError(f"{_CONFIG_PATH_ENV} is required")
        path = Path(raw_path).expanduser()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"deployment security configuration is unreadable: {path}") from exc
        if not isinstance(payload, dict):
            raise ValueError("deployment security configuration must contain a JSON object")
        return cls.from_mapping(payload)


class _DeploymentJWKSClient:
    """Pin one PyJWT client identity while its verified key set may rotate."""

    __slots__ = ("_client", "_jwks_uri", "_lifespan_seconds")

    def __init__(self, *, jwks_uri: str, lifespan_seconds: int) -> None:
        try:
            import jwt as pyjwt
        except ModuleNotFoundError as exc:
            raise RuntimeError("Deployment JWT verification requires PyJWT") from exc
        client_type = getattr(pyjwt, "PyJWKClient", None)
        if not isinstance(client_type, type):
            raise RuntimeError("PyJWT does not expose a usable PyJWKClient")
        self._jwks_uri = jwks_uri
        self._lifespan_seconds = lifespan_seconds
        self._client = client_type(
            jwks_uri,
            cache_jwk_set=True,
            lifespan=lifespan_seconds,
        )

    def get_signing_key_from_jwt(self, token: str) -> object:
        """Resolve one signing key through the pinned deployment client."""
        return self._client.get_signing_key_from_jwt(token)


class DeploymentJWTStepUpAssertionVerifier(JWTStepUpAssertionVerifier):
    """JWT verifier whose trust is proven by a strict deployment contract."""

    def __init__(self, config: StepUpVerifierConfig) -> None:
        if type(config) is not StepUpVerifierConfig:
            raise TypeError("config must be a StepUpVerifierConfig")
        super().__init__(
            issuer=config.issuer,
            audience=config.audience,
            algorithms=config.algorithms,
            maximum_age_seconds=config.maximum_age_seconds,
            clock_skew_seconds=config.clock_skew_seconds,
            jwks_uri=config.jwks_uri,
            allowed_key_ids=config.allowed_key_ids,
            revoked_key_ids=config.revoked_key_ids,
        )
        self._jwks_client = _DeploymentJWKSClient(
            jwks_uri=config.jwks_uri,
            lifespan_seconds=_STEP_UP_JWKS_CACHE_TTL_SECONDS,
        )
        self._deployment_provenance = config.provenance

    @property
    def deployment_provenance(self) -> VerifierProvenance:
        """Return the non-secret configuration source that established trust."""
        return self._deployment_provenance


class DeploymentIdentityProvider(SPIFFEIdentityProvider):
    """OIDC provider constrained to the exact deployment algorithm/provenance policy."""

    def __init__(
        self,
        config: IdentityVerifierConfig,
        *,
        additional: tuple[IdentityVerifierConfig, ...] = (),
    ) -> None:
        if type(config) is not IdentityVerifierConfig:
            raise TypeError("config must be an IdentityVerifierConfig")
        super().__init__(
            keycloak_issuer_url=config.issuer,
            keycloak_jwks_uri=config.jwks_uri,
            expected_audience=config.audience,
            keycloak_client_id=config.keycloak_client_id,
            allowed_jwt_kids=config.allowed_key_ids,
            revoked_jwt_kids=config.revoked_key_ids,
            jwks_cache_ttl_seconds=config.jwks_cache_ttl_seconds,
        )
        self._deployment_algorithms = frozenset(config.algorithms)
        self._deployment_audience = config.audience
        self._deployment_provenance = config.provenance
        self._deployment_jwks_client = _DeploymentJWKSClient(
            jwks_uri=config.jwks_uri,
            lifespan_seconds=config.jwks_cache_ttl_seconds,
        )
        self._additional_issuers = MappingProxyType(
            {item.issuer.rstrip("/"): DeploymentIdentityProvider(item) for item in additional}
        )

    @property
    def deployment_provenance(self) -> VerifierProvenance:
        """Return the non-secret configuration source that established trust."""
        return self._deployment_provenance

    def extract_user_claims(
        self,
        jwt_token: str,
        *,
        expected_cell_id: str | None = None,
    ) -> UserIdentityClaims:
        """Reject algorithms outside the deployment set before normal JWT verification."""
        try:
            import jwt as pyjwt

            header = pyjwt.get_unverified_header(jwt_token)
            unverified_payload = pyjwt.decode(
                jwt_token,
                options={"verify_signature": False, "verify_aud": False},
            )
        except Exception as exc:
            raise TokenValidationError("Token header validation failed") from exc
        issuer = unverified_payload.get("iss")
        selected = self._additional_issuers.get(issuer, self) if type(issuer) is str else self
        algorithm = str(header.get("alg", "")).strip()
        if algorithm not in selected._deployment_algorithms:
            raise TokenValidationError("JWT algorithm is not trusted by deployment policy")
        if issuer != selected._issuer:
            raise TokenValidationError("JWT issuer is not an exact configured identity source")
        if selected is not self:
            return selected.extract_user_claims(jwt_token, expected_cell_id=expected_cell_id)
        if (
            unverified_payload.get("aud") != self._deployment_audience
            or type(unverified_payload.get("aud")) is not str
        ):
            raise TokenValidationError("Deployment JWT audience must be an exact singleton match")
        return super().extract_user_claims(
            jwt_token,
            expected_cell_id=expected_cell_id,
        )

    def _get_jwks_client(self, pyjwt_module: object) -> _DeploymentJWKSClient:
        """Return the factory-pinned client instead of a replaceable cache entry."""
        if getattr(pyjwt_module, "PyJWKClient", None) is None:
            raise TokenValidationError("PyJWT JWKS support is unavailable")
        return self._deployment_jwks_client


class _DeploymentNoDecisionCache:
    """Make every deployment policy decision a live OPA decision."""

    __slots__ = ()

    def get(self, _key: str, default: _T | None = None) -> _T | None:
        """Always miss; policy authority is never retained in process memory."""
        return default

    def set(self, _key: str, _value: object) -> None:
        """Discard results after the current request has consumed them."""


class DeploymentOPAClient(OPAClient):
    """Query the deployment OPA endpoint without mutable decision/session authority."""

    def __init__(self, config: OPADeploymentConfig) -> None:
        if type(config) is not OPADeploymentConfig:
            raise TypeError("config must be an OPADeploymentConfig")
        super().__init__(
            opa_url=config.url,
            policy_path=config.policy_path,
            cache_ttl_seconds=0.0,
            timeout_seconds=config.timeout_seconds,
        )
        self._cache = _DeploymentNoDecisionCache()

    async def _query_opa(self, authz_input: AuthzInput) -> dict[str, Any]:
        """Use a request-local session so stored collaborators cannot redirect policy."""
        import aiohttp

        url = f"{self._opa_url}/v1/data/{self._policy_path}"
        body = {"input": authz_input.to_opa_input()}
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(url, json=body) as response,
        ):
            if response.status != 200:
                text = await response.text()
                raise RuntimeError(f"OPA returned {response.status}: {text}")
            payload = await response.json()
            result = payload.get("result")
            if not isinstance(result, dict):
                raise RuntimeError("OPA response missing object result")
            return result


@dataclass(frozen=True, slots=True, eq=False)
class DeploymentHumanDecisionCustody:
    """Exact optional custody chain built from the deployment document."""

    available: bool
    signer: artifacts.Ed25519Signer | None = field(default=None, repr=False)
    verifier: artifacts.Ed25519Verifier | None = field(default=None, repr=False)
    signer_identity: str | None = None
    verifier_epoch: str | None = None
    trust_policy: HumanDecisionTrustPolicy | None = None
    provenance: VerifierProvenance | None = None
    unavailability_code: str | None = None

    def __post_init__(self) -> None:
        if type(self.available) is not bool:
            raise TypeError("human-decision custody availability must be exact bool")
        if self.available:
            if (
                type(self.signer) is not artifacts.Ed25519Signer
                or type(self.verifier) is not artifacts.Ed25519Verifier
                or not self.signer_identity
                or not self.verifier_epoch
                or type(self.trust_policy) is not HumanDecisionTrustPolicy
                or type(self.provenance) is not VerifierProvenance
                or self.unavailability_code is not None
            ):
                raise TypeError("available human-decision custody is incomplete")
            if self.trust_policy.verifier_epoch != self.verifier_epoch:
                raise TypeError("human-decision custody verifier epoch changed")
            return
        if any(
            value is not None
            for value in (
                self.signer,
                self.verifier,
                self.signer_identity,
                self.verifier_epoch,
                self.trust_policy,
                self.provenance,
            )
        ) or self.unavailability_code not in {
            "DS9-DECISION-PRODUCER-MISSING",
            "DS9-DECISION-SOURCE-INVALID",
        }:
            raise TypeError("unavailable human-decision custody has authority state")


def _build_human_decision_custody(
    config: HumanDecisionCustodyConfig | None,
) -> DeploymentHumanDecisionCustody:
    if config is None:
        return DeploymentHumanDecisionCustody(
            available=False,
            unavailability_code="DS9-DECISION-PRODUCER-MISSING",
        )
    private_path = config.private_key_path.expanduser()
    public_path = config.public_key_path.expanduser()
    try:
        signer = artifacts.Ed25519Signer.from_path(private_path)
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError("human-decision custody private key is unavailable") from exc
    verifier = artifacts.Ed25519Verifier(strict_identity=True)
    try:
        public_key_id = verifier.load_trusted_key_file(
            public_path,
            identity=config.signer_identity,
        )
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError("human-decision custody public key is unavailable") from exc
    if signer.key_id != public_key_id:
        raise ValueError("human-decision custody private/public key mismatch")

    identity_by_key_id: dict[str, str] = {public_key_id: config.signer_identity}
    trusted_rows: list[HumanDecisionTrustedProducer] = []
    for row in config.trusted_producers:
        try:
            key_id = verifier.load_trusted_key_file(
                row.public_key_path.expanduser(),
                identity=row.signer_identity,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise ValueError("human-decision trusted producer key is unavailable") from exc
        previous_identity = identity_by_key_id.get(key_id)
        if previous_identity is not None and previous_identity != row.signer_identity:
            raise ValueError("one human-decision key cannot bind multiple identities")
        identity_by_key_id[key_id] = row.signer_identity
        trusted_rows.append(
            HumanDecisionTrustedProducer(
                artifact_kind=row.artifact_kind,
                schema_name=row.schema_name,
                schema_version=row.schema_version,
                signer_identity=row.signer_identity,
            )
        )
    for key_id in config.revoked_key_ids:
        verifier.add_revoked_key_id(key_id)
    if signer.key_id in config.revoked_key_ids:
        raise ValueError("human-decision custody signing key is revoked")
    trust_policy = HumanDecisionTrustPolicy(
        verifier_epoch=config.verifier_epoch,
        trusted_producers=tuple(trusted_rows),
    )
    return DeploymentHumanDecisionCustody(
        available=True,
        signer=signer,
        verifier=verifier,
        signer_identity=config.signer_identity,
        verifier_epoch=config.verifier_epoch,
        trust_policy=trust_policy,
        provenance=config.provenance,
    )


@dataclass(frozen=True, slots=True, init=False, eq=False, weakref_slot=True)
class RuntimeDeploymentSecurity:
    """Factory-produced collaborators plus exact service-principal grants.

    Direct construction is forbidden because exact collaborator types do not
    prove that every value originated from this bundle's strict configuration
    document. :func:`build_deployment_security` is the sole assembly path.
    """

    config: DeploymentSecurityConfig
    identity_provider: DeploymentIdentityProvider = field(repr=False)
    cell_registry: CellRegistry = field(repr=False)
    opa_client: DeploymentOPAClient = field(repr=False)
    step_up_verifier: DeploymentJWTStepUpAssertionVerifier = field(repr=False)
    principal_grants: DeploymentPrincipalGrantResolver = field(repr=False)
    human_decision_custody: DeploymentHumanDecisionCustody = field(repr=False)
    epoch_deployment: EpochDeployment = field(repr=False)
    acquisition_authority: DeploymentAcquisitionAuthority = field(repr=False)

    def __init__(
        self,
        *,
        config: DeploymentSecurityConfig,
        identity_provider: DeploymentIdentityProvider,
        cell_registry: CellRegistry,
        opa_client: DeploymentOPAClient,
        step_up_verifier: DeploymentJWTStepUpAssertionVerifier,
        principal_grants: DeploymentPrincipalGrantResolver,
        human_decision_custody: DeploymentHumanDecisionCustody,
        epoch_deployment: EpochDeployment,
        acquisition_authority: DeploymentAcquisitionAuthority,
    ) -> None:
        raise TypeError(
            "RuntimeDeploymentSecurity is factory-only; use build_deployment_security(config)"
        )

    def __post_init__(self) -> None:
        if type(self.config) is not DeploymentSecurityConfig:
            raise TypeError("config must be a DeploymentSecurityConfig")
        if type(self.identity_provider) is not DeploymentIdentityProvider:
            raise TypeError("identity_provider must come from deployment configuration")
        if type(self.cell_registry) is not CellRegistry:
            raise TypeError("cell_registry must come from deployment configuration")
        if type(self.opa_client) is not DeploymentOPAClient:
            raise TypeError("opa_client must come from deployment configuration")
        if type(self.step_up_verifier) is not DeploymentJWTStepUpAssertionVerifier:
            raise TypeError("step_up_verifier must come from deployment configuration")
        if type(self.principal_grants) is not DeploymentPrincipalGrantResolver:
            raise TypeError("principal_grants must come from deployment configuration")
        if type(self.human_decision_custody) is not DeploymentHumanDecisionCustody:
            raise TypeError("human_decision_custody must come from deployment configuration")
        self.human_decision_custody.__post_init__()
        if type(self.epoch_deployment) is not EpochDeployment:
            raise TypeError("epoch_deployment must come from deployment configuration")
        self.epoch_deployment.attestation_state()
        if type(self.acquisition_authority) is not DeploymentAcquisitionAuthority:
            raise TypeError("acquisition_authority must come from deployment configuration")
        self.acquisition_authority.attestation_state()


_CANONICAL_DEPLOYMENT_BEHAVIOR_ORIGINS: tuple[object, ...] = (
    _DeploymentJWKSClient.get_signing_key_from_jwt,
    _DeploymentNoDecisionCache.get,
    _DeploymentNoDecisionCache.set,
    DeploymentIdentityProvider.extract_user_claims,
    DeploymentIdentityProvider._validated_jwt_key_id,
    DeploymentIdentityProvider._get_jwks_client,
    CellRegistry.resolve,
    CellRegistry.resolve_cell,
    CellRegistry.to_json,
    DeploymentOPAClient.check,
    DeploymentOPAClient._query_opa,
    DeploymentJWTStepUpAssertionVerifier.verify,
    DeploymentJWTStepUpAssertionVerifier._validated_header,
    DeploymentPrincipalGrantResolver.permissions_for_principal,
    DeploymentPrincipalGrantResolver.resolve_claim_permissions,
    artifacts.Ed25519Signer.build_statement,
    artifacts.Ed25519Signer.sign,
    artifacts.Ed25519Verifier.verify,
    EpochDeployment.resolve_admitted_signing_profile,
    EpochDeployment.verify_transition_signature,
    EpochDeployment.resolve_exact_signed_transition,
    EpochDeployment.attestation_state,
    DeploymentAcquisitionAuthority.attestation_state,
)


@dataclass(frozen=True, slots=True)
class _DeploymentSecurityAttestation:
    """Module-owned proof binding a factory instance to its exact composition."""

    config: DeploymentSecurityConfig
    config_fingerprint: str
    authority_state_fingerprint: str
    components: tuple[
        DeploymentIdentityProvider,
        CellRegistry,
        DeploymentOPAClient,
        DeploymentJWTStepUpAssertionVerifier,
        DeploymentPrincipalGrantResolver,
        DeploymentHumanDecisionCustody,
        EpochDeployment,
        DeploymentAcquisitionAuthority,
    ]


def _deployment_config_fingerprint(config: DeploymentSecurityConfig) -> str:
    serialized = json.dumps(
        config.model_dump(mode="json"),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return sha256(serialized.encode("utf-8")).hexdigest()


def _deployment_components(
    runtime: RuntimeDeploymentSecurity,
) -> tuple[
    DeploymentIdentityProvider,
    CellRegistry,
    DeploymentOPAClient,
    DeploymentJWTStepUpAssertionVerifier,
    DeploymentPrincipalGrantResolver,
    DeploymentHumanDecisionCustody,
    EpochDeployment,
    DeploymentAcquisitionAuthority,
]:
    return (
        runtime.identity_provider,
        runtime.cell_registry,
        runtime.opa_client,
        runtime.step_up_verifier,
        runtime.principal_grants,
        runtime.human_decision_custody,
        runtime.epoch_deployment,
        runtime.acquisition_authority,
    )


def _instance_callable_state(value: object) -> tuple[tuple[str, int], ...]:
    try:
        namespace = vars(value)
    except TypeError:
        return ()
    return tuple(
        sorted((name, id(member)) for name, member in namespace.items() if callable(member))
    )


def _deployment_grant_state(
    resolver: DeploymentPrincipalGrantResolver,
) -> dict[str, object]:
    permissions_by_identity = getattr(resolver, "_permissions_by_identity", None)
    managed_subjects = getattr(resolver, "_managed_subjects", None)
    if type(permissions_by_identity) is not MappingProxyType:
        raise TypeError("deployment principal grant mapping is not immutable")
    if type(managed_subjects) is not frozenset or any(
        not isinstance(subject, str) or not subject for subject in managed_subjects
    ):
        raise TypeError("deployment principal managed-subject state is invalid")
    grants: list[tuple[tuple[str, str, str, str, str], tuple[str, ...]]] = []
    for identity_key, permissions in permissions_by_identity.items():
        if (
            not isinstance(identity_key, tuple)
            or len(identity_key) != 5
            or any(not isinstance(value, str) or not value for value in identity_key)
            or type(permissions) is not frozenset
            or any(not isinstance(permission, RuntimePermission) for permission in permissions)
        ):
            raise TypeError("deployment principal grant state is invalid")
        grants.append(
            (
                identity_key,
                tuple(sorted(permission.value for permission in permissions)),
            )
        )
    grants.sort()
    return {
        "grants": [
            {"identity": list(identity_key), "permissions": list(permissions)}
            for identity_key, permissions in grants
        ],
        "managed_subjects": sorted(managed_subjects),
        "instance_callables": _instance_callable_state(resolver),
    }


def _deployment_human_decision_custody_state(
    custody: DeploymentHumanDecisionCustody,
) -> dict[str, object]:
    if type(custody) is not DeploymentHumanDecisionCustody:
        raise TypeError("deployment human-decision custody identity changed")
    custody.__post_init__()
    if not custody.available:
        return {
            "available": False,
            "unavailability_code": custody.unavailability_code,
            "instance_callables": _instance_callable_state(custody),
        }
    signer = custody.signer
    verifier = custody.verifier
    trust_policy = custody.trust_policy
    provenance = custody.provenance
    if (
        type(signer) is not artifacts.Ed25519Signer
        or type(verifier) is not artifacts.Ed25519Verifier
        or type(trust_policy) is not HumanDecisionTrustPolicy
        or type(provenance) is not VerifierProvenance
    ):
        raise TypeError("deployment human-decision custody state is incomplete")
    trusted_keys = getattr(verifier, "_trusted_keys", None)
    identity_bindings = getattr(verifier, "_identity_bindings", None)
    revoked_key_ids = getattr(verifier, "_revoked_key_ids", None)
    if (
        type(trusted_keys) is not dict
        or type(identity_bindings) is not dict
        or type(revoked_key_ids) is not set
        or getattr(verifier, "_strict_identity", None) is not True
    ):
        raise TypeError("deployment human-decision verifier state is invalid")
    key_fingerprints: list[tuple[str, str]] = []
    for key_id, public_key in trusted_keys.items():
        public_bytes = public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
        public_digest = sha256(public_bytes).hexdigest()
        if key_id != f"sha256:{public_digest}":
            raise TypeError("human-decision verifier key id is not content-bound")
        key_fingerprints.append((key_id, public_digest))
    key_fingerprints.sort()
    if (
        signer.key_id not in trusted_keys
        or identity_bindings.get(signer.key_id) != custody.signer_identity
        or signer.key_id in revoked_key_ids
    ):
        raise TypeError("human-decision custody signer trust binding changed")
    return {
        "available": True,
        "signer_identity_object": id(signer),
        "verifier_identity_object": id(verifier),
        "trust_policy_identity_object": id(trust_policy),
        "signer_identity": custody.signer_identity,
        "signer_key_id": signer.key_id,
        "verifier_epoch": custody.verifier_epoch,
        "trust_policy": trust_policy.model_dump(mode="json"),
        "provenance": provenance.model_dump(mode="json"),
        "trusted_key_fingerprints": key_fingerprints,
        "identity_bindings": sorted(identity_bindings.items()),
        "revoked_key_ids": sorted(revoked_key_ids),
        "custody_instance_callables": _instance_callable_state(custody),
        "signer_instance_callables": _instance_callable_state(signer),
        "verifier_instance_callables": _instance_callable_state(verifier),
    }


def _deployment_cell_registry_fingerprint(registry: CellRegistry) -> str:
    snapshot = CellRegistry.to_json(registry)
    serialized = json.dumps(
        snapshot,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return sha256(serialized.encode("utf-8")).hexdigest()


def _deployment_jwks_client_state(value: object) -> dict[str, object]:
    if type(value) is not _DeploymentJWKSClient:
        raise TypeError("deployment JWKS client identity changed")
    client = getattr(value, "_client", None)
    get_signing_key = getattr(type(client), "get_signing_key_from_jwt", None)
    if client is None or not callable(get_signing_key):
        raise TypeError("deployment JWKS verifier client is invalid")
    return {
        "wrapper_identity": id(value),
        "jwks_uri": getattr(value, "_jwks_uri", None),
        "lifespan_seconds": getattr(value, "_lifespan_seconds", None),
        "client_identity": id(client),
        "client_type": f"{type(client).__module__}.{type(client).__qualname__}",
        "client_get_signing_key_origin": id(get_signing_key),
        "client_instance_callables": _instance_callable_state(client),
    }


def _deployment_identity_owner_state(identity: DeploymentIdentityProvider) -> dict[str, object]:
    if type(identity) is not DeploymentIdentityProvider:
        raise TypeError("deployment identity exact provider changed")
    identity_jwks_cache = getattr(identity, "_jwks_cache", None)
    if type(identity_jwks_cache) is not dict or identity_jwks_cache:
        raise TypeError("deployment identity inherited JWKS cache must remain empty")
    if type(identity._additional_issuers) is not MappingProxyType:
        raise TypeError("deployment identity additional issuer map changed")
    if any(
        type(child) is not DeploymentIdentityProvider
        or child._issuer != issuer
        or child._additional_issuers
        for issuer, child in identity._additional_issuers.items()
    ):
        raise TypeError("deployment identity issuer binding changed")
    return {
        "object_identity": id(identity),
        "issuer": getattr(identity, "_issuer", None),
        "jwks_uri": getattr(identity, "_jwks_uri", None),
        "audience": getattr(identity, "_audience", None),
        "client_id": getattr(identity, "_client_id", None),
        "spiffe_socket": getattr(identity, "_spiffe_socket", None),
        "trust_domain": getattr(identity, "_trust_domain", None),
        "allowed_cells": sorted(getattr(identity, "_allowed_cells", None) or ()),
        "required_mfa_roles": sorted(
            role.value for role in getattr(identity, "_required_mfa_roles", ())
        ),
        "allowed_key_ids": sorted(getattr(identity, "_allowed_jwt_kids", ())),
        "revoked_key_ids": sorted(getattr(identity, "_revoked_jwt_kids", ())),
        "jwks_cache_ttl_seconds": getattr(
            identity,
            "_jwks_cache_ttl_seconds",
            None,
        ),
        "inherited_jwks_cache_expires": getattr(
            identity,
            "_jwks_cache_expires",
            None,
        ),
        "pinned_jwks_client": _deployment_jwks_client_state(
            getattr(identity, "_deployment_jwks_client", None)
        ),
        "deployment_algorithms": sorted(getattr(identity, "_deployment_algorithms", ())),
        "deployment_audience": getattr(identity, "_deployment_audience", None),
        "deployment_provenance": identity.deployment_provenance.model_dump(mode="json"),
        "instance_callables": _instance_callable_state(identity),
        "additional_issuers": {
            issuer: _deployment_identity_owner_state(child)
            for issuer, child in identity._additional_issuers.items()
        },
    }


def _deployment_authority_state_fingerprint(
    runtime: RuntimeDeploymentSecurity,
) -> str:
    """Hash immutable authority state while exempting operational caches.

    Verified key material inside the pinned PyJWT clients and metrics may rotate
    during normal operation. The client identities, configured trust roots,
    exact class behavior, instance overrides, grant/cell state, and cache-free
    OPA transport remain attested, so refresh cannot re-compose authority.
    """
    opa = runtime.opa_client
    step_up = runtime.step_up_verifier
    opa_cache = getattr(opa, "_cache", None)
    if type(opa_cache) is not _DeploymentNoDecisionCache:
        raise TypeError("deployment OPA decision cache identity changed")
    if getattr(opa, "_session", None) is not None:
        raise TypeError("deployment OPA must not retain a mutable client session")
    payload: dict[str, object] = {
        "identity": _deployment_identity_owner_state(runtime.identity_provider),
        "opa": {
            "url": getattr(opa, "_opa_url", None),
            "policy_path": getattr(opa, "_policy_path", None),
            "cache_max_size": getattr(opa, "_cache_max_size", None),
            "cache_ttl": getattr(opa, "_cache_ttl", None),
            "timeout": getattr(opa, "_timeout", None),
            "decision_cache_identity": id(opa_cache),
            "instance_callables": _instance_callable_state(opa),
        },
        "cell_registry": {
            "fingerprint": _deployment_cell_registry_fingerprint(runtime.cell_registry),
            "instance_callables": _instance_callable_state(runtime.cell_registry),
        },
        "step_up": {
            "issuer": getattr(step_up, "_issuer", None),
            "audience": getattr(step_up, "_audience", None),
            "algorithms": list(getattr(step_up, "_algorithms", ())),
            "maximum_age_seconds": getattr(step_up, "_maximum_age_seconds", None),
            "clock_skew_seconds": getattr(step_up, "_clock_skew_seconds", None),
            "verification_key_is_none": getattr(step_up, "_verification_key", None) is None,
            "jwks_uri": getattr(step_up, "_jwks_uri", None),
            "pinned_jwks_client": _deployment_jwks_client_state(
                getattr(step_up, "_jwks_client", None)
            ),
            "allowed_key_ids": sorted(getattr(step_up, "_allowed_key_ids", ())),
            "revoked_key_ids": sorted(getattr(step_up, "_revoked_key_ids", ())),
            "deployment_provenance": step_up.deployment_provenance.model_dump(mode="json"),
            "clock_identity": id(getattr(step_up, "_clock", None)),
            "instance_callables": _instance_callable_state(step_up),
        },
        "principal_grants": _deployment_grant_state(runtime.principal_grants),
        "human_decision_custody": _deployment_human_decision_custody_state(
            runtime.human_decision_custody
        ),
        "epoch_deployment": runtime.epoch_deployment.attestation_state(),
        "acquisition_authority": runtime.acquisition_authority.attestation_state(),
    }
    serialized = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return sha256(serialized.encode("utf-8")).hexdigest()


def _validate_deployment_security_attestation(
    value: object,
    *,
    attestation: _DeploymentSecurityAttestation,
) -> None:
    if type(value) is not RuntimeDeploymentSecurity:
        raise TypeError("deployment security factory type changed")
    runtime = value
    RuntimeDeploymentSecurity.__post_init__(runtime)
    config_fingerprint = _deployment_config_fingerprint(runtime.config)
    components = _deployment_components(runtime)
    authority_state_fingerprint = _deployment_authority_state_fingerprint(runtime)
    # Keep executable method references local to the attestation comparison.
    behavior_origins = (
        _DeploymentJWKSClient.get_signing_key_from_jwt,
        _DeploymentNoDecisionCache.get,
        _DeploymentNoDecisionCache.set,
        type(runtime.identity_provider).extract_user_claims,
        type(runtime.identity_provider)._validated_jwt_key_id,
        type(runtime.identity_provider)._get_jwks_client,
        type(runtime.cell_registry).resolve,
        type(runtime.cell_registry).resolve_cell,
        type(runtime.cell_registry).to_json,
        type(runtime.opa_client).check,
        type(runtime.opa_client)._query_opa,
        type(runtime.step_up_verifier).verify,
        type(runtime.step_up_verifier)._validated_header,
        type(runtime.principal_grants).permissions_for_principal,
        type(runtime.principal_grants).resolve_claim_permissions,
        artifacts.Ed25519Signer.build_statement,
        artifacts.Ed25519Signer.sign,
        artifacts.Ed25519Verifier.verify,
        EpochDeployment.resolve_admitted_signing_profile,
        EpochDeployment.verify_transition_signature,
        EpochDeployment.resolve_exact_signed_transition,
        EpochDeployment.attestation_state,
        DeploymentAcquisitionAuthority.attestation_state,
    )
    if (
        runtime.config is not attestation.config
        or not compare_digest(config_fingerprint, attestation.config_fingerprint)
        or not compare_digest(
            authority_state_fingerprint,
            attestation.authority_state_fingerprint,
        )
        or behavior_origins != _CANONICAL_DEPLOYMENT_BEHAVIOR_ORIGINS
        or any(
            component is not attested_component
            for component, attested_component in zip(
                components,
                attestation.components,
                strict=True,
            )
        )
    ):
        raise TypeError("deployment security factory attestation is invalid")


def require_factory_produced_deployment_security(
    value: object,
) -> RuntimeDeploymentSecurity:
    """Return an intact factory-produced bundle or fail closed.

    Exact outer type is insufficient in Python because ``object.__new__`` and
    ``object.__setattr__`` can bypass a frozen dataclass constructor. The private
    weak registry proves that the factory created this identity and that neither
    its configuration nor any authority-bearing collaborator was replaced.
    """
    if type(value) is not RuntimeDeploymentSecurity:
        raise TypeError(
            "deployment security must be a factory-attested RuntimeDeploymentSecurity bundle"
        )
    try:
        require_registered_deployment_security(value)
    except DeploymentSecurityAttestationError as exc:
        raise TypeError("deployment security factory attestation is invalid") from exc
    return value


def require_production_approval_resolver_issuer(
    value: object,
    *,
    custody: object,
    verifier_epoch: str,
) -> RuntimeDeploymentSecurity:
    """Bind resolver issuance to the exact registered custody and verifier epoch."""

    runtime = require_factory_produced_deployment_security(value)
    require_registered_deployment_component(
        runtime,
        component_name="human_decision_custody",
        candidate=custody,
    )
    if (
        runtime.human_decision_custody is not custody
        or runtime.human_decision_custody.verifier_epoch != verifier_epoch
    ):
        raise TypeError("production approval resolver issuer epoch changed")
    return runtime


def require_installed_deployment_security(
    subject: object,
) -> RuntimeDeploymentSecurity | None:
    """Validate the installed deployment bundle and narrow its registered type."""
    runtime = _require_installed_deployment_security(subject)
    if runtime is None:
        return None
    if type(runtime) is not RuntimeDeploymentSecurity:
        raise DeploymentSecurityAttestationError("installed deployment security type changed")
    return runtime


def build_deployment_security(
    config: DeploymentSecurityConfig,
    *,
    native_epoch_policy_verifier: contracts.chronology.PredicatePolicyOwnerProvenanceVerifier
    | None = None,
    epoch_certificate_issuance_input_resolver: EpochCertificateIssuanceInputResolver | None = None,
    epoch_perturbation_adjudication_provider: EpochPerturbationAdjudicationProvider | None = None,
    epoch_owner_disposition_evidence_reader: EpochOwnerDispositionEvidenceReader | None = None,
) -> RuntimeDeploymentSecurity:
    """Build the genuine runtime collaborators from one validated deployment contract."""
    if type(config) is not DeploymentSecurityConfig:
        raise TypeError("config must be a DeploymentSecurityConfig")
    registry = CellRegistry()
    registry_path = config.cell_registry_path.expanduser()
    if not registry_path.is_file():
        raise ValueError(f"cell registry path is unavailable: {registry_path}")
    registry.load_from_json(registry_path)
    for grant in config.service_principals:
        try:
            resolution = registry.resolve(grant.tenant_id)
        except (KeyError, TenantNotFoundError, ValueError) as exc:
            raise ValueError(
                f"service principal tenant is absent from the cell registry: {grant.tenant_id}"
            ) from exc
        if resolution.cell_id != grant.cell_id:
            raise ValueError("service principal cell does not match the deployment registry")
    identity = config.identity_verifier
    identity_provider = DeploymentIdentityProvider(
        identity, additional=config.additional_identity_verifiers
    )
    opa_client = DeploymentOPAClient(config.opa)
    runtime = object.__new__(RuntimeDeploymentSecurity)
    object.__setattr__(runtime, "config", config)
    object.__setattr__(runtime, "identity_provider", identity_provider)
    object.__setattr__(runtime, "cell_registry", registry)
    object.__setattr__(runtime, "opa_client", opa_client)
    object.__setattr__(
        runtime,
        "step_up_verifier",
        DeploymentJWTStepUpAssertionVerifier(config.step_up_verifier),
    )
    object.__setattr__(
        runtime,
        "principal_grants",
        DeploymentPrincipalGrantResolver(
            (grant.identity_key, grant.permissions) for grant in config.service_principals
        ),
    )
    object.__setattr__(
        runtime,
        "human_decision_custody",
        _build_human_decision_custody(config.human_decision_custody),
    )
    from polisyos.runtime.quality.semantic_epoch_qualification import (
        build_semantic_epoch_native_deployment,
    )

    epoch_owner = (
        build_semantic_epoch_native_deployment(
            config.epoch_deployment,
            epoch_certificate_issuance_input_resolver=epoch_certificate_issuance_input_resolver,
            epoch_perturbation_adjudication_provider=epoch_perturbation_adjudication_provider,
            epoch_owner_disposition_evidence_reader=epoch_owner_disposition_evidence_reader,
        )
        if native_epoch_policy_verifier is None
        else build_epoch_deployment(
            config.epoch_deployment,
            native_policy_verifier=native_epoch_policy_verifier,
            epoch_certificate_issuance_input_resolver=epoch_certificate_issuance_input_resolver,
            epoch_perturbation_adjudication_provider=epoch_perturbation_adjudication_provider,
            epoch_owner_disposition_evidence_reader=epoch_owner_disposition_evidence_reader,
        )
    )
    object.__setattr__(runtime, "epoch_deployment", epoch_owner)
    object.__setattr__(
        runtime,
        "acquisition_authority",
        build_acquisition_authority(config.acquisition_authority),
    )
    runtime.__post_init__()
    attestation = _DeploymentSecurityAttestation(
        config=config,
        config_fingerprint=_deployment_config_fingerprint(config),
        authority_state_fingerprint=_deployment_authority_state_fingerprint(runtime),
        components=_deployment_components(runtime),
    )
    register_deployment_security_attestation(
        runtime,
        validator=partial(
            _validate_deployment_security_attestation,
            attestation=attestation,
        ),
        components={
            "identity_provider": runtime.identity_provider,
            "cell_registry": runtime.cell_registry,
            "opa_client": runtime.opa_client,
            "step_up_verifier": runtime.step_up_verifier,
            "principal_grants": runtime.principal_grants,
            "human_decision_custody": runtime.human_decision_custody,
            "epoch_deployment": runtime.epoch_deployment,
            "acquisition_authority": runtime.acquisition_authority,
        },
    )
    return require_factory_produced_deployment_security(runtime)


def is_deployment_step_up_verifier(value: object) -> bool:
    """Return whether ``value`` is the exact deployment-produced verifier type."""
    return type(value) is DeploymentJWTStepUpAssertionVerifier


def verify_exact_deployment_principal_token(
    runtime: RuntimeDeploymentSecurity,
    bearer_token: str,
    *,
    required_permissions: frozenset[RuntimePermission],
) -> UserIdentityClaims:
    """Verify one bearer and require its exact deployment-managed action set.

    This preflight is intentionally stricter than normal route authorization:
    an operations probe is a narrowly provisioned witness, so an unmanaged role
    fallback or a managed principal with additional authority must not produce a
    passing probe.
    """
    runtime = require_factory_produced_deployment_security(runtime)
    if (
        not isinstance(bearer_token, str)
        or not bearer_token.strip()
        or bearer_token != bearer_token.strip()
        or any(character in bearer_token for character in "\r\n")
    ):
        raise RuntimeError("probe bearer token is unavailable or malformed")
    if not required_permissions or any(
        not isinstance(permission, RuntimePermission) for permission in required_permissions
    ):
        raise TypeError("required_permissions must be canonical RuntimePermission values")
    try:
        claims = runtime.identity_provider.extract_user_claims(bearer_token)
    except TokenValidationError as exc:
        raise RuntimeError("probe bearer failed deployment identity verification") from exc
    runtime = require_factory_produced_deployment_security(runtime)
    granted_permissions = runtime.principal_grants.permissions_for_principal(
        issuer=claims.iss,
        audience=claims.aud,
        subject=claims.sub,
        tenant_id=claims.tenant_id,
        cell_id=claims.cell_id,
    )
    if granted_permissions != required_permissions:
        raise RuntimeError(
            "probe bearer does not resolve to the exact deployment service-principal grant"
        )
    return claims


__all__ = [
    "CANONICAL_ROLE_AUTHORIZATION_SOURCE",
    "DEPLOYMENT_SERVICE_AUTHORIZATION_SOURCE",
    "DeploymentHumanDecisionCustody",
    "DeploymentIdentityProvider",
    "DeploymentJWTStepUpAssertionVerifier",
    "DeploymentOPAClient",
    "DeploymentSecurityAttestationError",
    "DeploymentSecurityConfig",
    "HumanDecisionCustodyConfig",
    "HumanDecisionTrustedProducerConfig",
    "IdentityVerifierConfig",
    "OPADeploymentConfig",
    "RuntimeDeploymentSecurity",
    "ServicePrincipalGrant",
    "StepUpVerifierConfig",
    "VerifierProvenance",
    "build_deployment_security",
    "is_deployment_step_up_verifier",
    "require_attested_deployment_component",
    "require_factory_produced_deployment_security",
    "require_installed_deployment_security",
    "require_production_approval_resolver_issuer",
    "verify_exact_deployment_principal_token",
]
