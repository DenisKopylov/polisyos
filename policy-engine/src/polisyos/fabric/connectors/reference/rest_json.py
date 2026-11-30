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
import json
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, TypedDict, TypeGuard

if TYPE_CHECKING:
    from pydantic import JsonValue

import aiohttp
from multidict import CIMultiDict

from polisyos.common.logger import get_logger
from polisyos.core.canon import streaming_hash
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
from polisyos.fabric.connectors.resilience.rate_limiter import (
    _validate_rate_limit_rps,
    parse_retry_after_header,
)
from polisyos.fabric.connectors.types import (
    ConfigurationError,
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


def _parse_http_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    except (TypeError, ValueError):
        logger.debug(
            "Failed to parse HTTP datetime value %r",
            value,
            exc_info=True,
        )
        return None


def _extract_nested(obj: JsonValue, path: str | tuple[str, ...]) -> JsonValue:
    """Resolve a dot-separated path through nested dicts/lists."""
    return extract_bounded_data_path(obj, path)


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
    max_response_bytes: int
    max_json_bytes: int
    max_decompressed_bytes: int
    max_rows: int
    max_pages: int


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


class GenericRESTConnector(BaseConnector[list[dict[str, Any]]]):
    """Paginated JSON REST connector with auth, date filtering, and rate-limit awareness."""

    connector_id: ClassVar[str] = "reference.rest_json"
    _STATE_SESSION_KEY: ClassVar[str] = "session"
    _STATE_SESSION_LOCK_KEY: ClassVar[str] = "_session_lock"

    def __init__(self) -> None:
        # One long-lived wrapper retains the canonical rate and circuit owners
        # across calls; key selection follows the existing decorator identities.
        self._page_request = self._decorate_request(self._request_page_raw)

    capabilities: ClassVar[ConnectorCapability] = (
        ConnectorCapability.FULL_FETCH
        | ConnectorCapability.DATE_RANGE_FILTER
        | ConnectorCapability.INCREMENTAL_FETCH
        | ConnectorCapability.RATE_LIMIT_AWARE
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
            "page_size": int(config.headers.get("X-REST-PageSize", "100")),
            "page_param": config.headers.get("X-REST-PageParam", "page"),
            "page_size_param": config.headers.get("X-REST-PageSizeParam", "limit"),
            "cursor_param": config.headers.get("X-REST-CursorParam", "next_cursor"),
            "cursor_path": validate_data_path(config.headers.get("X-REST-CursorPath", "")),
            "date_start_param": config.headers.get("X-REST-DateStart", "start_date"),
            "date_end_param": config.headers.get("X-REST-DateEnd", "end_date"),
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
        }

    @staticmethod
    def _strip_internal_headers(headers: Mapping[str, str]) -> dict[str, str]:
        return {k: v for k, v in headers.items() if not k.startswith("X-REST-")}

    def _build_auth_headers(self, config: ConnectionConfig) -> dict[str, str]:
        headers = self._strip_internal_headers(config.headers)
        if config.auth_method == "bearer":
            token = config.auth_credentials.get("token", "")
            headers["Authorization"] = f"Bearer {token}"
        elif config.auth_method == "api_key":
            key_name = config.auth_credentials.get("header", "X-API-Key")
            headers[key_name] = config.auth_credentials.get("key", "")
        return headers

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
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
        start = time.monotonic()
        headers = self._build_auth_headers(handle.config)
        try:
            session = await self._get_session(handle)
            async with session.get(handle.config.url, headers=headers) as resp:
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
    async def fetch(
        self,
        handle: ConnectionHandle,
        request: FetchRequest,
    ) -> FetchResult[list[dict[str, Any]]]:
        cfg = self._parse_rest_config(handle.config)
        headers = self._build_auth_headers(handle.config)
        all_rows: list[dict[str, Any]] = []
        start = time.monotonic()
        total_bytes = 0
        payload_chunks: list[bytes] = []

        state = handle._setdefault_typed_state(
            _REST_JSON_RATE_STATE_KEY,
            {"rate_limit_remaining": None, "retry_after": None},
        )
        state["rate_limit_remaining"] = None
        state["retry_after"] = None

        page_size = request.page_size or cfg["page_size"]

        params: dict[str, Any] = {cfg["page_size_param"]: page_size}
        if request.date_start:
            params[cfg["date_start_param"]] = request.date_start.isoformat()
        if request.date_end:
            params[cfg["date_end_param"]] = request.date_end.isoformat()
        if request.incremental_since:
            params["since"] = request.incremental_since.value
        for key, values in request.filters:
            if not values:
                continue
            params[key] = ",".join(str(value) for value in values)

        page_number = 1
        pages_seen = 0
        cursor: str | None = None
        has_more = True
        seen_cursors: set[str] = set()
        first_page_headers: Mapping[str, str] = {}

        rate_limit_rps = handle.config.rate_limit_rps
        if rate_limit_rps is not None:
            _validate_rate_limit_rps(rate_limit_rps)
        session = await self._get_session(handle)
        retry_policy = RetryPolicy(
            max_attempts=max(1, int(handle.config.max_retries)),
            base_delay=handle.config.retry_delay_seconds,
            max_delay=max(60.0, handle.config.retry_delay_seconds),
        )

        async def request_page(
            handle: ConnectionHandle, *, request: FetchRequest
        ) -> _PageRequestResult:
            # Give the retry owner the caller's request without changing the
            # provider-scoped rate limiter and circuit breaker keys.
            return await self._page_request(handle, session, handle.config.url, params, headers)

        while has_more:
            if pages_seen >= cfg["max_pages"]:
                raise FetchError(
                    message=f"REST pagination exceeded safe page limit ({cfg['max_pages']})",
                    connector_id=self.connector_id,
                    request_params={"url": handle.config.url, "max_pages": cfg["max_pages"]},
                )
            if cfg["pagination"] == PaginationStrategy.PAGE_NUMBER:
                params[cfg["page_param"]] = str(page_number)
            elif cursor:
                params[cfg["cursor_param"]] = cursor

            try:
                body, resp_headers, bytes_xferred = await retry_policy.execute(
                    request_page, handle, request=request
                )
            except (RetryExhaustedError, RateLimitError, aiohttp.ClientError, TimeoutError) as exc:
                raise FetchError(
                    message=f"REST page request failed ({type(exc).__name__})",
                    connector_id=self.connector_id,
                    dataset_id=request.dataset_id,
                ) from exc
            pages_seen += 1
            total_bytes += bytes_xferred
            payload_chunks.append(body["_raw"])

            if pages_seen == 1:
                first_page_headers = resp_headers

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
            if len(all_rows) + len(page_data) > cfg["max_rows"]:
                raise FetchError(
                    message=f"REST row count exceeds safe limit ({cfg['max_rows']})",
                    connector_id=self.connector_id,
                    request_params={"url": handle.config.url, "max_rows": cfg["max_rows"]},
                )
            all_rows.extend(page_data)

            if not page_data:
                has_more = False
            elif cfg["pagination"] == PaginationStrategy.PAGE_NUMBER:
                page_number += 1
                has_more = len(page_data) >= page_size
            else:
                cursor = self._extract_cursor(body["json"], cfg)
                if cursor is not None:
                    if cursor in seen_cursors:
                        raise FetchError(
                            message=f"REST cursor pagination repeated cursor {cursor!r}",
                            connector_id=self.connector_id,
                            request_params={"url": handle.config.url},
                        )
                    seen_cursors.add(cursor)
                has_more = cursor is not None

        duration_ms = (time.monotonic() - start) * 1000
        fetched_at = datetime.now(UTC)
        version_headers = first_page_headers if pages_seen == 1 else {}
        version = self._build_version(
            content_hash=streaming_hash(payload_chunks, prefix=True),
            etag=version_headers.get("ETag"),
            last_modified=version_headers.get("Last-Modified"),
            fetched_at=fetched_at,
        )
        source_updated_at = (
            version.timestamp if version.strategy is VersionStrategy.TIMESTAMP else None
        )

        return FetchResult(
            data=all_rows,
            row_count=len(all_rows),
            schema_id=make_schema_id(self.connector_id, request.dataset_id),
            schema_version="1.0.0",
            version=version,
            fetched_at=fetched_at,
            source_updated_at=source_updated_at,
            completeness=1.0,
            quality_tier=QualityTier.SILVER,
            fetch_duration_ms=round(duration_ms, 2),
            bytes_transferred=total_bytes,
        )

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
        if cursor_value is None:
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

        parsed_last_modified = _parse_http_datetime(last_modified)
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
        async with session.get(
            url,
            params=params,
            headers=headers,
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
                max_decompressed_bytes=cfg["max_decompressed_bytes"],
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
                body_json = json.loads(raw)
            except json.JSONDecodeError as exc:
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
        if issues:
            return ValidationResult.failure(*issues)
        return ValidationResult.success()
