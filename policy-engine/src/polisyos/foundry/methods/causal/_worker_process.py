"""Bounded operating-system boundary for isolated Foundry method workers.

Catalog methods own worker protocols and candidate interpretation. This module
owns environment selection, fixed profile file access, and bounded subprocess
transport so those method modules remain free of filesystem/process imports.
"""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from polisyos.core.contracts import ResolvedLimit, resolve_limit, verify_limit

type WorkerPath = Path

_IO_CHUNK = 64 * 1024


class _PathLike(Protocol):
    """A string path or an object accepted by the operating-system path API."""

    def __fspath__(self) -> str: ...


class WorkerProfileUnavailableError(RuntimeError):
    """A fixed worker profile or one of its required files is unavailable."""


class WorkerInterpreterUnavailableError(RuntimeError):
    """The explicitly configured worker interpreter is not an available file."""


class WorkerReservationUnavailableError(RuntimeError):
    """A bounded invocation could not acquire its shared memory lease."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"worker_memory_reservation_{reason}")


WorkerProcessFailureReason = Literal[
    "timeout", "stdout_limit", "stderr_limit", "launch", "transport"
]


class WorkerProcessFailure(RuntimeError):
    """A bounded worker process failed before returning a complete transport result."""

    def __init__(
        self,
        reason: WorkerProcessFailureReason,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        limit_bytes: int | None = None,
        observed_bytes: int | None = None,
    ) -> None:
        self.reason = reason
        self.stdout = stdout
        self.stderr = stderr
        self.limit_bytes = limit_bytes
        self.observed_bytes = observed_bytes
        super().__init__(f"worker_process_{reason}")


@dataclass(frozen=True, slots=True)
class WorkerProcessResult:
    """Completed process status and captured output within caller-selected bounds."""

    returncode: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True, slots=True)
class WorkerInvocationProfile:
    """Trusted worker contract for input shape, partitioning and resource limits."""

    profile_id: str
    profile_version: str
    input_form: str
    partition_strategy: Literal["whole_input_only"]
    max_request_bytes: int
    max_response_bytes: int
    max_runtime_ms: int
    max_rows: int | None = None
    max_columns: int | None = None

    def __post_init__(self) -> None:
        if not self.profile_id or not self.profile_version or not self.input_form:
            raise ValueError("worker resource profile identity and input form are required")
        for name in ("max_request_bytes", "max_response_bytes", "max_runtime_ms"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ValueError(f"worker resource profile {name} must be positive")
        for name in ("max_rows", "max_columns"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"worker resource profile {name} must be positive when set")


@dataclass(frozen=True, slots=True)
class WorkerExecutableProfile:
    """Owner-selected interpreter contract for one isolated worker profile."""

    profile_id: str
    profile_version: str
    environment_name: str
    expected_python_minor: str

    def __post_init__(self) -> None:
        if not all(
            value and value == value.strip()
            for value in (
                self.profile_id,
                self.profile_version,
                self.environment_name,
                self.expected_python_minor,
            )
        ):
            raise ValueError("worker executable profile fields must be non-empty canonical text")
        if not self.environment_name.startswith("POLISYOS_"):
            raise ValueError("worker executable environment must use the PolicyOS namespace")


@dataclass(frozen=True, slots=True)
class WorkerExecutableSelection:
    """Configured executable plus the trusted profile and its resolved target identity."""

    profile_id: str
    profile_version: str
    environment_name: str
    expected_python_minor: str
    configured_path: str
    resolved_path: str
    is_linked_path: bool

    def to_json(self) -> dict[str, object]:
        """Return a compact, JSON-compatible executable-selection record."""
        return {
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "environment_name": self.environment_name,
            "expected_python_minor": self.expected_python_minor,
            "configured_path": self.configured_path,
            "resolved_path": self.resolved_path,
            "is_linked_path": self.is_linked_path,
        }


@dataclass(frozen=True, slots=True)
class WorkerExecutableIdentity:
    """Content identity of a selected interpreter and its virtual environment."""

    configured_path: str
    executable_sha256: str
    virtual_environment_root: str
    pyvenv_cfg_sha256: str

    def to_json(self) -> dict[str, str]:
        """Return the compact interpreter and virtual environment identity."""
        return {
            "configured_path": self.configured_path,
            "executable_sha256": self.executable_sha256,
            "virtual_environment_root": self.virtual_environment_root,
            "pyvenv_cfg_sha256": self.pyvenv_cfg_sha256,
        }


def read_worker_setting(name: str, default: str) -> str:
    """Read one explicitly named PolicyOS worker setting at the OS boundary."""
    if not isinstance(name, str) or not name.startswith("POLISYOS_") or name != name.strip():
        raise ValueError("worker setting must use a canonical PolicyOS environment name")
    if not isinstance(default, str):
        raise TypeError("worker setting default must be text")
    return os.environ.get(name, default)


@dataclass(frozen=True, slots=True)
class WorkerReservationReceipt:
    """Parent-observed memory lease held while the worker request was executing."""

    profile_id: str
    profile_version: str
    owner: str
    work_unit: str
    reservation_id: str
    requested_bytes: int
    reserved_bytes: int
    capacity_bytes: int
    capacity_source: str

    def to_json(self) -> dict[str, object]:
        """Return a JSON-compatible record of the completed shared lease."""
        return {
            "schema_version": "policyos.worker.memory-reservation.v1",
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "owner": self.owner,
            "work_unit": self.work_unit,
            "reservation_id": self.reservation_id,
            "requested_bytes": self.requested_bytes,
            "reserved_bytes": self.reserved_bytes,
            "capacity_bytes": self.capacity_bytes,
            "capacity_source": self.capacity_source,
            "lifetime": "worker_invocation",
            "released_after_invocation": True,
        }


@dataclass(frozen=True, slots=True)
class WorkerInvocationReceipt:
    """Measured resource admission for a single nonauthoritative worker invocation."""

    profile_id: str
    profile_version: str
    input_form: str
    partition_strategy: str
    operation: str
    request_bytes: int
    response_bytes_estimate: int
    runtime_ms: int
    rows: int
    columns: int
    estimated_peak_bytes: int
    available_bytes: int
    memory_source: str
    limits: tuple[ResolvedLimit, ...]
    executable: WorkerExecutableSelection | None = None
    reservation: WorkerReservationReceipt | None = None

    def to_json(self) -> dict[str, object]:
        """Return a JSON-compatible replay of every dimensional preflight."""
        return {
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "input_form": self.input_form,
            "partition_strategy": self.partition_strategy,
            "operation": self.operation,
            "request_bytes": self.request_bytes,
            "response_bytes_estimate": self.response_bytes_estimate,
            "runtime_ms": self.runtime_ms,
            "rows": self.rows,
            "columns": self.columns,
            "estimated_peak_bytes": self.estimated_peak_bytes,
            "available_bytes": self.available_bytes,
            "memory_source": self.memory_source,
            "limits": [limit.model_dump(mode="json") for limit in self.limits],
            "admission": "bounded_before_launch",
            "admission_scope": (
                "cross_process_memory_lease" if self.reservation is not None else "preflight_only"
            ),
            "executable_profile": self.executable.to_json() if self.executable else None,
            "memory_reservation": self.reservation.to_json() if self.reservation else None,
        }


class WorkerCapacityUnavailableError(RuntimeError):
    """Refuse a worker call before launch when its measured capacity is unknown or short."""

    def __init__(self, message: str, *, decision: ResolvedLimit) -> None:
        self.decision = decision
        super().__init__(message)


def observe_available_worker_memory() -> tuple[int | None, str]:
    """Read the shared resource owner's conservative memory observation."""
    from polisyos.core.resources import ResourceReservationError, available_memory_bytes

    try:
        return available_memory_bytes()
    except ResourceReservationError:
        return None, "unknown"


