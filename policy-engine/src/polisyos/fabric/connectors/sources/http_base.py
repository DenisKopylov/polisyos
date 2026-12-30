"""Shared HTTP runtime used by production Fabric connectors."""

from __future__ import annotations

import asyncio
import json
import math
import time
from asyncio import timeout as _http_request_timeout
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime as _datetime
from typing import Any, ClassVar, Protocol, TypeGuard, TypeVar

import aiohttp

from polisyos.fabric.connectors.base import (
    BaseConnector,
    ConnectionConfig,
    ConnectionHandle,
    FetchResult,
    _ConnectionStateKey,
    _invoke_runtime_async_callable,
    _invoke_runtime_callable,
    _is_runtime_callable,
)
from polisyos.fabric.connectors.resilience import (
    CircuitBreakerConfig,
    ResilienceConfig,
    RetryPolicy,
    apply_resilience,
)
from polisyos.fabric.connectors.sources.http_common import (
    build_data_version,
    quality_flags_from_source_metadata,
    read_bounded_response_body,
    retry_after_seconds,
    safe_int,
)
from polisyos.fabric.connectors.types import (
    FetchError,
    RateLimitError,
    ValidationIssue,
    ValidationResult,
    ValidationSeverity,
)
from polisyos.ir.connectors import (
    QualityTier as _QualityTier,
)
from polisyos.ir.connectors import (
    ResilienceInfo as _ResilienceInfo,
)

# These runtime aliases keep public postponed annotations resolvable by get_type_hints.
datetime = _datetime
QualityTier = _QualityTier
ResilienceInfo = _ResilienceInfo

# Retain this module alias so get_type_hints resolves postponed method annotations.
DataT = TypeVar("DataT")
_JsonRequestResult = tuple[object, dict[str, str], bytes]
_JsonRequestExecutor = Callable[..., Awaitable[_JsonRequestResult]]


def _is_string_header_map(value: object) -> TypeGuard[dict[str, str]]:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


class _CheckedJsonRequestExecutor:
    """Nominal cache owner that validates each executor result at its consumer."""

    __slots__ = ("_executor",)

    def __init__(self, executor: object) -> None:
        if not _is_runtime_callable(executor):
            raise TypeError("HTTP JSON request executor must be callable")
        self._executor = executor

    async def __call__(self, **kwargs: object) -> _JsonRequestResult:
        result = await _invoke_runtime_async_callable(self._executor, **kwargs)
        if not isinstance(result, tuple) or len(result) != 3:
            raise TypeError("HTTP JSON request executor returned an invalid response tuple")
        body, headers, raw = result
        if not _is_string_header_map(headers):
            raise TypeError("HTTP JSON request executor returned invalid string headers")
        if not isinstance(raw, bytes):
            raise TypeError("HTTP JSON request executor returned a non-bytes raw body")
        return body, headers, raw


_CacheNumber = int | float
_ResilienceCacheKey = tuple[
    int,
    _CacheNumber,
    _CacheNumber | None,
    _CacheNumber,
    _CacheNumber,
    _CacheNumber,
    bool,
    tuple[int, int, _CacheNumber, int, _CacheNumber, int] | None,
]
_RAW_HTTP_RESPONSE_OBSERVER_STATE_KEY = "_raw_http_response_observer"


def _is_string(value: object) -> TypeGuard[str]:
    return isinstance(value, str)


def _is_optional_client_session(value: object) -> TypeGuard[aiohttp.ClientSession | None]:
    return value is None or isinstance(value, aiohttp.ClientSession)


def _is_asyncio_lock(value: object) -> TypeGuard[asyncio.Lock]:
    return isinstance(value, asyncio.Lock)


def _is_optional_json_executor(
    value: object,
) -> TypeGuard[_CheckedJsonRequestExecutor | None]:
    return value is None or isinstance(value, _CheckedJsonRequestExecutor)


def _is_finite_number(value: object) -> bool:
    if type(value) is int:
        return True
    return type(value) is float and math.isfinite(value)


def _is_optional_resilience_cache_key(
    value: object,
) -> TypeGuard[_ResilienceCacheKey | None]:
    return value is None or _is_resilience_cache_key(value)


