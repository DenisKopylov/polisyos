"""Shared resource capacity leases and preallocated output files."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from polisyos.core.contracts.resource_policy import resolve_limit


class ResourceReservationError(RuntimeError):
    """A requested resource could not be reserved before work began."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class WorkResourceProfile(BaseModel):
    """Versioned memory estimate and capacity provenance for one work unit."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["policyos.resource.work-profile.v1"] = (
        "policyos.resource.work-profile.v1"
    )
    owner: str
    work_unit: str
    memory_bytes_per_unit: int
    memory_capacity_bytes: int
    memory_estimate_source: str
    capacity_source: str

    @model_validator(mode="after")
    def _validate_profile(self) -> WorkResourceProfile:
        for value in (
            self.owner,
            self.work_unit,
            self.memory_estimate_source,
            self.capacity_source,
        ):
            if not value or value != value.strip():
                raise ValueError("resource profile fields must be non-empty canonical text")
        if type(self.memory_bytes_per_unit) is not int or self.memory_bytes_per_unit < 1:
            raise ValueError("memory_bytes_per_unit must be positive")
        if type(self.memory_capacity_bytes) is not int or self.memory_capacity_bytes < 1:
            raise ValueError("memory_capacity_bytes must be positive")
        return self


class WorkRequestStatus(BaseModel):
    """Read-only view of a durable FIFO resource request."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["policyos.resource.work-request-status.v1"] = (
        "policyos.resource.work-request-status.v1"
    )
    request_id: str
    sequence: int
    deadline_ns: int
    state: Literal["waiting", "active", "expired"]
    attached: bool
    profile_fingerprint: str

    @model_validator(mode="after")
    def _validate_status(self) -> WorkRequestStatus:
        if re.fullmatch(r"[0-9a-f]{64}", self.request_id) is None:
            raise ValueError("request_id must be a lowercase SHA-256 digest")
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("sequence must be a positive integer")
        if type(self.deadline_ns) is not int or self.deadline_ns < 1:
            raise ValueError("deadline_ns must be a positive integer")
        if type(self.attached) is not bool:
            raise ValueError("attached must be a boolean")
        if re.fullmatch(r"[0-9a-f]{64}", self.profile_fingerprint) is None:
            raise ValueError("profile_fingerprint must be a SHA-256 digest")
        return self