def preflight_worker_invocation(
    *,
    profile: WorkerInvocationProfile,
    operation: str,
    request_bytes: int,
    response_bytes_estimate: int,
    runtime_ms: int,
    rows: int,
    columns: int,
    estimated_peak_bytes: int,
    observed_capacity: tuple[int | None, str] | None = None,
) -> WorkerInvocationReceipt:
    """Intersect method limits with fresh capacity before one launch, without reserving it."""
    amounts = {
        "request_bytes": request_bytes,
        "response_bytes_estimate": response_bytes_estimate,
        "runtime_ms": runtime_ms,
        "rows": rows,
        "columns": columns,
        "estimated_peak_bytes": estimated_peak_bytes,
    }
    if any(type(value) is not int or value < 0 for value in amounts.values()):
        raise WorkerCapacityInputError("worker capacity estimates must be nonnegative integers")
    available, source = (
        observed_capacity if observed_capacity is not None else observe_available_worker_memory()
    )
    if available is not None and (type(available) is not int or available < 0):
        raise WorkerCapacityInputError("observed memory capacity must be nonnegative or unknown")
    limits: list[ResolvedLimit] = []

    def require_capacity(
        unit: str, constraints: dict[str, int | None], requested: int, dimension: str
    ) -> None:
        decision = resolve_limit(
            operation=f"{profile.profile_id}.{operation}.{dimension}",
            unit=unit,
            constraints=constraints,
            requested=requested,
            profile_version=profile.profile_version,
        )
        limits.append(decision)
        if decision.effective is None:
            raise WorkerCapacityUnavailableError(
                f"worker {profile.profile_id} {dimension} capacity is unknown; "
                f"requested {requested} {unit}",
                decision=decision,
            )
        if decision.effective < requested:
            raise WorkerCapacityUnavailableError(
                f"worker {profile.profile_id} {dimension} request {requested} {unit} "
                f"exceeds selected capacity {decision.effective} {unit}",
                decision=decision,
            )

    require_capacity(
        "byte", {"worker_protocol": profile.max_request_bytes}, request_bytes, "request"
    )
    require_capacity(
        "byte", {"worker_capture": profile.max_response_bytes}, response_bytes_estimate, "response"
    )
    require_capacity(
        "millisecond",
        {"worker_profile": profile.max_runtime_ms},
        runtime_ms,
        "deadline",
    )
    if profile.max_rows is not None:
        require_capacity("row", {"worker_method": profile.max_rows}, rows, "rows")
    if profile.max_columns is not None:
        require_capacity("column", {"worker_method": profile.max_columns}, columns, "columns")
    require_capacity(
        "byte", {"observed_available_memory": available}, estimated_peak_bytes, "working_set"
    )
    return WorkerInvocationReceipt(
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        input_form=profile.input_form,
        partition_strategy=profile.partition_strategy,
        operation=operation,
        request_bytes=request_bytes,
        response_bytes_estimate=response_bytes_estimate,
        runtime_ms=runtime_ms,
        rows=rows,
        columns=columns,
        estimated_peak_bytes=estimated_peak_bytes,
        available_bytes=available,
        memory_source=source,
        limits=tuple(limits),
    )


