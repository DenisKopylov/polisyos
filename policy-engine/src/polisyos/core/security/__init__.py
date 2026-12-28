"""Lazy facade for tenant routing, quota, audit, identity, authz, TEE, and SBOM APIs."""

from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

_EXPORTS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "verify_signed_evidence": (
            "polisyos.core.security.chronology_anchor",
            "verify_signed_evidence",
        ),
        "verify_acceptance_appointment": (
            "polisyos.core.security.chronology_anchor",
            "verify_acceptance_appointment",
        ),
        "verify_holder_appointment": (
            "polisyos.core.security.chronology_anchor",
            "verify_holder_appointment",
        ),
        "C3_CANONICAL_CODECS": (
            "polisyos.core.security.chronology_anchor",
            "C3_CANONICAL_CODECS",
        ),
        "ExactAnchorAcceptanceReceiptVerifier": (
            "polisyos.core.security.chronology_anchor",
            "ExactAnchorAcceptanceReceiptVerifier",
        ),
        "ExactAnchorHolderReceiptVerifier": (
            "polisyos.core.security.chronology_anchor",
            "ExactAnchorHolderReceiptVerifier",
        ),
        "InMemoryAnchorReadbackChallengeRepository": (
            "polisyos.core.security.chronology_anchor",
            "InMemoryAnchorReadbackChallengeRepository",
        ),
        "build_retention_package": (
            "polisyos.core.security.chronology_anchor",
            "build_retention_package",
        ),
        "canonical_statement_bytes": (
            "polisyos.core.security.chronology_anchor",
            "canonical_statement_bytes",
        ),
        "parse_canonical_statement": (
            "polisyos.core.security.chronology_anchor",
            "parse_canonical_statement",
        ),
        "raw_content_hash": (
            "polisyos.core.security.chronology_anchor",
            "raw_content_hash",
        ),
        "semantic_content_hash": (
            "polisyos.core.security.chronology_anchor",
            "semantic_content_hash",
        ),
        "FileAnchorAcceptanceLineageRepository": (
            "polisyos.core.security.anchor_lineage",
            "FileAnchorAcceptanceLineageRepository",
        ),
        "FullPrefixVerifier": (
            "polisyos.core.security.full_prefix",
            "FullPrefixVerifier",
        ),
        "build_full_prefix_bundle": (
            "polisyos.core.security.full_prefix",
            "build_full_prefix_bundle",
        ),
        "CellAssignment": ("polisyos.core.security.cell", "CellAssignment"),
        "CellResolution": ("polisyos.core.security.registry", "CellResolution"),
        "CellSpec": ("polisyos.core.security.cell", "CellSpec"),
        "CellTier": ("polisyos.core.security.cell", "CellTier"),
        "IsolationLevel": ("polisyos.core.security.cell", "IsolationLevel"),
        "TenantSpec": ("polisyos.core.security.cell", "TenantSpec"),
        "AuditActor": ("polisyos.core.security.audit_models", "AuditActor"),
        "AuditCorrelation": ("polisyos.core.security.audit_models", "AuditCorrelation"),
        "AuditEventType": ("polisyos.core.security.audit_models", "AuditEventType"),
        "AuditResource": ("polisyos.core.security.audit_models", "AuditResource"),
        "ChainedLogEntry": ("polisyos.core.security.audit_models", "ChainedLogEntry"),
        "AuditLog": ("polisyos.core.security.audit_protocol", "AuditLog"),
        "ChainedAuditSink": ("polisyos.core.security.audit_sink", "ChainedAuditSink"),
        "LocalJsonlBackend": ("polisyos.core.security.audit_sink", "LocalJsonlBackend"),
        "HotTierBackend": ("polisyos.core.security.audit_sink", "HotTierBackend"),
        "ColdTierBackend": ("polisyos.core.security.audit_sink", "ColdTierBackend"),
        "ChainVerificationResult": (
            "polisyos.core.security.audit_verifier",
            "ChainVerificationResult",
        ),
        "ChainVerifier": ("polisyos.core.security.audit_verifier", "ChainVerifier"),
        "build_default_audit_backends_from_env": (
            "polisyos.core.security.audit_sink",
            "build_default_audit_backends_from_env",
        ),
        "AccessScope": ("polisyos.core.security.access_scope", "AccessScope"),
        "PolicyOSRole": ("polisyos.core.security.identity", "PolicyOSRole"),
        "PIIAccessLevel": ("polisyos.core.security.identity", "PIIAccessLevel"),
        "UserIdentityClaims": ("polisyos.core.security.identity", "UserIdentityClaims"),
        "ServiceIdentity": ("polisyos.core.security.identity", "ServiceIdentity"),
        "ServiceIdentityInfo": ("polisyos.core.security.identity", "ServiceIdentityInfo"),
        "SPIFFEIdentityProvider": (
            "polisyos.core.security.identity",
            "SPIFFEIdentityProvider",
        ),
        "DelegationContextClaims": (
            "polisyos.core.security.delegation",
            "DelegationContextClaims",
        ),
        "DelegationTokenManager": (
            "polisyos.core.security.delegation",
            "DelegationTokenManager",
        ),
        "AuthzDecision": ("polisyos.core.security.authz", "AuthzDecision"),
        "AuthzInput": ("polisyos.core.security.authz", "AuthzInput"),
        "AuthzResult": ("polisyos.core.security.authz", "AuthzResult"),
        "OPAClient": ("polisyos.core.security.authz", "OPAClient"),
        "DatabaseBackend": ("polisyos.core.security.db_backend", "DatabaseBackend"),
        "PostgresBackend": ("polisyos.core.security.db_backend", "PostgresBackend"),
        "DuckDBLegacyBackend": ("polisyos.core.security.db_backend", "DuckDBLegacyBackend"),
        "validate_tenant_id": ("polisyos.core.security.db_backend", "validate_tenant_id"),
        "TenantIsolationError": (
            "polisyos.core.security.exceptions",
            "TenantIsolationError",
        ),
        "CrossTenantAccessError": (
            "polisyos.core.security.exceptions",
            "CrossTenantAccessError",
        ),
        "TenantNotFoundError": ("polisyos.core.security.exceptions", "TenantNotFoundError"),
        "CellCapacityError": ("polisyos.core.security.exceptions", "CellCapacityError"),
        "TenantContextNotSetError": (
            "polisyos.core.security.exceptions",
            "TenantContextNotSetError",
        ),
        "IdentityError": ("polisyos.core.security.exceptions", "IdentityError"),
        "IdentityNotAvailableError": (
            "polisyos.core.security.exceptions",
            "IdentityNotAvailableError",
        ),
        "IdentityVerificationError": (
            "polisyos.core.security.exceptions",
            "IdentityVerificationError",
        ),
        "TokenValidationError": (
            "polisyos.core.security.exceptions",
            "TokenValidationError",
        ),
        "MFARequiredError": ("polisyos.core.security.exceptions", "MFARequiredError"),
        "DelegationError": ("polisyos.core.security.exceptions", "DelegationError"),
        "DelegationVerificationError": (
            "polisyos.core.security.exceptions",
            "DelegationVerificationError",
        ),
        "AuthorizationError": (
            "polisyos.core.security.exceptions",
            "AuthorizationError",
        ),
        "AuthorizationDeniedError": (
            "polisyos.core.security.exceptions",
            "AuthorizationDeniedError",
        ),
        "MissingTenantHeaderError": (
            "polisyos.core.security.router",
            "MissingTenantHeaderError",
        ),
        "TenantRoutingError": ("polisyos.core.security.router", "TenantRoutingError"),
        "CellRegistry": ("polisyos.core.security.registry", "CellRegistry"),
        "NamespacedArtifactStore": (
            "polisyos.core.security.namespace",
            "NamespacedArtifactStore",
        ),
        "SECURITY_ASSURANCE_REPORT_REF_KEY": (
            "polisyos.core.security.quality_gates",
            "SECURITY_ASSURANCE_REPORT_REF_KEY",
        ),
        "SECURITY_REPORT_FILE": (
            "polisyos.core.security.quality_gates",
            "SECURITY_REPORT_FILE",
        ),
        "build_security_assurance_report": (
            "polisyos.core.security.quality_gates",
            "build_security_assurance_report",
        ),
        "SECURITY_ASSURANCE_ARTIFACT_KIND": (
            "polisyos.core.security.quality_gates",
            "SECURITY_ASSURANCE_ARTIFACT_KIND",
        ),
        "SECURITY_ASSURANCE_ARTIFACT_MEDIA_TYPE": (
            "polisyos.core.security.quality_gates",
            "SECURITY_ASSURANCE_ARTIFACT_MEDIA_TYPE",
        ),
        "SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME": (
            "polisyos.core.security.quality_gates",
            "SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME",
        ),
        "SECURITY_ASSURANCE_ARTIFACT_SCHEMA_VERSION": (
            "polisyos.core.security.quality_gates",
            "SECURITY_ASSURANCE_ARTIFACT_SCHEMA_VERSION",
        ),
        "security_gates_from_report": (
            "polisyos.core.security.quality_gates",
            "security_gates_from_report",
        ),
        "QuotaAccountingError": (
            "polisyos.core.security.quota_enforcer",
            "QuotaAccountingError",
        ),
        "QuotaEnforcer": (
            "polisyos.core.security.quota_enforcer",
            "QuotaEnforcer",
        ),
        "QuotaExceededError": (
            "polisyos.core.security.quota_enforcer",
            "QuotaExceededError",
        ),
        "TenantQuotaRegistry": (
            "polisyos.core.security.quota_registry",
            "TenantQuotaRegistry",
        ),
        "TenantQuotaLimits": (
            "polisyos.core.security.tenant_quota",
            "TenantQuotaLimits",
        ),
        "TenantContext": ("polisyos.core.security.tenant_context", "TenantContext"),
        "action_commit_bound": ("polisyos.core.security.tenant_context", "action_commit_bound"),
        "assert_not_owner_delivery_reentry": (
            "polisyos.core.security.tenant_context",
            "assert_not_owner_delivery_reentry",
        ),
        "bind_action_commit": ("polisyos.core.security.tenant_context", "bind_action_commit"),
        "bind_owner_delivery": ("polisyos.core.security.tenant_context", "bind_owner_delivery"),
        "hold_action_commit": ("polisyos.core.security.tenant_context", "hold_action_commit"),
        "clear_tenant_context": (
            "polisyos.core.security.tenant_context",
            "clear_tenant_context",
        ),
        "tenant_scope": ("polisyos.core.security.tenant_context", "tenant_scope"),
        "require_tenant_context": (
            "polisyos.core.security.tenant_context",
            "require_tenant_context",
        ),
        "get_current_tenant_id": (
            "polisyos.core.security.tenant_context",
            "get_current_tenant_id",
        ),
        "get_current_tenant_id_or_none": (
            "polisyos.core.security.tenant_context",
            "get_current_tenant_id_or_none",
        ),
        "get_current_cell_id": (
            "polisyos.core.security.tenant_context",
            "get_current_cell_id",
        ),
        "get_current_access_scope_or_none": (
            "polisyos.core.security.tenant_context",
            "get_current_access_scope_or_none",
        ),
        "set_current_access_scope": (
            "polisyos.core.security.tenant_context",
            "set_current_access_scope",
        ),
        "reset_current_access_scope": (
            "polisyos.core.security.tenant_context",
            "reset_current_access_scope",
        ),
        "TENANT_HEADER": ("polisyos.core.security.router", "TENANT_HEADER"),
        "RoutingResult": ("polisyos.core.security.router", "RoutingResult"),
        "resolve_routing": ("polisyos.core.security.router", "resolve_routing"),
        "SecuritySettings": ("polisyos.core.security.settings", "SecuritySettings"),
        "get_security_settings": (
            "polisyos.core.security.settings",
            "get_security_settings",
        ),
        "TEEPlatform": ("polisyos.core.security.tee", "TEEPlatform"),
        "AttestationStatus": ("polisyos.core.security.tee", "AttestationStatus"),
        "AttestationReport": ("polisyos.core.security.tee", "AttestationReport"),
        "AttestationPolicy": ("polisyos.core.security.tee", "AttestationPolicy"),
        "AttestationResult": ("polisyos.core.security.tee", "AttestationResult"),
        "SEVSNPVerifier": ("polisyos.core.security.tee", "SEVSNPVerifier"),
        "NoOpVerifier": ("polisyos.core.security.tee", "NoOpVerifier"),
        "TEEGatekeeper": ("polisyos.core.security.tee_middleware", "TEEGatekeeper"),
        "AttestationDeniedError": (
            "polisyos.core.security.tee_middleware",
            "AttestationDeniedError",
        ),
        "SBOMGenerator": ("polisyos.core.security.sbom", "SBOMGenerator"),
        "SBOMVerifier": ("polisyos.core.security.sbom", "SBOMVerifier"),
        "SBOMMetadata": ("polisyos.core.security.sbom", "SBOMMetadata"),
        "SBOMVerificationResult": (
            "polisyos.core.security.sbom",
            "SBOMVerificationResult",
        ),
        "InTotoStatement": (
            "polisyos.core.security.slsa.models",
            "InTotoStatement",
        ),
        "VulnerabilityRecord": ("polisyos.core.security.sbom", "VulnerabilityRecord"),
        "VulnerabilitySeverity": ("polisyos.core.security.sbom", "VulnerabilitySeverity"),
    }
)

