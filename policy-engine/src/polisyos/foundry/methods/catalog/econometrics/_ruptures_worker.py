"""Run bounded candidate ruptures computations in its locked Python 3.12 profile."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import selectors
import signal
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any, Final, Literal

PROFILE_ID = "ruptures-1110"
_MAX_BYTES: Final = 8 * 1024 * 1024
_TIMEOUT_S: Final = 60.0
_IO_CHUNK: Final = 64 * 1024
_REQUEST_SCHEMA: Final = "polisyos.ruptures.request.v1"
_RESPONSE_SCHEMA: Final = "polisyos.ruptures.response.v1"
_PROFILE_REQUIRED_ASSETS: Final[frozenset[str]] = frozenset(
    {"worker.py", "pyproject.toml", "uv.lock", ".python-version", "README.md"}
)
_ALLOWED_MODELS: Final[frozenset[str]] = frozenset({"ar", "l1", "l2", "normal", "rbf"})
_MAX_SIGNAL: Final = 100_000


class WorkerUnavailableError(RuntimeError):
    """Indicate the selected worker profile, interpreter, or transport is unavailable."""


class WorkerBindingError(ValueError):
    """Indicate that the selected worker returned an invalid or unbound result."""


def _worker_directory() -> Path:
    """Resolve only the packaged profile or the repository's fixed worker directory."""
    module = Path(__file__).resolve()
    candidates = [module.parent / "_ruptures_profile"]
    source_suffix = Path("src/polisyos/foundry/methods/catalog/econometrics/_ruptures_worker.py")
    candidates.extend(
        parent / "workers" / PROFILE_ID
        for parent in module.parents
        if module == parent / source_suffix
    )
    for candidate in candidates:
        if candidate.is_dir() and all(
            (candidate / name).is_file() for name in _PROFILE_REQUIRED_ASSETS
        ):
            return candidate
    raise WorkerUnavailableError("selected ruptures profile assets are unavailable")


def _configured_interpreter() -> Path:
    """Return the explicitly configured absolute interpreter without resolving symlinks."""
    configured = os.environ.get("POLISYOS_RUPTURES_WORKER_PYTHON", "")
    executable = Path(configured)
    if not configured or not executable.is_absolute() or not executable.is_file():
        raise WorkerUnavailableError(
            "POLISYOS_RUPTURES_WORKER_PYTHON must name an available absolute interpreter"
        )
    return executable