def select_worker_executable(profile: WorkerExecutableProfile) -> WorkerExecutableSelection:
    """Resolve one owner-selected interpreter profile from its explicit environment value.

    The caller supplies a fixed profile constant owned by the adapter. Input payloads do
    not select a profile or path. The resolved path is recorded so linked environments
    remain visible in the parent-owned invocation receipt.
    """
    configured_text = os.environ.get(profile.environment_name, "")
    configured = Path(configured_text)
    if not configured_text or not configured.is_absolute() or not configured.is_file():
        raise WorkerInterpreterUnavailableError(
            f"{profile.environment_name} must name an available absolute interpreter"
        )
    try:
        resolved = configured.resolve(strict=True)
    except OSError as exc:
        raise WorkerInterpreterUnavailableError(
            f"{profile.environment_name} interpreter link cannot be resolved"
        ) from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise WorkerInterpreterUnavailableError(
            f"{profile.environment_name} must resolve to an executable file"
        )
    return WorkerExecutableSelection(
        profile_id=profile.profile_id,
        profile_version=profile.profile_version,
        environment_name=profile.environment_name,
        expected_python_minor=profile.expected_python_minor,
        configured_path=str(configured),
        resolved_path=str(resolved),
        is_linked_path=configured != resolved,
    )


def worker_executable_launch_path(selection: WorkerExecutableSelection) -> str:
    """Return the configured executable path after checking its selected target is unchanged.

    Virtual environment interpreters are often symlinks. Launching their resolved base
    interpreter bypasses the environment's package directory, so adapters launch through
    the selected path while retaining and rechecking its resolved identity.
    """
    configured = Path(selection.configured_path)
    try:
        resolved = configured.resolve(strict=True)
    except OSError as exc:
        raise WorkerInterpreterUnavailableError(
            "selected worker executable link is no longer available"
        ) from exc
    if (
        not configured.is_absolute()
        or not resolved.is_absolute()
        or str(resolved) != selection.resolved_path
        or not configured.is_file()
        or not os.access(configured, os.X_OK)
    ):
        raise WorkerInterpreterUnavailableError(
            "selected worker executable changed after profile selection"
        )
    return selection.configured_path


