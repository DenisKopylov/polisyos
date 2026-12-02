"""Connector protocol, connection contracts, and shared runtime models.

This module defines the capability boundary for all Fabric connectors: concrete implementations
must expose ``SourceConnector`` semantics and may extend ``BaseConnector`` while planners and
profile resolvers pass immutable ``ConnectionConfig`` / ``ConnectionHandle`` objects at runtime.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import threading
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Protocol,
    TypedDict,
    TypeGuard,
    TypeVar,
    runtime_checkable,
)
from urllib.parse import unquote, urlparse
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from polisyos.core import scan_secret_and_pii
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    DataVersion,
)
from polisyos.ir.connectors import (
    FetchRequest as FetchRequest,
)
from polisyos.ir.connectors import (
    FetchResult as FetchResult,
)
from polisyos.ir.connectors import (
    QualityTier as QualityTier,
)
from polisyos.ir.connectors import (
    ResilienceInfo as ResilienceInfo,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.fabric.connectors.types import (
        DataChunk,
        FreshnessResult,
        ValidationResult,
    )
    from polisyos.fabric.connectors.types import (
        DatasetDescriptor as DatasetDescriptor,
    )


@dataclass(frozen=True, slots=True)
class _LocalCapturePolicy:
    """Code-owned Catalog locator fields for a root-bounded file transport."""

    locator_keys: tuple[str, ...]


def _safe_local_path(location: str, *, scheme: str) -> Path:
    """Return the lexical local path used by Fabric's file connectors.

    This private projection is shared with local-route custody checks so both
    resolve the same configured string before a connector reads it.
    """
    raw_path = unquote(urlparse(location).path) if scheme == "file" else location
    if any(part == ".." for part in Path(raw_path).parts):
        raise ValueError(f"Unsafe local data path: traversal is not allowed in {location!r}")
    return Path(raw_path)


def _is_runtime_callable(value: object) -> TypeGuard[Callable[..., object]]:
    """Prove callability only; callback arguments and results remain checked at use."""
    return callable(value)


def _is_runtime_awaitable(value: object) -> TypeGuard[Awaitable[object]]:
    """Prove the value implements the await protocol without claiming its result shape."""
    return inspect.isawaitable(value)


def _is_runtime_async_iterable(value: object) -> TypeGuard[AsyncIterable[object]]:
    """Prove async iteration only; yielded items remain opaque until consumed."""
    return isinstance(value, AsyncIterable)


def _call_runtime_callable(
    callback: object,
    *args: object,
    **kwargs: object,
) -> object:
    """Invoke a callable without imposing a sync or async result contract."""
    if not _is_runtime_callable(callback):
        raise TypeError("runtime callback is not callable")
    return callback(*args, **kwargs)


def _discard_runtime_awaitable(value: Awaitable[object]) -> None:
    """Dispose awaitables returned to a synchronous callback boundary when supported."""
    if isinstance(value, asyncio.Future):
        value.cancel()
        return
    if inspect.iscoroutine(value):
        value.close()
        return
    disposer = getattr(value, "close", None)
    if not _is_runtime_callable(disposer):
        disposer = getattr(value, "cancel", None)
    if _is_runtime_callable(disposer):
        disposal_result = _call_runtime_callable(disposer)
        if isinstance(disposal_result, asyncio.Future):
            disposal_result.cancel()
        elif inspect.iscoroutine(disposal_result):
            disposal_result.close()


def _invoke_runtime_callable(
    callback: object,
    *args: object,
    **kwargs: object,
) -> object:
    """Invoke a synchronous runtime callback and refuse awaitable results."""
    result = _call_runtime_callable(callback, *args, **kwargs)
    if _is_runtime_awaitable(result):
        _discard_runtime_awaitable(result)
        raise TypeError("runtime synchronous callback returned an awaitable")
    return result


async def _invoke_runtime_async_callable(
    callback: object,
    *args: object,
    **kwargs: object,
) -> object:
    """Invoke an async runtime callback and await its validated result."""
    result = _call_runtime_callable(callback, *args, **kwargs)
    if not _is_runtime_awaitable(result):
        raise TypeError("runtime callback did not return an awaitable")
    return await result


DataT = TypeVar("DataT")
StateT = TypeVar("StateT")


@dataclass(frozen=True, slots=True)
class _ConnectionStateKey[StateT]:
    name: str
    accepts: Callable[[object], TypeGuard[StateT]]


class _MissingConnectionState:
    __slots__ = ()


_MISSING_CONNECTION_STATE = _MissingConnectionState()


class _DatasetSchemaState(TypedDict):
    schema_by_dataset: dict[str, dict[str, object]]


def _is_string_keyed_dict(value: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict):
        return False
    return all(isinstance(key, str) for key in value)


def _is_string_map_of_string_keyed_dicts(
    value: object,
) -> TypeGuard[dict[str, dict[str, object]]]:
    if not _is_string_keyed_dict(value):
        return False
    return all(_is_string_keyed_dict(item) for item in value.values())


def _is_dataset_schema_state(value: object) -> TypeGuard[_DatasetSchemaState]:
    if not _is_string_keyed_dict(value) or set(value) != {"schema_by_dataset"}:
        return False
    return _is_string_map_of_string_keyed_dicts(value.get("schema_by_dataset"))


def _freeze_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType({str(key): _freeze_nested(item) for key, item in value.items()})


def _freeze_nested(value: object) -> object:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, list):
        return tuple(_freeze_nested(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_nested(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_nested(item) for item in value)
    return value


class ConnectionState:
    """Mutable runtime state owner hidden behind immutable handle snapshots."""

    __slots__ = ("_data", "_lock")

    def __init__(self) -> None:
        self._data: dict[str, object] = {}
        self._lock = threading.RLock()

    def get(self, key: str, default: object = None) -> object:
        with self._lock:
            return self._data.get(key, default)

    def _read_typed(
        self,
        key: _ConnectionStateKey[StateT],
    ) -> StateT | _MissingConnectionState:
        with self._lock:
            if key.name not in self._data:
                return _MISSING_CONNECTION_STATE
            value = self._data[key.name]
            if not key.accepts(value):
                raise TypeError(
                    f"connection state key {key.name!r} has invalid value type "
                    f"{type(value).__name__}"
                )
            return value

    def _set_typed(self, key: _ConnectionStateKey[StateT], value: object) -> None:
        if not key.accepts(value):
            raise TypeError(
                f"connection state key {key.name!r} has invalid value type {type(value).__name__}"
            )
        with self._lock:
            self._data[key.name] = value

    def _setdefault_typed(
        self,
        key: _ConnectionStateKey[StateT],
        default: object,
    ) -> StateT:
        with self._lock:
            if not key.accepts(default):
                raise TypeError(
                    f"connection state key {key.name!r} has invalid value type "
                    f"{type(default).__name__}"
                )
            if key.name in self._data:
                value = self._data[key.name]
                if not key.accepts(value):
                    raise TypeError(
                        f"connection state key {key.name!r} has invalid value type "
                        f"{type(value).__name__}"
                    )
                return value
            self._data[key.name] = default
            return default

    def set(self, key: str, value: object) -> None:
        with self._lock:
            self._data[key] = value

    def setdefault(self, key: str, default: object) -> object:
        with self._lock:
            return self._data.setdefault(key, default)

    def pop(self, key: str, default: object = None) -> object:
        with self._lock:
            return self._data.pop(key, default)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def snapshot(self) -> Mapping[str, object]:
        with self._lock:
            return _freeze_mapping(self._data)


# ============================================================================
# Connection Configuration
# ============================================================================


@dataclass(frozen=True, slots=True)
class ConnectionConfig:
    """Immutable runtime connection settings for one connector endpoint.

    ``ConnectionConfig`` carries transport/auth/retry/rate-limit knobs only; planner-facing
    capability semantics live in ``SourceExecutionPolicy`` and connector ``capabilities``.
    """

    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    auth_method: str | None = None
    auth_credentials: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: int = 30
    max_retries: int = 3
    retry_delay_seconds: float = 1.0
    rate_limit_rps: float | None = None

    # Connection pooling
    max_connections: int = 10
    keepalive_seconds: int = 30

    # SSL/TLS settings
    verify_ssl: bool = True
    ca_bundle_path: str | None = None
    source_profile_fingerprint: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", _freeze_nested(dict(self.headers)))
        object.__setattr__(self, "auth_credentials", _freeze_nested(dict(self.auth_credentials)))
        if self.source_profile_fingerprint is not None and (
            not isinstance(self.source_profile_fingerprint, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", self.source_profile_fingerprint) is None
        ):
            raise ValueError("source_profile_fingerprint must be sha256:<64 lowercase hex>")

    @property
    def cache_scope_fingerprint(self) -> str:
        """Return a stable digest of this effective source configuration for cache isolation.

        The digest includes the source-profile fingerprint and the effective connection settings.
        It is safe to persist as a cache key component; the underlying settings are never returned.
        """
        canonical = json.dumps(
            self.to_dict(redact=False),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"

    def redacted(self) -> ConnectionConfig:
        """Return config with sensitive fields redacted for logging."""
        # A sensitive mapping key is redacted as a whole by the scanner. Give
        # each credential a sensitive value key so its original name survives.
        sanitized = scan_secret_and_pii(
            {
                "headers": dict(self.headers),
                "auth_method": self.auth_method,
                "fields": [{"credential": value} for value in self.auth_credentials.values()],
            },
            scope="connector request/response payloads",
            artifact_ref_or_route="connector://connection_config",
            redact=True,
            block_on_findings=False,
        ).redacted_payload
        if not isinstance(sanitized, Mapping):
            raise ValueError(
                "connection config redaction UNRUN: incomplete scanner output shape; "
                "credentials and headers have no complete redaction verdict"
            )
        redacted_headers = sanitized.get("headers")
        redacted_fields = sanitized.get("fields")
        if (
            not isinstance(redacted_headers, Mapping)
            or set(redacted_headers) != set(self.headers)
            or not all(isinstance(value, str) for value in redacted_headers.values())
            or not isinstance(redacted_fields, list)
            or len(redacted_fields) != len(self.auth_credentials)
            or not all(
                isinstance(field, Mapping)
                and set(field) == {"credential"}
                and isinstance(field["credential"], str)
                for field in redacted_fields
            )
        ):
            raise ValueError(
                "connection config redaction UNRUN: incomplete scanner output shape; "
                "credentials and headers have no complete redaction verdict"
            )
        validated_headers = {
            key: value
            for key, value in redacted_headers.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        if len(validated_headers) != len(redacted_headers):
            raise ValueError(
                "connection config redaction UNRUN: incomplete scanner output shape; "
                "credentials and headers have no complete redaction verdict"
            )
        redacted_creds = {
            key: field["credential"]
            for key, field in zip(self.auth_credentials, redacted_fields, strict=True)
        }

        return ConnectionConfig(
            url=self.url,
            headers=validated_headers,
            auth_method=self.auth_method,
            auth_credentials=redacted_creds,
            timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
            retry_delay_seconds=self.retry_delay_seconds,
            rate_limit_rps=self.rate_limit_rps,
            max_connections=self.max_connections,
            keepalive_seconds=self.keepalive_seconds,
            verify_ssl=self.verify_ssl,
            ca_bundle_path=self.ca_bundle_path,
            source_profile_fingerprint=self.source_profile_fingerprint,
        )

    def to_dict(self, redact: bool = True) -> dict[str, Any]:
        """Convert to dictionary, optionally redacting sensitive fields."""
        config = self.redacted() if redact else self
        return {
            "url": config.url,
            "headers": dict(config.headers),
            "auth_method": config.auth_method,
            "auth_credentials": dict(config.auth_credentials),
            "timeout_seconds": config.timeout_seconds,
            "max_retries": config.max_retries,
            "retry_delay_seconds": config.retry_delay_seconds,
            "rate_limit_rps": config.rate_limit_rps,
            "max_connections": config.max_connections,
            "keepalive_seconds": config.keepalive_seconds,
            "verify_ssl": config.verify_ssl,
            "ca_bundle_path": config.ca_bundle_path,
            "source_profile_fingerprint": config.source_profile_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class ConnectionHandle:
    """Ephemeral connection/session handle created by ``SourceConnector.connect``."""

    connector_id: str
    config: ConnectionConfig
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    session_id: str = field(default_factory=lambda: str(uuid4()))
    _state: ConnectionState = field(
        default_factory=ConnectionState,
        compare=False,
        hash=False,
        repr=False,
        init=False,
    )

    @property
    def age_seconds(self) -> float:
        """Get the age of this connection in seconds."""
        delta = datetime.now(UTC) - self.created_at
        return delta.total_seconds()

    @property
    def state(self) -> Mapping[str, object]:
        """Immutable snapshot of runtime state for diagnostics and read-only inspection."""
        return self._state.snapshot()

    def get_state(self, key: str, default: object = None) -> object:
        return self._state.get(key, default)

    def _read_typed_state(
        self,
        key: _ConnectionStateKey[StateT],
    ) -> StateT | _MissingConnectionState:
        return self._state._read_typed(key)

    def _set_typed_state(self, key: _ConnectionStateKey[StateT], value: object) -> None:
        self._state._set_typed(key, value)

    def _setdefault_typed_state(
        self,
        key: _ConnectionStateKey[StateT],
        default: object,
    ) -> StateT:
        return self._state._setdefault_typed(key, default)

    def _read_typed_state_or_default(
        self,
        key: _ConnectionStateKey[StateT],
        default: object,
    ) -> StateT:
        value = self._read_typed_state(key)
        if isinstance(value, _MissingConnectionState):
            if not key.accepts(default):
                raise TypeError(
                    f"connection state key {key.name!r} has invalid default type "
                    f"{type(default).__name__}"
                )
            return default
        return value

    def set_state(self, key: str, value: object) -> None:
        self._state.set(key, value)

    def setdefault_state(self, key: str, default: object) -> object:
        return self._state.setdefault(key, default)

    def pop_state(self, key: str, default: object = None) -> object:
        return self._state.pop(key, default)

    def clear_state(self) -> None:
        self._state.clear()


class HealthStatus(BaseModel):
    """Health check result for a connector connection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    healthy: bool = Field(description="Whether the connection is healthy")
    message: str = Field(default="", description="Status message")
    latency_ms: float | None = Field(
        default=None,
        description="Round-trip latency in milliseconds",
    )
    rate_limit_remaining: int | None = Field(
        default=None,
        description="Remaining API calls before rate limit",
    )
    checked_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the health check was performed",
    )

    source_version: str | None = Field(
        default=None,
        description="API/service version reported by source",
    )
    features_available: frozenset[str] = Field(
        default=frozenset(),
        description="Features available on this connection",
    )

    @field_validator("checked_at", mode="after")
    @classmethod
    def _ensure_tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