def _normalize_distribution(name: str) -> str:
    """Apply the distribution-name normalization used by package metadata."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _locked_versions(lock_bytes: bytes, *, project_name: str) -> dict[str, str]:
    """Read every pinned distribution except the lock's virtual project row."""
    try:
        lock = tomllib.loads(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise WorkerUnavailableError("ruptures profile lock is malformed") from exc
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise WorkerUnavailableError("ruptures profile lock has no package inventory")
    versions: dict[str, str] = {}
    for package in packages:
        if not isinstance(package, dict):
            raise WorkerUnavailableError("ruptures profile lock contains an invalid package row")
        source = package.get("source")
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
            raise WorkerUnavailableError("ruptures profile lock contains an unpinned package row")
        normalized = _normalize_distribution(name)
        if normalized == _normalize_distribution(project_name):
            if not isinstance(source, dict) or source.get("virtual") is None:
                raise WorkerUnavailableError("ruptures profile project row is not virtual")
            continue
        previous = versions.get(normalized)
        if previous is not None and previous != version:
            raise WorkerUnavailableError(
                "ruptures profile lock has multiple versions per distribution"
            )
        versions[normalized] = version
    if versions.get("ruptures") != "1.1.10":
        raise WorkerUnavailableError("ruptures profile lock does not pin ruptures 1.1.10")
    return versions


def _read_profile(directory: Path) -> tuple[Path, bytes, bytes, dict[str, str]]:
    """Read and verify the selected profile's fixed source, interpreter target, and lock."""
    script = directory / "worker.py"
    lock_path = directory / "uv.lock"
    try:
        source_bytes = script.read_bytes()
        lock_bytes = lock_path.read_bytes()
        pyproject = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
        python_version = (directory / ".python-version").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise WorkerUnavailableError("ruptures profile assets could not be read") from exc
    project = pyproject.get("project")
    project_name = project.get("name") if isinstance(project, dict) else None
    dependencies = project.get("dependencies") if isinstance(project, dict) else None
    pinned = isinstance(dependencies, list) and any(
        isinstance(item, str)
        and re.fullmatch(r"\s*ruptures\s*==\s*1\.1\.10\s*", item, re.IGNORECASE) is not None
        for item in dependencies
    )
    if (
        not isinstance(project_name, str)
        or not project_name
        or not pinned
        or not python_version.startswith("3.12")
    ):
        raise WorkerUnavailableError("ruptures profile must pin 1.1.10 for Python 3.12")
    versions = _locked_versions(lock_bytes, project_name=project_name)
    return script, source_bytes, lock_bytes, versions


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject repeated JSON object fields at any depth."""
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise WorkerBindingError(f"duplicate worker response field: {key}")
        value[key] = item
    return value


def _kill_process(process: subprocess.Popen[bytes]) -> None:
    """Stop the selected process group and reap its leader after an abnormal exchange."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2.0)
    except (OSError, subprocess.SubprocessError):
        pass


def _exchange(executable: Path, script: Path, directory: Path, request_bytes: bytes) -> bytes:
    """Exchange one bounded JSON message with the fixed worker process."""
    child_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("POLISYOS_") and key != "PYTHONPATH"
    }
    process: subprocess.Popen[bytes] | None = None
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    try:
        process = subprocess.Popen(  # noqa: S603 -- fixed worker and explicit server interpreter
            [str(executable), "-I", "-B", str(script)],
            cwd=directory,
            env=child_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        deadline = time.monotonic() + _TIMEOUT_S
        streams = {
            process.stdin: ("stdin", selectors.EVENT_WRITE),
            process.stdout: ("stdout", selectors.EVENT_READ),
            process.stderr: ("stderr", selectors.EVENT_READ),
        }
        for stream, (name, event) in streams.items():
            if stream is None:
                raise WorkerUnavailableError("selected worker transport pipe is unavailable")
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, event, name)
        offset = 0
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerUnavailableError("ruptures worker exceeded its 60-second deadline")
            for key, _ in selector.select(remaining):
                stream = key.fileobj
                if key.data == "stdin":
                    if offset >= len(request_bytes):
                        selector.unregister(stream)
                        stream.close()
                        continue
                    try:
                        written = os.write(
                            stream.fileno(), request_bytes[offset : offset + _IO_CHUNK]
                        )
                    except BrokenPipeError:
                        selector.unregister(stream)
                        stream.close()
                        continue
                    if written <= 0:
                        raise WorkerUnavailableError("ruptures worker request pipe closed early")
                    offset += written
                    if offset >= len(request_bytes):
                        selector.unregister(stream)
                        stream.close()
                    continue
                try:
                    limit = min(_IO_CHUNK, _MAX_BYTES + 1 - len(stdout))
                    chunk = os.read(stream.fileno(), limit if key.data == "stdout" else _IO_CHUNK)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                elif key.data == "stdout":
                    stdout.extend(chunk)
                    if len(stdout) > _MAX_BYTES:
                        raise WorkerBindingError("ruptures worker response exceeds the 8-MiB limit")
                # Drain stderr without retaining worker-controlled diagnostic output.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerUnavailableError("ruptures worker exceeded its 60-second deadline")
        try:
            return_code = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise WorkerUnavailableError("ruptures worker exceeded its 60-second deadline") from exc
        if return_code != 0:
            raise WorkerUnavailableError("ruptures worker exited unsuccessfully")
        return bytes(stdout)
    except WorkerBindingError:
        if process is not None:
            _kill_process(process)
        raise
    except WorkerUnavailableError:
        if process is not None:
            _kill_process(process)
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if process is not None:
            _kill_process(process)
        raise WorkerUnavailableError("ruptures worker transport failed") from exc
    finally:
        selector.close()
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()