def worker_executable_identity(selection: WorkerExecutableSelection) -> WorkerExecutableIdentity:
    """Bind executable bytes and the metadata of its selected virtual environment.

    The selected interpreter must be under the conventional ``bin`` or ``Scripts``
    directory of an absolute Python virtual environment containing ``pyvenv.cfg``.
    Missing or unreadable executable/environment material fails closed.
    """
    configured_path = Path(worker_executable_launch_path(selection))
    if configured_path.parent.name.lower() not in {"bin", "scripts"}:
        raise WorkerInterpreterUnavailableError(
            "selected worker interpreter has no virtual environment layout"
        )
    try:
        environment_root = configured_path.parent.parent.resolve(strict=True)
        if not environment_root.is_dir():
            raise OSError("virtual environment root is not a directory")
        metadata_path = environment_root / "pyvenv.cfg"
        if not metadata_path.is_file():
            raise OSError("virtual environment metadata is unavailable")
        executable_sha256 = _sha256_file(configured_path)
        pyvenv_cfg_sha256 = _sha256_file(metadata_path)
    except OSError as exc:
        raise WorkerInterpreterUnavailableError(
            "selected worker executable or virtual environment metadata is unavailable"
        ) from exc
    return WorkerExecutableIdentity(
        configured_path=str(configured_path),
        executable_sha256=executable_sha256,
        virtual_environment_root=str(environment_root),
        pyvenv_cfg_sha256=pyvenv_cfg_sha256,
    )