def _is_resilience_cache_key(value: object) -> TypeGuard[_ResilienceCacheKey]:
    if not isinstance(value, tuple) or len(value) != 8:
        return False
    max_retries, retry_delay, rate_limit, backoff, jitter, max_delay, adaptive, breaker = value
    if type(max_retries) is not int:
        return False
    if not all(_is_finite_number(item) for item in (retry_delay, backoff, jitter, max_delay)):
        return False
    if rate_limit is not None and not _is_finite_number(rate_limit):
        return False
    if type(adaptive) is not bool:
        return False
    if breaker is None:
        return True
    return (
        isinstance(breaker, tuple)
        and len(breaker) == 6
        and type(breaker[0]) is int
        and type(breaker[1]) is int
        and _is_finite_number(breaker[2])
        and type(breaker[3]) is int
        and _is_finite_number(breaker[4])
        and type(breaker[5]) is int
    )


class RawHTTPResponseObserver(Protocol):
    """Observe bounded HTTP attempts and exact bytes before interpretation.

    An observer may additionally expose a positive ``heartbeat_interval_seconds``
    value and an ``on_waiting(connector_id, url, params, elapsed_seconds)`` callback.
    The runtime invokes that optional pair periodically until response headers arrive.
    An optional positive ``request_time_limit_seconds`` bounds the live wait in
    addition to the connector's configured limits.
    """

    @property
    def max_response_bytes(self) -> int:
        """Maximum encoded response bytes authorized for this execution."""
        ...

    @property
    def max_decompressed_bytes(self) -> int:
        """Maximum decoded response bytes authorized for this execution."""
        ...

    def before_request(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
    ) -> None:
        """Authorize one network attempt before ``session.get`` is called."""
        ...

    def on_raw_response(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
        status_code: int,
        response_headers: Mapping[str, str],
        body: bytes,
    ) -> None:
        """Persist one bounded response witness before status or JSON interpretation."""
        ...


class _CheckedRawHTTPResponseObserver:
    """Adapt an observer and check required calls with their real arguments."""

    __slots__ = ("_observer",)

    def __init__(self, observer: object) -> None:
        self._observer = observer

    def _required_callback(self, name: str) -> Callable[..., object]:
        callback = getattr(self._observer, name, None)
        if not _is_runtime_callable(callback):
            raise TypeError(f"raw HTTP observer {name} must be callable")
        return callback

    def optional_callback(self, name: str) -> Callable[..., object] | None:
        callback = getattr(self._observer, name, None)
        if not _is_runtime_callable(callback):
            return None
        return callback

    def optional_value(self, name: str) -> object:
        return getattr(self._observer, name, None)

    @property
    def request_time_limit_seconds(self) -> float | None:
        value = self.optional_value("request_time_limit_seconds")
        if value is None:
            return None
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(
                "raw HTTP observer request_time_limit_seconds must be a positive finite number"
            )
        return float(value)

    @staticmethod
    def _positive_limit(value: object, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"raw HTTP observer {name} must be a positive integer")
        return value

    @property
    def max_response_bytes(self) -> int:
        return self._positive_limit(
            getattr(self._observer, "max_response_bytes", None), "max_response_bytes"
        )

    @property
    def max_decompressed_bytes(self) -> int:
        return self._positive_limit(
            getattr(self._observer, "max_decompressed_bytes", None), "max_decompressed_bytes"
        )

    def before_request(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
    ) -> None:
        _invoke_runtime_callable(
            self._required_callback("before_request"), connector_id, url, params
        )

    def on_raw_response(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
        status_code: int,
        response_headers: Mapping[str, str],
        body: bytes,
    ) -> None:
        _invoke_runtime_callable(
            self._required_callback("on_raw_response"),
            connector_id,
            url,
            params,
            status_code,
            response_headers,
            body,
        )


def _as_checked_raw_http_response_observer(
    value: RawHTTPResponseObserver | None,
) -> _CheckedRawHTTPResponseObserver | None:
    if value is None:
        return None
    if isinstance(value, _CheckedRawHTTPResponseObserver):
        return value
    return _CheckedRawHTTPResponseObserver(value)


