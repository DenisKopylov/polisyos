"""
GenericRESTConnector - Reference implementation for paginated JSON REST APIs.

Capabilities
------------
FULL_FETCH            Fetch all pages of a paginated endpoint.
DATE_RANGE_FILTER     Injects date_start/date_end into query params.
INCREMENTAL_FETCH     Adds a "since" param for incremental fetches.
RATE_LIMIT_AWARE      Uses rate limit headers for retry and reports failed fetches.

Design Decisions
----------------
* aiohttp is used for async I/O; no thread pool fallbacks.
* Pagination supports PAGE_NUMBER and CURSOR strategies.
* A dot-path extractor pulls data from nested JSON envelopes.
* Response JSON is parsed from raw bytes once (avoids double-read issues).
* Single responses may use ETag or Last-Modified. Paginated responses use
  the content hash of all fetched pages.
* ``fetch_stream`` yields a page before fetching the next. Page checkpoints
  carry the actual page hash, a rolling hash chain and candidate-grade source
  snapshot information. A provider marker and pagination exhaustion do not
  prove independent source completeness or a right to use the data.
* ``X-REST-SnapshotHeader`` names a provider-supplied common release marker.
  It must be present and stable across pages to resume a saved continuation.
  Without it the stream is readable but a later rewind is refused.
* ``X-REST-MaxAttempts`` and ``X-REST-OperationTimeoutSeconds`` can bound all
  pages and their retries in one invocation. A caller may supply a durable
  ``attempt_authorizer`` to share the bound across processes and restarts.
  Otherwise counters in an earlier checkpoint cannot account for later failed
  attempts. Health checks use a separate callback against the same owner.
* ``X-REST-AsOf`` can name the source query parameter for a requested
  historical boundary. Its semantics remain a source assertion; the
  connector refuses an as-of request when no parameter was declared.

Example ConnectionConfig
------------------------
>>> config_json = {
...     "url": "https://api.example.org/v2/indicators",
...     "headers": {
...         "Accept": "application/json",
...         "X-REST-DataPath": "data.items",
...         "X-REST-Pagination": "cursor",   # or "page_number"
...         "X-REST-PageSize": "100",
...         "X-REST-PageParam": "page",
...         "X-REST-CursorParam": "next_cursor",
...         "X-REST-DateStart": "start_date",
...         "X-REST-DateEnd": "end_date",
...     },
...     "auth_method": "bearer",
...     "auth_credentials": {"token": "sk-live-xxxxx"},
...     "timeout_seconds": 30,
...     "max_retries": 5,
...     "rate_limit_rps": 10.0,
... }
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypedDict, TypeGuard
from uuid import uuid4

if TYPE_CHECKING:
    from pydantic import JsonValue

    from polisyos.core.contracts import StreamCheckpoint

import aiohttp
from multidict import CIMultiDict
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

import polisyos.fabric.connectors._http_date as _http_date
from polisyos.common.logger import get_logger
from polisyos.core.canon import fingerprint
from polisyos.core.security import (
    get_current_access_scope_or_none,
    get_current_cell_id,
    get_current_tenant_id_or_none,
)
from polisyos.fabric.connectors.base import (
    BaseConnector,
    ConnectionConfig,
    ConnectionHandle,
    HealthStatus,
    _ConnectionStateKey,
)
from polisyos.fabric.connectors.contracts import make_schema_id
from polisyos.fabric.connectors.http_limits import read_bounded_response_body
from polisyos.fabric.connectors.resilience import (
    RetryExhaustedError,
    RetryPolicy,
    with_circuit_breaker,
    with_rate_limit,
    with_retry,
)
from polisyos.fabric.connectors.resilience._bounded_registry import _physical_attempt_refusal
from polisyos.fabric.connectors.resilience.rate_limiter import (
    _validate_rate_limit_rps,
    parse_retry_after_header,
)
from polisyos.fabric.connectors.types import (
    ConfigurationError,
    DataChunk,
    FetchError,
    RateLimitError,
    ValidationIssue,
    ValidationResult,
    ValidationSeverity,
)
from polisyos.fabric.quality.safety import (
    UnsafeDataPathError,
    extract_bounded_data_path,
    validate_data_path,
)
from polisyos.ir.connectors import (
    ConnectorCapability,
    ConnectorMetadataSpec,
    DataVersion,
    FetchRequest,
    FetchResult,
    QualityTier,
    TrustLevel,
    VersionStrategy,
    capabilities_from_flags,
)

logger = get_logger(__name__)

_DEFAULT_MAX_RESPONSE_BYTES = 20 * 1024 * 1024
_DEFAULT_MAX_JSON_BYTES = 10 * 1024 * 1024
_DEFAULT_MAX_DECOMPRESSED_BYTES = 50 * 1024 * 1024
_DEFAULT_MAX_ROWS = 250_000
_DEFAULT_MAX_PAGES = 1_000


def _positive_int_header(
    headers: Mapping[str, str],
    header_name: str,
    *,
    default: int,
) -> int:
    raw = headers.get(header_name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(
            message=f"{header_name} must be a positive integer",
            connector_id="reference.rest_json",
            field=header_name,
        ) from exc
    if value <= 0:
        raise ConfigurationError(
            message=f"{header_name} must be a positive integer",
            connector_id="reference.rest_json",
            field=header_name,
        )
    return value


def _optional_positive_int_header(headers: Mapping[str, str], name: str) -> int | None:
    if headers.get(name) in (None, ""):
        return None
    return _positive_int_header(headers, name, default=1)


def _optional_timeout_header(headers: Mapping[str, str]) -> float | None:
    name = "X-REST-OperationTimeoutSeconds"
    raw = headers.get(name)
    if raw in (None, ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(
            message=f"{name} must be a positive finite duration",
            connector_id="reference.rest_json",
            field=name,
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigurationError(
            message=f"{name} must be a positive finite duration",
            connector_id="reference.rest_json",
            field=name,
        )
    return value


def _extract_nested(obj: JsonValue, path: str | tuple[str, ...]) -> JsonValue:
    """Resolve a dot-separated path through nested dicts/lists."""
    return extract_bounded_data_path(obj, path)


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse duplicate JSON members instead of silently changing a row."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _reject_json_constant(_value: str) -> Any:  # noqa: ANN401
    raise ValueError("non-finite JSON constant")


def _is_json_object_list(
    value: list[JsonValue],
) -> TypeGuard[list[dict[str, JsonValue]]]:
    """Narrow an already parsed JSON list after verifying every row is an object."""
    return all(isinstance(row, dict) for row in value)


class PaginationStrategy(str, Enum):
    """Supported pagination schemes."""

    PAGE_NUMBER = "page_number"  # ?page=1&page=2 ...
    CURSOR = "cursor"  # response body contains a next-page token


class _RestJsonConfig(TypedDict):
    """Validated connector settings consumed by the REST JSON page reader."""

    data_path: tuple[str, ...]
    pagination: PaginationStrategy
    page_size: int
    page_param: str
    page_size_param: str
    cursor_param: str
    cursor_path: tuple[str, ...]
    date_start_param: str
    date_end_param: str
    as_of_param: str | None
    max_response_bytes: int
    max_json_bytes: int
    max_decompressed_bytes: int
    max_rows: int
    max_pages: int
    max_attempts: int | None
    operation_timeout: float | None
    snapshot_header: str | None


class RESTPageCheckpoint(BaseModel):
    """Page continuation and its candidate-grade source and content binding.

    A provider snapshot marker is a provider assertion. Neither the marker nor
    exhaustion of pagination establishes independent source completeness.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    schema_version: Literal["fabric.rest_page_checkpoint.v1", "fabric.rest_page_checkpoint.v2"] = (
        "fabric.rest_page_checkpoint.v2"
    )
    connector_id: str
    connection_scope: str
    access_scope_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_binding_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    query_key: str
    pagination: Literal["page_number", "cursor"]
    page_size: int = Field(gt=0)
    page_index: int = Field(ge=0)
    next_position: int | str | None
    pages_seen: int = Field(gt=0)
    rows_seen: int = Field(ge=0)
    attempts_seen: int = Field(gt=0)
    expires_at_unix: float | None
    snapshot: str | None
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    rows_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_count: int = Field(ge=0)
    chain_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    terminal: bool
    source_completeness: Literal["not_established"] = "not_established"
    attempt_admission: Literal["consumer_asserted", "not_established"] = "not_established"

    @model_validator(mode="after")
    def _consistent_position(self) -> RESTPageCheckpoint:
        if (
            self.pages_seen != self.page_index + 1
            or self.attempts_seen < self.pages_seen
            or self.rows_seen < self.row_count
            or self.terminal != (self.next_position is None)
            or (self.expires_at_unix is not None and not math.isfinite(self.expires_at_unix))
        ):
            raise ValueError("REST page checkpoint has inconsistent progress")
        if not self.terminal:
            if self.pagination == "page_number":
                if type(self.next_position) is not int or self.next_position != self.pages_seen + 1:
                    raise ValueError("REST page checkpoint has invalid page position")
            elif not isinstance(self.next_position, str) or not self.next_position:
                raise ValueError("REST page checkpoint has invalid cursor position")
        return self