def _sha256_file(path: Path) -> str:
    """Hash a selected filesystem object in bounded chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


@contextmanager
def reserve_worker_invocation(
    receipt: WorkerInvocationReceipt,
    *,
    reservation_dir: Path | None = None,
) -> Iterator[WorkerReservationReceipt]:
    """Hold shared memory capacity for one invocation and release it on every exit.

    The lease uses the same cross-process registry as other resource consumers. The
    preflight observation is only a ceiling; reservation rechecks current capacity
    and arbitrates against active leases before the adapter starts its subprocess.
    """
    if receipt.available_bytes < 1 or receipt.estimated_peak_bytes < 1:
        raise WorkerReservationUnavailableError("invalid_capacity")
    from polisyos.core.resources import (
        ResourceReservationError,
        WorkResourceProfile,
        reserve_work,
    )

    profile = WorkResourceProfile(
        owner=receipt.profile_id,
        work_unit=f"{receipt.operation}.worker_invocation",
        memory_bytes_per_unit=receipt.estimated_peak_bytes,
        memory_capacity_bytes=receipt.available_bytes,
        memory_estimate_source=f"{receipt.profile_version}.estimated_peak_bytes",
        capacity_source=receipt.memory_source,
    )
    try:
        lease = reserve_work(profile=profile, requested_units=1, reservation_dir=reservation_dir)
    except ResourceReservationError as exc:
        raise WorkerReservationUnavailableError(exc.reason) from exc
    if lease.effective_units != 1 or lease.memory_bytes < receipt.estimated_peak_bytes:
        lease.release()
        raise WorkerReservationUnavailableError("reservation_did_not_cover_estimate")
    archived = WorkerReservationReceipt(
        profile_id=receipt.profile_id,
        profile_version=receipt.profile_version,
        owner=profile.owner,
        work_unit=profile.work_unit,
        reservation_id=lease.path.name,
        requested_bytes=receipt.estimated_peak_bytes,
        reserved_bytes=lease.memory_bytes,
        capacity_bytes=profile.memory_capacity_bytes,
        capacity_source=profile.capacity_source,
    )
    with lease:
        yield archived


def verify_worker_invocation_receipt(
    receipt: Mapping[str, object],
    *,
    profile: WorkerInvocationProfile,
    operation: str,
    request_bytes: int,
    response_bytes_estimate: int,
    runtime_ms: int,
    rows: int,
    columns: int,
    estimated_peak_bytes: int,
    observed_capacity: tuple[int | None, str],
    executable_profile: WorkerExecutableProfile | None = None,
    require_reservation: bool = False,
) -> WorkerInvocationReceipt:
    """Replay a parent-owned preflight against independently rebuilt demand inputs.

    The profile and requested dimensions come from the active caller. The archived
    available-memory observation came from the invoking process and cannot be
    independently reconstructed later. A lease receipt records that the shared
    coordinator admitted the invocation; after release, its record is replayable
    provenance rather than a live reservation or external capacity attestation.
    """
    expected = preflight_worker_invocation(
        profile=profile,
        operation=operation,
        request_bytes=request_bytes,
        response_bytes_estimate=response_bytes_estimate,
        runtime_ms=runtime_ms,
        rows=rows,
        columns=columns,
        estimated_peak_bytes=estimated_peak_bytes,
        observed_capacity=observed_capacity,
    )
    expected_json = expected.to_json()
    if not isinstance(receipt, Mapping):
        raise WorkerCapacityInputError("worker resource receipt is malformed")
    if set(receipt) != set(expected_json):
        raise WorkerCapacityInputError("worker resource receipt fields are incomplete or unknown")
    stable_keys = {
        "profile_id",
        "profile_version",
        "input_form",
        "partition_strategy",
        "operation",
        "request_bytes",
        "response_bytes_estimate",
        "runtime_ms",
        "rows",
        "columns",
        "estimated_peak_bytes",
        "available_bytes",
        "memory_source",
        "admission",
    }
    if any(receipt[key] != expected_json[key] for key in stable_keys):
        raise WorkerCapacityInputError("worker resource receipt does not match caller inputs")
    raw_executable = receipt["executable_profile"]
    if executable_profile is None:
        if raw_executable is not None:
            raise WorkerCapacityInputError("worker executable profile was not caller-selected")
    elif not _valid_executable_receipt(raw_executable, executable_profile):
        raise WorkerCapacityInputError("worker executable profile receipt is malformed")
    raw_reservation = receipt["memory_reservation"]
    if require_reservation and not isinstance(raw_reservation, Mapping):
        raise WorkerCapacityInputError("worker memory reservation receipt is missing")
    if raw_reservation is None:
        if receipt["admission_scope"] != "preflight_only":
            raise WorkerCapacityInputError("worker memory reservation scope is inconsistent")
    elif (
        not _valid_reservation_receipt(
            raw_reservation,
            profile=profile,
            operation=operation,
            estimated_peak_bytes=estimated_peak_bytes,
            capacity_bytes=expected.available_bytes,
            capacity_source=expected.memory_source,
        )
        or receipt["admission_scope"] != "cross_process_memory_lease"
    ):
        raise WorkerCapacityInputError("worker memory reservation receipt is malformed")
    records = receipt["limits"]
    if not isinstance(records, list) or len(records) != len(expected.limits):
        raise WorkerCapacityInputError("worker resource receipt limit records are incomplete")
    for raw_record, decision in zip(records, expected.limits, strict=True):
        if not isinstance(raw_record, Mapping):
            raise WorkerCapacityInputError("worker resource limit record is malformed")
        try:
            record = ResolvedLimit.model_validate_json(
                json.dumps(raw_record, sort_keys=True, allow_nan=False)
            )
            verified = verify_limit(
                record,
                operation=decision.operation,
                unit=decision.unit,
                constraints=dict(decision.constraints),
                profile_version=decision.profile_version,
                requested=decision.requested,
            )
        except (TypeError, ValueError) as exc:
            raise WorkerCapacityInputError("worker resource limit record failed readback") from exc
        if verified != decision:
            raise WorkerCapacityInputError("worker resource limit decision changed on readback")
    return expected


def _valid_executable_receipt(value: object, profile: WorkerExecutableProfile) -> bool:
    if not isinstance(value, Mapping) or set(value) != {
        "profile_id",
        "profile_version",
        "environment_name",
        "expected_python_minor",
        "configured_path",
        "resolved_path",
        "is_linked_path",
    }:
        return False
    configured = value["configured_path"]
    resolved = value["resolved_path"]
    return (
        value["profile_id"] == profile.profile_id
        and value["profile_version"] == profile.profile_version
        and value["environment_name"] == profile.environment_name
        and value["expected_python_minor"] == profile.expected_python_minor
        and isinstance(configured, str)
        and Path(configured).is_absolute()
        and isinstance(resolved, str)
        and Path(resolved).is_absolute()
        and type(value["is_linked_path"]) is bool
        and value["is_linked_path"] == (configured != resolved)
    )


def _valid_reservation_receipt(
    value: Mapping[str, object],
    *,
    profile: WorkerInvocationProfile,
    operation: str,
    estimated_peak_bytes: int,
    capacity_bytes: int | None,
    capacity_source: str,
) -> bool:
    if set(value) != {
        "schema_version",
        "profile_id",
        "profile_version",
        "owner",
        "work_unit",
        "reservation_id",
        "requested_bytes",
        "reserved_bytes",
        "capacity_bytes",
        "capacity_source",
        "lifetime",
        "released_after_invocation",
    }:
        return False
    requested = value["requested_bytes"]
    reserved = value["reserved_bytes"]
    reservation_id = value["reservation_id"]
    return (
        value["schema_version"] == "policyos.worker.memory-reservation.v1"
        and value["profile_id"] == profile.profile_id
        and value["profile_version"] == profile.profile_version
        and value["owner"] == profile.profile_id
        and value["work_unit"] == f"{operation}.worker_invocation"
        and isinstance(reservation_id, str)
        and len(reservation_id) == 38
        and reservation_id.endswith(".lease")
        and all(character in "0123456789abcdef" for character in reservation_id[:-6])
        and type(requested) is int
        and requested == estimated_peak_bytes
        and type(reserved) is int
        and reserved >= requested
        and (capacity_bytes is None or reserved <= capacity_bytes)
        and type(value["capacity_bytes"]) is int
        and (capacity_bytes is None or value["capacity_bytes"] == capacity_bytes)
        and value["capacity_source"] == capacity_source
        and value["lifetime"] == "worker_invocation"
        and value["released_after_invocation"] is True
    )


class WorkerCapacityInputError(ValueError):
    """Reject malformed estimates before they reach a selected worker."""


def resolve_worker_directory(
    *,
    module_file: str,
    packaged_directory_name: str,
    profile_id: str,
    required_assets: tuple[str, ...],
    source_module_suffix: str | None = None,
    project_marker: str | None = None,
) -> Path:
    """Resolve one packaged worker profile or its fixed source-checkout profile.

    Source-checkout discovery is constrained either by the exact module suffix or
    by a named project marker. The helper never searches arbitrary sibling worker
    directories and only returns a directory containing every required asset.
    """
    module_path = Path(module_file).resolve(strict=True)
    if not module_path.is_file():
        raise WorkerProfileUnavailableError("worker bridge source is unavailable")
    candidates = [module_path.parent / packaged_directory_name]
    if source_module_suffix is not None:
        suffix = Path(source_module_suffix)
        candidates.extend(
            parent / "workers" / profile_id
            for parent in module_path.parents
            if module_path == parent / suffix
        )
    elif project_marker is not None:
        marker = Path(project_marker)
        if marker.is_absolute() or ".." in marker.parts:
            raise ValueError("worker project marker must be a fixed relative path")
        candidates.extend(
            parent / "workers" / profile_id
            for parent in module_path.parents
            if (parent / marker).is_file()
        )
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_dir() and all(
            _required_asset_exists(resolved, name) for name in required_assets
        ):
            return resolved
    raise WorkerProfileUnavailableError("selected worker profile assets are unavailable")


def sanitized_worker_environment() -> dict[str, str]:
    """Copy the current environment without PolicyOS configuration or Python paths."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("POLISYOS_") and key != "PYTHONPATH"
    }