def _is_optional_raw_http_response_observer(
    value: object,
) -> TypeGuard[_CheckedRawHTTPResponseObserver | None]:
    return value is None or isinstance(value, _CheckedRawHTTPResponseObserver)


_RAW_HTTP_RESPONSE_OBSERVER_KEY: _ConnectionStateKey[_CheckedRawHTTPResponseObserver | None] = (
    _ConnectionStateKey(
        _RAW_HTTP_RESPONSE_OBSERVER_STATE_KEY,
        _is_optional_raw_http_response_observer,
    )
)
_HTTP_BASE_URL_KEY: _ConnectionStateKey[str] = _ConnectionStateKey("base_url", _is_string)
_HTTP_SESSION_KEY: _ConnectionStateKey[aiohttp.ClientSession | None] = _ConnectionStateKey(
    "session", _is_optional_client_session
)
_HTTP_OWNED_SESSION_KEY: _ConnectionStateKey[aiohttp.ClientSession | None] = _ConnectionStateKey(
    "_http_owned_session", _is_optional_client_session
)
_HTTP_SESSION_LOCK_KEY: _ConnectionStateKey[asyncio.Lock] = _ConnectionStateKey(
    "_session_lock", _is_asyncio_lock
)
_HTTP_JSON_EXECUTOR_KEY: _ConnectionStateKey[_CheckedJsonRequestExecutor | None] = (
    _ConnectionStateKey("_http_json_executor", _is_optional_json_executor)
)
_HTTP_JSON_EXECUTOR_CONFIG_KEY: _ConnectionStateKey[_ResilienceCacheKey | None] = (
    _ConnectionStateKey(
        "_http_json_executor_config",
        _is_optional_resilience_cache_key,
    )
)


def _install_raw_http_response_observer(
    handle: ConnectionHandle,
    observer: RawHTTPResponseObserver,
) -> None:
    checked_observer = _as_checked_raw_http_response_observer(observer)
    handle._set_typed_state(_RAW_HTTP_RESPONSE_OBSERVER_KEY, checked_observer)


def _remove_raw_http_response_observer(handle: ConnectionHandle) -> None:
    handle.pop_state(_RAW_HTTP_RESPONSE_OBSERVER_STATE_KEY, None)


def _raw_http_response_observer(
    handle: ConnectionHandle,
) -> _CheckedRawHTTPResponseObserver | None:
    return handle._read_typed_state_or_default(_RAW_HTTP_RESPONSE_OBSERVER_KEY, None)


def _raise_for_http_status(
    *,
    connector_id: str,
    url: str,
    status_code: int,
    headers: Mapping[str, str],
) -> None:
    if status_code == 429:
        retry_after = retry_after_seconds(headers)
        raise RateLimitError(
            connector_id=connector_id,
            retry_after=int(retry_after) if retry_after is not None else None,
            limit_remaining=safe_int(headers.get("X-RateLimit-Remaining")) or 0,
        )
    if status_code >= 400:
        error = FetchError(
            message=f"HTTP {status_code}",
            connector_id=connector_id,
            request_params={"url": url, "status": status_code},
        )
        error.status_code = status_code  # type: ignore[attr-defined]
        raise error


def _observer_byte_limit(observer: _CheckedRawHTTPResponseObserver, field_name: str) -> int:
    value = getattr(observer, field_name, None)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"raw HTTP observer {field_name} must be a positive integer")
    return value


def _start_waiting_heartbeat(
    observer: _CheckedRawHTTPResponseObserver | None,
    *,
    connector_id: str,
    url: str,
    params: Mapping[str, str],
) -> asyncio.Task[None] | None:
    """Start optional E9 progress evidence while response headers are pending."""

    if observer is None:
        return None
    callback = observer.optional_callback("on_waiting")
    interval = observer.optional_value("heartbeat_interval_seconds")
    if callback is None or interval is None:
        return None
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or not math.isfinite(float(interval))
        or interval <= 0
    ):
        raise ValueError(
            "raw HTTP observer heartbeat_interval_seconds must be a positive finite number"
        )
    normalized_params = dict(params)

    async def _emit() -> None:
        started_at = time.monotonic()
        while True:
            await asyncio.sleep(float(interval))
            _invoke_runtime_callable(
                callback,
                connector_id,
                url,
                dict(normalized_params),
                max(time.monotonic() - started_at, 0.0),
            )

    return asyncio.create_task(
        _emit(),
        name=f"fabric-http-waiting:{connector_id}",
    )


