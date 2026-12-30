"""Data Fabric Connectors - Protocol Foundation & Registry Architecture."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

import polisyos.fabric.connectors._registry_models as _connector_registry_models
import polisyos.fabric.connectors.live_transport as _live_transport

# IR-level contracts
# Protocol and core types
from polisyos.fabric.connectors._async_iterators import resolve_async_iterator
from polisyos.fabric.connectors.base import (
    AsyncFetchLease,
    BaseConnector,
    ConnectionConfig,
    ConnectionHandle,
    DatasetCapabilitySnapshot,
    FetchRequest,
    FetchResult,
    HealthStatus,
    SourceConnector,
    SourceConnectorInstance,
    SourceConnectorValue,
)

# Caching layer (Phase 2.7)
from polisyos.fabric.connectors.cache import (
    CachedFetchResult,
    CacheMetadata,
    CachePolicy,
    CacheStats,
    CachingConnectorProxy,
    ConnectorCacheStore,
    InvalidationEvent,
    InvalidationOrchestrator,
    InvalidationStrategy,
    InvalidationTrigger,
    LRUPolicy,
    PolicyRegistry,
    PrefetchJob,
    PrefetchScheduler,
    ResultSerializer,
    SchemaChangeInvalidationTrigger,
    SizeBoundedPolicy,
    SmartExpiryPolicy,
    StaticDataPolicy,
    TTLPolicy,
    VolatileDataPolicy,
    make_schema_hash_provider,
    verify_selected_cache_payload_ref,
    verify_selected_cache_payload_writer_profile,
)

# Capability utilities
from polisyos.fabric.connectors.capabilities import (
    CAPABILITY_METHOD_REQUIREMENTS,
    REQUIRED_ATTRIBUTES,
    REQUIRED_METHODS,
    capabilities_summary,
    check_capability_at_runtime,
    describe_capabilities,
    get_missing_capabilities,
    requires_any_capability,
    requires_capability,
    validate_protocol_compliance,
)
from polisyos.fabric.connectors.contracts import (
    ContractRegistry,
    SourceMetricUnitDeclaration,
    SourceMetricUnitDeclarationRef,
    create_source_metric_unit_declaration,
    load_source_metric_unit_declaration,
)
from polisyos.fabric.connectors.contracts.schema import normalize_unit_id

# Discovery System (Phase 2.2)
from polisyos.fabric.connectors.discovery import (
    ConnectorDiscovery,
    DiscoveryError,
    DiscoveryResult,
    discover_connectors,
    discover_connectors_from_modules,
    get_discovery_errors,
)
from polisyos.fabric.connectors.family_contracts import (
    API_PROTOCOL_CONNECTOR_CONTRACT,
    CONNECTOR_FAMILY_CONTRACTS,
    DATABASE_CONNECTOR_CONTRACT,
    FILE_CONNECTOR_CONTRACT,
    OBJECT_STORAGE_CONNECTOR_CONTRACT,
    SPATIAL_CONNECTOR_CONTRACT,
    STREAM_CONNECTOR_CONTRACT,
    ConnectorFamilyContract,
    contract_for_family,
)
from polisyos.fabric.connectors.governance_metadata import (
    ConnectorGovernanceMetadataIssue,
    ConnectorGovernanceMetadataReport,
    validate_connector_governance_metadata,
)

# Connection Pooling (Phase 2.2)
from polisyos.fabric.connectors.pool import (
    ConnectionPool,
    PoolClosedError,
    PoolConfig,
    PooledConnection,
    PoolExhaustedError,
    PoolStats,
)
from polisyos.fabric.connectors.profiles import SourceProfile, SourceProfileRegistry
from polisyos.fabric.connectors.profiles.resolver import (
    resolve_connection_config,
    resolve_execution_policy,
)

# Registry Architecture (Phase 2.2)
from polisyos.fabric.connectors.registry import (
    AmbiguousConnectorError,
    ConnectorAlreadyRegisteredError,
    ConnectorConfigError,
    ConnectorEntry,
    ConnectorNotFoundError,
    ConnectorPreferences,
    ConnectorRegistry,
    RegistryError,
    RegistryMetrics,
    RegistryStats,
)

# Resilience layer (Phase 2.9)
from polisyos.fabric.connectors.resilience import (
    AdaptiveRateLimiter,
    CacheFallback,
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitOpenError,
    CircuitState,
    FallbackChain,
    FallbackStrategy,
    MockFallback,
    RaiseFallback,
    RateLimiter,
    RateLimiterConfig,
    ResilienceConfig,
    RetryExhaustedError,
    RetryPolicy,
    apply_resilience,
    is_retryable_error,
    resolve_resilience_config,
    with_circuit_breaker,
    with_fallback,
    with_rate_limit,
    with_retry,
)
from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
from polisyos.fabric.connectors.sources.http_base import RawHTTPResponseObserver
from polisyos.fabric.connectors.sources.world_bank import normalize_worldbank_records

# Error types and supporting structures
from polisyos.fabric.connectors.types import (
    CapabilityError,
    CatalogRegistrySchemaError,
    ConfigurationError,
    ConnectionError,
    ConnectorError,
    DataChunk,
    DatasetDescriptor,
    FetchError,
    FreshnessResult,
    FreshnessStatus,
    RateLimitError,
    RateLimitStatus,
    SchemaError,
    ValidationIssue,
    ValidationResult,
    ValidationSeverity,
)
from polisyos.fabric.connectors.types.fixed_units import (
    FixedUnitFactor,
    FixedUnitFactorError,
    resolve_fixed_unit_factor,
)

# Validation helpers (schema coercion)
from polisyos.fabric.connectors.validation import (
    coerce_fetch_result_against_schema,
    validate_fetch_result_against_schema,
)
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    DataVersion,
    QualityTier,
    TrustLevel,
    VersionStrategy,
    capabilities_from_flags,
    flags_from_capabilities,
)

if TYPE_CHECKING:
    from polisyos.fabric.connectors.reference.rest_json import (
        GenericRESTConnector,
        require_canonical_rest_page_owner,
        rest_connection_scope_fingerprint,
    )

# Internal cross-root ABI re-exports; intentionally excluded from ``__all__``.
_ConnectorRegistrationBinding = _connector_registry_models._ConnectorRegistrationBinding
_LiveAcquisitionTransportCapability = _live_transport.LiveAcquisitionTransportCapability
_LiveAcquisitionTransportSelection = _live_transport.LiveAcquisitionTransportSelection
_LiveTransportProjection = _live_transport.LiveTransportProjection
_LiveTransportValidationError = _live_transport.LiveTransportValidationError

__all__ = [
    "API_PROTOCOL_CONNECTOR_CONTRACT",
    "CAPABILITY_METHOD_REQUIREMENTS",
    "CONNECTOR_FAMILY_CONTRACTS",
    "DATABASE_CONNECTOR_CONTRACT",
    "FILE_CONNECTOR_CONTRACT",
    "OBJECT_STORAGE_CONNECTOR_CONTRACT",
    "REQUIRED_ATTRIBUTES",
    "REQUIRED_METHODS",
    "SPATIAL_CONNECTOR_CONTRACT",
    "STREAM_CONNECTOR_CONTRACT",
    "AdaptiveRateLimiter",
    "AmbiguousConnectorError",
    "AsyncFetchLease",
    "BaseConnector",
    "CacheFallback",
    "CacheMetadata",
    "CachePolicy",
    "CacheStats",
    "CachedFetchResult",
    "CachingConnectorProxy",
    "CapabilityError",
    "CatalogRegistrySchemaError",
    "CircuitBreaker",
    "CircuitBreakerConfig",
    "CircuitOpenError",
    "CircuitState",
    "ConfigurationError",
    "ConnectionConfig",
    "ConnectionError",
    "ConnectionHandle",
    # === Connection Pooling (Phase 2.2) ===
    "ConnectionPool",
    "ConnectorAlreadyRegisteredError",
    # === Caching Layer (Phase 2.7) ===
    "ConnectorCacheStore",
    # === IR Contracts ===
    "ConnectorCapability",
    "ConnectorConfigError",
    # === Discovery System (Phase 2.2) ===
    "ConnectorDiscovery",
    "ConnectorEntry",
    # === Error Types ===
    "ConnectorError",
    # === Family contracts (WS-5B) ===
    "ConnectorFamilyContract",
    "ConnectorGovernanceMetadataIssue",
    "ConnectorGovernanceMetadataReport",
    "ConnectorMetadataSpec",
    "ConnectorNotFoundError",
    "ConnectorPreferences",
    # === Registry Architecture (Phase 2.2) ===
    "ConnectorRegistry",
    "ContractRegistry",
    # === Supporting Types ===
    "DataChunk",
    "DataVersion",
    "DatasetCapabilitySnapshot",
    "DatasetDescriptor",
    "DiscoveryError",
    "DiscoveryResult",
    "FallbackChain",
    "FallbackStrategy",
    "FetchError",
    "FetchRequest",
    "FetchResult",
    "FileTabularConnector",
    "FixedUnitFactor",
    "FixedUnitFactorError",
    "FreshnessResult",
    "FreshnessStatus",
    "GenericRESTConnector",
    "HealthStatus",
    "InvalidationEvent",
    "InvalidationOrchestrator",
    "InvalidationStrategy",
    "InvalidationTrigger",
    "LRUPolicy",
    "MockFallback",
    "PolicyRegistry",
    "PoolClosedError",
    "PoolConfig",
    "PoolExhaustedError",
    "PoolStats",
    "PooledConnection",
    "PrefetchJob",
    "PrefetchScheduler",
    "QualityTier",
    "RaiseFallback",
    "RateLimitError",
    "RateLimitStatus",
    "RateLimiter",
    "RateLimiterConfig",
    "RawHTTPResponseObserver",
    "RegistryError",
    "RegistryMetrics",
    "RegistryStats",
    "ResilienceConfig",
    "ResultSerializer",
    "RetryExhaustedError",
    # === Resilience Layer (Phase 2.9) ===
    "RetryPolicy",
    "SchemaChangeInvalidationTrigger",
    "SchemaError",
    "SizeBoundedPolicy",
    "SmartExpiryPolicy",
    # === Protocol & Core Types ===
    "SourceConnector",
    "SourceConnectorInstance",
    "SourceConnectorValue",
    "SourceMetricUnitDeclaration",
    "SourceMetricUnitDeclarationRef",
    "SourceProfile",
    "SourceProfileRegistry",
    "StaticDataPolicy",
    "TTLPolicy",
    "TrustLevel",
    "ValidationIssue",
    "ValidationResult",
    "ValidationSeverity",
    "VersionStrategy",
    "VolatileDataPolicy",
    "apply_resilience",
    "capabilities_from_flags",
    "capabilities_summary",
    "check_capability_at_runtime",
    "coerce_fetch_result_against_schema",
    "contract_for_family",
    "create_source_metric_unit_declaration",
    "describe_capabilities",
    "discover_connectors",
    "discover_connectors_from_modules",
    "flags_from_capabilities",
    "get_discovery_errors",
    "get_missing_capabilities",
    "get_registry",
    "is_retryable_error",
    "load_source_metric_unit_declaration",
    "make_schema_hash_provider",
    "normalize_unit_id",
    "normalize_worldbank_records",
    "require_canonical_rest_page_owner",
    "requires_any_capability",
    # === Capability Utilities ===
    "requires_capability",
    "resolve_async_iterator",
    "resolve_connection_config",
    "resolve_execution_policy",
    "resolve_fixed_unit_factor",
    "resolve_resilience_config",
    "rest_connection_scope_fingerprint",
    "validate_connector_governance_metadata",
    # === Validation Helpers ===
    "validate_fetch_result_against_schema",
    "validate_protocol_compliance",
    "verify_selected_cache_payload_ref",
    "verify_selected_cache_payload_writer_profile",
    "with_circuit_breaker",
    "with_fallback",
    "with_rate_limit",
    "with_retry",
]

__version__ = "2.2.0"
__phase__ = "Phase 2.2: Registry Architecture & Lazy Loading"


def _default_connector_registry() -> ConnectorRegistry:
    return ConnectorRegistry.get_instance()


def get_registry() -> ConnectorRegistry:
    """
    Convenience function to get the ConnectorRegistry singleton.

    Usage:
        from polisyos.fabric.connectors import get_registry

        registry = get_registry()
        connector = registry.get("world_bank")
    """
    return _default_connector_registry()


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "GenericRESTConnector": (
        "polisyos.fabric.connectors.reference.rest_json",
        "GenericRESTConnector",
    ),
    "require_canonical_rest_page_owner": (
        "polisyos.fabric.connectors.reference.rest_json",
        "require_canonical_rest_page_owner",
    ),
    "rest_connection_scope_fingerprint": (
        "polisyos.fabric.connectors.reference.rest_json",
        "rest_connection_scope_fingerprint",
    ),
}


def __getattr__(name: str) -> object:
    """Lazily expose the reference REST connector through the stable facade."""
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute_name = _LAZY_EXPORTS[name]
    module = importlib.import_module(module_name)
    value = getattr(module, attribute_name)
    globals()[name] = value
    return value