class DatasetCapabilitySnapshot(BaseModel):
    """Connector-provided dataset capability metadata for query planning."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(description="Logical source name")
    dataset_id: str = Field(description="Dataset identifier requested by the planner")
    resolved_dataset_id: str = Field(description="Transport-resolved dataset identifier")
    preferred_transport: str = Field(default="default", description="Recommended transport mode")
    dimension_order: tuple[str, ...] = Field(
        default=(),
        description="Preferred dimension order for keyed transport APIs",
    )
    allowed_positions: Mapping[str, tuple[str, ...]] = Field(
        default_factory=dict,
        description="Allowed dimension members by dimension id",
    )
    availability_hash: str = Field(
        default="", description="Hash of availability/constraint metadata"
    )
    constraint_hash: str = Field(default="", description="Hash of content constraints")
    estimated_cardinality: int | None = Field(
        default=None,
        description="Estimated number of cells for the dataset or request domain",
    )
    version_hint: str = Field(default="", description="Dataset version or transport revision hint")
    last_checked_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the snapshot was produced",
    )

    @field_validator("last_checked_at", mode="after")
    @classmethod
    def _ensure_snapshot_tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value

    @field_validator("version_hint", mode="before")
    @classmethod
    def _normalize_version_hint(cls, value: object) -> str:
        if value is None:
            return ""
        text = str(value).strip()
        return text

    @field_validator("allowed_positions", mode="before")
    @classmethod
    def _freeze_allowed_positions(cls, value: object) -> Mapping[str, tuple[str, ...]]:
        if value is None:
            return MappingProxyType({})
        if not isinstance(value, Mapping):
            raise TypeError("allowed_positions must be a mapping")
        normalized: dict[str, tuple[str, ...]] = {}
        for key, values in value.items():
            if not isinstance(values, Iterable):
                raise TypeError("allowed_positions values must be iterable")
            normalized[str(key)] = tuple(str(item) for item in values)
        return MappingProxyType(normalized)


class AsyncFetchLease(BaseModel):
    """Lease describing an asynchronous or deferred connector fetch job."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lease_id: str = Field(description="Stable lease identifier for resume/poll")
    connector_id: str = Field(description="Connector that owns the lease")
    dataset_id: str = Field(description="Dataset id associated with the async job")
    request_key: str = Field(description="Logical request key")
    status: str = Field(default="pending", description="Lease status")
    poll_after_seconds: float = Field(default=5.0, ge=0.0)
    status_url: str | None = Field(default=None)
    download_url: str | None = Field(default=None)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the lease was created",
    )

    @field_validator("created_at", mode="after")
    @classmethod
    def _ensure_lease_tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