def available_memory_bytes() -> tuple[int, str]:
    """Read conservative host-available memory and identify the platform source."""
    if sys.platform.startswith("linux"):
        try:
            lines = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
        except OSError as exc:
            raise ResourceReservationError("host_memory_capacity_unknown") from exc
        host_available: int | None = None
        for line in lines:
            if line.startswith("MemAvailable:"):
                fields = line.split()
                if len(fields) == 3 and fields[2] == "kB" and fields[1].isdigit():
                    host_available = int(fields[1]) * 1024
                break
        if host_available is None:
            raise ResourceReservationError("host_memory_capacity_unknown")
        cgroup_available, cgroup_source = _linux_cgroup_memory_available_bytes()
        if cgroup_available is None:
            return host_available, "linux.proc.memavailable.v1"
        return min(host_available, cgroup_available), f"linux.proc.memavailable+{cgroup_source}"
    if sys.platform == "darwin":
        executable = shutil.which("vm_stat")
        if executable is None:
            raise ResourceReservationError("host_memory_capacity_unknown")
        try:
            result = subprocess.run(  # noqa: S603
                [executable],
                check=True,
                capture_output=True,
                text=True,
                timeout=2.0,
                env={**os.environ, "LC_ALL": "C"},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ResourceReservationError("host_memory_capacity_unknown") from exc
        page = re.search(r"page size of ([0-9]+) bytes", result.stdout)
        if page is None:
            raise ResourceReservationError("host_memory_capacity_unknown")
        pages: list[int] = []
        for label in ("Pages free", "Pages inactive", "Pages speculative"):
            match = re.search(rf"^{re.escape(label)}:\s*([0-9]+)\.", result.stdout, re.MULTILINE)
            if match is None:
                raise ResourceReservationError("host_memory_capacity_unknown")
            pages.append(int(match.group(1)))
        page_size = int(page.group(1))
        if page_size < 1:
            raise ResourceReservationError("host_memory_capacity_unknown")
        return sum(pages) * page_size, "darwin.vm_stat.reclaimable.v1"
    raise ResourceReservationError("host_memory_capacity_unknown")


def _linux_cgroup_memory_available_bytes() -> tuple[int | None, str | None]:
    """Return cgroup v1/v2 headroom when this process is inside a memory limit."""
    try:
        rows = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
    except OSError as exc:
        raise ResourceReservationError("cgroup_memory_capacity_unknown") from exc
    locations: list[tuple[Path, Literal["v1", "v2"]]] = []
    for row in rows:
        fields = row.split(":", 2)
        if len(fields) != 3:
            continue
        _, controllers, membership = fields
        relative = Path(membership.lstrip("/"))
        if controllers == "":
            locations.append((Path("/sys/fs/cgroup") / relative, "v2"))
        elif "memory" in controllers.split(","):
            locations.append((Path("/sys/fs/cgroup/memory") / relative, "v1"))
    locations.extend(((Path("/sys/fs/cgroup"), "v2"), (Path("/sys/fs/cgroup/memory"), "v1")))
    for location, version in locations:
        current = location
        while current != current.parent and str(current).startswith("/sys/fs/cgroup"):
            if version == "v2":
                limit_path = current / "memory.max"
                usage_path = current / "memory.current"
            else:
                limit_path = current / "memory.limit_in_bytes"
                usage_path = current / "memory.usage_in_bytes"
            if limit_path.is_file():
                try:
                    limit_raw = limit_path.read_text(encoding="ascii").strip()
                    if version == "v2" and limit_raw == "max":
                        current = current.parent
                        continue
                    limit = int(limit_raw)
                    if version == "v1" and limit >= 1 << 60:
                        current = current.parent
                        continue
                    usage = int(usage_path.read_text(encoding="ascii").strip())
                except (OSError, ValueError) as exc:
                    raise ResourceReservationError("cgroup_memory_capacity_unknown") from exc
                if limit < 0 or usage < 0:
                    raise ResourceReservationError("cgroup_memory_capacity_unknown")
                return max(0, limit - usage), f"linux.cgroup.{version}.v1"
            current = current.parent
    return None, None


def _root_path(root: Path | None) -> Path:
    selected = root or Path(
        os.environ.get(
            "POLISYOS_RESOURCE_RESERVATION_DIR",
            Path(tempfile.gettempdir()) / f"polisyos-resource-reservations-{os.getuid()}",
        )
    )
    try:
        selected.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = selected.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ResourceReservationError("resource_registry_path_invalid")
        if info.st_uid != os.getuid():
            raise ResourceReservationError("resource_registry_owner_invalid")
        permissions = stat.S_IMODE(info.st_mode)
        if permissions & 0o077 or permissions & 0o700 != 0o700:
            raise ResourceReservationError("resource_registry_permissions_invalid")
    except ResourceReservationError:
        raise
    except OSError as exc:
        raise ResourceReservationError("resource_registry_unavailable") from exc
    return selected


def _same_owned_regular_file(path: Path, fd: int) -> bool:
    """Check that a path still names its opened, owner-held regular inode."""
    try:
        visible = path.lstat()
        opened = os.fstat(fd)
    except OSError:
        return False
    return (
        stat.S_ISREG(visible.st_mode)
        and visible.st_uid == os.getuid()
        and visible.st_nlink == 1
        and stat.S_ISREG(opened.st_mode)
        and opened.st_uid == os.getuid()
        and opened.st_nlink == 1
        and (visible.st_dev, visible.st_ino) == (opened.st_dev, opened.st_ino)
    )


def _unlink_if_same_inode(path: Path, identity: tuple[int, int]) -> OSError | None:
    """Remove only an owner-held path that still names the recorded inode."""
    try:
        visible = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    if (
        not stat.S_ISREG(visible.st_mode)
        or visible.st_uid != os.getuid()
        or visible.st_nlink != 1
        or (visible.st_dev, visible.st_ino) != identity
    ):
        return None
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    return None


_WAIT_REQUEST_SCHEMA = "policyos.resource.wait-request.v1"
_WAIT_SEQUENCE_SCHEMA = "policyos.resource.wait-sequence.v1"
_WAIT_REQUEST_KEYS = {
    "created_ns",
    "deadline_ns",
    "profile_fingerprint",
    "request_id",
    "schema_version",
    "sequence",
    "state",
}
_REGISTRY_LOCK_STATE = threading.local()


@dataclass(slots=True)
class _WorkWaitTicket:
    """Held durable ticket lock for one node-level FIFO request."""

    root: Path
    request_id: str
    sequence: int
    deadline_ns: int
    profile_fingerprint: str
    record_path: Path
    lock_path: Path
    lock_fd: int
    lock_identity: tuple[int, int]


def _request_token(request_id: str) -> str:
    if type(request_id) is not str or re.fullmatch(r"[0-9a-f]{64}", request_id) is None:
        raise ValueError("request_id must be a lowercase SHA-256 digest")
    return request_id


def _request_paths(root: Path, request_id: str) -> tuple[Path, Path]:
    token = _request_token(request_id)
    return root / f"waiter-{token}.json", root / f"waiter-{token}.lock"


def _profile_fingerprint(profile: WorkResourceProfile) -> str:
    material = json.dumps(
        {
            "schema_version": profile.schema_version,
            "owner": profile.owner,
            "work_unit": profile.work_unit,
            "memory_bytes_per_unit": profile.memory_bytes_per_unit,
            "memory_estimate_source": profile.memory_estimate_source,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _read_private_json(
    path: Path, *, reason: str
) -> tuple[dict[str, object], tuple[int, int]] | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ResourceReservationError(reason) from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 65_536
        ):
            raise ResourceReservationError(reason)
        payload_bytes = os.read(fd, 65_537)
        try:
            payload = json.loads(payload_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResourceReservationError(reason) from exc
        if not isinstance(payload, dict) or not _same_owned_regular_file(path, fd):
            raise ResourceReservationError(reason)
        return payload, (info.st_dev, info.st_ino)
    except OSError as exc:
        raise ResourceReservationError(reason) from exc
    finally:
        os.close(fd)


def _write_private_json(root: Path, path: Path, value: dict[str, object]) -> None:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    temporary = root / f".queue-write-{uuid.uuid4().hex}.tmp"
    fd: int | None = None
    identity: tuple[int, int] | None = None
    try:
        fd = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        if not _same_owned_regular_file(temporary, fd):
            raise ResourceReservationError("resource_queue_state_unknown")
        pending = memoryview(payload)
        while pending:
            written = os.write(fd, pending)
            if written < 1:
                raise OSError(errno.EIO, "short resource queue write")
            pending = pending[written:]
        os.fsync(fd)
        if not _same_owned_regular_file(temporary, fd):
            raise ResourceReservationError("resource_queue_state_unknown")
        os.replace(temporary, path)
        directory_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except (OSError, ResourceReservationError) as exc:
        cleanup_error = _unlink_if_same_inode(temporary, identity) if identity is not None else None
        if cleanup_error is not None:
            raise ResourceReservationError("resource_queue_cleanup_failed") from cleanup_error
        if isinstance(exc, ResourceReservationError):
            raise
        raise ResourceReservationError("resource_queue_state_unavailable") from exc
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _read_request_record(
    root: Path, request_id: str
) -> tuple[dict[str, object], tuple[int, int]] | None:
    record_path, _ = _request_paths(root, request_id)
    result = _read_private_json(record_path, reason="resource_queue_state_unknown")
    if result is None:
        return None
    record, identity = result
    if set(record) != _WAIT_REQUEST_KEYS:
        raise ResourceReservationError("resource_queue_state_unknown")
    if (
        record.get("schema_version") != _WAIT_REQUEST_SCHEMA
        or record.get("request_id") != request_id
        or type(record.get("sequence")) is not int
        or record["sequence"] < 1
        or type(record.get("deadline_ns")) is not int
        or record["deadline_ns"] < 1
        or type(record.get("created_ns")) is not int
        or record["created_ns"] < 1
        or record.get("state") not in {"waiting", "active", "expired"}
        or type(record.get("profile_fingerprint")) is not str
        or re.fullmatch(r"[0-9a-f]{64}", record["profile_fingerprint"]) is None
    ):
        raise ResourceReservationError("resource_queue_state_unknown")
    return record, identity


def _next_request_sequence(root: Path) -> int:
    path = root / "wait-sequence.json"
    current = _read_private_json(path, reason="resource_queue_state_unknown")
    if current is None:
        next_sequence = 1
    else:
        payload, _identity = current
        if (
            set(payload) != {"next_sequence", "schema_version"}
            or payload.get("schema_version") != _WAIT_SEQUENCE_SCHEMA
            or type(payload.get("next_sequence")) is not int
            or payload["next_sequence"] < 1
        ):
            raise ResourceReservationError("resource_queue_state_unknown")
        next_sequence = payload["next_sequence"]
    _write_private_json(
        root,
        path,
        {"next_sequence": next_sequence + 1, "schema_version": _WAIT_SEQUENCE_SCHEMA},
    )
    return next_sequence


def _ticket_is_attached(root: Path, request_id: str) -> bool:
    """Return whether a live process currently owns the request lock."""
    _record_path, lock_path = _request_paths(root, request_id)
    try:
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ResourceReservationError("resource_request_lock_unknown") from exc
    try:
        if not _same_owned_regular_file(lock_path, fd):
            raise ResourceReservationError("resource_request_lock_unknown")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            raise ResourceReservationError("resource_request_lock_unknown") from exc
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _blocking_wait_records(root: Path, now_ns: int) -> list[dict[str, object]]:
    """Return live FIFO waiters, including detached tickets awaiting reattach."""
    blocking: list[dict[str, object]] = []
    for path in root.glob("waiter-*.json"):
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ResourceReservationError("resource_queue_state_unknown") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > 65_536
            ):
                raise ResourceReservationError("resource_queue_state_unknown")
            try:
                raw = os.read(fd, 65_537)
                record = json.loads(raw)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ResourceReservationError("resource_queue_state_unknown") from exc
            if not isinstance(record, dict) or not _same_owned_regular_file(path, fd):
                raise ResourceReservationError("resource_queue_state_unknown")
            request_id = record.get("request_id")
            if type(request_id) is not str or _request_paths(root, request_id)[0] != path:
                raise ResourceReservationError("resource_queue_state_unknown")
            checked = _read_request_record(root, request_id)
            if checked is None:
                raise ResourceReservationError("resource_queue_state_unknown")
            record, record_identity = checked
            deadline_ns = record["deadline_ns"]
            if type(deadline_ns) is not int or deadline_ns <= now_ns:
                _reap_expired_ticket(root, request_id, record_identity)
                continue
            state = record["state"]
            attached = _ticket_is_attached(root, request_id)
            if state == "waiting" or (state == "active" and not attached):
                blocking.append(record)
        finally:
            os.close(fd)
    blocking.sort(key=lambda record: int(record["sequence"]))
    return blocking


def _raise_if_waiting_requests(root: Path) -> None:
    if _blocking_wait_records(root, time.time_ns()):
        raise ResourceReservationError("resource_wait_queue_has_preceding_request")


def _create_or_attach_ticket(
    *,
    profile: WorkResourceProfile,
    request_id: str,
    deadline_ns: int,
    root: Path,
) -> _WorkWaitTicket:
    fingerprint = _profile_fingerprint(profile)
    record_path, _lock_path = _request_paths(root, request_id)
    lock_fd: int | None = None
    try:
        with _registry_lock(root):
            lock_path, lock_fd, lock_identity = _open_ticket_lock(root, request_id)
            existing = _read_request_record(root, request_id)
            now_ns = time.time_ns()
            if existing is None:
                if deadline_ns <= now_ns:
                    raise ResourceReservationError("resource_request_deadline_expired")
                sequence = _next_request_sequence(root)
                record = {
                    "created_ns": now_ns,
                    "deadline_ns": deadline_ns,
                    "profile_fingerprint": fingerprint,
                    "request_id": request_id,
                    "schema_version": _WAIT_REQUEST_SCHEMA,
                    "sequence": sequence,
                    "state": "waiting",
                }
                _write_private_json(root, record_path, record)
            else:
                record, _identity = existing
                if (
                    record["deadline_ns"] != deadline_ns
                    or record["profile_fingerprint"] != fingerprint
                ):
                    raise ResourceReservationError("resource_request_identity_conflict")
                if record["deadline_ns"] <= now_ns or record["state"] == "expired":
                    raise ResourceReservationError("resource_request_deadline_expired")
                sequence = int(record["sequence"])
                if record["state"] == "active":
                    record["state"] = "waiting"
                    _write_private_json(root, record_path, record)
        return _WorkWaitTicket(
            root,
            request_id,
            sequence,
            deadline_ns,
            fingerprint,
            record_path,
            lock_path,
            lock_fd,
            lock_identity,
        )
    except BaseException:
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        raise


def _set_ticket_state(
    ticket: _WorkWaitTicket, state: Literal["waiting", "active", "expired"]
) -> None:
    with _registry_lock(ticket.root):
        existing = _read_request_record(ticket.root, ticket.request_id)
        if existing is None:
            raise ResourceReservationError("resource_queue_state_unknown")
        record, _identity = existing
        if (
            record["sequence"] != ticket.sequence
            or record["deadline_ns"] != ticket.deadline_ns
            or record["profile_fingerprint"] != ticket.profile_fingerprint
        ):
            raise ResourceReservationError("resource_request_identity_conflict")
        record["state"] = state
        _write_private_json(ticket.root, ticket.record_path, record)


def _finish_ticket(ticket: _WorkWaitTicket) -> None:
    try:
        with _registry_lock(ticket.root):
            existing = _read_request_record(ticket.root, ticket.request_id)
            if existing is not None:
                _record, identity = existing
                error = _unlink_if_same_inode(ticket.record_path, identity)
                if error is not None:
                    raise ResourceReservationError("resource_queue_cleanup_failed") from error
            lock_error = _unlink_if_same_inode(ticket.lock_path, ticket.lock_identity)
            if lock_error is not None:
                raise ResourceReservationError("resource_queue_cleanup_failed") from lock_error
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(ticket.lock_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(ticket.lock_fd)


def inspect_work_request(
    *, request_id: str, reservation_dir: Path | None = None
) -> WorkRequestStatus | None:
    """Inspect durable request state without mutating the FIFO queue."""
    _request_token(request_id)
    root = _root_path(reservation_dir)
    with _registry_lock(root):
        existing = _read_request_record(root, request_id)
        if existing is None:
            return None
        record, _identity = existing
        deadline_ns = int(record["deadline_ns"])
        state = record["state"]
        if deadline_ns <= time.time_ns():
            state = "expired"
        return WorkRequestStatus(
            request_id=request_id,
            sequence=int(record["sequence"]),
            deadline_ns=deadline_ns,
            state=state,  # type: ignore[arg-type]
            attached=_ticket_is_attached(root, request_id),
            profile_fingerprint=str(record["profile_fingerprint"]),
        )


def _try_acquire_queued_work(
    ticket: _WorkWaitTicket, profile: WorkResourceProfile
) -> WorkReservation | None:
    """Perform one bounded FIFO admission attempt without occupying a waiting thread."""
    root = ticket.root
    if time.time_ns() >= ticket.deadline_ns:
        _set_ticket_state(ticket, "expired")
        raise ResourceReservationError("resource_request_deadline_expired")
    with _registry_lock(root):
        now_ns = time.time_ns()
        if now_ns >= ticket.deadline_ns:
            raise ResourceReservationError("resource_request_deadline_expired")
        waiters = _blocking_wait_records(root, now_ns)
        if not waiters or waiters[0]["sequence"] != ticket.sequence:
            return None
        capacity_limit = _capacity_limit(profile)
        try:
            lease = _reserve_profile_locked(profile, 1, root, capacity_limit)
        except ResourceReservationError as exc:
            if exc.reason == "memory_capacity_exhausted":
                return None
            raise
        try:
            record = _read_request_record(root, ticket.request_id)
            if record is None:
                raise ResourceReservationError("resource_queue_state_unknown")
            ticket_record, _identity = record
            if ticket_record["sequence"] != ticket.sequence:
                raise ResourceReservationError("resource_request_identity_conflict")
            ticket_record["state"] = "active"
            _write_private_json(root, ticket.record_path, ticket_record)
            return lease
        except BaseException:
            lease.release()
            raise


def _create_queued_request(
    *,
    profile: WorkResourceProfile,
    request_id: str,
    deadline_ns: int,
    reservation_dir: Path | None,
) -> _WorkWaitTicket:
    """Create or reattach a durable request in the selected private registry."""
    return _create_or_attach_ticket(
        profile=profile,
        request_id=request_id,
        deadline_ns=deadline_ns,
        root=_root_path(reservation_dir),
    )


def _open_ticket_lock(root: Path, request_id: str) -> tuple[Path, int, tuple[int, int]]:
    _record_path, lock_path = _request_paths(root, request_id)
    try:
        fd = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError as exc:
        raise ResourceReservationError("resource_request_lock_unavailable") from exc
    try:
        info = os.fstat(fd)
        if (
            not _same_owned_regular_file(lock_path, fd)
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_mode & 0o600 != 0o600
        ):
            raise ResourceReservationError("resource_request_lock_unknown")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ResourceReservationError("resource_request_already_attached") from exc
        if not _same_owned_regular_file(lock_path, fd):
            raise ResourceReservationError("resource_request_lock_unknown")
        return lock_path, fd, (info.st_dev, info.st_ino)
    except BaseException:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        raise


def _reap_expired_ticket(root: Path, request_id: str, record_identity: tuple[int, int]) -> None:
    """Remove an expired unattached ticket while registry admission is locked."""
    current = _read_request_record(root, request_id)
    if current is None:
        return
    record, current_identity = current
    if current_identity != record_identity or int(record["deadline_ns"]) > time.time_ns():
        return
    try:
        lock_path, lock_fd, lock_identity = _open_ticket_lock(root, request_id)
    except ResourceReservationError as exc:
        if exc.reason == "resource_request_already_attached":
            return
        raise
    try:
        error = _unlink_if_same_inode(_request_paths(root, request_id)[0], record_identity)
        if error is not None:
            raise ResourceReservationError("resource_queue_cleanup_failed") from error
        error = _unlink_if_same_inode(lock_path, lock_identity)
        if error is not None:
            raise ResourceReservationError("resource_queue_cleanup_failed") from error
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lock_fd)


@contextlib.contextmanager
def _registry_lock(root: Path) -> Iterator[None]:
    try:
        path = root / "registry.lock"
        fd = os.open(
            path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError as exc:
        raise ResourceReservationError("resource_registry_unavailable") from exc
    try:
        info = os.fstat(fd)
        if (
            not _same_owned_regular_file(path, fd)
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_mode & 0o600 != 0o600
        ):
            raise ResourceReservationError("resource_registry_path_invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise ResourceReservationError("resource_registry_unavailable") from exc
        held = getattr(_REGISTRY_LOCK_STATE, "held", None)
        if held is None:
            held = {}
            _REGISTRY_LOCK_STATE.held = held
        key = str(root.absolute())
        held[key] = held.get(key, 0) + 1
        try:
            yield
        finally:
            remaining = held[key] - 1
            if remaining:
                held[key] = remaining
            else:
                del held[key]
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _registry_lock_is_held(root: Path) -> bool:
    held = getattr(_REGISTRY_LOCK_STATE, "held", {})
    return bool(held.get(str(root.absolute()), 0))


def _record_from_fd(fd: int) -> tuple[int, int]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        payload = json.loads(os.read(fd, 8192))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResourceReservationError("resource_lease_state_unknown") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "capacity_bytes",
        "created_ns",
        "memory_bytes",
        "owner",
        "pid",
        "units",
        "version",
    }:
        raise ResourceReservationError("resource_lease_state_unknown")
    memory_bytes = payload.get("memory_bytes")
    capacity_bytes = payload.get("capacity_bytes")
    owner = payload.get("owner")
    pid = payload.get("pid")
    units = payload.get("units")
    created_ns = payload.get("created_ns")
    if (
        type(memory_bytes) is not int
        or memory_bytes < 1
        or type(capacity_bytes) is not int
        or capacity_bytes < memory_bytes
        or type(owner) is not str
        or not owner
        or owner != owner.strip()
        or type(pid) is not int
        or pid < 1
        or type(units) is not int
        or units < 1
        or type(created_ns) is not int
        or created_ns < 1
        or type(payload.get("version")) is not int
        or payload.get("version") != 1
    ):
        raise ResourceReservationError("resource_lease_state_unknown")
    return memory_bytes, capacity_bytes


def _active_records(root: Path) -> list[tuple[int, int]]:
    records: list[tuple[int, int]] = []
    for path in root.glob("*.lease"):
        try:
            fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ResourceReservationError("resource_lease_state_unknown") from exc
        try:
            if not _same_owned_regular_file(path, fd):
                raise ResourceReservationError("resource_lease_state_unknown")
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not _same_owned_regular_file(path, fd):
                    raise ResourceReservationError("resource_lease_state_unknown") from None
                records.append(_record_from_fd(fd))
            else:
                error = _unlink_if_same_inode(path, identity)
                if error is not None:
                    raise ResourceReservationError("resource_lease_cleanup_failed") from error
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    return records


class WorkReservation:
    """A held cross-process lease for one admitted work capacity profile."""

    def __init__(
        self,
        root: Path,
        path: Path,
        fd: int,
        profile: WorkResourceProfile,
        requested_units: int,
        effective_units: int,
        memory_bytes: int,
    ) -> None:
        self.root = root
        self.path = path
        self.fd = fd
        self.profile = profile
        self.requested_units = requested_units
        self.effective_units = effective_units
        self.memory_bytes = memory_bytes
        self._released = False
        self._release_requested = False
        self._borrowed_bytes = 0
        self._borrow_lock = threading.RLock()

    def __enter__(self) -> WorkReservation:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    def release(self) -> None:
        """Release the lease; later admission reclaims any leftover record."""
        with self._borrow_lock:
            if self._released:
                return
            if self._borrowed_bytes:
                self._release_requested = True
                return
        if _registry_lock_is_held(self.root):
            self._release_locked()
            return
        try:
            with _registry_lock(self.root):
                self._release_locked()
        except (OSError, ResourceReservationError):
            # If durable deletion is temporarily unavailable, unlock the record so
            # the next admission can reclaim it as stale.
            self._unlock()

    def _release_locked(self) -> None:
        with self._borrow_lock:
            if self._released:
                return
            if self._borrowed_bytes:
                self._release_requested = True
                return
            try:
                try:
                    visible = self.path.lstat()
                except FileNotFoundError:
                    return
                opened = os.fstat(self.fd)
                identity = (opened.st_dev, opened.st_ino)
                if (
                    not stat.S_ISREG(visible.st_mode)
                    or visible.st_uid != os.getuid()
                    or visible.st_nlink != 1
                    or (visible.st_dev, visible.st_ino) != identity
                ):
                    raise ResourceReservationError("resource_lease_state_unknown")
                error = _unlink_if_same_inode(self.path, identity)
                if error is not None:
                    raise ResourceReservationError("resource_lease_cleanup_failed") from error
            finally:
                self._unlock()

    def borrow(
        self,
        memory_bytes: int,
        requested_units: int,
        profile: WorkResourceProfile,
    ) -> _BorrowedWorkReservation:
        """Account for child work inside this already-admitted memory lease."""
        if type(memory_bytes) is not int or memory_bytes < 1:
            raise ValueError("borrowed memory_bytes must be positive")
        if type(requested_units) is not int or requested_units < 1:
            raise ValueError("borrowed requested_units must be positive")
        with self._borrow_lock:
            if self._released or self._release_requested:
                raise ResourceReservationError("nested_resource_parent_releasing")
            if self._borrowed_bytes + memory_bytes > self.memory_bytes:
                raise ResourceReservationError("nested_resource_exceeds_parent_lease")
            self._borrowed_bytes += memory_bytes
        return _BorrowedWorkReservation(self, memory_bytes, requested_units, profile)

    def _release_borrow(self, memory_bytes: int) -> None:
        with self._borrow_lock:
            self._borrowed_bytes = max(0, self._borrowed_bytes - memory_bytes)
            release_parent = self._release_requested and self._borrowed_bytes == 0
        if release_parent:
            self.release()

    def _unlock(self) -> None:
        self._released = True
        with contextlib.suppress(OSError):
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(self.fd)


class _BorrowedWorkReservation:
    """A child view of memory already covered by the active parent lease."""

    def __init__(
        self,
        parent: WorkReservation,
        memory_bytes: int,
        requested_units: int,
        profile: WorkResourceProfile,
    ) -> None:
        self._parent = parent
        self.memory_bytes = memory_bytes
        self.requested_units = requested_units
        self.effective_units = requested_units
        self.profile = profile
        self.root = parent.root
        self._released = False

    def release(self) -> None:
        """Return this child allocation to the parent lease."""
        if self._released:
            return
        self._parent._release_borrow(self.memory_bytes)
        self._released = True


_ACTIVE_QUEUED_WORK: contextvars.ContextVar[tuple[_WorkWaitTicket, WorkReservation] | None] = (
    contextvars.ContextVar("polisyos_active_queued_work", default=None)
)


def _reserve_profile_locked(
    profile: WorkResourceProfile, requested_units: int, root: Path, capacity_limit: int
) -> WorkReservation:
    active = _active_records(root)
    capacity = min((capacity_limit, *(row[1] for row in active)))
    reserved = sum(row[0] for row in active)
    effective_units = min(
        requested_units,
        max(0, capacity - reserved) // profile.memory_bytes_per_unit,
    )
    if effective_units < 1:
        raise ResourceReservationError("memory_capacity_exhausted")
    memory_bytes = effective_units * profile.memory_bytes_per_unit
    path = root / f"{uuid.uuid4().hex}.lease"
    fd: int | None = None
    identity: tuple[int, int] | None = None
    try:
        fd = os.open(
            path,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        opened = os.fstat(fd)
        identity = (opened.st_dev, opened.st_ino)
        if not _same_owned_regular_file(path, fd):
            raise ResourceReservationError("resource_lease_state_unknown")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        payload = json.dumps(
            {
                "capacity_bytes": capacity,
                "created_ns": time.time_ns(),
                "memory_bytes": memory_bytes,
                "owner": profile.owner,
                "pid": os.getpid(),
                "units": effective_units,
                "version": 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        pending = memoryview(payload)
        while pending:
            written = os.write(fd, pending)
            if written < 1:
                raise OSError(errno.EIO, "short resource lease write")
            pending = pending[written:]
        os.fsync(fd)
        if not _same_owned_regular_file(path, fd):
            raise ResourceReservationError("resource_lease_state_unknown")
    except (OSError, ResourceReservationError) as exc:
        cleanup_error = _unlink_if_same_inode(path, identity) if identity is not None else None
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
        if cleanup_error is not None:
            raise ResourceReservationError("resource_lease_cleanup_failed") from cleanup_error
        if isinstance(exc, ResourceReservationError):
            raise
        raise ResourceReservationError("resource_lease_create_failed") from exc
    if fd is None:
        raise ResourceReservationError("resource_lease_create_failed")
    return WorkReservation(root, path, fd, profile, requested_units, effective_units, memory_bytes)


def _capacity_limit(profile: WorkResourceProfile) -> int:
    resolved = resolve_limit(
        operation=f"reserve_work:{profile.owner}",
        unit="bytes",
        constraints={
            "profile": profile.memory_capacity_bytes,
            "host_available": available_memory_bytes()[0],
        },
    )
    if resolved.effective is None:
        raise ResourceReservationError("memory_capacity_unknown")
    return resolved.effective


def _reserve_profile(
    profile: WorkResourceProfile, requested_units: int, reservation_dir: Path | None
) -> WorkReservation | _BorrowedWorkReservation:
    if type(requested_units) is not int or requested_units < 1:
        raise ValueError("requested_units must be positive")
    active = _ACTIVE_QUEUED_WORK.get()
    if active is not None:
        ticket, _lease = active
        if reservation_dir is None:
            root = ticket.root
        else:
            requested_root = Path(reservation_dir)
            if requested_root.absolute() != ticket.root.absolute():
                raise ResourceReservationError("nested_resource_parent_mismatch")
            root = _root_path(requested_root)
        if root != ticket.root:
            raise ResourceReservationError("nested_resource_parent_mismatch")
        with _registry_lock(root):
            borrowed = _borrowed_parent_lease(
                root=root,
                memory_bytes=requested_units * profile.memory_bytes_per_unit,
                requested_units=requested_units,
                profile=profile,
            )
            if borrowed is None:
                raise ResourceReservationError("resource_request_identity_conflict")
            return borrowed
    root = _root_path(reservation_dir)
    capacity_limit = _capacity_limit(profile)
    with _registry_lock(root):
        _raise_if_waiting_requests(root)
        return _reserve_profile_locked(profile, requested_units, root, capacity_limit)


def reserve_work(
    *, profile: WorkResourceProfile, requested_units: int, reservation_dir: Path | None = None
) -> WorkReservation | _BorrowedWorkReservation:
    """Reserve memory capacity and return the admitted unit count."""
    return _reserve_profile(profile, requested_units, reservation_dir)


def _disk_capacity(parent: Path) -> tuple[int, int]:
    try:
        details = os.statvfs(parent)
    except OSError as exc:
        raise ResourceReservationError("disk_capacity_unknown") from exc
    block_size = details.f_frsize or details.f_bsize
    available = details.f_bavail * block_size
    if block_size < 1 or available < 0:
        raise ResourceReservationError("disk_capacity_unknown")
    return available, block_size


def _preallocate(fd: int, amount: int) -> None:
    if sys.platform.startswith("linux") and hasattr(os, "posix_fallocate"):
        try:
            os.posix_fallocate(fd, 0, amount)
            return
        except OSError as exc:
            reason = (
                "disk_capacity_exhausted"
                if exc.errno in (errno.ENOSPC, errno.EDQUOT)
                else "disk_preallocation_failed"
            )
            raise ResourceReservationError(reason) from exc
    if sys.platform == "darwin":
        # Darwin fstore ABI: flags, position mode, offset, length, allocated bytes.
        allocation_error: OSError | None = None
        for flags in (0x00000006, 0x00000004):  # CONTIG|ALL, then F_ALLOCATEALL.
            request = struct.pack("@Iiqqq", flags, 3, 0, amount, 0)  # F_PREALLOCATE, F_PEOFPOSMODE.
            try:
                response = fcntl.fcntl(fd, 42, request)
            except OSError as exc:
                if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                    allocation_error = exc
                    continue
                if exc.errno in (errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL)):
                    allocation_error = exc
                    continue
                raise ResourceReservationError("disk_preallocation_failed") from exc
            if (
                len(response) >= struct.calcsize("@Iiqqq")
                and struct.unpack_from("@Iiqqq", response)[4] >= amount
            ):
                return
        reason = (
            "disk_capacity_exhausted"
            if allocation_error is not None
            and allocation_error.errno in (errno.ENOSPC, errno.EDQUOT)
            else "disk_preallocation_failed"
        )
        raise ResourceReservationError(reason) from allocation_error
    raise ResourceReservationError("disk_preallocation_unavailable")


class ReservedOutputFile:
    """Open preallocated inode that can be renamed into the final record."""

    def __init__(
        self,
        stream: BinaryIO,
        lease: WorkReservation | _BorrowedWorkReservation,
        path: Path,
        disk_bytes: int,
    ) -> None:
        self.stream = stream
        self.path = path
        self._lease = lease
        self._disk_bytes = disk_bytes
        opened = os.fstat(stream.fileno())
        self._identity = (opened.st_dev, opened.st_ino)
        self._closed = False

    @property
    def name(self) -> str:
        return self.stream.name

    def fileno(self) -> int:
        return self.stream.fileno()

    def write(self, data: bytes) -> int:
        if self.stream.tell() + len(data) > self._disk_bytes:
            raise ResourceReservationError("disk_reservation_exceeded")
        return self.stream.write(data)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self.stream.seek(offset, whence)

    def truncate(self, size: int | None = None) -> int:
        selected = self.stream.tell() if size is None else size
        if type(selected) is not int or selected < 0 or selected > self._disk_bytes:
            raise ResourceReservationError("disk_reservation_exceeded")
        return self.stream.truncate(size)

    def tell(self) -> int:
        return self.stream.tell()

    def flush(self) -> None:
        self.stream.flush()

    def __enter__(self) -> ReservedOutputFile:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Release live memory accounting without deleting the output file."""
        if self._closed:
            return
        try:
            self.stream.close()
        finally:
            self._lease.release()
            self._closed = True

    def discard(self) -> None:
        """Delete the reserved file after a known failed operation."""
        self.close()
        try:
            visible = self.path.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ResourceReservationError("output_cleanup_failed") from exc
        if (visible.st_dev, visible.st_ino) != self._identity:
            raise ResourceReservationError("output_path_identity_changed")
        error = _unlink_if_same_inode(self.path, self._identity)
        if error is not None:
            raise ResourceReservationError("output_cleanup_failed") from error


def _borrowed_parent_lease(
    *,
    root: Path,
    memory_bytes: int,
    requested_units: int = 1,
    profile: WorkResourceProfile,
) -> _BorrowedWorkReservation | None:
    active = _ACTIVE_QUEUED_WORK.get()
    if active is None:
        return None
    ticket, lease = active
    if ticket.root != root:
        raise ResourceReservationError("nested_resource_parent_mismatch")
    if not _same_owned_regular_file(ticket.lock_path, ticket.lock_fd):
        raise ResourceReservationError("resource_request_lock_unknown")
    existing = _read_request_record(root, ticket.request_id)
    if existing is None:
        raise ResourceReservationError("resource_queue_state_unknown")
    record, _identity = existing
    if (
        record["sequence"] != ticket.sequence
        or record["deadline_ns"] != ticket.deadline_ns
        or record["profile_fingerprint"] != ticket.profile_fingerprint
        or record["state"] != "active"
    ):
        raise ResourceReservationError("resource_request_identity_conflict")
    return lease.borrow(memory_bytes, requested_units, profile)


def reserve_output_file(
    path: Path,
    *,
    disk_bytes: int,
    memory_bytes: int,
    minimum_free_bytes: int = 0,
    owner: str = "resource.output",
    reservation_dir: Path | None = None,
) -> ReservedOutputFile:
    """Preallocate a final output inode and reserve its working memory."""
    for name, amount, minimum in (
        ("disk_bytes", disk_bytes, 1),
        ("memory_bytes", memory_bytes, 1),
        ("minimum_free_bytes", minimum_free_bytes, 0),
    ):
        if type(amount) is not int or amount < minimum:
            raise ValueError(f"{name} is outside its allowed range")
    if disk_bytes > (1 << 63) - 1:
        raise ValueError("disk_bytes exceeds the supported file offset range")
    active_work = _ACTIVE_QUEUED_WORK.get()
    if active_work is None:
        host_capacity, capacity_source = available_memory_bytes()
    else:
        host_capacity = active_work[1].profile.memory_capacity_bytes
        capacity_source = active_work[1].profile.capacity_source
    if active_work is not None and reservation_dir is None:
        root = active_work[0].root
    elif active_work is not None:
        requested_root = Path(reservation_dir)
        if requested_root.absolute() != active_work[0].root.absolute():
            raise ResourceReservationError("nested_resource_parent_mismatch")
        root = _root_path(requested_root)
    else:
        root = _root_path(reservation_dir)
    profile = WorkResourceProfile(
        owner=owner,
        work_unit="output_record",
        memory_bytes_per_unit=memory_bytes,
        memory_capacity_bytes=host_capacity,
        memory_estimate_source="caller_declared_bytes.v1",
        capacity_source=capacity_source,
    )
    with _registry_lock(root):
        borrowed_lease = _borrowed_parent_lease(
            root=root, memory_bytes=memory_bytes, profile=profile
        )
        if borrowed_lease is None:
            _raise_if_waiting_requests(root)
            capacity_limit = _capacity_limit(profile)
        else:
            capacity_limit = None
        available, block_size = _disk_capacity(path.parent)
        allocation = ((disk_bytes + block_size - 1) // block_size) * block_size
        minimum = ((minimum_free_bytes + block_size - 1) // block_size) * block_size
        if available - allocation < minimum:
            raise ResourceReservationError("disk_capacity_exhausted")
        lease: WorkReservation | _BorrowedWorkReservation
        if borrowed_lease is None:
            if capacity_limit is None:
                raise ResourceReservationError("memory_capacity_unknown")
            lease = _reserve_profile_locked(profile, 1, root, capacity_limit)
        else:
            lease = borrowed_lease
        fd: int | None = None
        stream: BinaryIO | None = None
        identity: tuple[int, int] | None = None
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
            opened = os.fstat(fd)
            identity = (opened.st_dev, opened.st_ino)
            if not _same_owned_regular_file(path, fd):
                raise ResourceReservationError("output_path_identity_changed")
            _preallocate(fd, disk_bytes)
            if not _same_owned_regular_file(path, fd):
                raise ResourceReservationError("output_path_identity_changed")
            os.ftruncate(fd, disk_bytes)
            os.fsync(fd)
            if not _same_owned_regular_file(path, fd):
                raise ResourceReservationError("output_path_identity_changed")
            after, _ = _disk_capacity(path.parent)
            if after < minimum:
                raise ResourceReservationError("disk_minimum_free_not_preserved")
            if not _same_owned_regular_file(path, fd):
                raise ResourceReservationError("output_path_identity_changed")
            stream = os.fdopen(fd, "r+b", buffering=65_536)
            fd = None
            stream.seek(0)
            return ReservedOutputFile(stream, lease, path, disk_bytes)
        except (OSError, ResourceReservationError) as exc:
            cleanup_error = _unlink_if_same_inode(path, identity) if identity is not None else None
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                if isinstance(lease, WorkReservation):
                    lease._release_locked()
                else:
                    lease.release()
            if cleanup_error is not None:
                raise ResourceReservationError("output_cleanup_failed") from cleanup_error
            if isinstance(exc, ResourceReservationError):
                raise
            if exc.errno == errno.EEXIST:
                raise ResourceReservationError("output_path_exists") from exc
            reason = (
                "disk_capacity_exhausted"
                if exc.errno in (errno.ENOSPC, errno.EDQUOT)
                else "disk_preallocation_failed"
            )
            raise ResourceReservationError(reason) from exc


@contextlib.asynccontextmanager
async def async_reserve_work(
    *,
    profile: WorkResourceProfile,
    requested_units: int,
    reservation_dir: Path | None = None,
    request_id: str | None = None,
    deadline_ns: int | None = None,
    poll_interval_seconds: float = 0.05,
) -> AsyncIterator[WorkReservation]:
    """Acquire and release a work lease without blocking an event loop.

    When ``request_id`` and ``deadline_ns`` are supplied, acquisition enters a
    durable FIFO queue. The deadline is an absolute Unix epoch time in
    nanoseconds; the same identity must be reused when resuming a request.
    """
    if (request_id is None) != (deadline_ns is None):
        raise ValueError("request_id and deadline_ns must be supplied together")
    if request_id is not None:
        if _ACTIVE_QUEUED_WORK.get() is not None:
            raise ResourceReservationError("nested_ticketed_reservation_not_supported")
        _request_token(request_id)
        if type(deadline_ns) is not int or deadline_ns < 1:
            raise ValueError("deadline_ns must be a positive Unix epoch nanosecond value")
        if type(requested_units) is not int or requested_units != 1:
            raise ValueError("durable FIFO requests reserve exactly one unit")
        if type(poll_interval_seconds) not in (int, float) or not poll_interval_seconds > 0:
            raise ValueError("poll_interval_seconds must be positive")
        ticket: _WorkWaitTicket | None = None
        queued_lease: WorkReservation | None = None
        try:
            ticket_task = asyncio.create_task(
                asyncio.to_thread(
                    _create_queued_request,
                    profile=profile,
                    request_id=request_id,
                    deadline_ns=deadline_ns,
                    reservation_dir=reservation_dir,
                )
            )
            ticket, interrupted = await _wait_for_task_without_abandoning(ticket_task)
            if interrupted is not None:
                raise interrupted
            while queued_lease is None:
                attempt = asyncio.create_task(
                    asyncio.to_thread(_try_acquire_queued_work, ticket, profile)
                )
                queued_lease, interrupted = await _wait_for_task_without_abandoning(attempt)
                if interrupted is not None:
                    raise interrupted
                if queued_lease is None:
                    await asyncio.sleep(float(poll_interval_seconds))
        except BaseException:
            if ticket is not None:
                cleanup = asyncio.create_task(
                    asyncio.to_thread(_cleanup_queued_request, ticket, queued_lease)
                )
                with contextlib.suppress(BaseException):
                    await _wait_for_task_without_abandoning(cleanup)
            raise
        if ticket is None or queued_lease is None:
            raise ResourceReservationError("resource_queue_state_unknown")
        context_token = _ACTIVE_QUEUED_WORK.set((ticket, queued_lease))
        try:
            try:
                yield queued_lease
            except BaseException:
                cleanup = asyncio.create_task(
                    asyncio.to_thread(_release_queued_work, ticket, queued_lease)
                )
                with contextlib.suppress(BaseException):
                    await _wait_for_task_without_abandoning(cleanup)
                raise
            else:
                cleanup = asyncio.create_task(
                    asyncio.to_thread(_release_queued_work, ticket, queued_lease)
                )
                _, interrupted = await _wait_for_task_without_abandoning(cleanup)
                if interrupted is not None:
                    raise interrupted
        finally:
            _ACTIVE_QUEUED_WORK.reset(context_token)
        return

    task = asyncio.create_task(
        asyncio.to_thread(
            reserve_work,
            profile=profile,
            requested_units=requested_units,
            reservation_dir=reservation_dir,
        )
    )
    lease, interrupted = await _wait_for_task_without_abandoning(task)
    if interrupted is not None:
        release = asyncio.create_task(asyncio.to_thread(lease.release))
        await _wait_for_task_without_abandoning(release)
        raise interrupted
    try:
        yield lease
    except BaseException:
        release = asyncio.create_task(asyncio.to_thread(lease.release))
        with contextlib.suppress(BaseException):
            await _wait_for_task_without_abandoning(release)
        raise
    else:
        release = asyncio.create_task(asyncio.to_thread(lease.release))
        _, interrupted = await _wait_for_task_without_abandoning(release)
        if interrupted is not None:
            raise interrupted


def _release_queued_work(ticket: _WorkWaitTicket, lease: WorkReservation) -> None:
    lease.release()
    _finish_ticket(ticket)


def _cleanup_queued_request(ticket: _WorkWaitTicket, lease: WorkReservation | None) -> None:
    if lease is None:
        _finish_ticket(ticket)
    else:
        _release_queued_work(ticket, lease)


async def _wait_for_task_without_abandoning[T](
    task: asyncio.Task[T],
) -> tuple[T, asyncio.CancelledError | None]:
    """Wait for a physical worker to finish despite repeated outer cancellation."""
    interrupted: asyncio.CancelledError | None = None
    while True:
        try:
            return await asyncio.shield(task), interrupted
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            if interrupted is None:
                interrupted = exc
            if task.done():
                return task.result(), interrupted