def _validate_response(
    raw: bytes,
    *,
    request_sha256: str,
    expected_versions: dict[str, str],
    signal_size: int,
    min_size: int,
    operation: str,
    breaks: int,
) -> dict[str, Any]:
    """Validate exact protocol shape, source lock identity, Python, and breakpoints."""
    if len(raw) > _MAX_BYTES:
        raise WorkerBindingError("ruptures worker response exceeds the 8-MiB limit")
    try:
        response = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicates,
            parse_constant=lambda value: (_ for _ in ()).throw(WorkerBindingError(value)),
        )
    except WorkerBindingError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise WorkerBindingError("ruptures worker response is malformed JSON") from exc
    fields = {"schema", "request_sha256", "python", "versions", "breakpoints"}
    if not isinstance(response, dict) or set(response) != fields:
        raise WorkerBindingError("ruptures worker response has unexpected fields")
    if (
        response["schema"] != _RESPONSE_SCHEMA
        or response["request_sha256"] != request_sha256
        or not isinstance(response["request_sha256"], str)
    ):
        raise WorkerBindingError("ruptures worker response request binding mismatch")
    python_version = response["python"]
    if (
        not isinstance(python_version, str)
        or re.fullmatch(r"3\.12\.[0-9]{1,5}", python_version) is None
    ):
        raise WorkerBindingError("ruptures worker must report Python 3.12 major.minor.patch")
    versions = response["versions"]
    if not isinstance(versions, dict):
        raise WorkerBindingError("ruptures worker distribution inventory is malformed")
    actual_versions: dict[str, str] = {}
    for name, version in versions.items():
        if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
            raise WorkerBindingError("ruptures worker distribution inventory is malformed")
        normalized = _normalize_distribution(name)
        if normalized in actual_versions:
            raise WorkerBindingError("ruptures worker distribution names are duplicated")
        actual_versions[normalized] = version
    if actual_versions != expected_versions:
        raise WorkerBindingError("ruptures worker distributions do not match the selected lock")
    breakpoints = response["breakpoints"]
    if not isinstance(breakpoints, list) or any(type(point) is not int for point in breakpoints):
        raise WorkerBindingError("ruptures worker breakpoints must be strict integers")
    if any(not 0 < point < signal_size for point in breakpoints):
        raise WorkerBindingError(
            "ruptures worker breakpoint is outside the nonterminal signal range"
        )
    if any(left >= right for left, right in zip(breakpoints, breakpoints[1:])):
        raise WorkerBindingError("ruptures worker breakpoints are not strictly increasing")
    if operation == "probe" and breakpoints:
        raise WorkerBindingError("ruptures worker probe must not return breakpoints")
    if operation != "probe":
        boundaries = [0, *breakpoints, signal_size]
        if any(right - left < min_size for left, right in zip(boundaries, boundaries[1:])):
            raise WorkerBindingError("ruptures worker segments are shorter than min_size")
    if operation == "binseg" and len(breakpoints) != breaks:
        raise WorkerBindingError("ruptures worker returned a different Binseg break count")
    return response


