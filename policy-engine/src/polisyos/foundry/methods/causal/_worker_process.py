"""Bounded operating-system boundary for isolated Foundry method workers.

Catalog methods own worker protocols and candidate interpretation. This module
owns environment selection, fixed profile file access, and bounded subprocess
transport so those method modules remain free of filesystem/process imports.
"""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

type WorkerPath = Path

_IO_CHUNK = 64 * 1024


class _PathLike(Protocol):
    """A string path or an object accepted by the operating-system path API."""

    def __fspath__(self) -> str: ...


class WorkerProfileUnavailableError(RuntimeError):
    """A fixed worker profile or one of its required files is unavailable."""


class WorkerInterpreterUnavailableError(RuntimeError):
    """The explicitly configured worker interpreter is not an available file."""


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


def configured_worker_interpreter(environment_name: str) -> Path:
    """Return a configured absolute interpreter without resolving its symlink."""
    configured = os.environ.get(environment_name, "")
    executable = Path(configured)
    if not configured or not executable.is_absolute() or not executable.is_file():
        raise WorkerInterpreterUnavailableError(
            f"{environment_name} must name an available absolute interpreter"
        )
    return executable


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