if TYPE_CHECKING:
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.anchor_lineage import (
        FileAnchorAcceptanceLineageRepository,
    )
    from polisyos.core.security.audit_models import (
        AuditActor,
        AuditCorrelation,
        AuditEventType,
        AuditResource,
        ChainedLogEntry,
    )
    from polisyos.core.security.audit_protocol import AuditLog
    from polisyos.core.security.audit_sink import (
        ChainedAuditSink,
        ColdTierBackend,
        HotTierBackend,
        LocalJsonlBackend,
        build_default_audit_backends_from_env,
    )
    from polisyos.core.security.audit_verifier import (
        ChainVerificationResult,
        ChainVerifier,
    )
    from polisyos.core.security.authz import (
        AuthzDecision,
        AuthzInput,
        AuthzResult,
        OPAClient,
    )
    from polisyos.core.security.cell import (
        CellAssignment,
        CellSpec,
        CellTier,
        IsolationLevel,
        TenantSpec,
    )
    from polisyos.core.security.chronology_anchor import (
        C3_CANONICAL_CODECS,
        ExactAnchorAcceptanceReceiptVerifier,
        ExactAnchorHolderReceiptVerifier,
        InMemoryAnchorReadbackChallengeRepository,
        build_retention_package,
        canonical_statement_bytes,
        parse_canonical_statement,
        raw_content_hash,
        semantic_content_hash,
        verify_acceptance_appointment,
        verify_holder_appointment,
        verify_signed_evidence,
    )
    from polisyos.core.security.db_backend import (
        DatabaseBackend,
        DuckDBLegacyBackend,
        PostgresBackend,
        validate_tenant_id,
    )
    from polisyos.core.security.delegation import (
        DelegationContextClaims,
        DelegationTokenManager,
    )
    from polisyos.core.security.exceptions import (
        AuthorizationDeniedError,
        AuthorizationError,
        CellCapacityError,
        CrossTenantAccessError,
        DelegationError,
        DelegationVerificationError,
        IdentityError,
        IdentityNotAvailableError,
        IdentityVerificationError,
        MFARequiredError,
        TenantContextNotSetError,
        TenantIsolationError,
        TenantNotFoundError,
        TokenValidationError,
    )
    from polisyos.core.security.full_prefix import (
        FullPrefixVerifier,
        build_full_prefix_bundle,
    )
    from polisyos.core.security.identity import (
        PIIAccessLevel,
        PolicyOSRole,
        ServiceIdentity,
        ServiceIdentityInfo,
        SPIFFEIdentityProvider,
        UserIdentityClaims,
    )
    from polisyos.core.security.namespace import NamespacedArtifactStore
    from polisyos.core.security.quality_gates import (
        SECURITY_ASSURANCE_REPORT_REF_KEY,
        SECURITY_REPORT_FILE,
        build_security_assurance_report,
        security_gates_from_report,
    )
    from polisyos.core.security.quota_enforcer import (
        QuotaAccountingError,
        QuotaEnforcer,
        QuotaExceededError,
    )
    from polisyos.core.security.quota_registry import TenantQuotaRegistry
    from polisyos.core.security.registry import (
        CellRegistry,
        CellResolution,
    )
    from polisyos.core.security.router import (
        TENANT_HEADER,
        MissingTenantHeaderError,
        RoutingResult,
        TenantRoutingError,
        resolve_routing,
    )
    from polisyos.core.security.sbom import (
        SBOMGenerator,
        SBOMMetadata,
        SBOMVerificationResult,
        SBOMVerifier,
        VulnerabilityRecord,
        VulnerabilitySeverity,
    )
    from polisyos.core.security.settings import (
        SecuritySettings,
        get_security_settings,
    )
    from polisyos.core.security.slsa.models import InTotoStatement
    from polisyos.core.security.tee import (
        AttestationPolicy,
        AttestationReport,
        AttestationResult,
        AttestationStatus,
        NoOpVerifier,
        SEVSNPVerifier,
        TEEPlatform,
    )
    from polisyos.core.security.tee_middleware import (
        AttestationDeniedError,
        TEEGatekeeper,
    )
    from polisyos.core.security.tenant_context import (
        TenantContext,
        action_commit_bound,
        assert_not_owner_delivery_reentry,
        bind_action_commit,
        bind_owner_delivery,
        clear_tenant_context,
        get_current_access_scope_or_none,
        get_current_cell_id,
        get_current_tenant_id,
        get_current_tenant_id_or_none,
        hold_action_commit,
        require_tenant_context,
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )
    from polisyos.core.security.tenant_quota import TenantQuotaLimits