def _request_bytes(
    *,
    operation: Literal["probe", "pelt", "binseg"],
    signal_values: list[float],
    model: str,
    min_size: int,
    penalty: float,
    breaks: int,
) -> bytes:
    """Build one strict, finite request with fixed operation-specific parameters."""
    if operation not in {"probe", "pelt", "binseg"}:
        raise ValueError("unsupported ruptures operation")
    if not isinstance(model, str) or model not in _ALLOWED_MODELS:
        raise ValueError("unsupported ruptures cost model")
    if type(min_size) is not int or min_size < 2:
        raise ValueError("min_size must be an integer of at least 2")
    if type(breaks) is not int or breaks < 0:
        raise ValueError("breaks must be a nonnegative integer")
    if type(penalty) not in {int, float}:
        raise ValueError("penalty must be a finite positive number")
    try:
        penalty_value = float(penalty)
    except OverflowError as exc:
        raise ValueError("penalty must be a finite positive number") from exc
    if not math.isfinite(penalty_value) or penalty_value <= 0:
        raise ValueError("penalty must be a finite positive number")
    if operation == "pelt" and breaks != 0:
        raise ValueError("PELT does not accept a requested break count")
    if operation == "binseg" and penalty_value != 1.0:
        raise ValueError("Binseg uses breaks; penalty must retain its 1.0 default")
    if operation == "probe":
        if signal_values or (model, min_size, penalty_value, breaks) != ("l2", 2, 1.0, 0):
            raise ValueError("ruptures probe parameters are fixed")
    elif len(signal_values) < 2 or min_size > len(signal_values):
        raise ValueError("ruptures requires at least min_size signal values")
    if len(signal_values) > _MAX_SIGNAL:
        raise ValueError("ruptures signal exceeds the 100000-value profile limit")
    if operation == "binseg" and breaks > len(signal_values) // min_size - 1:
        raise ValueError("Binseg break count exceeds the signal's minimum segment capacity")
    finite_signal: list[float] = []
    for value in signal_values:
        if type(value) not in {int, float}:
            raise ValueError("ruptures signal values must be finite numbers")
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise ValueError("ruptures signal values must be finite numbers") from exc
        if not math.isfinite(numeric):
            raise ValueError("ruptures signal values must be finite numbers")
        finite_signal.append(numeric)
    request = {
        "schema": _REQUEST_SCHEMA,
        "operation": operation,
        "signal": finite_signal,
        "model": model,
        "min_size": min_size,
        "penalty": penalty_value,
        "breaks": breaks,
    }
    try:
        raw = json.dumps(
            request, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("ruptures request is not finite JSON") from exc
    if len(raw) > _MAX_BYTES:
        raise ValueError("ruptures request exceeds the 8-MiB limit")
    return raw


def _invoke(
    *,
    operation: Literal["probe", "pelt", "binseg"],
    signal_values: list[float],
    model: str,
    min_size: int,
    penalty: float,
    breaks: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Launch the selected profile, bind its response, and observe candidate provenance."""
    request = _request_bytes(
        operation=operation,
        signal_values=signal_values,
        model=model,
        min_size=min_size,
        penalty=penalty,
        breaks=breaks,
    )
    request_sha256 = hashlib.sha256(request).hexdigest()
    directory = _worker_directory()
    executable = _configured_interpreter()
    script, source_bytes, lock_bytes, expected_versions = _read_profile(directory)
    try:
        response_bytes = _exchange(executable, script, directory, request)
    finally:
        try:
            source_after = script.read_bytes()
            lock_after = (directory / "uv.lock").read_bytes()
        except OSError as exc:
            raise WorkerBindingError(
                "ruptures worker source or lock changed during execution"
            ) from exc
        if source_after != source_bytes or lock_after != lock_bytes:
            raise WorkerBindingError("ruptures worker source or lock changed during execution")
    response = _validate_response(
        response_bytes,
        request_sha256=request_sha256,
        expected_versions=expected_versions,
        signal_size=len(signal_values),
        min_size=min_size,
        operation=operation,
        breaks=breaks,
    )
    provenance = {
        "backend": "ruptures",
        "profile": PROFILE_ID,
        "operation": operation,
        "request_sha256": request_sha256,
        "python": response["python"],
        "versions": response["versions"],
        "worker_source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "worker_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "candidate_only": True,
    }
    return response, provenance


def run_breaks(
    signal: list[float],
    *,
    operation: Literal["pelt", "binseg"],
    model: str,
    min_size: int = 2,
    penalty: float = 1.0,
    breaks: int = 0,
) -> tuple[list[int], dict[str, Any]]:
    """Run one selected ruptures operation and return nonterminal candidate breakpoints.

    Args:
        signal: Finite numeric signal values bound into the worker request.
        operation: PELT penalty selection or binary segmentation break-count selection.
        model: Explicit ruptures cost model name.
        min_size: Minimum segment length.
        penalty: PELT penalty; Binseg requires the unused-field default of 1.0.
        breaks: Requested Binseg break count; PELT requires the default of 0.

    Returns:
        Nonterminal breakpoint positions and verified candidate backend provenance.

    Raises:
        ValueError: The caller supplied unsupported or malformed input.
        WorkerUnavailableError: The selected interpreter or worker transport is unavailable.
        WorkerBindingError: The worker response does not match its request or locked profile.
    """
    if not isinstance(signal, list):
        raise ValueError("signal must be a list of finite numbers")
    response, provenance = _invoke(
        operation=operation,
        signal_values=signal,
        model=model,
        min_size=min_size,
        penalty=penalty,
        breaks=breaks,
    )
    return list(response["breakpoints"]), provenance


def worker_available() -> bool:
    """Perform a fresh, bounded probe of the currently configured worker profile."""
    try:
        _invoke(
            operation="probe",
            signal_values=[],
            model="l2",
            min_size=2,
            penalty=1.0,
            breaks=0,
        )
    except (WorkerUnavailableError, WorkerBindingError):
        return False
    return True
