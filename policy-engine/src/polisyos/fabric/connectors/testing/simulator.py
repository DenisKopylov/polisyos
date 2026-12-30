"""
APISimulator -- record / replay / synthetic HTTP mocking engine.

Three modes control how the simulator serves responses to connector code:

    REPLAY      (default, CI-safe)
        Intercepts every outbound HTTP request and serves the response
        from a JSON fixture file on disk. If the fixture is missing,
        the test FAILS immediately -- it never falls through to the network.

    RECORD
        Proxies the real request to the network, captures the full
        response (status, headers, body), and writes it to a fixture
        file. Activate with pytest --record-mode or by explicitly
        constructing APISimulator(mode=SimulatorMode.RECORD).

    SYNTHETIC
        Generates random response payloads that conform to a given
        DataSchema. Useful for load / property-based tests where
        fixture diversity matters more than realism.

Architecture
------------
The simulator patches aiohttp.ClientSession (the transport layer used by
BaseConnector) via a context manager. All connector code under
"async with simulator:" sees the patched session transparently.

Fixture layout on disk::

    tests/unit/fabric/connectors/fixtures/
    +-- <connector_id>/
        +-- <dataset_id>/
            +-- <request_content_hash>.json

If dataset_id is not provided, it defaults to "unknown" so the layout
remains consistent with the documented structure.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from polisyos.core.canon import content_hash
from polisyos.fabric.connectors.base import _get_fetch_source_namespace
from polisyos.fabric.connectors.http_limits import read_bounded_response_body
from polisyos.fabric.io.atomic import atomic_write_text, fsync_parent

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Mapping

    from polisyos.fabric.connectors.contracts.schema import DataSchema


_MAX_RECORDED_FIXTURE_BYTES = 50 * 1024 * 1024

# ---------------------------------------------------------------------------
# Enums & data objects
# ---------------------------------------------------------------------------


class SimulatorMode(Enum):
    """Operating mode for APISimulator."""

    REPLAY = auto()  # Serve from fixture; fail if missing
    RECORD = auto()  # Proxy to network, save fixture
    SYNTHETIC = auto()  # Generate schema-conformant random data


class ReplayFixtureIdentityError(ValueError):
    """Recorded request identity cannot be reconciled with the actual request."""


_RECORDING_FIXTURE_RESERVATION_LOCK = threading.Lock()
_RECORDING_FIXTURE_RESERVATIONS: set[Path] = set()


def _reserve_recording_fixture(path: Path) -> Path:
    """Claim one destination before RECORD mode performs network I/O."""
    key = path.resolve()
    with _RECORDING_FIXTURE_RESERVATION_LOCK:
        if os.path.lexists(path) or key in _RECORDING_FIXTURE_RESERVATIONS:
            raise ReplayFixtureIdentityError("record_request_duplicate_capture")
        _RECORDING_FIXTURE_RESERVATIONS.add(key)
    return key


def _release_recording_fixture(key: Path) -> None:
    """Release the in-process claim after a capture finishes or fails."""
    with _RECORDING_FIXTURE_RESERVATION_LOCK:
        _RECORDING_FIXTURE_RESERVATIONS.discard(key)


def _fixture_path_for_namespace(
    root: Path, connector_id: str, dataset_id: str, request_hash: str
) -> Path:
    """Resolve supported nested identifiers within the owned fixture root."""
    components = (connector_id, dataset_id, request_hash)
    if any(
        not isinstance(part, str) or not part or Path(part).is_absolute() for part in components
    ):
        raise ReplayFixtureIdentityError("fixture_root_namespace_escape")
    path = root / connector_id / dataset_id / f"{request_hash}.json"
    try:
        confined = path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        raise ReplayFixtureIdentityError("fixture_root_namespace_escape") from exc
    if not confined:
        raise ReplayFixtureIdentityError("fixture_root_namespace_escape")
    return path


@dataclass(frozen=True)
class SimulatorFixture:
    """
    On-disk representation of a single captured API response.

    Attributes:
        status_code:      HTTP status that was returned.
        headers:          Response headers (string -> string).
        body:             Base64-encoded response body.
        captured_at:      ISO-8601 timestamp when the fixture was recorded.
        request_url:      The URL that was originally requested.
        request_method:   HTTP method (GET, POST, ...).
        request_hash:     SHA-256 of the canonical request for lookup.
        connector_id:     Which connector produced this fixture.
        dataset_id:       Logical dataset identifier.
    """

    status_code: int
    headers: dict[str, str]
    body: str  # base64
    captured_at: str
    request_url: str
    request_method: str
    request_hash: str
    connector_id: str = ""
    dataset_id: str = ""
    request_body_kind: str | None = None
    request_body: str | None = None

    # ------------------------------------------------------------------
    # Serialisation helpers
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "headers": self.headers,
            "body": self.body,
            "captured_at": self.captured_at,
            "request_url": self.request_url,
            "request_method": self.request_method,
            "request_hash": self.request_hash,
            "connector_id": self.connector_id,
            "dataset_id": self.dataset_id,
            "request_body_kind": self.request_body_kind,
            "request_body": self.request_body,
        }

    def reconciled_request_hash(self) -> str:
        """Recompute request identity from explicit captured body bytes."""
        if not isinstance(self.request_method, str) or not self.request_method.strip():
            raise ReplayFixtureIdentityError("replay_request_method_invalid")
        if not isinstance(self.request_url, str) or not self.request_url:
            raise ReplayFixtureIdentityError("replay_request_url_invalid")
        body_kind = self.request_body_kind
        if (
            type(body_kind) is str
            and body_kind in {"none", "json", "data"}
            and isinstance(self.request_body, str)
        ):
            try:
                request_body = base64.b64decode(self.request_body, validate=True)
            except (binascii.Error, TypeError, ValueError) as exc:
                raise ReplayFixtureIdentityError("replay_request_body_invalid") from exc
            if body_kind == "none" and request_body:
                raise ReplayFixtureIdentityError("replay_request_body_invalid")
        else:
            raise ReplayFixtureIdentityError("replay_request_body_identity_not_established")
        canonical_url = _canonicalize_url(self.request_url)
        expected_hash = _request_hash(self.request_method, canonical_url, body_kind, request_body)
        if expected_hash != self.request_hash:
            raise ReplayFixtureIdentityError("replay_request_identity_mismatch")
        return expected_hash

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SimulatorFixture:
        """Parse only the current complete fixture with request-bound body bytes."""
        expected = {
            "status_code",
            "headers",
            "body",
            "captured_at",
            "request_url",
            "request_method",
            "request_hash",
            "connector_id",
            "dataset_id",
            "request_body_kind",
            "request_body",
        }
        if type(data) is not dict or set(data) != expected:
            raise ReplayFixtureIdentityError("replay_fixture_schema_unsupported")
        status = data["status_code"]
        if type(status) is not int or not 100 <= status <= 599:
            raise ReplayFixtureIdentityError("replay_fixture_status_invalid")
        headers = data["headers"]
        if type(headers) is not dict or any(
            type(name) is not str or type(value) is not str for name, value in headers.items()
        ):
            raise ReplayFixtureIdentityError("replay_fixture_headers_invalid")
        for name in ("body", "request_body"):
            if type(data[name]) is not str:
                raise ReplayFixtureIdentityError("replay_fixture_body_invalid")
            try:
                base64.b64decode(data[name], validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ReplayFixtureIdentityError("replay_fixture_body_invalid") from exc
        if type(data["request_body_kind"]) is not str or data["request_body_kind"] not in {
            "none",
            "json",
            "data",
        }:
            raise ReplayFixtureIdentityError("replay_request_body_kind_invalid")
        request_body = base64.b64decode(data["request_body"], validate=True)
        if data["request_body_kind"] == "none" and request_body:
            raise ReplayFixtureIdentityError("replay_request_body_invalid")
        if data["request_body_kind"] == "json":
            try:
                json.loads(request_body)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ReplayFixtureIdentityError("replay_request_body_invalid") from exc
        for name in (
            "captured_at",
            "request_url",
            "request_method",
            "request_hash",
            "connector_id",
            "dataset_id",
        ):
            value = data[name]
            if type(value) is not str or not value.strip():
                raise ReplayFixtureIdentityError(f"replay_fixture_{name}_invalid")
        normalized = (
            data["captured_at"][:-1] + "+00:00"
            if data["captured_at"].endswith("Z")
            else data["captured_at"]
        )
        try:
            timestamp = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ReplayFixtureIdentityError("replay_fixture_captured_at_invalid") from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ReplayFixtureIdentityError("replay_fixture_captured_at_must_be_aware")
        fixture = cls(**data)
        fixture.reconciled_request_hash()
        return fixture

    def write(self, path: Path) -> None:
        """Persist fixture to path (creates parent dirs)."""
        payload = self.to_dict()
        self.from_dict(payload)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(payload, indent=2))

    @classmethod
    def read(cls, path: Path) -> SimulatorFixture:
        """Load fixture from path."""
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))

    # ------------------------------------------------------------------
    # Decoded accessors
    # ------------------------------------------------------------------

    @property
    def body_bytes(self) -> bytes:
        """Decode the base64 body back to raw bytes."""
        return base64.b64decode(self.body)

    @property
    def body_text(self) -> str:
        """Decode the body as UTF-8 text."""
        return self.body_bytes.decode("utf-8")


def _write_record_fixture_exclusive(fixture: SimulatorFixture, path: Path) -> None:
    """Publish a complete fixture only if its deterministic path is unused."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(json.dumps(fixture.to_dict(), indent=2).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_path, path)
        except FileExistsError as exc:
            raise ReplayFixtureIdentityError("record_request_duplicate_capture") from exc
    finally:
        temp_path.unlink(missing_ok=True)
    fsync_parent(path)