__all__ = [
    "C3_CANONICAL_CODECS",
    "SECURITY_ASSURANCE_REPORT_REF_KEY",
    "SECURITY_REPORT_FILE",
    "TENANT_HEADER",
    "AccessScope",
    "AttestationDeniedError",
    "AttestationPolicy",
    "AttestationReport",
    "AttestationResult",
    "AttestationStatus",
    "AuditActor",
    "AuditCorrelation",
    "AuditEventType",
    "AuditLog",
    "AuditResource",
    "AuthorizationDeniedError",
    "AuthorizationError",
    "AuthzDecision",
    "AuthzInput",
    "AuthzResult",
    "CellAssignment",
    "CellCapacityError",
    "CellRegistry",
    "CellResolution",
    "CellSpec",
    "CellTier",
    "ChainVerificationResult",
    "ChainVerifier",
    "ChainedAuditSink",
    "ChainedLogEntry",
    "ColdTierBackend",
    "CrossTenantAccessError",
    "DatabaseBackend",
    "DelegationContextClaims",
    "DelegationError",
    "DelegationTokenManager",
    "DelegationVerificationError",
    "DuckDBLegacyBackend",
    "ExactAnchorAcceptanceReceiptVerifier",
    "ExactAnchorHolderReceiptVerifier",
    "FileAnchorAcceptanceLineageRepository",
    "FullPrefixVerifier",
    "HotTierBackend",
    "IdentityError",
    "IdentityNotAvailableError",
    "IdentityVerificationError",
    "InMemoryAnchorReadbackChallengeRepository",
    "InTotoStatement",
    "IsolationLevel",
    "LocalJsonlBackend",
    "MFARequiredError",
    "MissingTenantHeaderError",
    "NamespacedArtifactStore",
    "NoOpVerifier",
    "OPAClient",
    "PIIAccessLevel",
    "PolicyOSRole",
    "PostgresBackend",
    "QuotaAccountingError",
    "QuotaEnforcer",
    "QuotaExceededError",
    "RoutingResult",
    "SBOMGenerator",
    "SBOMMetadata",
    "SBOMVerificationResult",
    "SBOMVerifier",
    "SEVSNPVerifier",
    "SPIFFEIdentityProvider",
    "SecuritySettings",
    "ServiceIdentity",
    "ServiceIdentityInfo",
    "TEEGatekeeper",
    "TEEPlatform",
    "TenantContext",
    "TenantContextNotSetError",
    "TenantIsolationError",
    "TenantNotFoundError",
    "TenantQuotaLimits",
    "TenantQuotaRegistry",
    "TenantRoutingError",
    "TenantSpec",
    "TokenValidationError",
    "UserIdentityClaims",
    "VulnerabilityRecord",
    "VulnerabilitySeverity",
    "action_commit_bound",
    "assert_not_owner_delivery_reentry",
    "bind_action_commit",
    "bind_owner_delivery",
    "build_default_audit_backends_from_env",
    "build_full_prefix_bundle",
    "build_retention_package",
    "build_security_assurance_report",
    "canonical_statement_bytes",
    "clear_tenant_context",
    "get_current_access_scope_or_none",
    "get_current_cell_id",
    "get_current_tenant_id",
    "get_current_tenant_id_or_none",
    "get_security_settings",
    "hold_action_commit",
    "parse_canonical_statement",
    "raw_content_hash",
    "require_tenant_context",
    "reset_current_access_scope",
    "resolve_routing",
    "security_gates_from_report",
    "semantic_content_hash",
    "set_current_access_scope",
    "tenant_scope",
    "validate_tenant_id",
    "verify_acceptance_appointment",
    "verify_holder_appointment",
    "verify_signed_evidence",
]


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        module = import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__.extend(
    [
        "SECURITY_ASSURANCE_ARTIFACT_KIND",
        "SECURITY_ASSURANCE_ARTIFACT_MEDIA_TYPE",
        "SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME",
        "SECURITY_ASSURANCE_ARTIFACT_SCHEMA_VERSION",
    ]
)

if TYPE_CHECKING:
    from polisyos.core.security.quality_gates import (
        SECURITY_ASSURANCE_ARTIFACT_KIND as SECURITY_ASSURANCE_ARTIFACT_KIND,
    )
    from polisyos.core.security.quality_gates import (
        SECURITY_ASSURANCE_ARTIFACT_MEDIA_TYPE as SECURITY_ASSURANCE_ARTIFACT_MEDIA_TYPE,
    )
    from polisyos.core.security.quality_gates import (
        SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME as SECURITY_ASSURANCE_ARTIFACT_SCHEMA_NAME,
    )
    from polisyos.core.security.quality_gates import (
        SECURITY_ASSURANCE_ARTIFACT_SCHEMA_VERSION as SECURITY_ASSURANCE_ARTIFACT_SCHEMA_VERSION,
    )
