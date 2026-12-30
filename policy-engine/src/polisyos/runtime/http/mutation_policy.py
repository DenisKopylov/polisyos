"""Shared write-path hardening for runtime mutations and live streams."""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import uuid
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from polisyos.common.serialization import fast_json_dumps
from polisyos.core.artifacts import (
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    enforce_core_json_structure_bounds,
    fsync_directory,
    write_bytes_once,
)
from polisyos.core.resources import ResourceReservationError
from polisyos.core.security import AccessScope
from polisyos.runtime.http.errors import problem_response
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.resource_limits import (
    authorization_body_limit,
    mutation_json_limits,
    mutation_minimum_free_bytes,
    mutation_record_limit,
    mutation_record_reservation,
    mutation_response_limits,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from starlette.middleware.base import BaseHTTPMiddleware as _BaseHTTPMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.types import Receive, Scope, Send
else:  # pragma: no cover - optional runtime dependency
    try:
        from starlette.middleware.base import BaseHTTPMiddleware as _BaseHTTPMiddleware
        from starlette.requests import Request
        from starlette.responses import JSONResponse, Response
    except ModuleNotFoundError:  # pragma: no cover
        _BaseHTTPMiddleware = cast("type[Any]", object)
        Request = cast("Any", None)
        Response = cast("Any", None)
        JSONResponse = cast("Any", None)


def _as_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _now_seconds() -> float:
    return time.monotonic()


def _normalize_tenant_id(request: Request) -> str:
    access_scope = getattr(request.state, "access_scope", None)
    if access_scope is not None and getattr(access_scope, "tenant_id", None):
        return str(access_scope.tenant_id)
    if getattr(request.state, "tenant_id", None):
        return str(request.state.tenant_id)
    header_tenant = request.headers.get("X-Tenant-ID")
    if header_tenant:
        return header_tenant
    return "anonymous"


def _request_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _scoped_request_hash(request: Request, body: bytes) -> str:
    """Bind the exact body, query and representation headers without ambiguity."""
    query = request.scope.get("query_string", b"")
    if not isinstance(query, bytes):
        raise ValueError("request query bytes unavailable")
    digest = hashlib.sha256(b"policyos.runtime.scoped-request.v1\0")
    for part in (
        body,
        query,
        fast_json_dumps(request.headers.getlist("Content-Type")).encode("utf-8"),
        fast_json_dumps(request.headers.getlist("Content-Encoding")).encode("utf-8"),
    ):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def _requested_record_reservation(request: Request, *, ceiling: int) -> int:
    """Choose a per-operation file size within the deployment ceiling."""
    raw = request.headers.get("X-PolicyOS-Record-Reservation-Bytes")
    if raw is None:
        return min(mutation_record_reservation(), ceiling)
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("record reservation must be a positive integer")
    requested = int(raw)
    if requested < 1 or requested > ceiling:
        raise ValueError("record reservation exceeds the configured ceiling")
    return requested


def _requested_response_dimension(request: Request, *, header: str, ceiling: int) -> int:
    """Allow a request to narrow one dimension without widening deployment policy."""
    raw = request.headers.get(header)
    if raw is None:
        return ceiling
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("response capacity must be a positive integer")
    requested = int(raw)
    if requested < 1 or requested > ceiling:
        raise ValueError("response capacity exceeds the deployment ceiling")
    return requested


def _estimated_mutation_working_bytes(*, wire: int, decoded: int, nodes: int, record: int) -> int:
    """Estimate a bounded working set; ambient non-cooperating work can still change."""
    node_cost = sys.getsizeof({0: 0}) + sys.getsizeof("") + sys.getsizeof(0)
    # Simultaneous input bytes, decoded Python Unicode, parsed strings and
    # encoder buffers can substantially exceed the serialized byte count.
    return 2 * wire + 12 * decoded + min(nodes, decoded) * node_cost + record


def _reserve_mutation_record(
    root: Path, *, size: int, memory_bytes: int, minimum_free: int
) -> _MutationRecordReservation:
    """Claim capacity and hold the actual future receipt inode."""
    from polisyos.core.resources import reserve_output_file

    if minimum_free:
        observed = os.statvfs(root)
        fragment = observed.f_frsize or observed.f_bsize
        if fragment < 1:
            raise ResourceReservationError("disk_capacity_unknown")
        # Hold extra blocks for the guard, audit, lock and reservation metadata.
        minimum_free += 16 * fragment
        if observed.f_bavail * fragment - size < minimum_free:
            raise ResourceReservationError("disk_capacity_exhausted")
    with _mutation_reservation_registry(root):
        directory = _mutation_reservation_directory(root)
        target = directory / f"{uuid.uuid4().hex}.tmp"
        manager = reserve_output_file(
            target,
            disk_bytes=size,
            memory_bytes=memory_bytes,
            minimum_free_bytes=minimum_free,
            owner="runtime.mutation",
        )
        stream = manager.__enter__()
        claim = target.with_suffix(".claim")
        claim_identity: tuple[int, int] | None = None
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            opened = os.fstat(stream.fileno())
            claim_bytes = f"{opened.st_dev}:{opened.st_ino}\n".encode("ascii")
            if not write_bytes_once(claim, claim_bytes, durable_parent=True):
                raise OSError("mutation reservation claim already exists")
            selected_claim = claim.lstat()
            claim_identity = (selected_claim.st_dev, selected_claim.st_ino)
        except BaseException:
            if _discard_owned_reservation(manager) and claim_identity is not None:
                _remove_reservation_claim(claim, claim_identity)
            raise
    return _MutationRecordReservation(target, stream, manager, size, claim_identity=claim_identity)


@contextlib.contextmanager
def _mutation_reservation_registry(root: Path) -> Iterator[None]:
    """Serialize reservation creation and abandoned-file recovery."""
    fd = os.open(root / ".mutation-capacity.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _mutation_reservation_directory(root: Path) -> Path:
    directory = root / ".mutation-capacity"
    with contextlib.suppress(FileExistsError):
        directory.mkdir(mode=0o700)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise OSError("mutation reservation directory owner is unknown")
    marker = directory / ".owner"
    expected = b"polisyos-mutation-reservation-v1\n"
    if not marker.exists():
        if any(directory.iterdir()):
            raise OSError("mutation reservation directory owner is unknown")
        write_bytes_once(marker, expected, durable_parent=True)
    if (
        marker.is_symlink()
        or marker.stat().st_size != len(expected)
        or marker.read_bytes() != expected
    ):
        raise OSError("mutation reservation directory owner is unknown")
    return directory


def _read_reservation_claim(path: Path) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Read the private inode claim and its own identity without following links."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_size > 128
        ):
            return None
        raw = os.read(fd, 129)
        parts = raw.strip().split(b":")
        if len(parts) != 2 or any(not part.isdigit() for part in parts):
            return None
        visible = path.lstat()
        if (visible.st_dev, visible.st_ino) != (info.st_dev, info.st_ino):
            return None
        return (int(parts[0]), int(parts[1])), (info.st_dev, info.st_ino)
    except OSError:
        return None
    finally:
        os.close(fd)


def _remove_reservation_claim(path: Path, identity: tuple[int, int]) -> None:
    """Remove only the claim inode created or opened by this owner."""
    try:
        current = path.lstat()
        if (
            stat.S_ISREG(current.st_mode)
            and current.st_uid == os.getuid()
            and current.st_nlink == 1
            and (current.st_dev, current.st_ino) == identity
        ):
            path.unlink()
    except FileNotFoundError:
        pass


def _discard_owned_reservation(manager: Any) -> bool:
    """Release the lease without deleting a substituted pathname."""
    try:
        manager.discard()
    except ResourceReservationError as exc:
        if exc.reason == "output_path_identity_changed":
            return False
        raise
    return True


def _assert_reserved_identity(path: Path, fd: int) -> None:
    """Require the visible name to identify the owned, singly linked open inode."""
    visible = path.lstat()
    opened = os.fstat(fd)
    if (
        not stat.S_ISREG(visible.st_mode)
        or not stat.S_ISREG(opened.st_mode)
        or visible.st_uid != os.getuid()
        or opened.st_uid != os.getuid()
        or visible.st_nlink != 1
        or opened.st_nlink != 1
        or (visible.st_dev, visible.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        raise OSError("reserved receipt inode changed")


def _recover_mutation_reservations(root: Path) -> None:
    """Remove only unlocked files from this owner's private working directory."""
    if not os.path.lexists(root / ".mutation-capacity"):
        return
    with _mutation_reservation_registry(root):
        directory = _mutation_reservation_directory(root)
        for path in directory.glob("*.tmp"):
            name = path.stem
            if len(name) != 32 or any(char not in "0123456789abcdef" for char in name):
                continue
            claim = path.with_suffix(".claim")
            claimed = _read_reservation_claim(claim)
            if claimed is None:
                continue
            owner_identity, claim_identity = claimed
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            except (FileNotFoundError, OSError):
                continue
            try:
                selected = os.fstat(fd)
                if (
                    not stat.S_ISREG(selected.st_mode)
                    or selected.st_uid != os.getuid()
                    or selected.st_nlink != 1
                    or (selected.st_dev, selected.st_ino) != owner_identity
                ):
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    current = path.lstat()
                    if (current.st_dev, current.st_ino) == (selected.st_dev, selected.st_ino):
                        path.unlink()
                        _remove_reservation_claim(claim, claim_identity)
                except FileNotFoundError:
                    pass
            finally:
                os.close(fd)


def _cache_key(*, tenant_id: str, method: str, path: str, idempotency_key: str) -> str:
    material = f"{tenant_id}:{method}:{path}:{idempotency_key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _resource_ids_from_payload(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    resource_ids: list[str] = []
    for key in (
        "run_id",
        "job_id",
        "reissued_run_id",
        "promotion_id",
        "pipeline_id",
        "plan_id",
        "data_snapshot_ref",
        "evidence_bundle_ref",
        "record_ref",
        "cursor_ref",
        "decision_packet_ref",
        "event_id",
    ):
        value = payload.get(key)
        if isinstance(value, str) and value:
            resource_ids.append(value)
    for key in ("monitoring_report_ref", "compare_report_ref", "reissue_plan_ref"):
        value = payload.get(key)
        if isinstance(value, dict):
            artifact_id = value.get("artifact_id")
            if isinstance(artifact_id, str) and artifact_id:
                resource_ids.append(artifact_id)
    return sorted(set(resource_ids))


def _is_live_stream_path(path: str) -> bool:
    if path == "/api/v1/runs/live":
        return True
    if path.startswith("/api/v1/runs/") and path.endswith("/live"):
        return True
    return path == "/api/v1/review/live"


def _is_run_predictive_calibration_path(path: str) -> bool:
    """Recognize exactly one run-bound predictive-calibration resource path."""
    parts = path.rstrip("/").split("/")
    return (
        len(parts) == 6
        and parts[:4] == ["", "api", "v1", "runs"]
        and bool(parts[4])
        and parts[5] == "predictive-calibration"
    )


def _is_repeatable_operation_path(method: str, path: str) -> bool:
    """Identify operations whose invocation can create a distinct attempt."""
    if method != "POST":
        return False
    normalized = path.rstrip("/")
    if normalized in {
        "/api/v1/control/runs",
        "/api/v1/control/lex/trigger",
        "/api/v1/control/data/ingest",
    }:
        return True
    parts = normalized.split("/")
    return (
        len(parts) == 7
        and parts[:5] == ["", "api", "v1", "control", "runs"]
        and bool(parts[5])
        and parts[6] == "reissue"
    )


def _scoped_intent_key(request: Request, raw_key: str) -> str | None:
    """Bind a caller key to the verified tenant, cell, subject and issuer."""
    scope = getattr(request.state, "authz_effective_scope", None)
    if not isinstance(scope, AccessScope):
        return None
    principal = RuntimePrincipal.from_access_scope(
        scope, verified_claims=getattr(request.state, "user_claims", None)
    )
    if (
        not principal.authenticated
        or not principal.tenant_id
        or not principal.cell_id
        or not principal.subject
        or (scope.principal_type == "user" and not principal.actor_issuer_sha256)
        or scope.principal_type not in {"user", "service"}
    ):
        return None
    identity = [
        "policyos.runtime.scoped-intent.v1",
        principal.tenant_id,
        principal.cell_id,
        scope.principal_type,
        principal.subject,
        principal.actor_issuer_sha256,
        raw_key,
    ]
    return hashlib.sha256(fast_json_dumps(identity).encode("utf-8")).hexdigest()


_CONTROL_OWNER_ACTIONS = {
    "observation-lifecycle": frozenset({"revisions", "rechecks", "advance"}),
    "policy-revisions": frozenset({"preview", "confirm", "branches", "offline-grants"}),
}


def _is_control_owner_mutation(path: str) -> bool:
    parts = path.rstrip("/").split("/")
    return (
        len(parts) == 7
        and parts[:4] == ["", "api", "v1", "control"]
        and bool(parts[5])
        and parts[4] in _CONTROL_OWNER_ACTIONS
        and parts[6] in _CONTROL_OWNER_ACTIONS[parts[4]]
    )


def _is_mutation_path(method: str, path: str) -> bool:
    return method.upper() == "POST" and (
        path.startswith("/api/v1/control") or _is_run_predictive_calibration_path(path)
    )


def _uses_route_owned_idempotency(
    method: str,
    path: str,
    *,
    has_workflow_intent: bool = False,
    has_durable_workflow_launch_owner: bool = False,
) -> bool:
    """Return whether a route exclusively owns idempotency in its typed store."""
    return method.upper() == "POST" and (
        path.rstrip("/") == "/api/v1/control/runs/nl"
        or path.rstrip("/") == "/api/v1/control/lex/trigger"
        or _is_run_predictive_calibration_path(path)
        or _is_control_owner_mutation(path)
        or (has_workflow_intent and path.rstrip("/") == "/api/v1/control/data/ingest")
        or (has_durable_workflow_launch_owner and path.rstrip("/") == "/api/v1/control/runs")
    )


def _request_has_durable_workflow_launch_owner(body: bytes, *, limits: CoreJsonReadLimits) -> bool:
    """Identify only typed run requests with an installed durable intent owner."""
    try:
        enforce_core_json_structure_bounds(body, limits=limits)
        from polisyos.core.contracts import WorkflowRunRequest

        request = WorkflowRunRequest.model_validate_json(body)
    except (
        CoreJsonReadBoundsRefusalError,
        TypeError,
        ValueError,
        OverflowError,
        UnicodeError,
        RecursionError,
    ):
        return False
    return request.uses_durable_launch_owner


def _rest_ingestion_owner_ready(request: Request) -> bool:
    """Return whether the resolved control service has the durable ingest owner."""
    try:
        from polisyos.runtime.http.container import resolve_control_service
        from polisyos.runtime.http.services.control.rest_ingestion_budget import (
            is_rest_ingestion_owner_ready,
        )
    except ImportError:
        return False
    service = resolve_control_service(request)
    return is_rest_ingestion_owner_ready(getattr(service, "_rest_ingestion_owner", None))


def _is_managed_request(method: str, path: str) -> bool:
    return _is_mutation_path(method, path) or (
        method.upper() == "GET" and _is_live_stream_path(path)
    )


@dataclass(frozen=True, slots=True)
class IdempotencyReplay:
    status_code: int
    body: Any
    media_type: str
    content_encoding: str = ""
    capacity_profile: MutationResponseCapacity | None = None


@dataclass(frozen=True, slots=True)
class MutationResponseCapacity:
    """Selected resource dimensions for one protected response operation."""

    wire_bytes: int
    decoded_bytes: int
    json_depth: int
    json_elements: int
    record_bytes: int
    estimated_memory_bytes: int

    def as_record(self) -> dict[str, int | str]:
        """Return a versioned operational record without conferring authority."""
        return {
            "schema": "policyos.runtime.mutation-response-capacity.v1",
            "wire_bytes": self.wire_bytes,
            "decoded_bytes": self.decoded_bytes,
            "json_depth": self.json_depth,
            "json_elements": self.json_elements,
            "record_bytes": self.record_bytes,
            "estimated_memory_bytes": self.estimated_memory_bytes,
        }

    @classmethod
    def from_record(cls, value: object) -> MutationResponseCapacity:
        """Read the complete profile and reject ambiguous or invalid values."""
        keys = {
            "schema",
            "wire_bytes",
            "decoded_bytes",
            "json_depth",
            "json_elements",
            "record_bytes",
            "estimated_memory_bytes",
        }
        if (
            not isinstance(value, dict)
            or set(value) != keys
            or value.get("schema") != "policyos.runtime.mutation-response-capacity.v1"
        ):
            raise ValueError("invalid mutation response capacity profile")
        numbers = {key: value[key] for key in keys - {"schema"}}
        if any(type(number) is not int or number < 1 for number in numbers.values()):
            raise ValueError("invalid mutation response capacity profile")
        return cls(**numbers)


@dataclass(slots=True)
class _MutationRecordReservation:
    path: Path
    stream: Any
    manager: Any
    capacity: int
    profile: MutationResponseCapacity | None = None
    claim_identity: tuple[int, int] | None = None

    def close(self) -> None:
        """Release the working allocation without removing a published receipt."""
        with _mutation_reservation_registry(self.path.parent.parent):
            if _discard_owned_reservation(self.manager) and self.claim_identity is not None:
                _remove_reservation_claim(self.path.with_suffix(".claim"), self.claim_identity)


class _ResponseCaptureError(Exception):
    """A response could not be captured for a protected mutation."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _decode_response_body(body: bytes, *, content_encoding: str, ceiling: int) -> bytes:
    """Bound decoded bytes independently of the wire representation."""
    encoding = content_encoding.strip().lower()
    if encoding in {"", "identity"}:
        if len(body) > ceiling:
            raise _ResponseCaptureError("decoded_limit")
        return body
    if encoding != "gzip":
        raise _ResponseCaptureError("unsupported_encoding")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(body), mode="rb") as stream:
            decoded = bytearray()
            while True:
                remaining = ceiling - len(decoded)
                chunk = stream.read(min(65_536, remaining + 1))
                if not chunk:
                    break
                if len(chunk) > remaining:
                    raise _ResponseCaptureError("decoded_limit")
                decoded.extend(chunk)
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise _ResponseCaptureError("invalid_encoding") from exc
    return bytes(decoded)


def _gzip_response_bounded(body: bytes, *, ceiling: int) -> bytes:
    """Reconstruct a gzip replay without retaining more than its wire budget."""
    compressor = zlib.compressobj(level=9, wbits=31)
    encoded = bytearray()
    for offset in range(0, len(body), 16_384):
        chunk = compressor.compress(body[offset : offset + 16_384])
        if len(chunk) > ceiling - len(encoded):
            raise _ResponseCaptureError("wire_limit")
        encoded.extend(chunk)
    chunk = compressor.flush()
    if len(chunk) > ceiling - len(encoded):
        raise _ResponseCaptureError("wire_limit")
    encoded.extend(chunk)
    return bytes(encoded)


class RuntimeRateLimiter:
    """Fixed-window rate limits for mutations plus concurrent live-stream budgets."""

    def __init__(
        self,
        *,
        write_limit: int = 24,
        write_window_seconds: int = 60,
        live_limit: int = 8,
        live_window_seconds: int = 60,
        live_concurrency_limit: int = 4,
        metrics: Any | None = None,
    ) -> None:
        self._write_limit = max(write_limit, 1)
        self._write_window_seconds = max(write_window_seconds, 1)
        self._live_limit = max(live_limit, 1)
        self._live_window_seconds = max(live_window_seconds, 1)
        self._live_concurrency_limit = max(live_concurrency_limit, 1)
        self._metrics = metrics
        self._lock = threading.Lock()
        self._request_windows: dict[tuple[str, str], list[float]] = {}
        self._active_live_streams: dict[tuple[str, str], int] = {}

    def check_request(self, *, tenant_id: str, method: str, path: str) -> tuple[bool, int | None]:
        endpoint_key = self._endpoint_bucket(method=method, path=path)
        now = _now_seconds()
        window = (
            self._live_window_seconds
            if endpoint_key.startswith("live:")
            else self._write_window_seconds
        )
        limit = self._live_limit if endpoint_key.startswith("live:") else self._write_limit
        bucket_key = (tenant_id, endpoint_key)
        with self._lock:
            timestamps = [
                stamp for stamp in self._request_windows.get(bucket_key, []) if now - stamp < window
            ]
            if len(timestamps) >= limit:
                retry_after = max(1, int(window - (now - timestamps[0])))
                self._request_windows[bucket_key] = timestamps
                self._record_rate_limit_event(
                    endpoint=endpoint_key, mode="request", outcome="throttled"
                )
                return False, retry_after
            timestamps.append(now)
            self._request_windows[bucket_key] = timestamps
        self._record_rate_limit_event(endpoint=endpoint_key, mode="request", outcome="allowed")
        return True, None

    def acquire_live_stream(self, *, tenant_id: str, path: str) -> tuple[bool, str]:
        endpoint_key = self._endpoint_bucket(method="GET", path=path)
        stream_key = (tenant_id, endpoint_key)
        with self._lock:
            active = self._active_live_streams.get(stream_key, 0)
            if active >= self._live_concurrency_limit:
                self._record_rate_limit_event(
                    endpoint=endpoint_key, mode="concurrency", outcome="throttled"
                )
                return False, ""
            active += 1
            self._active_live_streams[stream_key] = active
        self._record_rate_limit_event(endpoint=endpoint_key, mode="concurrency", outcome="acquired")
        self._set_live_streams(endpoint=endpoint_key, active_streams=active)
        return True, f"{tenant_id}:{path}"

    def release_live_stream(self, *, tenant_id: str, path: str) -> None:
        endpoint_key = self._endpoint_bucket(method="GET", path=path)
        stream_key = (tenant_id, endpoint_key)
        with self._lock:
            active = self._active_live_streams.get(stream_key, 0)
            if active <= 1:
                self._active_live_streams.pop(stream_key, None)
                active = 0
            else:
                active -= 1
                self._active_live_streams[stream_key] = active
        self._set_live_streams(endpoint=endpoint_key, active_streams=active)

    @staticmethod
    def _endpoint_bucket(*, method: str, path: str) -> str:
        if _is_live_stream_path(path):
            if path == "/api/v1/review/live" or path == "/api/v1/runs/live":
                normalized_path = path
            else:
                normalized_path = "/api/v1/runs/{run_id}/live"
            return f"live:{normalized_path}"
        return f"{method.upper()}:{path}"

    def _record_rate_limit_event(self, *, endpoint: str, mode: str, outcome: str) -> None:
        recorder = getattr(self._metrics, "record_runtime_rate_limit_event", None)
        if callable(recorder):
            recorder(endpoint=endpoint, mode=mode, outcome=outcome)

    def _set_live_streams(self, *, endpoint: str, active_streams: int) -> None:
        setter = getattr(self._metrics, "set_runtime_live_streams", None)
        if callable(setter):
            setter(endpoint=endpoint, active_streams=active_streams)


class RuntimeIdempotencyStore:
    """Store completed responses and unresolved keyed HTTP dispatch guards."""

    def __init__(self, *, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        _recover_mutation_reservations(self._root)
        self._lock = threading.Lock()
        self._pending: set[str] = set()

    @contextlib.contextmanager
    def _serialized(self, key: str) -> Iterator[None]:
        """Serialize one key across stores sharing the directory."""
        descriptor = os.open(
            self._root / f".replay-{key}.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def begin(
        self,
        *,
        tenant_id: str,
        method: str,
        path: str,
        idempotency_key: str,
        request_hash: str,
        record_limits: CoreJsonReadLimits | None = None,
        allow_existing_read: bool = True,
    ) -> tuple[str, IdempotencyReplay | None]:
        key = _cache_key(
            tenant_id=tenant_id,
            method=method,
            path=path,
            idempotency_key=idempotency_key,
        )
        path_on_disk = self._root / f"{key}.json"
        with self._serialized(key):
            if os.path.lexists(path_on_disk.with_suffix(path_on_disk.suffix + ".rollback")):
                with self._lock:
                    return ("pending" if key in self._pending else "unresolved"), None
            if path_on_disk.exists():
                if not allow_existing_read:
                    return "reservation_required", None
                state, replay = self._read_record(
                    path_on_disk, request_hash=request_hash, limits=record_limits
                )
                with self._lock:
                    if state == "unresolved" and key in self._pending:
                        return "pending", None
                return state, replay
            with self._lock:
                if key in self._pending:
                    return "pending", None
                self._pending.add(key)
        return "started", None

    @staticmethod
    def _read_record(
        target: Path, *, request_hash: str, limits: CoreJsonReadLimits | None = None
    ) -> tuple[str, IdempotencyReplay | None]:
        # A durable rollback link fences a receipt whose final sync failed.
        if os.path.lexists(target.with_suffix(target.suffix + ".rollback")):
            return "unresolved", None
        if limits is None:
            record = json.loads(target.read_text(encoding="utf-8"))
        else:
            bounded = bytearray()
            with target.open("rb") as handle:
                while True:
                    remaining = limits.max_bytes - len(bounded)
                    chunk = handle.read(min(65_536, remaining + 1))
                    if not chunk:
                        break
                    if len(chunk) > remaining:
                        return "record_unavailable", None
                    bounded.extend(chunk)
            raw = bytes(bounded)
            try:
                enforce_core_json_structure_bounds(raw, limits=limits)
            except CoreJsonReadBoundsRefusalError:
                return "record_unavailable", None
            try:
                record = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return "unresolved", None
            except (ValueError, RecursionError):
                # The interpreter can refuse numeric conversion or nesting
                # even when the selected byte limit permits the record.
                return "record_unavailable", None
        if not isinstance(record, dict):
            return "unresolved", None
        recorded_hash = record.get("request_hash")
        if type(recorded_hash) is not str:
            return "record_unavailable", None
        if recorded_hash != request_hash:
            return "mismatch", None
        # Completed receipts use the original format without a state tag.
        if "state" in record:
            return "unresolved", None
        status_code = record.get("status_code")
        if type(status_code) is not int or not 100 <= status_code <= 599:
            return "record_unavailable", None
        content_encoding = record.get("content_encoding", "")
        if type(content_encoding) is not str or content_encoding not in {"", "gzip"}:
            return "unresolved", None
        capacity_profile = None
        if "response_capacity" in record:
            try:
                capacity_profile = MutationResponseCapacity.from_record(record["response_capacity"])
            except ValueError:
                return "unresolved", None
        return (
            "replay",
            IdempotencyReplay(
                status_code=status_code,
                body=record.get("body"),
                media_type=str(record.get("media_type") or "application/json"),
                content_encoding=content_encoding,
                capacity_profile=capacity_profile,
            ),
        )

    def _protect_http_dispatch(
        self,
        *,
        tenant_id: str,
        method: str,
        path: str,
        idempotency_key: str,
        request_hash: str,
        record_limits: CoreJsonReadLimits | None = None,
        capacity_profile: MutationResponseCapacity | None = None,
    ) -> tuple[str, IdempotencyReplay | None]:
        """Publish the HTTP guard before effect handoff, or read the prior outcome."""
        key = _cache_key(
            tenant_id=tenant_id,
            method=method,
            path=path,
            idempotency_key=idempotency_key,
        )
        target = self._root / f"{key}.json"
        guard: dict[str, Any] = {
            "state": "unresolved",
            "request_hash": request_hash,
            "opened_at": time.time(),
        }
        if capacity_profile is not None:
            guard["response_capacity"] = capacity_profile.as_record()
        guard_bytes = fast_json_dumps(guard, sort_keys=True).encode("utf-8")
        if record_limits is not None and len(guard_bytes) > record_limits.max_bytes:
            raise _ResponseCaptureError("record_limit")
        with self._serialized(key):
            with self._lock:
                if key not in self._pending:
                    raise RuntimeError("Keyed HTTP dispatch has no local reservation")
            if os.path.lexists(target.with_suffix(target.suffix + ".rollback")):
                return "unresolved", None
            if write_bytes_once(target, guard_bytes, durable_parent=True):
                return "started", None
            return self._read_record(target, request_hash=request_hash, limits=record_limits)

    def complete(
        self,
        *,
        tenant_id: str,
        method: str,
        path: str,
        idempotency_key: str,
        request_hash: str,
        status_code: int,
        media_type: str,
        body: Any,
        max_record_bytes: int | None = None,
        content_encoding: str = "",
        reservation: _MutationRecordReservation | None = None,
    ) -> None:
        key = _cache_key(
            tenant_id=tenant_id,
            method=method,
            path=path,
            idempotency_key=idempotency_key,
        )
        record = {
            "tenant_id": tenant_id,
            "method": method,
            "path": path,
            "idempotency_key": idempotency_key,
            "request_hash": request_hash,
            "status_code": status_code,
            "media_type": media_type,
            "body": body,
            "completed_at": time.time(),
        }
        if content_encoding:
            if content_encoding != "gzip":
                raise ValueError("unsupported retained content encoding")
            record["content_encoding"] = content_encoding
        if reservation is not None and reservation.profile is not None:
            record["response_capacity"] = reservation.profile.as_record()
        target = self._root / f"{key}.json"
        with self._serialized(key):
            if max_record_bytes is None:
                self._atomic_write_json(target, record)
            elif reservation is not None:
                self._atomic_write_json(
                    target, record, max_bytes=max_record_bytes, reservation=reservation
                )
            else:
                self._atomic_write_json(target, record, max_bytes=max_record_bytes)
            with self._lock:
                self._pending.discard(key)

    def fail(
        self,
        *,
        tenant_id: str,
        method: str,
        path: str,
        idempotency_key: str,
    ) -> None:
        key = _cache_key(
            tenant_id=tenant_id,
            method=method,
            path=path,
            idempotency_key=idempotency_key,
        )
        with self._lock:
            self._pending.discard(key)

    @staticmethod
    def _atomic_write_json(
        target: Path,
        payload: dict[str, Any],
        *,
        max_bytes: int | None = None,
        reservation: _MutationRecordReservation | None = None,
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if reservation is None:
            fd, tmp_name = tempfile.mkstemp(prefix=target.stem, suffix=".tmp", dir=target.parent)
            manager = os.fdopen(fd, "w+b")
        else:
            fd, tmp_name = reservation.stream.fileno(), str(reservation.path)
            _assert_reserved_identity(reservation.path, fd)
            if max_bytes != reservation.capacity:
                raise ValueError("reserved receipt capacity changed")
            manager = contextlib.nullcontext(reservation.stream)
        try:
            with manager as handle:
                handle.seek(0)
                if max_bytes is None:
                    handle.write(fast_json_dumps(payload, sort_keys=True).encode("utf-8"))
                else:
                    encoder = json.JSONEncoder(
                        ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
                    )
                    written = 0
                    for piece in encoder.iterencode(payload):
                        if len(piece) > max_bytes - written:
                            raise _ResponseCaptureError("record_limit")
                        data = piece.encode("utf-8")
                        written += len(data)
                        if written > max_bytes:
                            raise _ResponseCaptureError("record_limit")
                        handle.write(data)
                handle.flush()
                if max_bytes is not None:
                    os.ftruncate(handle.fileno(), written)
                os.fsync(handle.fileno())
            # The retained dispatch guard remains a durable witness until the
            # completed receipt has been installed and its directory synced.
            rollback = target.with_suffix(target.suffix + ".rollback")
            if max_bytes is not None:
                os.link(target, rollback, follow_symlinks=False)
                fsync_directory(target.parent)
            if reservation is not None:
                _assert_reserved_identity(reservation.path, fd)
            os.replace(tmp_name, target)
            if reservation is not None:
                _assert_reserved_identity(target, fd)
            if max_bytes is not None:
                fsync_directory(target.parent)
                rollback.unlink()
                # Receipt publication is already durable. A resurrected
                # rollback after a crash can only produce a safe refusal.
                with contextlib.suppress(OSError):
                    fsync_directory(target.parent)
        finally:
            if reservation is None and os.path.exists(tmp_name):
                os.unlink(tmp_name)


class RuntimeMutationAuditTrail:
    """Append-only mutation audit log for compliance review and incident analysis."""

    def __init__(self, *, path: Path) -> None:
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, entry: dict[str, Any]) -> None:
        line = fast_json_dumps(entry, sort_keys=False) + "\n"
        with self._lock, self._path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


class MutationProtectionMiddleware(_BaseHTTPMiddleware):
    """Apply rate limiting, idempotency replay, and mutation audit logging."""

    def __init__(
        self,
        app: Any,
        *,
        rate_limiter: RuntimeRateLimiter,
        idempotency_store: RuntimeIdempotencyStore,
        audit_trail: RuntimeMutationAuditTrail,
    ) -> None:
        if JSONResponse is None:
            raise RuntimeError(
                "MutationProtectionMiddleware requires starlette/fastapi dependencies"
            )
        super().__init__(app)
        self._rate_limiter = rate_limiter
        self._idempotency_store = idempotency_store
        self._scoped_intent_store: RuntimeIdempotencyStore | None = None
        self._scoped_intent_store_lock = threading.Lock()
        self._audit_trail = audit_trail
        self._json_response_cls = cast("Any", JSONResponse)
        self._live_stream_slot_key = f"polisyos.runtime.http.live_stream_slot.{id(self)}"
        self._mutation_slot_key = f"polisyos.runtime.http.mutation_slot.{id(self)}"
        self._record_reservation_slot_key = f"polisyos.runtime.http.record_reservation.{id(self)}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Release request-local reservations even when the ASGI request is interrupted."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            slot = scope.pop(self._live_stream_slot_key, None)
            if slot is not None:
                tenant_id, path = slot
                self._rate_limiter.release_live_stream(tenant_id=tenant_id, path=path)
            mutation_slot = scope.pop(self._mutation_slot_key, None)
            reservation = scope.pop(self._record_reservation_slot_key, None)
            try:
                if reservation is not None:
                    reservation.close()
            finally:
                if mutation_slot is not None:
                    tenant_id, method, path, idempotency_key, store = mutation_slot
                    store.fail(
                        tenant_id=tenant_id,
                        method=method,
                        path=path,
                        idempotency_key=idempotency_key,
                    )

    def _get_scoped_intent_store(self) -> RuntimeIdempotencyStore:
        with self._scoped_intent_store_lock:
            if self._scoped_intent_store is None:
                self._scoped_intent_store = RuntimeIdempotencyStore(
                    root=self._idempotency_store._root / ".scoped-intents"
                )
            return self._scoped_intent_store

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        method = request.method.upper()
        path = str(getattr(request.url, "path", ""))
        if not _is_managed_request(method, path):
            return await call_next(request)

        tenant_id = _normalize_tenant_id(request)
        request_id = getattr(getattr(request, "state", object()), "request_id", None)
        # Resolve the capture capacity before the route may change state.
        try:
            if _is_mutation_path(method, path):
                wire_limit, decoded_limit = mutation_response_limits()
                max_depth, max_elements = mutation_json_limits()
                # HTTP response bytes have no artifact manifest to inspect.
                json_limits = CoreJsonReadLimits(
                    max_bytes=decoded_limit,
                    max_depth=max_depth,
                    max_elements=max_elements,
                    max_manifest_bytes=1,
                )
                # The record envelope adds one JSON level and a fixed set of
                # metadata fields around the captured response body.
                record_limits = CoreJsonReadLimits(
                    max_bytes=mutation_record_limit(),
                    max_depth=max_depth + 1,
                    max_elements=max_elements + 64,
                    max_manifest_bytes=1,
                )
            else:
                wire_limit, decoded_limit, json_limits, record_limits = 0, 0, None, None
        except ValueError:
            return problem_response(
                status_code=503,
                code="mutation_response_capacity_unavailable",
                detail="Response capture capacity is not available. No mutation was started.",
                request_id=request_id,
                instance=path,
                error="mutation_response_capacity_unavailable",
            )
        legacy_idempotency_key = (
            request.headers.get("X-Idempotency-Key") if _is_mutation_path(method, path) else None
        )
        repeatable = _is_repeatable_operation_path(method, path)
        standard_key = request.headers.get("Idempotency-Key") if repeatable else None
        intent_store = self._idempotency_store
        if repeatable:
            standard_count = len(request.headers.getlist("Idempotency-Key"))
            legacy_count = len(request.headers.getlist("X-Idempotency-Key"))
            if standard_count > 1 or legacy_count > 1 or (standard_count and legacy_count):
                return problem_response(
                    status_code=422,
                    code="operation_intent_key_ambiguous",
                    detail="Supply at most one operation intent key.",
                    request_id=request_id,
                    instance=path,
                    error="operation_intent_key_ambiguous",
                )
            if path.rstrip("/") == "/api/v1/control/data/ingest":
                if not standard_key or legacy_count:
                    return problem_response(
                        status_code=422,
                        code="ingestion_intent_key_required",
                        detail="Data ingestion requires one Idempotency-Key.",
                        request_id=request_id,
                        instance=path,
                        error="ingestion_intent_key_required",
                    )
                # A header alone does not establish route-owned idempotency.
                # The concrete service owner must be installed and verified.
                if not _rest_ingestion_owner_ready(request):
                    return problem_response(
                        status_code=503,
                        code="ingestion_intent_owner_unavailable",
                        detail="The data ingestion intent owner is not available.",
                        request_id=request_id,
                        instance=path,
                        error="ingestion_intent_owner_unavailable",
                    )
            if not standard_count and not legacy_count:
                code = (
                    "ingestion_intent_key_required"
                    if path.rstrip("/") == "/api/v1/control/data/ingest"
                    else "operation_intent_key_required"
                )
                return problem_response(
                    status_code=422,
                    code=code,
                    detail="This operation requires one durable Idempotency-Key.",
                    request_id=request_id,
                    instance=path,
                    error=code,
                )
        workflow_owner_body: bytes | None = None
        has_durable_workflow_launch_owner = False
        if (
            method == "POST"
            and path.rstrip("/") == "/api/v1/control/runs"
            and request.headers.getlist("Idempotency-Key")
        ):
            # The route-level owner consumes the standard header. Its legacy X-key path
            # still relies on the compatibility response cache below.
            workflow_owner_body = await request.body()
            if json_limits is not None:
                workflow_owner_limits = CoreJsonReadLimits(
                    max_bytes=authorization_body_limit(),
                    max_depth=max_depth,
                    max_elements=max_elements,
                    max_manifest_bytes=1,
                )
                has_durable_workflow_launch_owner = _request_has_durable_workflow_launch_owner(
                    workflow_owner_body, limits=workflow_owner_limits
                )

        # Even a rejected route-owned request must reach its scoped validation.
        route_owned = _uses_route_owned_idempotency(
            method,
            path,
            has_workflow_intent="Idempotency-Key" in request.headers,
            has_durable_workflow_launch_owner=has_durable_workflow_launch_owner,
        )
        idempotency_key = None if route_owned else legacy_idempotency_key
        if repeatable and not route_owned and standard_count:
            idempotency_key = standard_key
        if repeatable and not route_owned and (standard_count or legacy_count):
            if (
                not idempotency_key
                or len(idempotency_key) > 128
                or any(ord(char) < 33 or ord(char) > 126 for char in idempotency_key)
            ):
                return problem_response(
                    status_code=422,
                    code="operation_intent_key_invalid",
                    detail=(
                        "The operation intent key must be printable ASCII and at most "
                        "128 characters."
                    ),
                    request_id=request_id,
                    instance=path,
                    error="operation_intent_key_invalid",
                )
            raw_key = idempotency_key
            idempotency_key = _scoped_intent_key(request, raw_key)
            if idempotency_key is None:
                return problem_response(
                    status_code=403,
                    code="operation_intent_scope_unavailable",
                    detail="A verified tenant, cell and principal are required for this intent.",
                    request_id=request_id,
                    instance=path,
                    error="operation_intent_scope_unavailable",
                )
            old_key = _cache_key(
                tenant_id=tenant_id, method=method, path=path, idempotency_key=raw_key
            )
            old_record = self._idempotency_store._root / f"{old_key}.json"
            if os.path.lexists(old_record) or os.path.lexists(
                old_record.with_suffix(old_record.suffix + ".rollback")
            ):
                return problem_response(
                    status_code=409,
                    code="operation_intent_legacy_scope_unverifiable",
                    detail=(
                        "The earlier intent has no verified principal scope; "
                        "its owner must reconcile it."
                    ),
                    request_id=request_id,
                    instance=path,
                    error="operation_intent_legacy_scope_unverifiable",
                )
            intent_store = self._get_scoped_intent_store()
        if idempotency_key:
            try:
                wire_limit = _requested_response_dimension(
                    request, header="X-PolicyOS-Response-Wire-Bytes", ceiling=wire_limit
                )
                decoded_limit = _requested_response_dimension(
                    request, header="X-PolicyOS-Response-Decoded-Bytes", ceiling=decoded_limit
                )
                max_depth = _requested_response_dimension(
                    request, header="X-PolicyOS-Response-JSON-Depth", ceiling=max_depth
                )
                max_elements = _requested_response_dimension(
                    request, header="X-PolicyOS-Response-JSON-Elements", ceiling=max_elements
                )
                json_limits = CoreJsonReadLimits(
                    max_bytes=decoded_limit,
                    max_depth=max_depth,
                    max_elements=max_elements,
                    max_manifest_bytes=1,
                )
                record_limits = CoreJsonReadLimits(
                    max_bytes=record_limits.max_bytes if record_limits else 1,
                    max_depth=max_depth + 1,
                    max_elements=max_elements + 64,
                    max_manifest_bytes=1,
                )
            except ValueError:
                return problem_response(
                    status_code=422,
                    code="mutation_response_reservation_invalid",
                    detail="A requested response dimension is outside the deployment profile.",
                    request_id=request_id,
                    instance=path,
                    error="mutation_response_reservation_invalid",
                )
        request_hash_value: str | None = None
        if legacy_idempotency_key or idempotency_key:
            raw_body = (
                workflow_owner_body if workflow_owner_body is not None else await request.body()
            )
            if repeatable and not route_owned and idempotency_key:
                try:
                    request_hash_value = _scoped_request_hash(request, raw_body)
                except (ValueError, OverflowError, UnicodeError):
                    return problem_response(
                        status_code=422,
                        code="operation_intent_binding_invalid",
                        detail="The request could not be bound to its intent key.",
                        request_id=request_id,
                        instance=path,
                        error="operation_intent_binding_invalid",
                    )
            else:
                request_hash_value = _request_hash(raw_body)
            if idempotency_key:
                state, replay = intent_store.begin(
                    tenant_id=tenant_id,
                    method=method,
                    path=path,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash_value,
                    record_limits=record_limits,
                    allow_existing_read=False,
                )
                if state == "reservation_required":
                    # A retained response can be much larger than the caller's
                    # current output allowance. Reserve its parsing/rendering
                    # working set before opening the record; a concurrent
                    # replacement may be smaller, but may not grow this read.
                    key = _cache_key(
                        tenant_id=tenant_id,
                        method=method,
                        path=path,
                        idempotency_key=idempotency_key,
                    )
                    try:
                        size = (intent_store._root / f"{key}.json").stat().st_size
                        if record_limits is None or size < 0 or size > record_limits.max_bytes:
                            raise ValueError("retained record exceeds current capacity")
                        read_limit = max(1, size)
                        read_limits = CoreJsonReadLimits(
                            max_bytes=read_limit,
                            max_depth=record_limits.max_depth,
                            max_elements=record_limits.max_elements,
                            max_manifest_bytes=1,
                        )
                        # JSON re-encoding may escape a scalar by up to six
                        # bytes per input byte before the output check runs.
                        render_bound = 6 * read_limit
                        read_working_bytes = _estimated_mutation_working_bytes(
                            wire=render_bound,
                            decoded=render_bound,
                            nodes=record_limits.max_elements,
                            record=read_limit,
                        )
                        reservation = _reserve_mutation_record(
                            intent_store._root,
                            size=1,
                            memory_bytes=read_working_bytes,
                            minimum_free=mutation_minimum_free_bytes(),
                        )
                        request.scope[self._record_reservation_slot_key] = reservation
                        state, replay = intent_store.begin(
                            tenant_id=tenant_id,
                            method=method,
                            path=path,
                            idempotency_key=idempotency_key,
                            request_hash=request_hash_value,
                            record_limits=read_limits,
                        )
                    except (OSError, ValueError, OverflowError, ResourceReservationError):
                        state, replay = "record_unavailable", None
                    if state == "started":
                        request.scope[self._mutation_slot_key] = (
                            tenant_id,
                            method,
                            path,
                            idempotency_key,
                            intent_store,
                        )
                        reservation = request.scope.pop(self._record_reservation_slot_key, None)
                        if reservation is not None:
                            reservation.close()
                if state != "started":
                    return self._retained_mutation_response(
                        state,
                        replay,
                        request_id=request_id,
                        path=path,
                        wire_limit=wire_limit,
                        json_limits=json_limits,
                    )
                request.scope[self._mutation_slot_key] = (
                    tenant_id,
                    method,
                    path,
                    idempotency_key,
                    intent_store,
                )

        allowed, retry_after = self._rate_limiter.check_request(
            tenant_id=tenant_id,
            method=method,
            path=path,
        )
        if not allowed:
            return problem_response(
                status_code=429,
                code="rate_limit_exceeded",
                detail="Runtime request rate limit exceeded",
                request_id=request_id,
                instance=path,
                error="rate_limit_exceeded",
                extensions={"retry_after_seconds": retry_after},
            )

        if _is_live_stream_path(path):
            acquired, _ = self._rate_limiter.acquire_live_stream(
                tenant_id=tenant_id,
                path=path,
            )
            if not acquired:
                return problem_response(
                    status_code=429,
                    code="live_stream_limit_exceeded",
                    detail="Too many concurrent live streams for this tenant and endpoint",
                    request_id=request_id,
                    instance=path,
                    error="live_stream_limit_exceeded",
                )
            request.scope[self._live_stream_slot_key] = (tenant_id, path)

        if idempotency_key and request_hash_value is not None:
            # Bound one operation independently of the deployment ceiling and
            # reserve the actual future receipt inode before dispatch.
            try:
                capacity = _requested_record_reservation(
                    request, ceiling=record_limits.max_bytes if record_limits else 0
                )
            except ValueError:
                user_supplied = "X-PolicyOS-Record-Reservation-Bytes" in request.headers
                code = (
                    "mutation_response_reservation_invalid"
                    if user_supplied
                    else "mutation_response_capacity_unavailable"
                )
                return problem_response(
                    status_code=422 if user_supplied else 503,
                    code=code,
                    detail=(
                        "The receipt reservation is unavailable or outside the deployment profile."
                    ),
                    request_id=request_id,
                    instance=path,
                    error=code,
                )
            try:
                operation_wire_limit = wire_limit
                operation_decoded_limit = decoded_limit
                operation_json_limits = CoreJsonReadLimits(
                    max_bytes=operation_decoded_limit,
                    max_depth=max_depth,
                    max_elements=max_elements,
                    max_manifest_bytes=1,
                )
                operation_record_limits = CoreJsonReadLimits(
                    max_bytes=capacity,
                    max_depth=max_depth + 1,
                    max_elements=max_elements + 64,
                    max_manifest_bytes=1,
                )
                working_bytes = _estimated_mutation_working_bytes(
                    wire=operation_wire_limit,
                    decoded=operation_decoded_limit,
                    nodes=max_elements,
                    record=capacity,
                )
                minimum_free = mutation_minimum_free_bytes()
                try:
                    reservation = _reserve_mutation_record(
                        intent_store._root,
                        size=capacity,
                        memory_bytes=working_bytes,
                        minimum_free=minimum_free,
                    )
                except ResourceReservationError as exc:
                    if exc.reason != "disk_capacity_exhausted":
                        raise
                    _recover_mutation_reservations(intent_store._root)
                    reservation = _reserve_mutation_record(
                        intent_store._root,
                        size=capacity,
                        memory_bytes=working_bytes,
                        minimum_free=minimum_free,
                    )
            except (OSError, ValueError, OverflowError, ResourceReservationError):
                return problem_response(
                    status_code=503,
                    code="mutation_response_capacity_unavailable",
                    detail=(
                        "A working memory and receipt reservation could not be established. "
                        "No mutation was started."
                    ),
                    request_id=request_id,
                    instance=path,
                    error="mutation_response_capacity_unavailable",
                )
            request.scope[self._record_reservation_slot_key] = reservation
            reservation.profile = MutationResponseCapacity(
                wire_bytes=operation_wire_limit,
                decoded_bytes=operation_decoded_limit,
                json_depth=max_depth,
                json_elements=max_elements,
                record_bytes=capacity,
                estimated_memory_bytes=working_bytes,
            )
            request.state.mutation_record_reservation_bytes = capacity
            request.state.mutation_response_capacity = reservation.profile
            request.state.mutation_response_wire_bytes = operation_wire_limit
            request.state.mutation_response_decoded_bytes = operation_decoded_limit
            request.state.mutation_response_json_depth = max_depth
            request.state.mutation_response_json_elements = max_elements
            try:
                state, replay = intent_store._protect_http_dispatch(
                    tenant_id=tenant_id,
                    method=method,
                    path=path,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash_value,
                    record_limits=operation_record_limits,
                    capacity_profile=reservation.profile,
                )
            except _ResponseCaptureError:
                return problem_response(
                    status_code=503,
                    code="mutation_response_capacity_unavailable",
                    detail=(
                        "The dispatch guard exceeds configured record capacity. "
                        "No mutation was started."
                    ),
                    request_id=request_id,
                    instance=path,
                    error="mutation_response_capacity_unavailable",
                )
            if state != "started":
                return self._retained_mutation_response(
                    state,
                    replay,
                    request_id=request_id,
                    path=path,
                    wire_limit=wire_limit,
                    json_limits=json_limits,
                )
            wire_limit = operation_wire_limit
            decoded_limit = operation_decoded_limit
            json_limits = operation_json_limits
            record_limits = operation_record_limits

        try:
            response = await call_next(request)
        except Exception:
            if getattr(request.state, "mutation_repeat_safety", None) == "unprotected_new_attempt":
                return self._unavailable_mutation_response(
                    request=request,
                    tenant_id=tenant_id,
                    path=path,
                    request_hash_value=request_hash_value,
                    reason="handler_error",
                )
            self._append_audit_entry(
                request=request,
                tenant_id=tenant_id,
                path=path,
                outcome="error",
                status_code=500,
                resource_ids=[],
                request_hash_value=request_hash_value,
                response_hash=None,
            )
            raise

        if _is_live_stream_path(path):
            if getattr(response, "body_iterator", None) is not None:
                self._append_audit_entry(
                    request=request,
                    tenant_id=tenant_id,
                    path=path,
                    outcome="stream_opened",
                    status_code=int(getattr(response, "status_code", 200)),
                    resource_ids=[],
                    request_hash_value=None,
                    response_hash=None,
                )
            return response

        payload = None
        response_hash = None
        media_type = getattr(response, "media_type", None) or response.headers.get(
            "content-type", "application/json"
        )
        try:
            body_bytes = await self._capture_response_body(response, ceiling=wire_limit)
            if body_bytes:
                decoded_bytes = _decode_response_body(
                    body_bytes,
                    content_encoding=str(response.headers.get("content-encoding", "")),
                    ceiling=decoded_limit,
                )
                if "json" in str(media_type):
                    if json_limits is None:
                        raise _ResponseCaptureError("json_limits_unavailable")
                    try:
                        enforce_core_json_structure_bounds(decoded_bytes, limits=json_limits)
                    except CoreJsonReadBoundsRefusalError as exc:
                        raise _ResponseCaptureError(f"json_{exc.limit_name}") from exc
                    payload = json.loads(decoded_bytes.decode("utf-8"))
                else:
                    payload = decoded_bytes.decode("utf-8")
                response_hash = hashlib.sha256(body_bytes).hexdigest()
        except _ResponseCaptureError as exc:
            return self._unavailable_mutation_response(
                request=request,
                tenant_id=tenant_id,
                path=path,
                request_hash_value=request_hash_value,
                reason=exc.reason,
            )
        except Exception:
            return self._unavailable_mutation_response(
                request=request,
                tenant_id=tenant_id,
                path=path,
                request_hash_value=request_hash_value,
                reason="invalid_or_interrupted_response",
            )

        # Publish the audit entry before making the result replayable.
        try:
            self._append_audit_entry(
                request=request,
                tenant_id=tenant_id,
                path=path,
                outcome=(
                    "success" if int(getattr(response, "status_code", 500)) < 400 else "rejected"
                ),
                status_code=int(getattr(response, "status_code", 500)),
                resource_ids=_resource_ids_from_payload(payload),
                request_hash_value=request_hash_value,
                response_hash=response_hash,
            )
        except OSError:
            return self._unavailable_mutation_response(
                request=request,
                tenant_id=tenant_id,
                path=path,
                request_hash_value=request_hash_value,
                reason="audit_unavailable",
            )

        if (
            idempotency_key
            and request_hash_value is not None
            and int(getattr(response, "status_code", 500)) < 500
        ):
            try:
                intent_store.complete(
                    tenant_id=tenant_id,
                    method=method,
                    path=path,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash_value,
                    status_code=int(getattr(response, "status_code", 500)),
                    media_type=str(media_type),
                    body=payload,
                    max_record_bytes=record_limits.max_bytes if record_limits else None,
                    content_encoding=(
                        "gzip"
                        if str(response.headers.get("content-encoding", "")).strip().lower()
                        == "gzip"
                        else ""
                    ),
                    reservation=request.scope.get(self._record_reservation_slot_key),
                )
            except _ResponseCaptureError as exc:
                return self._unavailable_mutation_response(
                    request=request,
                    tenant_id=tenant_id,
                    path=path,
                    request_hash_value=request_hash_value,
                    reason=exc.reason,
                )
            except (OSError, ValueError, TypeError):
                return self._unavailable_mutation_response(
                    request=request,
                    tenant_id=tenant_id,
                    path=path,
                    request_hash_value=request_hash_value,
                    reason="receipt_unavailable",
                )
            request.scope.pop(self._mutation_slot_key)

        if getattr(request.state, "mutation_repeat_safety", None) == "unprotected_new_attempt":
            response.headers["X-PolicyOS-Idempotency"] = "unprotected-new-attempt"
        return response

    def _unavailable_mutation_response(
        self,
        *,
        request: Request,
        tenant_id: str,
        path: str,
        request_hash_value: str | None,
        reason: str,
    ) -> Any:
        """Keep the prior dispatch unresolved if its result cannot be retained."""
        # The durable dispatch guard still prevents a second keyed mutation.
        with contextlib.suppress(OSError):
            self._append_audit_entry(
                request=request,
                tenant_id=tenant_id,
                path=path,
                outcome="error",
                status_code=409,
                resource_ids=[],
                request_hash_value=request_hash_value,
                response_hash=None,
                capture_issue=reason,
            )
        unprotected = (
            getattr(request.state, "mutation_repeat_safety", None) == "unprotected_new_attempt"
        )
        code = (
            "mutation_response_unavailable_unprotected"
            if unprotected
            else "mutation_response_unavailable"
        )
        detail = (
            "The operation may have completed. No durable intent key was supplied; "
            "a retry can start another attempt. Check its owner before retrying."
            if unprotected
            else "The mutation may have completed. Check its owner before retrying."
        )
        return problem_response(
            status_code=409,
            code=code,
            detail=detail,
            request_id=getattr(request.state, "request_id", None),
            instance=path,
            error=code,
            extensions={
                "reason": reason,
                **({"repeat_safety": "unprotected"} if unprotected else {}),
            },
        )

    def _retained_mutation_response(
        self,
        state: str,
        replay: IdempotencyReplay | None,
        *,
        request_id: str | None,
        path: str,
        wire_limit: int,
        json_limits: CoreJsonReadLimits | None,
    ) -> Any:
        if state == "replay" and replay is not None:
            is_json = "json" in replay.media_type.lower()
            try:
                if is_json:
                    response = self._json_response_cls(
                        status_code=replay.status_code,
                        content=replay.body,
                        headers={"content-type": replay.media_type},
                    )
                else:
                    response = cast("Any", Response)(
                        status_code=replay.status_code,
                        content="" if replay.body is None else str(replay.body),
                        headers={"content-type": replay.media_type},
                    )
            except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
                # A malformed stored result is not proof of an executable replay.
                return self._retained_mutation_response(
                    "record_unavailable",
                    None,
                    request_id=request_id,
                    path=path,
                    wire_limit=wire_limit,
                    json_limits=json_limits,
                )
            if json_limits is None or len(response.body) > json_limits.max_bytes:
                state = "replay_limited"
            elif is_json:
                try:
                    enforce_core_json_structure_bounds(response.body, limits=json_limits)
                except CoreJsonReadBoundsRefusalError:
                    state = "replay_limited"
            prior = replay.capacity_profile
            if state == "replay" and prior is not None:
                if len(response.body) > prior.decoded_bytes:
                    state = "replay_limited"
                elif is_json:
                    prior_limits = CoreJsonReadLimits(
                        max_bytes=prior.decoded_bytes,
                        max_depth=prior.json_depth,
                        max_elements=prior.json_elements,
                        max_manifest_bytes=1,
                    )
                    try:
                        enforce_core_json_structure_bounds(response.body, limits=prior_limits)
                    except CoreJsonReadBoundsRefusalError:
                        state = "replay_limited"
            if state == "replay":
                if replay.content_encoding == "gzip":
                    try:
                        response.body = _gzip_response_bounded(
                            response.body,
                            ceiling=min(wire_limit, prior.wire_bytes) if prior else wire_limit,
                        )
                    except _ResponseCaptureError:
                        state = "replay_limited"
                    else:
                        response.headers["content-encoding"] = "gzip"
                        response.headers["content-length"] = str(len(response.body))
                elif len(response.body) > wire_limit or (
                    prior is not None and len(response.body) > prior.wire_bytes
                ):
                    state = "replay_limited"
            if state == "replay":
                response.headers["X-Idempotent-Replay"] = "true"
                return response
        if state == "mismatch":
            code = "idempotency_key_reused"
            detail = "X-Idempotency-Key cannot be reused with a different request payload"
        elif state == "pending":
            code = "idempotency_request_in_progress"
            detail = "A matching idempotent request is still in progress"
        elif state == "replay_limited":
            code = "idempotency_replay_limited"
            detail = "The retained outcome exceeds the current response or record capacity."
        elif state == "record_unavailable":
            code = "idempotency_record_unavailable"
            detail = (
                "The earlier mutation state cannot be read within available capacity. "
                "Check its owner before retrying."
            )
        else:
            code = "idempotency_request_unresolved"
            detail = "The earlier mutation outcome is unresolved. Check its owner before retrying."
        return problem_response(
            status_code=409,
            code=code,
            detail=detail,
            request_id=request_id,
            instance=path,
            error=code,
        )

    async def _capture_response_body(self, response: Response, *, ceiling: int) -> bytes:
        response_any = cast("Any", response)
        body_iterator = getattr(response_any, "body_iterator", None)
        if body_iterator is not None:
            chunks = bytearray()
            try:
                async for chunk in body_iterator:
                    if not isinstance(chunk, (str, bytes, memoryview)):
                        raise _ResponseCaptureError("invalid_chunk")
                    if len(chunk) > ceiling - len(chunks):
                        raise _ResponseCaptureError("wire_limit")
                    encoded = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                    if len(encoded) > ceiling - len(chunks):
                        raise _ResponseCaptureError("wire_limit")
                    chunks.extend(encoded)
            except BaseException:
                close = getattr(body_iterator, "aclose", None)
                if close is not None:
                    with contextlib.suppress(Exception):
                        await close()
                raise
            body = bytes(chunks)

            async def _replay_body() -> AsyncIterator[bytes]:
                if body:
                    yield body

            response_any.body_iterator = _replay_body()
            if body:
                response.headers["content-length"] = str(len(body))
            return body

        body = getattr(response, "body", b"")
        if len(body) > ceiling:
            raise _ResponseCaptureError("wire_limit")
        return body if isinstance(body, bytes) else bytes(body)

    def _append_audit_entry(
        self,
        *,
        request: Request,
        tenant_id: str,
        path: str,
        outcome: str,
        status_code: int,
        resource_ids: list[str],
        request_hash_value: str | None,
        response_hash: str | None,
        capture_issue: str | None = None,
    ) -> None:
        claims = getattr(request.state, "user_claims", None)
        effective_scope = getattr(request.state, "authz_effective_scope", None)
        actor = (
            getattr(effective_scope, "user_sub", None)
            or getattr(effective_scope, "spiffe_id", None)
            or getattr(claims, "sub", None)
            or getattr(request.state, "authenticated_tenant_id", None)
            or "anonymous"
        )
        request_id = getattr(getattr(request, "state", object()), "request_id", None)
        self._audit_trail.append(
            {
                "timestamp": time.time(),
                "request_id": request_id,
                "tenant_id": tenant_id,
                "actor": actor,
                "method": request.method.upper(),
                "endpoint": path,
                "operation": f"{request.method.upper()} {path}",
                "outcome": outcome,
                "status_code": status_code,
                "resource_ids": resource_ids,
                "before_hash": getattr(request.state, "mutation_before_hash", None),
                "after_hash": response_hash,
                "request_hash": request_hash_value,
                "idempotency_key": request.headers.get("X-Idempotency-Key"),
                **({"capture_issue": capture_issue} if capture_issue is not None else {}),
            }
        )


def build_runtime_mutation_services(
    *, cas_root: Path, metrics: Any | None = None
) -> tuple[
    RuntimeRateLimiter,
    RuntimeIdempotencyStore,
    RuntimeMutationAuditTrail,
]:
    runtime_root = cas_root / "runtime"
    rate_limiter = RuntimeRateLimiter(
        write_limit=int(os.getenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "24")),
        write_window_seconds=int(os.getenv("POLISYOS_RUNTIME_WRITE_RATE_WINDOW_SECONDS", "60")),
        live_limit=int(os.getenv("POLISYOS_RUNTIME_LIVE_RATE_LIMIT", "8")),
        live_window_seconds=int(os.getenv("POLISYOS_RUNTIME_LIVE_RATE_WINDOW_SECONDS", "60")),
        live_concurrency_limit=int(os.getenv("POLISYOS_RUNTIME_LIVE_CONCURRENCY_LIMIT", "4")),
        metrics=metrics,
    )
    idempotency_store = RuntimeIdempotencyStore(root=runtime_root / "idempotency")
    audit_trail = RuntimeMutationAuditTrail(path=runtime_root / "audit" / "mutations.jsonl")
    return rate_limiter, idempotency_store, audit_trail


__all__ = [
    "MutationProtectionMiddleware",
    "RuntimeIdempotencyStore",
    "RuntimeMutationAuditTrail",
    "RuntimeRateLimiter",
    "build_runtime_mutation_services",
]