# ---------------------------------------------------------------------------
# Request hashing (deterministic fixture lookup key)
# ---------------------------------------------------------------------------


def _normalize_params(params: object) -> list[tuple[str, str]]:
    """Normalize query params into a sorted list of (key, value) tuples."""
    if params is None:
        return []

    items: list[tuple[str, str]] = []

    if isinstance(params, dict):
        iterable: Iterable[tuple[Any, Any]] = params.items()
    elif isinstance(params, (list, tuple)):
        iterable = params
    else:
        # Fallback: treat as a single opaque value
        return [(str(params), "")]

    for key, value in iterable:
        if isinstance(value, (list, tuple, set)):
            for v in value:
                items.append((str(key), "" if v is None else str(v)))
        else:
            items.append((str(key), "" if value is None else str(value)))

    return sorted(items)


def _canonicalize_url(url: str, params: object | None = None) -> str:
    """Return a canonical URL with sorted query params."""
    parsed = urlparse(url)
    query_items = list(parse_qsl(parsed.query, keep_blank_values=True))
    query_items.extend(_normalize_params(params))

    query = urlencode(sorted((str(k), str(v)) for k, v in query_items), doseq=True)
    return urlunparse(parsed._replace(query=query))


def _canonical_body(kwargs: dict[str, object]) -> tuple[str, bytes]:
    """Return (body_kind, body_bytes) with deterministic encoding."""
    if "json" in kwargs and kwargs["json"] is not None:
        body_obj = kwargs["json"]
        body = json.dumps(body_obj, sort_keys=True, separators=(",", ":"), default=str)
        return "json", body.encode("utf-8")

    if "data" in kwargs and kwargs["data"] is not None:
        data = kwargs["data"]
        if isinstance(data, (bytes, bytearray)):
            return "data", bytes(data)
        if isinstance(data, str):
            return "data", data.encode("utf-8")
        if isinstance(data, dict):
            encoded = urlencode(_normalize_params(data), doseq=True)
            return "data", encoded.encode("utf-8")
        return "data", str(data).encode("utf-8")

    return "none", b""