def worker_asset_path(directory: _PathLike | str, relative_path: str) -> Path:
    """Return one existing profile asset after rejecting traversal and symlink escape."""
    root = Path(directory).resolve(strict=True)
    asset = _resolve_worker_asset(root, relative_path)
    if not asset.is_file():
        raise WorkerProfileUnavailableError("required worker profile asset is not a file")
    return asset


def read_worker_asset(directory: _PathLike | str, relative_path: str) -> bytes:
    """Read one fixed asset beneath an admitted profile directory."""
    return worker_asset_path(directory, relative_path).read_bytes()


def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: _PathLike | str,
    env: Mapping[str, str],
    input_bytes: bytes | None,
    timeout_s: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
) -> WorkerProcessResult:
    """Run a fixed argv in a new process group with streaming I/O and hard byte caps.

    Output is read incrementally and never buffered beyond the configured cap.
    Timeout or limit violations kill and reap the process group before returning a
    typed failure carrying only the bounded bytes already captured. A complete
    stdin write establishes transport only. The caller must validate the reply
    against the request digest before accepting the computation.
    """
    if not argv or any(not isinstance(argument, str) or not argument for argument in argv):
        raise ValueError("worker argv must contain nonempty strings")
    if timeout_s <= 0:
        raise ValueError("worker timeout must be positive")
    if type(max_stdout_bytes) is not int or max_stdout_bytes < 0:
        raise ValueError("worker stdout limit must be a nonnegative integer")
    if type(max_stderr_bytes) is not int or max_stderr_bytes < 0:
        raise ValueError("worker stderr limit must be a nonnegative integer")
    if input_bytes is not None and not isinstance(input_bytes, bytes):
        raise TypeError("worker input must be bytes or None")

    selector = selectors.DefaultSelector()
    process: subprocess.Popen[bytes] | None = None
    stdout = bytearray()
    stderr = bytearray()
    try:
        process = subprocess.Popen(  # noqa: S603 -- owner-fixed worker argv; request data stays on stdin
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        if process.stdout is None or process.stderr is None:
            raise WorkerProcessFailure("transport")
        for stream, label in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, label)
        offset = 0
        if process.stdin is not None:
            if not input_bytes:
                process.stdin.close()
            else:
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")

        deadline = time.monotonic() + timeout_s
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerProcessFailure("timeout", stdout=bytes(stdout), stderr=bytes(stderr))
            for key, _ in selector.select(remaining):
                stream = key.fileobj
                if key.data == "stdin":
                    assert input_bytes is not None
                    if offset >= len(input_bytes):
                        _close_selected_stream(selector, stream)
                        continue
                    try:
                        written = os.write(
                            stream.fileno(), input_bytes[offset : offset + _IO_CHUNK]
                        )
                    except BrokenPipeError:
                        _close_selected_stream(selector, stream)
                        continue
                    if written <= 0:
                        raise WorkerProcessFailure(
                            "transport", stdout=bytes(stdout), stderr=bytes(stderr)
                        )
                    offset += written
                    if offset >= len(input_bytes):
                        _close_selected_stream(selector, stream)
                    continue

                target = stdout if key.data == "stdout" else stderr
                limit = max_stdout_bytes if key.data == "stdout" else max_stderr_bytes
                previous_length = len(target)
                read_limit = min(_IO_CHUNK, limit + 1 - previous_length)
                try:
                    chunk = os.read(stream.fileno(), read_limit)
                except BlockingIOError:
                    continue
                if not chunk:
                    _close_selected_stream(selector, stream)
                    continue
                retained = max(0, limit - previous_length)
                target.extend(chunk[:retained])
                if previous_length + len(chunk) > limit:
                    reason: WorkerProcessFailureReason = (
                        "stdout_limit" if key.data == "stdout" else "stderr_limit"
                    )
                    raise WorkerProcessFailure(
                        reason,
                        stdout=bytes(stdout),
                        stderr=bytes(stderr),
                        limit_bytes=limit,
                        observed_bytes=limit + 1,
                    )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerProcessFailure("timeout", stdout=bytes(stdout), stderr=bytes(stderr))
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise WorkerProcessFailure(
                "timeout", stdout=bytes(stdout), stderr=bytes(stderr)
            ) from exc
        if input_bytes is not None and offset != len(input_bytes):
            raise WorkerProcessFailure("transport", stdout=bytes(stdout), stderr=bytes(stderr))
        return WorkerProcessResult(returncode, bytes(stdout), bytes(stderr))
    except WorkerProcessFailure:
        if process is not None:
            _terminate_process_group(process)
        raise
    except OSError as exc:
        reason: WorkerProcessFailureReason = "launch" if process is None else "transport"
        raise WorkerProcessFailure(reason, stdout=bytes(stdout), stderr=bytes(stderr)) from exc
    except (subprocess.SubprocessError, ValueError) as exc:
        raise WorkerProcessFailure("transport", stdout=bytes(stdout), stderr=bytes(stderr)) from exc
    finally:
        selector.close()
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()


def _required_asset_exists(directory: Path, relative_path: str) -> bool:
    try:
        return _resolve_worker_asset(directory, relative_path).is_file()
    except (OSError, ValueError, WorkerProfileUnavailableError):
        return False


def _resolve_worker_asset(directory: Path, relative_path: str) -> Path:
    parts = relative_path.split("/")
    if (
        not relative_path
        or relative_path.startswith("/")
        or "\\" in relative_path
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise ValueError("worker asset path must be a fixed relative path")
    candidate = (directory / relative_path).resolve(strict=True)
    if candidate == directory or directory not in candidate.parents:
        raise WorkerProfileUnavailableError("worker profile asset escapes its selected root")
    return candidate


def _close_selected_stream(selector: selectors.BaseSelector, stream: object) -> None:
    selector.unregister(stream)
    stream.close()  # type: ignore[attr-defined]


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            pass
    except (OSError, subprocess.SubprocessError):
        pass