async def _stop_waiting_heartbeat(task: asyncio.Task[None] | None) -> None:
    """Cancel and reap one optional waiting task without hiding observer failures."""

    if task is None:
        return
    caller_task = asyncio.current_task()
    caller_cancellations = caller_task.cancelling() if caller_task is not None else 0
    cancellation_requested = task.cancel() if not task.done() else False
    try:
        await task
    except asyncio.CancelledError:
        caller_was_cancelled = (
            caller_task is not None and caller_task.cancelling() > caller_cancellations
        )
        if not cancellation_requested or caller_was_cancelled:
            raise


@dataclass(frozen=True, slots=True)
class HTTPResilienceProfile:
    """Retry, rate-limit, and circuit-breaker defaults for HTTP connectors.

    The profile captures source-specific resilience defaults that sit on top of
    per-connection overrides from ``ConnectionConfig``.
    """

    max_attempts: int = 3
    base_delay: float = 1.0
    backoff_factor: float = 2.0
    jitter_max: float = 0.5
    max_delay: float = 60.0
    rate_limit_rps: float | None = None
    adaptive_rate_limit: bool = False
    circuit_breaker: CircuitBreakerConfig | None = field(default_factory=CircuitBreakerConfig)
    max_response_bytes: int = 10 * 1024 * 1024
    max_json_bytes: int = 5 * 1024 * 1024
    max_decompressed_bytes: int = 25 * 1024 * 1024
    max_rows: int = 200_000