def _request_hash(method: str, url: str, body_kind: str, body: bytes) -> str:
    """
    Produce a stable SHA-256 key for a given HTTP request.

    The hash covers method + canonical URL + body kind + body bytes so
    that two requests to the same endpoint with the same payload always
    map to the same fixture file, regardless of header ordering or timing.
    """
    payload = b"".join(
        (
            method.upper().encode("utf-8"),
            b"\0",
            url.encode("utf-8"),
            b"\0",
            body_kind.encode("utf-8"),
            b"\0",
            body,
        )
    )
    return content_hash(payload)


# ---------------------------------------------------------------------------
# APISimulator
# ---------------------------------------------------------------------------


class MissingFixtureError(LookupError):
    """
    Raised in REPLAY mode when no fixture file exists for a request.

    This is a hard failure -- CI must never silently fall through to
    the network.
    """


class APISimulator:
    """
    Transparent HTTP interceptor for connector testing.

    Usage as a context manager::

        simulator = APISimulator(
            mode=SimulatorMode.REPLAY,
            fixture_root=Path("tests/unit/fabric/connectors/fixtures"),
            connector_id="worldbank.wdi",
            dataset_id="gdp",
        )
        async with simulator:
            result = await connector.fetch(handle, request)
            # ^^^ all HTTP calls served from fixtures

    Parameters
    ----------
    mode : SimulatorMode
        Operating mode (REPLAY / RECORD / SYNTHETIC).
    fixture_root : Path
        Root directory where fixture JSON files live.
    connector_id : str
        Logical connector identifier (used to namespace fixtures).
    dataset_id : str | None
        Logical dataset identifier for fixture namespacing.
    schema : DataSchema | None
        Required only in SYNTHETIC mode -- the schema used to generate
        random payloads.
    fixture_namespaces : Mapping[str, tuple[str, str]] | None
        Pre-admitted exact request hashes and connector/dataset namespaces.
        Replay snapshots this mapping and refuses hashes absent from it.
    """

    def __init__(
        self,
        mode: SimulatorMode = SimulatorMode.REPLAY,
        fixture_root: Path | None = None,
        connector_id: str = "unknown",
        dataset_id: str | None = None,
        schema: DataSchema | None = None,
        max_call_log_entries: int = 10_000,
        fixture_namespaces: Mapping[str, tuple[str, str]] | None = None,
        require_source_namespace: bool = False,
    ) -> None:
        self.mode = mode
        self.fixture_root = fixture_root or Path("tests/unit/fabric/connectors/fixtures")
        self.connector_id = connector_id
        self.dataset_id = dataset_id or "unknown"
        self.schema = schema
        self.max_call_log_entries = max(1, max_call_log_entries)
        self._require_source_namespace = require_source_namespace
        self._fixture_namespaces = (
            MappingProxyType(dict(fixture_namespaces)) if fixture_namespaces is not None else None
        )

        # Internal call log for assertion helpers
        self._call_log: list[dict[str, Any]] = []
        # Patch handle -- assigned in __aenter__
        self._patch: Any = None
        # Original aiohttp request method (set in __aenter__)
        self._orig_request: Any = None

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    async def __aenter__(self) -> APISimulator:
        """
        Monkey-patch aiohttp.ClientSession to route through the simulator.

        We replace the _request method on the session class so that
        every session.get(), session.post() etc. hits our handler
        instead of the real network stack.
        """
        import aiohttp  # local import to avoid hard dependency at module import

        # Preserve the original method to avoid recursion in RECORD mode
        self._orig_request = aiohttp.ClientSession._request

        self._patch = patch(
            "aiohttp.ClientSession._request",
            new=self._handle_request,
        )
        self._patch.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Remove the patch and restore normal aiohttp behaviour."""
        if self._patch:
            self._patch.stop()
            self._patch = None

    # ------------------------------------------------------------------
    # Core dispatch
    # ------------------------------------------------------------------

    async def _handle_request(
        self,
        method: str,
        url: str,
        **kwargs: object,
    ) -> _MockResponse:
        """
        Central dispatcher -- routes to the appropriate mode handler.

        Logs every call for later assertion in tests.
        """
        body_kind, body_bytes = _canonical_body(kwargs)
        canonical_url = _canonicalize_url(str(url), kwargs.get("params"))
        req_hash = _request_hash(method, canonical_url, body_kind, body_bytes)
        if (
            self.mode is SimulatorMode.RECORD
            and self._require_source_namespace
            and _get_fetch_source_namespace() is None
        ):
            raise ReplayFixtureIdentityError("record_request_source_namespace_unavailable")
        recording_path: Path | None = None
        recording_key: Path | None = None
        if self.mode is SimulatorMode.RECORD:
            recording_path = self._fixture_path(req_hash)
            recording_key = _reserve_recording_fixture(recording_path)

        try:
            self._call_log.append(
                {
                    "method": method,
                    "url": canonical_url,
                    "hash": req_hash,
                    "timestamp": time.monotonic(),
                }
            )
            if len(self._call_log) > self.max_call_log_entries:
                del self._call_log[: len(self._call_log) - self.max_call_log_entries]

            match self.mode:
                case SimulatorMode.REPLAY:
                    return await self._replay(method, canonical_url, req_hash)
                case SimulatorMode.RECORD:
                    assert recording_path is not None
                    return await self._record(
                        method, canonical_url, req_hash, recording_path, **kwargs
                    )
                case SimulatorMode.SYNTHETIC:
                    return self._synthetic(method, canonical_url, req_hash)
                case _:  # pragma: no cover
                    raise ValueError(f"Unknown simulator mode: {self.mode}")
        finally:
            if recording_key is not None:
                _release_recording_fixture(recording_key)

    # ------------------------------------------------------------------
    # REPLAY mode
    # ------------------------------------------------------------------

    def _fixture_path(self, req_hash: str) -> Path:
        """Resolve the fixture file path for a given request hash."""
        connector_id, dataset_id = self.connector_id, self.dataset_id
        source_namespace = _get_fetch_source_namespace()
        if self.mode is SimulatorMode.REPLAY and self._fixture_namespaces is not None:
            namespace = self._fixture_namespaces.get(req_hash)
            if namespace is None:
                raise MissingFixtureError(
                    f"No admitted replay fixture namespace for request hash: {req_hash}"
                )
            connector_id, dataset_id = namespace
            if self._require_source_namespace and source_namespace != namespace:
                raise MissingFixtureError(
                    "Actual fetch namespace has no recorded request binding: "
                    f"{source_namespace!r}, request hash: {req_hash}"
                )
        elif self.mode is SimulatorMode.RECORD and source_namespace is not None:
            connector_id, dataset_id = source_namespace
        return _fixture_path_for_namespace(self.fixture_root, connector_id, dataset_id, req_hash)

    async def _replay(self, method: str, url: str, req_hash: str) -> _MockResponse:
        """
        Serve a response from a pre-recorded fixture.

        Raises MissingFixtureError if the fixture does not exist --
        this is the CI safety net that prevents live network access.
        """
        path = self._fixture_path(req_hash)
        if not path.exists():
            raise MissingFixtureError(
                f"No fixture found for {method} {url}\n"
                f"  Expected at: {path}\n"
                f"  Request hash: {req_hash}\n"
                f"  Run with --record-mode to capture this response."
            )

        try:
            fixture_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReplayFixtureIdentityError("replay_fixture_unreadable") from exc
        fixture = SimulatorFixture.from_dict(fixture_data)
        if (
            fixture.reconciled_request_hash() != req_hash
            or fixture.request_method.upper() != method.upper()
            or _canonicalize_url(fixture.request_url) != url
        ):
            raise ReplayFixtureIdentityError("replay_request_identity_mismatch")
        if (
            self._fixture_namespaces is not None
            and (fixture.connector_id, fixture.dataset_id) != self._fixture_namespaces[req_hash]
        ):
            raise ReplayFixtureIdentityError("replay_request_namespace_mismatch")
        return _MockResponse(
            status=fixture.status_code,
            headers=fixture.headers,
            body=fixture.body_bytes,
        )

    # ------------------------------------------------------------------
    # RECORD mode
    # ------------------------------------------------------------------

    async def _record(
        self, method: str, url: str, req_hash: str, fixture_path: Path, /, **kwargs: object
    ) -> _MockResponse:
        """
        Proxy the real request, capture the response, and write a fixture.

        This intentionally makes a real network call. It should only
        be activated via --record-mode or explicit construction.
        """
        import aiohttp  # real import -- only hit in RECORD mode

        if self._orig_request is None:
            raise RuntimeError("APISimulator missing original _request; did you enter context?")

        request_body_kind, request_body = _canonical_body(dict(kwargs))
        request_kwargs = dict(kwargs)
        # The URL already includes the canonicalized query parameters.
        request_kwargs.pop("params", None)
        async with aiohttp.ClientSession() as session:
            response = await self._orig_request(session, method, url, **request_kwargs)
            async with response as resp:
                body_bytes = await read_bounded_response_body(
                    resp,
                    connector_id="api_simulator.record",
                    url=url,
                    max_response_bytes=_MAX_RECORDED_FIXTURE_BYTES,
                    max_decompressed_bytes=_MAX_RECORDED_FIXTURE_BYTES,
                )
                # aiohttp exposes case-insensitive istr keys. Persist plain JSON
                # strings while retaining the original spelling and lookup semantics.
                headers = {str(key): resp.headers[key] for key in resp.headers}
                status = resp.status

        # Persist fixture
        connector_id, dataset_id = _get_fetch_source_namespace() or (
            self.connector_id,
            self.dataset_id,
        )
        fixture = SimulatorFixture(
            status_code=status,
            headers=headers,
            body=base64.b64encode(body_bytes).decode(),
            captured_at=__import__("datetime")
            .datetime.now(__import__("datetime").timezone.utc)
            .isoformat(),
            request_url=url,
            request_method=method,
            request_hash=req_hash,
            connector_id=connector_id,
            dataset_id=dataset_id,
            request_body_kind=request_body_kind,
            request_body=base64.b64encode(request_body).decode("ascii"),
        )
        _write_record_fixture_exclusive(fixture, fixture_path)

        return _MockResponse(status=status, headers=headers, body=body_bytes)

    # ------------------------------------------------------------------
    # SYNTHETIC mode
    # ------------------------------------------------------------------

    def _synthetic(self, method: str, url: str, req_hash: str) -> _MockResponse:
        """
        Generate a random response body that conforms to self.schema.

        Delegates to generate_dataframe_for_schema() from the contracts
        module, then serialises to JSON.
        """
        if self.schema is None:
            raise ValueError(
                "SYNTHETIC mode requires a DataSchema. Pass schema= to APISimulator()."
            )

        from polisyos.fabric.connectors.testing.contracts import (
            generate_dataframe_for_schema,
        )

        df = generate_dataframe_for_schema(self.schema, num_rows=100)
        body = df.to_json(orient="records").encode()

        return _MockResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=body,
        )

    # ------------------------------------------------------------------
    # Assertion helpers
    # ------------------------------------------------------------------

    @property
    def call_count(self) -> int:
        """Number of HTTP requests intercepted since entering context."""
        return len(self._call_log)

    @property
    def call_log(self) -> list[dict[str, Any]]:
        """Ordered log of every intercepted request."""
        return list(self._call_log)

    def assert_called_with(self, url: str, method: str = "GET") -> None:
        """Assert that at least one call matches the given URL and method."""
        matches = [
            c for c in self._call_log if c["url"] == url and c["method"].upper() == method.upper()
        ]
        assert matches, (
            f"APISimulator: no call to {method} {url} was recorded.\n"
            f"Actual calls: {[f'{c["method"]} {c["url"]}' for c in self._call_log]}"
        )


# ---------------------------------------------------------------------------
# Lightweight mock response (duck-types aiohttp.ClientResponse)
# ---------------------------------------------------------------------------


class _MockContentStream:
    """Expose fixture bytes through an aiohttp-style incremental body reader."""

    def __init__(self, body: bytes, *, expected_length: str | None = None) -> None:
        self._body = body
        self._expected_length = expected_length
        self._offset = 0
        self._closed = False

    def iter_chunked(self, chunk_size: int, /) -> AsyncIterator[bytes]:
        """Yield at most ``chunk_size`` unread bytes at a time."""
        if type(chunk_size) is not int or chunk_size < 1:
            raise ValueError("chunk_size must be a positive integer")
        return self._iterate_chunks(chunk_size)

    async def _iterate_chunks(self, chunk_size: int) -> AsyncIterator[bytes]:
        while not self._closed and self._offset < len(self._body):
            end = min(self._offset + chunk_size, len(self._body))
            chunk = self._body[self._offset : end]
            self._offset = end
            yield chunk
        if (
            not self._closed
            and self._expected_length is not None
            and str(len(self._body)) != self._expected_length
        ):
            import aiohttp

            raise aiohttp.ClientPayloadError(
                "replay fixture body does not match its declared Content-Length"
            )

    async def read(self) -> bytes:
        """Read the remaining fixture bytes, raising on a truncated fixture."""
        parts: list[bytes] = []
        async for chunk in self.iter_chunked(max(1, len(self._body))):
            parts.append(chunk)
        return b"".join(parts)

    def at_eof(self) -> bool:
        """Return whether the fixture stream has been exhausted or closed."""
        return self._closed or self._offset >= len(self._body)

    def close(self) -> None:
        """Stop further reads from this response stream."""
        self._closed = True
        self._offset = len(self._body)


def _mock_response_expected_length(headers: dict[str, str]) -> str | None:
    """Return a normalized identity-body length without parsing unbounded integers."""
    content_encoding = ""
    raw_length: str | None = None
    for key, value in headers.items():
        normalized_key = key.casefold()
        if normalized_key == "content-encoding":
            content_encoding = value.strip().casefold()
        elif normalized_key == "content-length":
            raw_length = value
    if content_encoding not in {"", "identity"}:
        return None
    if raw_length is None or not raw_length.isascii() or not raw_length.isdecimal():
        return None
    return raw_length.lstrip("0") or "0"


class _MockResponse:
    """
    Minimal response object that satisfies aiohttp.ClientResponse duck-typing.

    Connector code typically calls .status, .headers, .read(), and .json()
    on the response. We implement all four.
    """

    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self._body = body
        self._body_cache: bytes | None = None
        self.content = _MockContentStream(
            body,
            expected_length=_mock_response_expected_length(headers),
        )

    async def read(self) -> bytes:
        if self._body_cache is None:
            self._body_cache = await self.content.read()
        return self._body_cache

    async def json(self, **kwargs: object) -> object:
        del kwargs
        return json.loads((await self.read()).decode("utf-8"))

    async def text(self, **kwargs: object) -> str:
        del kwargs
        return (await self.read()).decode("utf-8")

    def close(self) -> None:
        """Close the fixture response body stream."""
        self.content.close()

    def release(self) -> None:
        """Release this response and prevent any further body reads."""
        self.close()

    async def __aenter__(self) -> _MockResponse:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.release()