# ============================================================================
# Source Connector Protocol
# ============================================================================


@runtime_checkable
class _SourceConnectorOperations(Protocol[DataT]):
    """Operations shared by registered connector classes and their instances."""

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle: ...

    async def disconnect(self, handle: ConnectionHandle) -> None: ...

    async def health_check(self, handle: ConnectionHandle) -> HealthStatus: ...

    async def fetch(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> FetchResult[DataT]: ...

    # Plain defs describe the iterator returned by async generators; fetch_stream also permits
    # coroutine-based producers that resolve to that same iterator surface.
    def list_datasets(self, handle: ConnectionHandle) -> AsyncIterator[DatasetDescriptor]: ...

    def fetch_stream(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> AsyncIterator[DataChunk[DataT]] | Awaitable[AsyncIterator[DataChunk[DataT]]]: ...

    async def check_freshness(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
        cached_version: DataVersion,
    ) -> FreshnessResult: ...

    async def get_dataset_schema(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> dict[str, Any]: ...

    async def describe_dataset(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> DatasetCapabilitySnapshot | None: ...

    async def fetch_async(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> AsyncFetchLease: ...

    async def poll_async_fetch(
        self,
        handle: ConnectionHandle,
        lease: AsyncFetchLease,
    ) -> AsyncFetchLease | FetchResult[DataT]: ...


@runtime_checkable
class SourceConnectorInstance(_SourceConnectorOperations[DataT], Protocol[DataT]):
    """Property-backed connector API implemented by bound runtime wrappers."""

    @property
    def connector_id(self) -> str: ...

    @property
    def capabilities(self) -> ConnectorCapability: ...

    @property
    def metadata(self) -> ConnectorMetadataSpec: ...

    def validate_config(self, config: ConnectionConfig) -> ValidationResult: ...


@runtime_checkable
class SourceConnector(_SourceConnectorOperations[DataT], Protocol[DataT]):
    """Class/factory contract for connector families registered with Fabric.

    ``capabilities`` is the hard contract planners should inspect before calling optional methods:
    unsupported async, streaming, or schema operations may raise ``CapabilityError``.
    """

    connector_id: ClassVar[str]
    capabilities: ClassVar[ConnectorCapability]
    metadata: ClassVar[ConnectorMetadataSpec]

    @classmethod
    def validate_config(cls, config: ConnectionConfig) -> ValidationResult: ...


type SourceConnectorValue[DataT] = SourceConnector[DataT] | SourceConnectorInstance[DataT]


_FETCH_SOURCE_NAMESPACE: ContextVar[tuple[str, str] | None] = ContextVar(
    "fabric_fetch_source_namespace", default=None
)


@contextmanager
def _bind_fetch_source_namespace(connector_id: str, dataset_id: str) -> Iterator[None]:
    """Bind actual selected fetch intent, without asserting source authority."""
    selected_owner = validate_connector_owner_id(connector_id)
    if not isinstance(dataset_id, str) or not dataset_id.strip():
        raise ValueError("fetch_dataset_id_missing_or_invalid")
    token = _FETCH_SOURCE_NAMESPACE.set((selected_owner, dataset_id))
    try:
        yield
    finally:
        _FETCH_SOURCE_NAMESPACE.reset(token)


def _get_fetch_source_namespace() -> tuple[str, str] | None:
    """Return the selected source only inside its actual connector fetch."""
    return _FETCH_SOURCE_NAMESPACE.get()


def validate_connector_owner_id(connector_id: object) -> str:
    """Return a nonblank connector owner ID or reject malformed runtime values."""
    if not isinstance(connector_id, str) or not connector_id.strip():
        raise ValueError("connector_owner_id_missing_or_invalid")
    return connector_id


def require_connector_owner(
    connector: SourceConnectorValue[Any],
    expected_connector_id: str | None = None,
) -> str:
    """Read a connector's typed owner and optionally bind it to a selected owner."""
    try:
        connector_id = validate_connector_owner_id(connector.connector_id)
    except AttributeError as exc:
        raise ValueError("connector_owner_id_missing_or_invalid") from exc
    if expected_connector_id is not None and connector_id != expected_connector_id:
        raise ValueError("connector_owner_id_mismatch")
    return connector_id


# ============================================================================
# Base Implementation Helpers
# ============================================================================


class BaseConnector[DataT]:
    """Shared connector helpers for capability checks and default dataset descriptions."""

    connector_id: ClassVar[str] = "base.connector"
    capabilities: ClassVar[ConnectorCapability] = ConnectorCapability(0)
    metadata: ClassVar[ConnectorMetadataSpec]

    def _check_capability(self, required: ConnectorCapability) -> None:
        from polisyos.fabric.connectors.types import CapabilityError

        if not (self.capabilities & required):
            raise CapabilityError(
                connector_id=self.connector_id,
                required=required,
                available=self.capabilities,
            )

    async def describe_dataset(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> DatasetCapabilitySnapshot | None:
        del handle
        return DatasetCapabilitySnapshot(
            source=str(self.connector_id).split(".", 1)[0],
            dataset_id=dataset_id,
            resolved_dataset_id=dataset_id,
        )

    async def fetch_async(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> AsyncFetchLease:
        from polisyos.fabric.connectors.types import CapabilityError

        del handle, request
        raise CapabilityError(
            connector_id=self.connector_id,
            required=ConnectorCapability.RESUMABLE,
            available=self.capabilities,
        )

    async def poll_async_fetch(
        self,
        handle: ConnectionHandle,
        lease: AsyncFetchLease,
    ) -> AsyncFetchLease | FetchResult[DataT]:
        from polisyos.fabric.connectors.types import CapabilityError

        del handle, lease
        raise CapabilityError(
            connector_id=self.connector_id,
            required=ConnectorCapability.RESUMABLE,
            available=self.capabilities,
        )

    def _ensure_overridden(self, method_name: str) -> None:
        if getattr(type(self), method_name) is getattr(BaseConnector, method_name):
            raise NotImplementedError(
                f"{type(self).__name__}.{method_name} must be implemented when "
                f"{method_name} capability is declared"
            )

    def _create_handle(self, config: ConnectionConfig) -> ConnectionHandle:
        return ConnectionHandle(connector_id=self.connector_id, config=config)

    async def list_datasets(self, handle: ConnectionHandle) -> AsyncIterator[DatasetDescriptor]:
        self._check_capability(ConnectorCapability.CATALOG_BROWSE)
        self._ensure_overridden("list_datasets")
        if False:  # pragma: no cover
            yield

    async def fetch_stream(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> AsyncIterator[DataChunk[DataT]]:
        self._check_capability(ConnectorCapability.STREAMING)
        self._ensure_overridden("fetch_stream")
        if False:  # pragma: no cover
            yield

    async def check_freshness(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
        cached_version: DataVersion,
    ) -> FreshnessResult:
        self._check_capability(ConnectorCapability.FRESHNESS_CHECK)
        self._ensure_overridden("check_freshness")
        from polisyos.fabric.connectors.types import FreshnessResult, FreshnessStatus

        return FreshnessResult(status=FreshnessStatus.UNKNOWN)

    async def get_dataset_schema(
        self,
        handle: ConnectionHandle,
        dataset_id: str,
    ) -> dict[str, Any]:
        self._check_capability(ConnectorCapability.SCHEMA_INTROSPECTION)
        self._ensure_overridden("get_dataset_schema")
        return {}

    @classmethod
    def validate_config(cls, config: ConnectionConfig) -> ValidationResult:
        from polisyos.fabric.connectors.types import ValidationResult

        return ValidationResult.success()