class HTTPConnectorBase[DataT](BaseConnector[DataT]):
    """Shared runtime for HTTP/JSON connector implementations.

    Provides authenticated request execution, resilient retry / rate-limit
    handling, session lifecycle management, and normalized ``FetchResult``
    construction for concrete source connectors.
    """

    _BASE_URL: ClassVar[str] = ""
    resilience_profile: ClassVar[HTTPResilienceProfile] = HTTPResilienceProfile()

    _STATE_BASE_URL_KEY: ClassVar[str] = "base_url"
    _STATE_SESSION_KEY: ClassVar[str] = "session"
    _STATE_SESSION_LOCK_KEY: ClassVar[str] = "_session_lock"
    _STATE_JSON_EXECUTOR_KEY: ClassVar[str] = "_http_json_executor"
    _STATE_JSON_EXECUTOR_CONFIG_KEY: ClassVar[str] = "_http_json_executor_config"
    _READ_CHUNK_SIZE: ClassVar[int] = 64 * 1024

    async def connect(self, config: ConnectionConfig) -> ConnectionHandle:
        """Initialize a connection with lazy allocation of an owned session."""
        handle = self._create_handle(config)
        handle._set_typed_state(_HTTP_BASE_URL_KEY, config.url or self._BASE_URL)
        handle._set_typed_state(_HTTP_SESSION_KEY, None)
        handle._set_typed_state(_HTTP_OWNED_SESSION_KEY, None)
        handle._set_typed_state(_HTTP_SESSION_LOCK_KEY, asyncio.Lock())
        handle._set_typed_state(_HTTP_JSON_EXECUTOR_KEY, None)
        handle._set_typed_state(_HTTP_JSON_EXECUTOR_CONFIG_KEY, None)
        return handle

    @asynccontextmanager
    async def open_connection(
        self, config: ConnectionConfig, *, session: aiohttp.ClientSession | None = None
    ) -> AsyncIterator[ConnectionHandle]:
        """Release connector-owned resources when the caller finishes or is canceled."""
        if session is not None and session.closed:
            raise ValueError("caller HTTP session is closed")
        handle = await self.connect(config)
        try:
            if session is not None:
                handle._set_typed_state(_HTTP_SESSION_KEY, session)
            yield handle
        finally:
            await self.disconnect(handle)

    async def disconnect(self, handle: ConnectionHandle) -> None:
        """Dispose only the session allocated by this connector handle."""
        lock = self._session_lock(handle)
        async with lock:
            session = handle._read_typed_state_or_default(_HTTP_OWNED_SESSION_KEY, None)
            if session is not None and not session.closed:
                await session.close()
            handle._set_typed_state(_HTTP_SESSION_KEY, None)
            handle._set_typed_state(_HTTP_OWNED_SESSION_KEY, None)
        handle._set_typed_state(_HTTP_JSON_EXECUTOR_KEY, None)
        handle._set_typed_state(_HTTP_JSON_EXECUTOR_CONFIG_KEY, None)

    @classmethod
    def validate_config(cls, config: ConnectionConfig) -> ValidationResult:
        issues: list[ValidationIssue] = []
        if not config.url and not cls._BASE_URL:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.ERROR,
                    message="URL is required",
                    field="url",
                )
            )
        if issues:
            return ValidationResult.failure(*issues)
        return ValidationResult.success()

    def _base_url(self, handle: ConnectionHandle) -> str:
        return handle._read_typed_state_or_default(_HTTP_BASE_URL_KEY, self._BASE_URL)

    async def _get_session(self, handle: ConnectionHandle) -> aiohttp.ClientSession:
        lock = self._session_lock(handle)
        async with lock:
            session = handle._read_typed_state_or_default(_HTTP_SESSION_KEY, None)
            if session is None or session.closed:
                timeout = aiohttp.ClientTimeout(total=handle.config.timeout_seconds)
                session = aiohttp.ClientSession(timeout=timeout)
                handle._set_typed_state(_HTTP_SESSION_KEY, session)
                handle._set_typed_state(_HTTP_OWNED_SESSION_KEY, session)
            return session

    def _session_lock(self, handle: ConnectionHandle) -> asyncio.Lock:
        return handle._setdefault_typed_state(_HTTP_SESSION_LOCK_KEY, asyncio.Lock())

    def _retry_policy(self, handle: ConnectionHandle) -> RetryPolicy:
        profile = self.resilience_profile
        max_attempts = max(1, int(handle.config.max_retries))
        base_delay = (
            float(handle.config.retry_delay_seconds)
            if handle.config.retry_delay_seconds > 0
            else profile.base_delay
        )
        return RetryPolicy(
            max_attempts=max_attempts,
            base_delay=base_delay,
            backoff_factor=profile.backoff_factor,
            jitter_max=profile.jitter_max,
            max_delay=profile.max_delay,
        )

    def _rate_limit_rps(self, handle: ConnectionHandle) -> float | None:
        if handle.config.rate_limit_rps is not None:
            return handle.config.rate_limit_rps
        return self.resilience_profile.rate_limit_rps

    def _resilience_cache_key(self, handle: ConnectionHandle) -> _ResilienceCacheKey:
        profile = self.resilience_profile
        cb = profile.circuit_breaker
        cb_key: tuple[int, int, _CacheNumber, int, _CacheNumber, int] | None = None
        if cb is not None:
            cb_key = (
                cb.failure_threshold,
                cb.success_threshold,
                cb.timeout_seconds,
                cb.half_open_max_calls,
                cb.window_size_seconds,
                cb.min_throughput,
            )
        return (
            handle.config.max_retries,
            handle.config.retry_delay_seconds,
            self._rate_limit_rps(handle),
            profile.backoff_factor,
            profile.jitter_max,
            profile.max_delay,
            profile.adaptive_rate_limit,
            cb_key,
        )

    def _resilience_config(self, handle: ConnectionHandle) -> ResilienceConfig:
        profile = self.resilience_profile
        return ResilienceConfig(
            retry_policy=self._retry_policy(handle),
            circuit_breaker=profile.circuit_breaker,
            rate_limit_rps=self._rate_limit_rps(handle),
            adaptive_rate_limit=profile.adaptive_rate_limit,
            inherit_connection_config=False,
        )

    def _json_executor(self, handle: ConnectionHandle) -> _JsonRequestExecutor:
        cached_key = handle._read_typed_state_or_default(_HTTP_JSON_EXECUTOR_CONFIG_KEY, None)
        key = self._resilience_cache_key(handle)
        cached = handle._read_typed_state_or_default(_HTTP_JSON_EXECUTOR_KEY, None)
        if cached is not None and cached_key == key:
            return cached

        async def _raw_request(
            *,
            handle: ConnectionHandle,
            session: aiohttp.ClientSession,
            url: str,
            params: dict[str, str],
            connector_id: str,
            headers: dict[str, str] | None = None,
        ) -> _JsonRequestResult:
            request_kwargs: dict[str, Any] = {
                "params": params,
                "connector_id": connector_id,
            }
            if headers:
                request_kwargs["headers"] = headers
            observer = _raw_http_response_observer(handle)
            if observer is not None:
                request_kwargs["raw_http_response_observer"] = observer
            return await self._request_json(session, url, **request_kwargs)

        wrapped = apply_resilience(
            _raw_request,
            config=self._resilience_config(handle),
        )
        checked = _CheckedJsonRequestExecutor(wrapped)
        handle._set_typed_state(_HTTP_JSON_EXECUTOR_KEY, checked)
        handle._set_typed_state(_HTTP_JSON_EXECUTOR_CONFIG_KEY, key)
        return checked

    async def _resilient_request_json(
        self,
        handle: ConnectionHandle,
        url: str,
        *,
        params: dict[str, str],
        connector_id: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[Any, dict[str, str], bytes]:
        session = await self._get_session(handle)
        executor = self._json_executor(handle)
        request_headers = self._build_auth_headers(handle, headers)
        kwargs: dict[str, Any] = {
            "handle": handle,
            "session": session,
            "url": url,
            "params": params,
            "connector_id": connector_id or self.connector_id,
        }
        if request_headers:
            kwargs["headers"] = request_headers
        return await executor(
            **kwargs,
        )

    async def _request_json(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        params: dict[str, str],
        connector_id: str,
        headers: dict[str, str] | None = None,
        raw_http_response_observer: RawHTTPResponseObserver | None = None,
    ) -> tuple[Any, dict[str, str], bytes]:
        observer = _as_checked_raw_http_response_observer(raw_http_response_observer)
        max_response_bytes = self.resilience_profile.max_response_bytes
        max_decompressed_bytes = self.resilience_profile.max_decompressed_bytes
        if observer is not None:
            max_response_bytes = min(
                max_response_bytes,
                _observer_byte_limit(observer, "max_response_bytes"),
            )
            max_decompressed_bytes = min(
                max_decompressed_bytes,
                _observer_byte_limit(
                    observer,
                    "max_decompressed_bytes",
                ),
            )
            observer.before_request(connector_id, url, dict(params))
        waiting_heartbeat = _start_waiting_heartbeat(
            observer,
            connector_id=connector_id,
            url=url,
            params=params,
        )
        try:
            request_time_limit = (
                observer.request_time_limit_seconds if observer is not None else None
            )
            async with (
                _http_request_timeout(request_time_limit),
                session.get(url, params=params, headers=headers) as response,
            ):
                try:
                    await _stop_waiting_heartbeat(waiting_heartbeat)
                finally:
                    waiting_heartbeat = None
                headers = dict(response.headers)
                on_progress: Callable[[int], None] | None = None
                if observer is not None:
                    response_headers_observer = observer.optional_callback("on_response_headers")
                    if response_headers_observer is not None:
                        _invoke_runtime_callable(
                            response_headers_observer,
                            connector_id,
                            url,
                            dict(params),
                            response.status,
                            dict(headers),
                        )
                    body_progress_observer = observer.optional_callback("on_body_progress")
                    if body_progress_observer is not None:

                        def _report_progress(bytes_read: int) -> None:
                            _invoke_runtime_callable(
                                body_progress_observer,
                                connector_id,
                                url,
                                dict(params),
                                bytes_read,
                            )

                        on_progress = _report_progress
                if observer is None:
                    _raise_for_http_status(
                        connector_id=connector_id,
                        url=url,
                        status_code=response.status,
                        headers=headers,
                    )
                before_classification: Callable[[bytes], None] | None = None
                if observer is not None:

                    def _persist_raw_before_classification(body: bytes) -> None:
                        observer.on_raw_response(
                            connector_id,
                            url,
                            dict(params),
                            response.status,
                            dict(headers),
                            body,
                        )

                    before_classification = _persist_raw_before_classification
                raw = await self._read_response_body(
                    response,
                    connector_id=connector_id,
                    url=url,
                    max_response_bytes=max_response_bytes,
                    max_decompressed_bytes=max_decompressed_bytes,
                    before_classification=before_classification,
                    on_progress=on_progress,
                )
                if observer is not None:
                    _raise_for_http_status(
                        connector_id=connector_id,
                        url=url,
                        status_code=response.status,
                        headers=headers,
                    )

                if len(raw) > self.resilience_profile.max_json_bytes:
                    raise FetchError(
                        message=(
                            "JSON response body exceeds safe limit "
                            f"({len(raw)} > {self.resilience_profile.max_json_bytes} bytes)"
                        ),
                        connector_id=connector_id,
                        request_params={"url": url},
                    )
                try:
                    body = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise FetchError(
                        message=f"Invalid JSON response: {exc}",
                        connector_id=connector_id,
                        request_params={"url": url},
                    ) from exc
                if isinstance(body, list) and len(body) > self.resilience_profile.max_rows:
                    raise FetchError(
                        message=(
                            "JSON response row count exceeds safe limit "
                            f"({len(body)} > {self.resilience_profile.max_rows})"
                        ),
                        connector_id=connector_id,
                        request_params={"url": url},
                    )
                return body, headers, raw
        finally:
            await _stop_waiting_heartbeat(waiting_heartbeat)

    async def _read_response_body(
        self,
        response: aiohttp.ClientResponse,
        *,
        connector_id: str,
        url: str,
        max_response_bytes: int | None = None,
        max_decompressed_bytes: int | None = None,
        before_classification: Callable[[bytes], None] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> bytes:
        """Read a response body in bounded chunks instead of one blind read."""
        return await read_bounded_response_body(
            response,
            connector_id=connector_id,
            url=url,
            max_response_bytes=max_response_bytes,
            max_decompressed_bytes=max_decompressed_bytes,
            chunk_size=self._READ_CHUNK_SIZE,
            before_classification=before_classification,
            on_progress=on_progress,
        )

    @staticmethod
    def _build_auth_headers(
        handle: ConnectionHandle,
        headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        request_headers = dict(headers or {})
        auth_method = (handle.config.auth_method or "").strip().lower()
        credentials = handle.config.auth_credentials or {}

        if auth_method == "bearer":
            token = str(credentials.get("token") or "").strip()
            if token:
                request_headers.setdefault("Authorization", f"Bearer {token}")
        elif auth_method == "api_key":
            key = str(credentials.get("key") or "").strip()
            header_name = str(credentials.get("header") or "X-API-Key").strip() or "X-API-Key"
            if key:
                request_headers.setdefault(header_name, key)

        return request_headers

    def _build_fetch_result(
        self,
        *,
        data: DataT,
        row_count: int,
        schema_id: str,
        schema_version: str,
        quality_tier: QualityTier,
        bytes_transferred: int,
        completeness: float,
        fetched_at: datetime,
        fetch_duration_ms: float,
        content_hash: str,
        etag: str | None = None,
        last_modified: str | None = None,
        quality_flags: tuple[str, ...] = (),
        resilience: ResilienceInfo | None = None,
    ) -> FetchResult[DataT]:
        version, source_updated_at = build_data_version(
            etag=etag,
            last_modified=last_modified,
            content_hash=content_hash,
            fetched_at=fetched_at,
        )
        normalized_flags = quality_flags_from_source_metadata(
            source_updated_at=source_updated_at,
            base_flags=quality_flags,
        )

        return FetchResult(
            data=data,
            row_count=row_count,
            schema_id=schema_id,
            schema_version=schema_version,
            version=version,
            fetched_at=fetched_at,
            source_updated_at=source_updated_at,
            completeness=completeness,
            quality_tier=quality_tier,
            quality_flags=normalized_flags,
            fetch_duration_ms=max(float(fetch_duration_ms), 0.001),
            bytes_transferred=bytes_transferred,
            resilience=resilience,
        )

    @staticmethod
    def _elapsed_ms(started_at_monotonic: float) -> float:
        return max((time.monotonic() - started_at_monotonic) * 1000.0, 0.001)


__all__ = ["HTTPConnectorBase", "HTTPResilienceProfile", "RawHTTPResponseObserver"]