@dataclass(frozen=True, slots=True)
class _RESTPage:
    rows: list[dict[str, Any]]
    checkpoint: RESTPageCheckpoint
    headers: Mapping[str, str]
    bytes_transferred: int
    concatenated_hash: str | None


def _rows_sha256(rows: list[dict[str, Any]]) -> str:
    """Hash canonical JSON rows without holding another copy of the whole page."""
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    for piece in encoder.iterencode(rows):
        digest.update(piece.encode("utf-8"))
    return digest.hexdigest()


def rest_access_scope_fingerprint() -> str:
    """Bind a page to the current request identity without storing raw identity data.

    The absence of a request scope remains an explicit, separate candidate
    scope. This fingerprint does not establish rights to the source.
    """
    tenant = get_current_tenant_id_or_none()
    cell = get_current_cell_id()
    scope = get_current_access_scope_or_none()
    if scope is not None:
        if (tenant is not None and tenant != scope.tenant_id) or (
            cell is not None and cell != scope.cell_id
        ):
            raise FetchError("REST access scope conflicts with tenant or cell")
        tenant, cell = scope.tenant_id, scope.cell_id
    return fingerprint(
        {
            "scope_version": "fabric.rest_request_access.v1",
            "has_tenant": tenant is not None,
            "tenant": tenant or "",
            "has_cell": cell is not None,
            "cell": cell or "",
            "has_access_scope": scope is not None,
            "principal_type": scope.principal_type if scope is not None else "",
            "user_sub": scope.user_sub if scope is not None else "",
            "spiffe_id": scope.spiffe_id if scope is not None else "",
            "delegation_jti": scope.delegation_jti if scope is not None else "",
            "roles": sorted(str(role.value) for role in scope.roles) if scope is not None else [],
            "max_pii_tier": str(scope.max_pii_tier.value) if scope is not None else "",
            "mfa_verified": scope.mfa_verified if scope is not None else False,
        }
    )


def rest_connection_scope_fingerprint(
    config: ConnectionConfig, *, schema_version: str = "fabric.rest_page_checkpoint.v2"
) -> str:
    """Bind source semantics while allowing a host-admitted capacity change.

    Earlier checkpoints retain their exact configuration binding. V2 excludes
    only response, JSON, decompression, row and page capacity headers; retry
    authority, operation deadline and all source semantics remain bound.
    This does not select or authorize the replacement resource profile.

    Args:
        config: The selected actual source configuration.
        schema_version: Version of the retained continuation.

    Returns:
        A digest of the corresponding connection scope.

    Raises:
        ValueError: If the checkpoint version is not supported.
    """
    if schema_version == "fabric.rest_page_checkpoint.v1":
        return config.cache_scope_fingerprint
    if schema_version != "fabric.rest_page_checkpoint.v2":
        raise ValueError("unsupported REST page checkpoint scope version")
    resource_headers = {
        "x-rest-maxresponsebytes",
        "x-rest-maxjsonbytes",
        "x-rest-maxdecompressedbytes",
        "x-rest-maxrows",
        "x-rest-maxpages",
    }
    payload = config.to_dict(redact=False)
    payload["headers"] = {
        name: value
        for name, value in config.headers.items()
        if name.casefold() not in resource_headers
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_rest_page_chunk(
    chunk: DataChunk[list[dict[str, Any]]],
    *,
    previous: RESTPageCheckpoint | None = None,
    connector_id: str | None = None,
    connection_scope: str | None = None,
    access_scope_fingerprint: str | None = None,
    operation_binding_sha256: str | None = None,
    query_key: str | None = None,
) -> RESTPageCheckpoint:
    """Recompute a REST page's row checksum and check its transport markers.

    Args:
        chunk: The page and its producer-issued continuation.
        previous: The actually retained preceding checkpoint, if available.
        connector_id: Actual selected connector, when known to the consumer.
        connection_scope: Digest of the selected connection, when known.
        access_scope_fingerprint: Digest of the active request identity, when known.
        operation_binding_sha256: Digest of the selected pagination profile, when known.
        query_key: Identity of the actual request, when known.

    Returns:
        Its validated candidate-grade checkpoint.

    Raises:
        FetchError: If the rows, position, count, or transport marker differ.

    The source snapshot and pagination coverage remain unverified assertions.
    A separately admitted source owner is needed to establish those properties.
    """
    try:
        if not isinstance(chunk.resume_token, str):
            raise ValueError("page checkpoint missing")
        checkpoint = RESTPageCheckpoint.model_validate_json(chunk.resume_token)
        if (
            not isinstance(chunk.data, list)
            or not all(isinstance(row, dict) for row in chunk.data)
            or chunk.chunk_index != checkpoint.page_index
            or chunk.row_count != len(chunk.data)
            or chunk.row_count != checkpoint.row_count
            or chunk.is_first != (chunk.chunk_index == 0)
            or chunk.is_last != checkpoint.terminal
            or chunk.total_chunks != (checkpoint.pages_seen if checkpoint.terminal else None)
            or (connector_id is not None and checkpoint.connector_id != connector_id)
            or (connection_scope is not None and checkpoint.connection_scope != connection_scope)
            or (
                access_scope_fingerprint is not None
                and checkpoint.access_scope_fingerprint != access_scope_fingerprint
            )
            or (
                operation_binding_sha256 is not None
                and checkpoint.operation_binding_sha256 != operation_binding_sha256
            )
            or (query_key is not None and checkpoint.query_key != query_key)
            or checkpoint.rows_sha256 != _rows_sha256(chunk.data)
        ):
            raise ValueError("page content or marker mismatch")
        if previous is not None:
            if (
                previous.terminal
                or checkpoint.schema_version != previous.schema_version
                or checkpoint.connector_id != previous.connector_id
                or checkpoint.connection_scope != previous.connection_scope
                or checkpoint.access_scope_fingerprint != previous.access_scope_fingerprint
                or checkpoint.operation_binding_sha256 != previous.operation_binding_sha256
                or checkpoint.attempt_admission != previous.attempt_admission
                or checkpoint.query_key != previous.query_key
                or checkpoint.pagination != previous.pagination
                or checkpoint.page_size != previous.page_size
                or checkpoint.snapshot != previous.snapshot
                or checkpoint.expires_at_unix != previous.expires_at_unix
                or checkpoint.page_index != previous.page_index + 1
                or checkpoint.rows_seen != previous.rows_seen + checkpoint.row_count
                or checkpoint.attempts_seen <= previous.attempts_seen
                or checkpoint.chain_sha256
                != hashlib.sha256(
                    bytes.fromhex(previous.chain_sha256) + bytes.fromhex(checkpoint.payload_sha256)
                ).hexdigest()
            ):
                raise ValueError("page chain or scope mismatch")
        elif (
            checkpoint.page_index != 0
            or checkpoint.rows_seen != checkpoint.row_count
            or checkpoint.chain_sha256
            != hashlib.sha256(bytes(32) + bytes.fromhex(checkpoint.payload_sha256)).hexdigest()
        ):
            raise ValueError("initial page chain mismatch or retained predecessor missing")
    except (TypeError, ValueError, UnicodeError, ValidationError) as exc:
        raise FetchError("REST page checksum or transport markers differ") from exc
    return checkpoint


@dataclass(slots=True)
class _RESTStreamControl:
    request: FetchRequest
    active: bool = True
    reading: bool = False
    pending_token: str | None = None
    rewind_pending: bool = False


def _is_rest_stream_control(value: object) -> TypeGuard[_RESTStreamControl]:
    return isinstance(value, _RESTStreamControl)


_REST_STREAM_STATE_KEY: _ConnectionStateKey[_RESTStreamControl] = _ConnectionStateKey(
    "rest_json_stream_control", _is_rest_stream_control
)


class _RestJsonRateState(TypedDict):
    rate_limit_remaining: int | None
    retry_after: float | None


def _is_rest_json_rate_state(value: object) -> TypeGuard[_RestJsonRateState]:
    if not isinstance(value, dict) or set(value) != {"rate_limit_remaining", "retry_after"}:
        return False
    remaining = value.get("rate_limit_remaining")
    retry_after = value.get("retry_after")
    return (remaining is None or type(remaining) is int) and (
        retry_after is None or (type(retry_after) is float and math.isfinite(retry_after))
    )


def _is_optional_client_session(
    value: object,
) -> TypeGuard[aiohttp.ClientSession | None]:
    return value is None or isinstance(value, aiohttp.ClientSession)


def _is_asyncio_lock(value: object) -> TypeGuard[asyncio.Lock]:
    return isinstance(value, asyncio.Lock)


_REST_JSON_RATE_STATE_KEY: _ConnectionStateKey[_RestJsonRateState] = _ConnectionStateKey(
    "rest_json", _is_rest_json_rate_state
)
_SESSION_STATE_KEY: _ConnectionStateKey[aiohttp.ClientSession | None] = _ConnectionStateKey(
    "session", _is_optional_client_session
)
_SESSION_LOCK_STATE_KEY: _ConnectionStateKey[asyncio.Lock] = _ConnectionStateKey(
    "_session_lock", _is_asyncio_lock
)


class _PageResponseEnvelope(TypedDict):
    """Mixed transport and parsed-JSON fields returned by one page request."""

    json: JsonValue
    _raw: bytes
    headers: Mapping[str, str]


_PageRequestResult = tuple[_PageResponseEnvelope, Mapping[str, str], int]
_PageRequest = Callable[
    [ConnectionHandle, aiohttp.ClientSession, str, dict[str, Any], dict[str, str]],
    Awaitable[_PageRequestResult],
]
PhysicalAttemptAuthorizer = Callable[[str, str, bool, str, str | None], Awaitable[None]]


@dataclass(slots=True)
class _PhysicalAttemptContext:
    request: FetchRequest
    authorizer: PhysicalAttemptAuthorizer | None
    logical_request_id: str
    operation_binding_sha256: str
    reserve_retry: Callable[[], None]
    sends: int = 0


_PHYSICAL_ATTEMPT_CONTEXT: ContextVar[_PhysicalAttemptContext | None] = ContextVar(
    "rest_json_physical_attempt", default=None
)

_PHYSICAL_AUTHORIZER_OVERRIDE: ContextVar[
    tuple[PhysicalAttemptAuthorizer, PhysicalAttemptAuthorizer] | None
] = ContextVar("rest_json_physical_authorizer_override", default=None)


@contextmanager
def bind_rest_physical_attempt_authorizers(
    data_authorizer: PhysicalAttemptAuthorizer,
    health_authorizer: PhysicalAttemptAuthorizer,
) -> Iterator[None]:
    """Bind durable send admission to this call without mutating a shared connector.

    The context is propagated through the connector's health check, fetch and
    transport callbacks. It is safe for concurrent ingestion calls because the
    long-lived connector instance is never modified.
    """
    if not callable(data_authorizer) or not callable(health_authorizer):
        raise TypeError("REST physical attempt authorizers must be callable")
    marker = _PHYSICAL_AUTHORIZER_OVERRIDE.set((data_authorizer, health_authorizer))
    try:
        yield
    finally:
        _PHYSICAL_AUTHORIZER_OVERRIDE.reset(marker)


class GenericRESTConnector(BaseConnector[list[dict[str, Any]]]):
    """Paginated JSON REST connector with auth, date filtering, and rate-limit awareness."""

    connector_id: ClassVar[str] = "reference.rest_json"
    _STATE_SESSION_KEY: ClassVar[str] = "session"
    _STATE_SESSION_LOCK_KEY: ClassVar[str] = "_session_lock"

    def __init__(
        self,
        *,
        attempt_authorizer: PhysicalAttemptAuthorizer | None = None,
        health_attempt_authorizer: PhysicalAttemptAuthorizer | None = None,
    ) -> None:
        # One long-lived wrapper retains the canonical rate and circuit owners
        # across calls; key selection follows the existing decorator identities.
        self._page_request = self._decorate_request(self._request_page_raw)
        self._canonical_page_request = self._page_request
        self._attempt_authorizer = attempt_authorizer
        self._health_attempt_authorizer = health_attempt_authorizer

    capabilities: ClassVar[ConnectorCapability] = (
        ConnectorCapability.FULL_FETCH
        | ConnectorCapability.DATE_RANGE_FILTER
        | ConnectorCapability.INCREMENTAL_FETCH
        | ConnectorCapability.RATE_LIMIT_AWARE
        | ConnectorCapability.STREAMING
    )

    metadata: ClassVar[ConnectorMetadataSpec] = ConnectorMetadataSpec(
        connector_id="rest_json",
        version="1.0.0",
        namespace="reference",
        source_name="Generic REST JSON API",
        source_organization="PolicyOS Reference",
        trust_level=TrustLevel.MEDIUM,
        quality_tier=QualityTier.SILVER,
        capabilities=capabilities_from_flags(
            ConnectorCapability.FULL_FETCH,
            ConnectorCapability.DATE_RANGE_FILTER,
            ConnectorCapability.INCREMENTAL_FETCH,
            ConnectorCapability.RATE_LIMIT_AWARE,
            ConnectorCapability.STREAMING,
        ),
    )

    # ------------------------------------------------------------------
    # REST-specific config parsing
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_rest_config(config: ConnectionConfig) -> _RestJsonConfig:
        pagination_raw = config.headers.get("X-REST-Pagination", "page_number")
        try:
            pagination = PaginationStrategy(pagination_raw)
        except ValueError as exc:
            raise ConfigurationError(
                message=f"Unknown pagination strategy: {pagination_raw}",
                connector_id="reference.rest_json",
                field="X-REST-Pagination",
            ) from exc
        return {
            "data_path": validate_data_path(config.headers.get("X-REST-DataPath", "data")),
            "pagination": pagination,
            "page_size": _positive_int_header(config.headers, "X-REST-PageSize", default=100),
            "page_param": config.headers.get("X-REST-PageParam", "page"),
            "page_size_param": config.headers.get("X-REST-PageSizeParam", "limit"),
            "cursor_param": config.headers.get("X-REST-CursorParam", "next_cursor"),
            "cursor_path": validate_data_path(config.headers.get("X-REST-CursorPath", "")),
            "date_start_param": config.headers.get("X-REST-DateStart", "start_date"),
            "date_end_param": config.headers.get("X-REST-DateEnd", "end_date"),
            "as_of_param": config.headers.get("X-REST-AsOf") or None,
            "max_response_bytes": _positive_int_header(
                config.headers,
                "X-REST-MaxResponseBytes",
                default=_DEFAULT_MAX_RESPONSE_BYTES,
            ),
            "max_json_bytes": _positive_int_header(
                config.headers,
                "X-REST-MaxJsonBytes",
                default=_DEFAULT_MAX_JSON_BYTES,
            ),
            "max_decompressed_bytes": _positive_int_header(
                config.headers,
                "X-REST-MaxDecompressedBytes",
                default=_DEFAULT_MAX_DECOMPRESSED_BYTES,
            ),
            "max_rows": _positive_int_header(
                config.headers,
                "X-REST-MaxRows",
                default=_DEFAULT_MAX_ROWS,
            ),
            "max_pages": _positive_int_header(
                config.headers,
                "X-REST-MaxPages",
                default=_DEFAULT_MAX_PAGES,
            ),
            "max_attempts": _optional_positive_int_header(config.headers, "X-REST-MaxAttempts"),
            "operation_timeout": _optional_timeout_header(config.headers),
            "snapshot_header": config.headers.get("X-REST-SnapshotHeader") or None,
        }

    @staticmethod
    def _strip_internal_headers(headers: Mapping[str, str]) -> dict[str, str]:
        return {k: v for k, v in headers.items() if not k.casefold().startswith("x-rest-")}

    def _build_auth_headers(self, config: ConnectionConfig) -> dict[str, str]:
        headers = self._strip_internal_headers(config.headers)
        if config.auth_method == "bearer":
            token = config.auth_credentials.get("token", "")
            headers["Authorization"] = f"Bearer {token}"
        elif config.auth_method == "api_key":
            key_name = config.auth_credentials.get("header", "X-API-Key")
            headers[key_name] = config.auth_credentials.get("key", "")
        return headers

    def physical_operation_binding(self, handle: ConnectionHandle, request: FetchRequest) -> str:
        """Hash the actual source and pagination plan without retaining credentials.

        A durable physical-attempt owner may bind this value to the operation
        before the first network call. Credentials configured as bearer or
        API-key authentication can rotate separately. Other headers remain
        bound because a generic connector cannot know their semantics.
        Changes to query interpretation or pagination require a new scope.
        """
        cfg = self._parse_rest_config(handle.config)
        page_size = request.page_size if request.page_size is not None else cfg["page_size"]
        if type(page_size) is not int or page_size <= 0:
            raise FetchError("REST page size must be positive", self.connector_id)
        auth_names: set[str] = set()
        if handle.config.auth_method == "bearer":
            auth_names.add("authorization")
        if handle.config.auth_method == "api_key":
            auth_names.add(handle.config.auth_credentials.get("header", "X-API-Key").casefold())
        public_headers = sorted(
            (name.casefold(), value)
            for name, value in handle.config.headers.items()
            if not name.casefold().startswith("x-rest-") and name.casefold() not in auth_names
        )
        return fingerprint(
            {
                "schema": "fabric.rest_physical_operation.v1",
                "connector_id": self.connector_id,
                "source_url": handle.config.url,
                "source_profile": handle.config.source_profile_fingerprint or "",
                "auth_method": handle.config.auth_method or "",
                "request_scope": rest_access_scope_fingerprint(),
                "query_key": request.query_key,
                "headers": public_headers,
                "pagination": cfg["pagination"].value,
                "page_size": page_size,
                "page_param": cfg["page_param"],
                "page_size_param": cfg["page_size_param"],
                "cursor_param": cfg["cursor_param"],
                "data_path": cfg["data_path"],
                "cursor_path": cfg["cursor_path"],
                "date_start_param": cfg["date_start_param"],
                "date_end_param": cfg["date_end_param"],
                "as_of_param": cfg["as_of_param"] or "",
                "snapshot_header": cfg["snapshot_header"] or "",
            }
        )

    async def _authorize_http_attempt(
        self,
        handle: ConnectionHandle,
        *,
        url: str,
        params: Mapping[str, object],
        headers: Mapping[str, str] | None,
        query_key: str,
        retryable: bool,
        purpose: str,
        logical_request_id: str,
        operation_binding_digest: str | None,
        authorizer: PhysicalAttemptAuthorizer,
    ) -> None:
        """Consult the caller's durable owner immediately before one HTTP request."""
        request_digest = fingerprint(
            {
                "method": "GET",
                "url": url,
                "connection_scope": handle.config.cache_scope_fingerprint,
                "access_scope_fingerprint": rest_access_scope_fingerprint(),
                "query_key": query_key,
                "params": dict(params),
                "headers": dict(headers or {}),
                "purpose": purpose,
            }
        )
        try:
            await authorizer(
                str(uuid4()),
                request_digest,
                retryable,
                logical_request_id,
                operation_binding_digest,
            )
        except Exception as exc:
            raise _physical_attempt_refusal(
                "REST physical attempt admission failed", self.connector_id
            ) from exc

    def _effective_physical_authorizers(
        self,
    ) -> tuple[PhysicalAttemptAuthorizer | None, PhysicalAttemptAuthorizer | None]:
        override = _PHYSICAL_AUTHORIZER_OVERRIDE.get()
        return (
            override
            if override is not None
            else (
                self._attempt_authorizer,
                self._health_attempt_authorizer,
            )
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        data_authorizer, health_authorizer = self._effective_physical_authorizers()
        if data_authorizer is not None or health_authorizer is not None:
            require_canonical_rest_page_owner(self)
        if not config.url:
            raise ConfigurationError(
                message="base_url is required",
                connector_id=self.connector_id,
                field="url",
            )
        handle = self._create_handle(config)
        handle._setdefault_typed_state(
            _REST_JSON_RATE_STATE_KEY,
            {"rate_limit_remaining": None, "retry_after": None},
        )
        handle._set_typed_state(_SESSION_STATE_KEY, None)
        handle._set_typed_state(_SESSION_LOCK_STATE_KEY, asyncio.Lock())
        return handle

    async def disconnect(self, handle: ConnectionHandle) -> None:
        lock = self._session_lock(handle)
        async with lock:
            session = handle._read_typed_state_or_default(_SESSION_STATE_KEY, None)
            if session is not None and not session.closed:
                await session.close()
            handle._set_typed_state(_SESSION_STATE_KEY, None)

    def _session_lock(self, handle: ConnectionHandle) -> asyncio.Lock:
        return handle._setdefault_typed_state(_SESSION_LOCK_STATE_KEY, asyncio.Lock())

    async def _get_session(self, handle: ConnectionHandle) -> aiohttp.ClientSession:
        lock = self._session_lock(handle)
        async with lock:
            session = handle._read_typed_state_or_default(_SESSION_STATE_KEY, None)
            if session is None or session.closed:
                timeout = aiohttp.ClientTimeout(total=handle.config.timeout_seconds)
                session = aiohttp.ClientSession(timeout=timeout)
                handle._set_typed_state(_SESSION_STATE_KEY, session)
            return session

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------
    @with_retry(max_attempts=3, base_delay=1.0)
    @with_circuit_breaker()
    async def health_check(self, handle: ConnectionHandle) -> HealthStatus:
        data_authorizer, health_authorizer = self._effective_physical_authorizers()
        if data_authorizer is not None or health_authorizer is not None:
            require_canonical_rest_page_owner(self)
        start = time.monotonic()
        headers = self._build_auth_headers(handle.config)
        try:
            session = await self._get_session(handle)
            if data_authorizer is not None and health_authorizer is None:
                raise FetchError(
                    "REST health attempt lacks durable authorization", self.connector_id
                )
            request_options: dict[str, Any] = {}
            if health_authorizer is not None:

                async def admit_health_send(
                    actual: aiohttp.ClientRequest,
                    handler: Callable[[aiohttp.ClientRequest], Awaitable[aiohttp.ClientResponse]],
                ) -> aiohttp.ClientResponse:
                    await self._authorize_http_attempt(
                        handle,
                        url=str(actual.url),
                        params={},
                        headers=actual.headers,
                        query_key="health_check",
                        retryable=True,
                        purpose="health_check",
                        logical_request_id=fingerprint(
                            {"connector_id": handle.connector_id, "purpose": "health_check"}
                        ),
                        operation_binding_digest=None,
                        authorizer=health_authorizer,
                    )
                    return await handler(actual)

                request_options = {
                    "middlewares": (admit_health_send,),
                    "allow_redirects": False,
                }
            async with session.get(handle.config.url, headers=headers, **request_options) as resp:
                latency = (time.monotonic() - start) * 1000
                remaining = resp.headers.get("X-RateLimit-Remaining")
                return HealthStatus(
                    healthy=(resp.status < 400),
                    message=f"HTTP {resp.status}",
                    latency_ms=round(latency, 2),
                    rate_limit_remaining=int(remaining) if remaining else None,
                )
        except Exception as exc:
            return HealthStatus(healthy=False, message=str(exc))

    # ------------------------------------------------------------------
    # Core fetch with pagination loop
    # ------------------------------------------------------------------
    def _read_checkpoint(
        self,
        token: str,
        *,
        handle: ConnectionHandle,
        request: FetchRequest,
        cfg: _RestJsonConfig,
        page_size: int,
    ) -> RESTPageCheckpoint:
        data_authorizer, _ = self._effective_physical_authorizers()
        if len(token.encode("utf-8")) > cfg["max_json_bytes"]:
            raise FetchError("REST continuation exceeds its configured bound", self.connector_id)
        try:
            checkpoint = RESTPageCheckpoint.model_validate_json(token)
        except (ValidationError, ValueError) as exc:
            raise FetchError("Invalid REST continuation", self.connector_id) from exc
        if (
            checkpoint.connector_id != self.connector_id
            or checkpoint.connection_scope
            != rest_connection_scope_fingerprint(
                handle.config, schema_version=checkpoint.schema_version
            )
            or checkpoint.access_scope_fingerprint != rest_access_scope_fingerprint()
            or checkpoint.operation_binding_sha256
            != self.physical_operation_binding(handle, request)
            or checkpoint.attempt_admission
            != ("consumer_asserted" if data_authorizer is not None else "not_established")
            or checkpoint.query_key != request.query_key
            or checkpoint.pagination != cfg["pagination"].value
            or checkpoint.page_size != page_size
            or checkpoint.pages_seen > cfg["max_pages"]
            or checkpoint.rows_seen > cfg["max_rows"]
            or (cfg["max_attempts"] is not None and checkpoint.attempts_seen > cfg["max_attempts"])
            or (cfg["operation_timeout"] is None) != (checkpoint.expires_at_unix is None)
            or not cfg["snapshot_header"]
            or not checkpoint.snapshot
        ):
            raise FetchError(
                "REST continuation does not match the source scope or snapshot", self.connector_id
            )
        return checkpoint

    async def _iter_pages(
        self, handle: ConnectionHandle, request: FetchRequest
    ) -> AsyncIterator[_RESTPage]:
        """Read each response once, yielding before requesting the next page."""
        data_authorizer, _ = self._effective_physical_authorizers()
        if data_authorizer is not None:
            require_canonical_rest_page_owner(self)
        cfg = self._parse_rest_config(handle.config)
        headers = self._build_auth_headers(handle.config)
        start = time.monotonic()
        access_scope_fingerprint = rest_access_scope_fingerprint()
        operation_binding = self.physical_operation_binding(handle, request)
        page_size = request.page_size if request.page_size is not None else cfg["page_size"]
        if type(page_size) is not int or page_size <= 0:
            raise FetchError("REST page size must be positive", self.connector_id)
        checkpoint = (
            self._read_checkpoint(
                request.page_token, handle=handle, request=request, cfg=cfg, page_size=page_size
            )
            if request.page_token is not None
            else None
        )
        if checkpoint is not None and checkpoint.terminal:
            raise FetchError(
                "A terminal REST checkpoint cannot establish currentness; start a new scan",
                self.connector_id,
            )
        if checkpoint is not None and cfg["max_attempts"] is not None and data_authorizer is None:
            # The last successful page cannot account for attempts that may
            # have failed later. Reusing its count would silently restore slots.
            raise FetchError(
                "Resuming a bounded REST attempt budget requires durable attempt admission",
                self.connector_id,
            )
        pages_seen = checkpoint.pages_seen if checkpoint else 0
        rows_seen = checkpoint.rows_seen if checkpoint else 0
        attempts_seen = checkpoint.attempts_seen if checkpoint else 0
        expected_snapshot = checkpoint.snapshot if checkpoint else None
        chain = bytes.fromhex(checkpoint.chain_sha256) if checkpoint else bytes(32)
        page_number = (
            int(checkpoint.next_position)
            if checkpoint and cfg["pagination"] == PaginationStrategy.PAGE_NUMBER
            else 1
        )
        cursor = (
            str(checkpoint.next_position)
            if checkpoint and cfg["pagination"] == PaginationStrategy.CURSOR
            else None
        )
        expires = (
            checkpoint.expires_at_unix
            if checkpoint
            else (
                time.time() + cfg["operation_timeout"]
                if cfg["operation_timeout"] is not None
                else None
            )
        )
        # The exact concatenated legacy digest cannot be reconstructed from an opaque
        # checkpoint. Resumed segments expose their explicit hash chain instead.
        concatenated = hashlib.sha256() if checkpoint is None else None
        params: dict[str, Any] = {cfg["page_size_param"]: page_size}
        position_param = (
            cfg["page_param"]
            if cfg["pagination"] == PaginationStrategy.PAGE_NUMBER
            else cfg["cursor_param"]
        )
        generated_names = {cfg["page_size_param"], position_param}
        if len(generated_names) != 2:
            raise FetchError("REST generated request parameter names collide", self.connector_id)

        def add_generated_param(name: str, value: str) -> None:
            if name in generated_names:
                raise FetchError(
                    "REST generated request parameter names collide", self.connector_id
                )
            generated_names.add(name)
            params[name] = value

        if request.date_start:
            add_generated_param(cfg["date_start_param"], request.date_start.isoformat())
        if request.date_end:
            add_generated_param(cfg["date_end_param"], request.date_end.isoformat())
        if request.as_of:
            as_of_param = cfg["as_of_param"]
            if as_of_param is None:
                raise FetchError(
                    "REST source has no declared as-of query parameter", self.connector_id
                )
            add_generated_param(as_of_param, request.as_of.isoformat())
        if request.incremental_since:
            add_generated_param("since", request.incremental_since.value)
        reserved_keys = generated_names | {cfg["page_param"], cfg["cursor_param"]}
        for key, values in request.filters:
            if values:
                if key in reserved_keys:
                    raise FetchError(
                        "REST request filter conflicts with reserved parameters",
                        connector_id=self.connector_id,
                        dataset_id=request.dataset_id,
                    )
                params[key] = ",".join(str(value) for value in values)
        state = handle._setdefault_typed_state(
            _REST_JSON_RATE_STATE_KEY,
            {"rate_limit_remaining": None, "retry_after": None},
        )
        state["rate_limit_remaining"] = None
        state["retry_after"] = None
        rate_limit_rps = handle.config.rate_limit_rps
        if rate_limit_rps is not None:
            _validate_rate_limit_rps(rate_limit_rps)
        if expires is None:
            session = await self._get_session(handle)
        else:
            remaining = expires - time.time()
            if cfg["operation_timeout"] is not None:
                remaining = min(remaining, cfg["operation_timeout"] - (time.monotonic() - start))
            if remaining <= 0:
                raise FetchError("REST operation deadline exceeded", self.connector_id)
            try:
                session = await asyncio.wait_for(self._get_session(handle), timeout=remaining)
            except TimeoutError as exc:
                raise FetchError("REST operation deadline exceeded", self.connector_id) from exc
        retry_policy = RetryPolicy(
            max_attempts=max(1, int(handle.config.max_retries)),
            base_delay=handle.config.retry_delay_seconds,
            max_delay=max(60.0, handle.config.retry_delay_seconds),
        )
        seen_cursors: set[str] = {cursor} if cursor is not None else set()
        last_outcome_unknown = False

        def observe_attempt_error(error: Exception, _attempt: int, _maximum: int) -> None:
            nonlocal last_outcome_unknown
            status = getattr(error, "status", None) or getattr(error, "status_code", None)
            last_outcome_unknown = (
                status is None
                and not isinstance(error, RateLimitError)
                and isinstance(error, (aiohttp.ClientError, TimeoutError, OSError))
            )

        def reserve_transport_retry() -> None:
            nonlocal attempts_seen
            if cfg["max_attempts"] is not None and attempts_seen >= cfg["max_attempts"]:
                raise _physical_attempt_refusal(
                    "REST operation attempt budget exhausted", self.connector_id
                )
            attempts_seen += 1

        async def request_page(
            handle: ConnectionHandle, *, request: FetchRequest
        ) -> _PageRequestResult:
            nonlocal attempts_seen, last_outcome_unknown
            if last_outcome_unknown and request.retryable is not True:
                raise FetchError(
                    "REST retry after unknown outcome requires explicit permission",
                    self.connector_id,
                )
            if cfg["max_attempts"] is not None and attempts_seen >= cfg["max_attempts"]:
                raise FetchError("REST operation attempt budget exhausted", self.connector_id)
            attempts_seen += 1
            data_authorizer, _ = self._effective_physical_authorizers()
            context = _PhysicalAttemptContext(
                request,
                data_authorizer,
                fingerprint(
                    {
                        "connector_id": handle.connector_id,
                        "query_key": request.query_key,
                        "pagination": cfg["pagination"].value,
                        "position": page_number
                        if cfg["pagination"] == PaginationStrategy.PAGE_NUMBER
                        else cursor,
                        "purpose": "fetch_page",
                    }
                ),
                operation_binding,
                reserve_transport_retry,
            )
            marker = _PHYSICAL_ATTEMPT_CONTEXT.set(context)
            try:
                result = await self._page_request(
                    handle, session, handle.config.url, params, headers
                )
            finally:
                _PHYSICAL_ATTEMPT_CONTEXT.reset(marker)
            last_outcome_unknown = False
            return result

        while True:
            if rest_access_scope_fingerprint() != access_scope_fingerprint:
                raise FetchError("REST active request scope changed", self.connector_id)
            if pages_seen >= cfg["max_pages"]:
                raise FetchError(
                    message=f"REST pagination exceeded safe page limit ({cfg['max_pages']})",
                    connector_id=self.connector_id,
                    request_params={"url": handle.config.url, "max_pages": cfg["max_pages"]},
                )
            if cfg["pagination"] == PaginationStrategy.PAGE_NUMBER:
                params[cfg["page_param"]] = str(page_number)
            elif cursor is not None:
                params[cfg["cursor_param"]] = cursor
            try:
                if expires is None:
                    body, resp_headers, bytes_xferred = await retry_policy.execute(
                        request_page, handle, request=request, on_error=observe_attempt_error
                    )
                else:
                    # The clock-bound envelope covers all retries and their delay,
                    # and is carried forward by a resumed checkpoint.
                    remaining = expires - time.time()
                    if cfg["operation_timeout"] is not None:
                        remaining = min(
                            remaining, cfg["operation_timeout"] - (time.monotonic() - start)
                        )
                    if remaining <= 0:
                        raise TimeoutError("REST operation deadline exceeded")
                    body, resp_headers, bytes_xferred = await asyncio.wait_for(
                        retry_policy.execute(
                            request_page, handle, request=request, on_error=observe_attempt_error
                        ),
                        timeout=remaining,
                    )
            except (RetryExhaustedError, RateLimitError, aiohttp.ClientError, TimeoutError) as exc:
                raise FetchError(
                    message=f"REST page request failed ({type(exc).__name__})",
                    connector_id=self.connector_id,
                    dataset_id=request.dataset_id,
                ) from exc
            if expires is not None and (
                time.time() >= expires
                or (
                    cfg["operation_timeout"] is not None
                    and time.monotonic() - start >= cfg["operation_timeout"]
                )
            ):
                raise FetchError("REST operation deadline exceeded", self.connector_id)
            if rest_access_scope_fingerprint() != access_scope_fingerprint:
                raise FetchError("REST active request scope changed", self.connector_id)
            snapshot = resp_headers.get(cfg["snapshot_header"]) if cfg["snapshot_header"] else None
            if cfg["snapshot_header"] and (
                not snapshot or (expected_snapshot is not None and snapshot != expected_snapshot)
            ):
                raise FetchError(
                    "REST source snapshot is missing or changed",
                    self.connector_id,
                    request.dataset_id,
                )
            if expected_snapshot is None:
                expected_snapshot = snapshot
            rl = resp_headers.get("X-RateLimit-Remaining")
            if rl is not None:
                try:
                    state["rate_limit_remaining"] = int(rl)
                except ValueError:
                    state["rate_limit_remaining"] = None
            try:
                page_data = _extract_nested(body["json"], cfg["data_path"])
            except (KeyError, TypeError) as exc:
                raise FetchError(
                    message=f"Data extraction failed at path '{cfg['data_path']}': {exc}",
                    connector_id=self.connector_id,
                    request_params={"data_path": cfg["data_path"]},
                ) from exc
            if not isinstance(page_data, list):
                raise FetchError(
                    message=f"Data path '{cfg['data_path']}' did not resolve to a row list",
                    connector_id=self.connector_id,
                    request_params={"data_path": cfg["data_path"]},
                )
            if not _is_json_object_list(page_data):
                raise FetchError(
                    message=f"Data path '{cfg['data_path']}' returned non-object rows",
                    connector_id=self.connector_id,
                    request_params={"data_path": cfg["data_path"]},
                )
            if rows_seen + len(page_data) > cfg["max_rows"]:
                raise FetchError(
                    message=f"REST row count exceeds safe limit ({cfg['max_rows']})",
                    connector_id=self.connector_id,
                    request_params={"url": handle.config.url, "max_rows": cfg["max_rows"]},
                )
            if cfg["pagination"] == PaginationStrategy.PAGE_NUMBER:
                has_more = len(page_data) >= page_size
                next_position: int | str | None = page_number + 1 if has_more else None
            else:
                # An empty page may still have a valid continuation.
                next_cursor = self._extract_cursor(body["json"], cfg)
                if next_cursor is not None:
                    if next_cursor in seen_cursors:
                        raise FetchError(
                            "REST cursor pagination repeated a cursor", self.connector_id
                        )
                    seen_cursors.add(next_cursor)
                has_more = next_cursor is not None
                next_position = next_cursor
            page_digest = hashlib.sha256(body["_raw"]).digest()
            chain = hashlib.sha256(chain + page_digest).digest()
            if concatenated is not None:
                concatenated.update(body["_raw"])
            try:
                rows_digest = _rows_sha256(page_data)
            except (TypeError, ValueError, UnicodeError) as exc:
                raise FetchError("REST page rows cannot be hashed", self.connector_id) from exc
            pages_seen += 1
            rows_seen += len(page_data)
            result_checkpoint = RESTPageCheckpoint(
                schema_version=(
                    checkpoint.schema_version
                    if checkpoint is not None
                    else "fabric.rest_page_checkpoint.v2"
                ),
                connector_id=self.connector_id,
                connection_scope=rest_connection_scope_fingerprint(
                    handle.config,
                    schema_version=(
                        checkpoint.schema_version
                        if checkpoint is not None
                        else "fabric.rest_page_checkpoint.v2"
                    ),
                ),
                access_scope_fingerprint=access_scope_fingerprint,
                operation_binding_sha256=operation_binding,
                query_key=request.query_key,
                pagination=cfg["pagination"].value,
                page_size=page_size,
                page_index=pages_seen - 1,
                next_position=next_position,
                pages_seen=pages_seen,
                rows_seen=rows_seen,
                attempts_seen=attempts_seen,
                expires_at_unix=expires,
                snapshot=expected_snapshot,
                payload_sha256=page_digest.hex(),
                rows_sha256=rows_digest,
                row_count=len(page_data),
                chain_sha256=chain.hex(),
                terminal=not has_more,
                attempt_admission=(
                    "consumer_asserted" if data_authorizer is not None else "not_established"
                ),
            )
            # Drop transport bytes before handing the current page to a consumer.
            del body
            yield _RESTPage(
                rows=page_data,
                checkpoint=result_checkpoint,
                headers=resp_headers,
                bytes_transferred=bytes_xferred,
                concatenated_hash=("sha256:" + concatenated.hexdigest()) if concatenated else None,
            )
            if not has_more:
                break
            if cfg["pagination"] == PaginationStrategy.PAGE_NUMBER:
                page_number += 1
            else:
                cursor = str(next_position)

    async def fetch(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> FetchResult[list[dict[str, Any]]]:
        """Materialize the existing bounded fetch; use fetch_stream for pagewise delivery."""
        if request.page_token is not None:
            raise FetchError(
                "A resumed REST suffix is not a complete materialized fetch", self.connector_id
            )
        start = time.monotonic()
        rows: list[dict[str, Any]] = []
        total_bytes = 0
        first_headers: Mapping[str, str] = {}
        last_page: _RESTPage | None = None
        async for page in self._iter_pages(handle, request):
            if last_page is None:
                first_headers = page.headers
            rows.extend(page.rows)
            total_bytes += page.bytes_transferred
            last_page = page
        if (
            last_page is None
            or not last_page.checkpoint.terminal
            or last_page.concatenated_hash is None
        ):
            raise FetchError(
                "REST materialized fetch did not reach its terminal page", self.connector_id
            )
        fetched_at = datetime.now(UTC)
        version_headers = first_headers if last_page.checkpoint.pages_seen == 1 else {}
        version = self._build_version(
            content_hash=last_page.concatenated_hash,
            etag=version_headers.get("ETag"),
            last_modified=version_headers.get("Last-Modified"),
            fetched_at=fetched_at,
        )
        flags = {"source_completeness_not_established"}
        if last_page.checkpoint.pages_seen > 1 and last_page.checkpoint.snapshot is None:
            flags.add("source_snapshot_not_established")
        return FetchResult(
            data=rows,
            row_count=len(rows),
            schema_id=make_schema_id(self.connector_id, request.dataset_id),
            schema_version="1.0.0",
            version=version,
            fetched_at=fetched_at,
            source_updated_at=version.timestamp
            if version.strategy is VersionStrategy.TIMESTAMP
            else None,
            # FetchResult cannot encode an unknown denominator. The conservative
            # lower bound matches the existing federation projection; the quality
            # flag preserves that this is an unknown, not an observed zero.
            completeness=0.0,
            quality_flags=frozenset(flags),
            quality_tier=QualityTier.SILVER,
            fetch_duration_ms=round((time.monotonic() - start) * 1000, 2),
            bytes_transferred=total_bytes,
        )

    async def fetch_stream(
        self, handle: ConnectionHandle, request: FetchRequest
    ) -> AsyncIterator[DataChunk[list[dict[str, Any]]]]:
        """Yield real pages; saved checkpoints bind scope and provider snapshot.

        Pagination exhaustion and a provider marker are candidate-grade facts.
        Independent source inventory and rights remain separate admission checks.
        """
        old = handle.get_state("rest_json_stream_control")
        if isinstance(old, _RESTStreamControl) and old.active:
            raise FetchError("REST handle already owns an active stream", self.connector_id)
        control = _RESTStreamControl(request=request)
        handle._set_typed_state(_REST_STREAM_STATE_KEY, control)
        current = request
        try:
            while True:
                restart = False
                pages = self._iter_pages(handle, current)
                try:
                    while True:
                        control.reading = True
                        try:
                            page = await anext(pages)
                        except StopAsyncIteration:
                            break
                        finally:
                            control.reading = False
                        c = page.checkpoint
                        yield DataChunk(
                            data=page.rows,
                            chunk_index=c.page_index,
                            row_count=len(page.rows),
                            bytes_size=page.bytes_transferred,
                            is_first=c.page_index == 0,
                            is_last=c.terminal,
                            total_chunks=c.pages_seen if c.terminal else None,
                            resume_token=c.model_dump_json(),
                        )
                        if control.rewind_pending:
                            current = request.with_pagination(page_token=control.pending_token)
                            control.rewind_pending = False
                            restart = True
                            break
                finally:
                    await pages.aclose()
                if not restart:
                    break
        finally:
            control.active = False

    async def rewind_stream(self, handle: ConnectionHandle, checkpoint: StreamCheckpoint) -> None:
        """Rewind only to a bound source snapshot, never blindly skip changed pages."""
        control = handle.get_state("rest_json_stream_control")
        if not isinstance(control, _RESTStreamControl) or not control.active:
            raise FetchError("No active REST stream to rewind", self.connector_id)
        if control.reading:
            raise FetchError("REST stream is reading; rewind was not applied", self.connector_id)
        if (
            checkpoint.connector_id != self.connector_id
            or checkpoint.dataset_id != control.request.dataset_id
        ):
            raise FetchError("REST checkpoint belongs to another source", self.connector_id)
        if checkpoint.metadata.get("frontier_committed") is False:
            control.pending_token = None
        else:
            if checkpoint.resume_token is None:
                raise FetchError(
                    "REST checkpoint lacks a source-bound continuation", self.connector_id
                )
            cfg = self._parse_rest_config(handle.config)
            size = (
                control.request.page_size
                if control.request.page_size is not None
                else cfg["page_size"]
            )
            saved = self._read_checkpoint(
                checkpoint.resume_token,
                handle=handle,
                request=control.request,
                cfg=cfg,
                page_size=size,
            )
            if saved.page_index != checkpoint.offset:
                raise FetchError(
                    "REST checkpoint offset disagrees with its continuation", self.connector_id
                )
            control.pending_token = checkpoint.resume_token
        control.rewind_pending = True

    def _extract_cursor(self, body: JsonValue, cfg: _RestJsonConfig) -> str | None:
        cursor_path = cfg.get("cursor_path") or ""
        if cursor_path:
            try:
                cursor_value = _extract_nested(body, cursor_path)
            except KeyError:
                cursor_value = None
        else:
            if not isinstance(body, dict):
                raise AttributeError(f"'{type(body).__name__}' object has no attribute 'get'")
            cursor_value = body.get(cfg["cursor_param"])
        if cursor_value is None or cursor_value == "":
            return None
        return str(cursor_value)

    def _build_version(
        self,
        *,
        content_hash: str,
        etag: str | None,
        last_modified: str | None,
        fetched_at: datetime,
    ) -> DataVersion:
        if etag:
            return DataVersion(
                strategy=VersionStrategy.ETAG,
                value=etag,
                timestamp=fetched_at,
                content_hash=content_hash,
            )

        parsed_last_modified = _http_date.parse_http_datetime(last_modified)
        if parsed_last_modified is not None:
            return DataVersion(
                strategy=VersionStrategy.TIMESTAMP,
                value=parsed_last_modified.isoformat(),
                timestamp=parsed_last_modified,
                content_hash=content_hash,
            )

        return DataVersion(
            strategy=VersionStrategy.CONTENT_HASH,
            value=content_hash,
            timestamp=fetched_at,
            content_hash=content_hash,
        )

    def _decorate_request(self, func: _PageRequest) -> _PageRequest:
        def rate_for_handle(
            handle: ConnectionHandle, *_args: object, **_kwargs: object
        ) -> float | None:
            return handle.config.rate_limit_rps

        wrapped = with_rate_limit(rate_limit_rps=rate_for_handle)(func)
        return with_circuit_breaker()(wrapped)

    async def _request_page_raw(
        self,
        handle: ConnectionHandle,
        session: aiohttp.ClientSession,
        url: str,
        params: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> _PageRequestResult:
        context = _PHYSICAL_ATTEMPT_CONTEXT.get()
        data_authorizer, _ = self._effective_physical_authorizers()
        if data_authorizer is not None and context is None:
            raise FetchError("REST physical attempt lacks its operation context", self.connector_id)
        request_options: dict[str, Any] = {}
        if context is not None:

            async def admit_send(
                actual: aiohttp.ClientRequest,
                handler: Callable[[aiohttp.ClientRequest], Awaitable[aiohttp.ClientResponse]],
            ) -> aiohttp.ClientResponse:
                if context.sends:
                    if context.request.retryable is not True:
                        raise _physical_attempt_refusal(
                            "REST retry after unknown outcome requires explicit permission",
                            self.connector_id,
                        )
                    context.reserve_retry()
                context.sends += 1
                if context.authorizer is not None:
                    await self._authorize_http_attempt(
                        handle,
                        url=str(actual.url),
                        params={},
                        headers=actual.headers,
                        query_key=context.request.query_key,
                        retryable=context.request.retryable is True,
                        purpose="fetch_page",
                        logical_request_id=context.logical_request_id,
                        operation_binding_digest=context.operation_binding_sha256,
                        authorizer=context.authorizer,
                    )
                return await handler(actual)

            # aiohttp can replay an idempotent request inside a single get().
            # Its supported per-request middleware runs for every such send.
            # Redirects need their own source admission and are not automatic.
            request_options = {"middlewares": (admit_send,), "allow_redirects": False}
        async with session.get(
            url,
            params=params,
            headers=headers,
            **request_options,
        ) as resp:
            response_headers = CIMultiDict(resp.headers)
            if resp.status == 429:
                retry_after_header = resp.headers.get("Retry-After")
                retry_after = parse_retry_after_header(retry_after_header)
                if retry_after is not None and not math.isfinite(retry_after):
                    raise FetchError(
                        message="Retry-After header is not a finite duration",
                        connector_id=self.connector_id,
                    )
                state = handle._setdefault_typed_state(
                    _REST_JSON_RATE_STATE_KEY,
                    {"rate_limit_remaining": None, "retry_after": None},
                )
                state["retry_after"] = retry_after
                rl = resp.headers.get("X-RateLimit-Remaining")
                try:
                    remaining = int(rl) if rl else None
                except ValueError:
                    remaining = None
                state["rate_limit_remaining"] = remaining
                raise RateLimitError(
                    connector_id=self.connector_id,
                    retry_after=int(retry_after) if retry_after is not None else None,
                    limit_remaining=remaining or 0,
                )

            if resp.status != 200:
                error = FetchError(
                    message=f"HTTP {resp.status}",
                    connector_id=self.connector_id,
                    request_params={"status_code": resp.status, "url": url},
                )
                error.status_code = resp.status  # type: ignore[attr-defined]
                raise error

            cfg = self._parse_rest_config(handle.config)
            raw = await read_bounded_response_body(
                resp,
                connector_id=self.connector_id,
                url=url,
                max_response_bytes=cfg["max_response_bytes"],
                max_decompressed_bytes=min(cfg["max_decompressed_bytes"], cfg["max_json_bytes"]),
                require_chunked=True,
            )
            bytes_xferred = len(raw)
            if len(raw) > cfg["max_json_bytes"]:
                raise FetchError(
                    message=(
                        "REST JSON body exceeds safe limit "
                        f"({len(raw)} > {cfg['max_json_bytes']} bytes)"
                    ),
                    connector_id=self.connector_id,
                    request_params={"url": url},
                )
            try:
                body_json = json.loads(
                    raw, object_pairs_hook=_strict_json_object, parse_constant=_reject_json_constant
                )
            except (ValueError, UnicodeError) as exc:
                raise FetchError(
                    message=f"JSON decode failed: {exc}",
                    connector_id=self.connector_id,
                    request_params={"url": url},
                ) from exc

        return (
            {
                "json": body_json,
                "_raw": raw,
                "headers": response_headers,
            },
            response_headers,
            bytes_xferred,
        )

    # ------------------------------------------------------------------
    # Config validation
    # ------------------------------------------------------------------
    @classmethod
    def validate_config(cls, config: ConnectionConfig) -> ValidationResult:
        issues: list[ValidationIssue] = []
        if not config.url:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.ERROR,
                    message="url (base_url) is required",
                    field="url",
                )
            )
        pagination = config.headers.get("X-REST-Pagination", "page_number")
        if pagination not in ("page_number", "cursor"):
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.ERROR,
                    message=f"Unknown pagination strategy: {pagination}",
                    field="X-REST-Pagination",
                )
            )
        for field_name, header_name, path_default in (
            ("data_path", "X-REST-DataPath", "data"),
            ("cursor_path", "X-REST-CursorPath", ""),
        ):
            try:
                validate_data_path(config.headers.get(header_name, path_default))
            except UnsafeDataPathError as exc:
                issues.append(
                    ValidationIssue(
                        severity=ValidationSeverity.ERROR,
                        message=str(exc),
                        field=field_name,
                    )
                )
        for header_name, limit_default in (
            ("X-REST-PageSize", 100),
            ("X-REST-MaxResponseBytes", _DEFAULT_MAX_RESPONSE_BYTES),
            ("X-REST-MaxJsonBytes", _DEFAULT_MAX_JSON_BYTES),
            ("X-REST-MaxDecompressedBytes", _DEFAULT_MAX_DECOMPRESSED_BYTES),
            ("X-REST-MaxRows", _DEFAULT_MAX_ROWS),
            ("X-REST-MaxPages", _DEFAULT_MAX_PAGES),
        ):
            try:
                _positive_int_header(config.headers, header_name, default=limit_default)
            except ConfigurationError as exc:
                issues.append(
                    ValidationIssue(
                        severity=ValidationSeverity.ERROR,
                        message=exc.message,
                        field=header_name,
                    )
                )
        try:
            _optional_positive_int_header(config.headers, "X-REST-MaxAttempts")
            _optional_timeout_header(config.headers)
        except ConfigurationError as exc:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.ERROR,
                    message=exc.message,
                    field=exc.field,
                )
            )
        if issues:
            return ValidationResult.failure(*issues)
        return ValidationResult.success()


_REST_PAGE_OWNER_METHODS = (
    "__init__",
    "_parse_rest_config",
    "_strip_internal_headers",
    "_build_auth_headers",
    "physical_operation_binding",
    "_authorize_http_attempt",
    "_create_handle",
    "connect",
    "disconnect",
    "_session_lock",
    "_get_session",
    "health_check",
    "_read_checkpoint",
    "_iter_pages",
    "fetch_stream",
    "rewind_stream",
    "_extract_cursor",
    "_build_version",
    "_decorate_request",
    "_request_page_raw",
)


def require_canonical_rest_page_owner(connector: GenericRESTConnector) -> None:
    """Require the producer used for admitted REST pages to retain its semantics.

    Metadata-only subclasses are supported. A replacement implementation needs
    its own producer and verification contract; inheriting one method while
    changing another must not silently inherit this owner's verification.

    Args:
        connector: REST connector whose page and operation binding are trusted.

    Raises:
        FetchError: If a semantic method or the retained request wrapper differs.
    """
    state = vars(connector)
    for name in _REST_PAGE_OWNER_METHODS:
        if name in state or getattr(type(connector), name, None) is not getattr(
            GenericRESTConnector, name
        ):
            raise FetchError(
                f"REST page producer is not canonical: {name} was overridden",
                connector.connector_id,
            )
    if "_canonical_page_request" not in state or state.get("_page_request") is not state.get(
        "_canonical_page_request"
    ):
        raise FetchError(
            "REST page producer is not canonical: request wrapper was overridden",
            connector.connector_id,
        )
