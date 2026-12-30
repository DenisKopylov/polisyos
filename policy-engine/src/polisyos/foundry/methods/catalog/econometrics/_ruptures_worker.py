"""Run bounded candidate ruptures computations in its locked Python 3.12 profile."""

from __future__ import annotations

import hashlib
import json
import math
import re
import tomllib
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, Protocol

import polisyos.foundry.methods.causal._worker_process as _worker_process
from polisyos.core.contracts.resource_policy import ResolvedLimit
from polisyos.foundry.methods.causal._worker_process import (
    WorkerCapacityUnavailableError,
    WorkerExecutableProfile,
    WorkerExecutableSelection,
    WorkerInterpreterUnavailableError,
    WorkerInvocationProfile,
    WorkerProcessFailure,
    WorkerProfileUnavailableError,
    preflight_worker_invocation,
    read_worker_asset,
    reserve_worker_invocation,
    resolve_worker_directory,
    run_bounded_process,
    sanitized_worker_environment,
    select_worker_executable,
    verify_worker_invocation_receipt,
    worker_asset_path,
    worker_executable_launch_path,
)

PROFILE_ID = "ruptures-1110"
_MAX_BYTES: Final = 8 * 1024 * 1024
_TIMEOUT_S: Final = 60.0
_IO_CHUNK: Final = 64 * 1024
_REQUEST_SCHEMA: Final = "polisyos.ruptures.request.v1"
_RESPONSE_SCHEMA: Final = "polisyos.ruptures.response.v2"
_RESOURCE_PROFILE_SCHEMA: Final = "polisyos.ruptures.resource-profile.v2"
_RESOURCE_ESTIMATE_SCHEMA: Final = "ruptures.memory-estimate.v1"
_RESOURCE_PROFILE_ENV: Final = "POLISYOS_RUPTURES_RESOURCE_PROFILE"
_DEFAULT_RESOURCE_PROFILE_ID: Final = "ruptures-1110.rows-100k.v1"
_EXTENDED_RESOURCE_PROFILE_ID: Final = "ruptures-1110.rows-200k.v1"
_PROFILE_INPUT_KEYS: Final[frozenset[str]] = frozenset(
    {"schema", "max_rows", "rbf_max_rows", "max_working_set_bytes"}
)
_MAX_PROFILE_INTEGER: Final = (1 << 63) - 1
_LINEAR_BASE_BYTES: Final = 64 * 1024 * 1024
_LINEAR_BYTES_PER_ROW: Final = 256
_RBF_BYTES_PER_PAIR: Final = 24
_RBF_LINEAR_BYTES_PER_ROW: Final = 256
_MAX_JSON_FLOAT_BYTES: Final = 24
_REQUEST_FIXED_ESTIMATE_BYTES: Final = 512
_PROFILE_REQUIRED_ASSETS: Final[frozenset[str]] = frozenset(
    {"worker.py", "pyproject.toml", "uv.lock", ".python-version", "README.md"}
)
_ALLOWED_MODELS: Final[frozenset[str]] = frozenset({"ar", "l1", "l2", "normal", "rbf"})
_EXECUTABLE_PROFILE: Final = WorkerExecutableProfile(
    profile_id=PROFILE_ID,
    profile_version="ruptures-1110.executable.v1",
    environment_name="POLISYOS_RUPTURES_WORKER_PYTHON",
    expected_python_minor="3.12",
)


def _request_bytes_upper_bound(rows: int) -> int:
    """Bound JSON size from fixed protocol fields and maximum finite-float text."""
    return min(_MAX_BYTES, _REQUEST_FIXED_ESTIMATE_BYTES + (_MAX_JSON_FLOAT_BYTES + 1) * rows)


def _estimated_peak_bytes(model: str, rows: int, request_bytes: int) -> int:
    """Estimate the worker's linear buffers and dense RBF intermediates."""
    linear = _LINEAR_BASE_BYTES + _LINEAR_BYTES_PER_ROW * rows + 8 * request_bytes
    if model == "rbf":
        return linear + _RBF_BYTES_PER_PAIR * rows**2
    return linear


@dataclass(frozen=True, slots=True)
class _OperatorResourceProfile:
    """Validated, operator-owned worker budget with a content-derived identity."""

    max_rows: int
    rbf_max_rows: int
    max_working_set_bytes: int
    profile_id: str = field(init=False)

    def __post_init__(self) -> None:
        for name in ("max_rows", "rbf_max_rows", "max_working_set_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 1 or value > _MAX_PROFILE_INTEGER:
                raise ValueError(f"ruptures resource profile {name} is outside its integer range")
        if self.rbf_max_rows > self.max_rows:
            raise ValueError("ruptures RBF row capacity exceeds the profile row capacity")
        max_response_estimate = 1024 + 12 * max(0, self.max_rows // 2 - 1)
        if max_response_estimate > _MAX_BYTES:
            raise ValueError("ruptures row capacity exceeds the v2 response byte budget")
        if self._maximum_peak_bytes("linear") > self.max_working_set_bytes:
            raise ValueError("ruptures linear row capacity exceeds its working-set ceiling")
        if self._maximum_peak_bytes("rbf") > self.max_working_set_bytes:
            raise ValueError("ruptures RBF row capacity exceeds its working-set ceiling")
        profile_id = (
            f"{PROFILE_ID}.resource.v2.{hashlib.sha256(self._identity_bytes()).hexdigest()}"
        )
        object.__setattr__(self, "profile_id", profile_id)

    def _maximum_peak_bytes(self, model: str) -> int:
        rows = self.rbf_max_rows if model == "rbf" else self.max_rows
        return _estimated_peak_bytes(model, rows, _request_bytes_upper_bound(rows))

    def _identity_fields(self) -> dict[str, object]:
        return {
            "schema": _RESOURCE_PROFILE_SCHEMA,
            "estimate_schema": _RESOURCE_ESTIMATE_SCHEMA,
            "max_rows": self.max_rows,
            "rbf_max_rows": self.rbf_max_rows,
            "max_working_set_bytes": self.max_working_set_bytes,
            "max_request_bytes": _MAX_BYTES,
            "max_response_bytes": _MAX_BYTES,
            "max_runtime_ms": int(_TIMEOUT_S * 1000),
            "partition_strategy": "whole_input_only",
        }

    def _identity_bytes(self) -> bytes:
        return json.dumps(
            self._identity_fields(), sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")

    def to_worker_mapping(self) -> dict[str, object]:
        """Return the complete canonical profile passed to the worker and echoed back."""
        return {**self._identity_fields(), "profile_id": self.profile_id}

    def to_worker_json(self) -> str:
        """Serialize only the selected profile controls for the sanitized child environment."""
        return json.dumps(
            self.to_worker_mapping(), sort_keys=True, separators=(",", ":"), allow_nan=False
        )

    @property
    def invocation_profile(self) -> WorkerInvocationProfile:
        """Return the common preflight profile with this identity and row limit."""
        return WorkerInvocationProfile(
            profile_id=PROFILE_ID,
            profile_version=self.profile_id,
            input_form="finite_univariate_series",
            partition_strategy="whole_input_only",
            max_request_bytes=_MAX_BYTES,
            max_response_bytes=_MAX_BYTES,
            max_runtime_ms=int(_TIMEOUT_S * 1000),
            max_rows=self.max_rows,
            max_columns=1,
        )

    def max_rows_for_model(self, model: str) -> int:
        """Return the row ceiling after accounting for the selected cost model."""
        return self.rbf_max_rows if model == "rbf" else self.max_rows


_OPERATOR_RESOURCE_PRESETS: Final = {
    _DEFAULT_RESOURCE_PROFILE_ID: _OperatorResourceProfile(
        max_rows=100_000,
        rbf_max_rows=2_500,
        max_working_set_bytes=256 * 1024 * 1024,
    ),
    _EXTENDED_RESOURCE_PROFILE_ID: _OperatorResourceProfile(
        max_rows=200_000,
        rbf_max_rows=3_200,
        max_working_set_bytes=384 * 1024 * 1024,
    ),
}


def _reject_profile_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject repeated operator resource profile keys."""
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("operator resource profile contains duplicate keys")
        value[key] = item
    return value


def _parse_operator_resource_profile(raw: str) -> _OperatorResourceProfile:
    """Resolve a retained preset or strict operator-owned v2 profile JSON value."""
    preset = _OPERATOR_RESOURCE_PRESETS.get(raw)
    if preset is not None:
        return preset
    if len(raw) > 1024:
        raise ValueError("operator resource profile is too large")
    try:
        value = json.loads(raw, object_pairs_hook=_reject_profile_duplicates)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("operator resource profile is malformed") from exc
    if not isinstance(value, dict) or set(value) != _PROFILE_INPUT_KEYS:
        raise ValueError("operator resource profile fields are incomplete or unknown")
    if value["schema"] != _RESOURCE_PROFILE_SCHEMA:
        raise ValueError("operator resource profile schema is unsupported")
    try:
        return _OperatorResourceProfile(
            max_rows=value["max_rows"],
            rbf_max_rows=value["rbf_max_rows"],
            max_working_set_bytes=value["max_working_set_bytes"],
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("operator resource profile controls are inconsistent") from exc


def _selected_operator_resource_profile() -> _OperatorResourceProfile:
    """Select a versioned operator setting, never a profile named in task data."""
    try:
        raw = _worker_process.read_worker_setting(
            _RESOURCE_PROFILE_ENV, _DEFAULT_RESOURCE_PROFILE_ID
        )
        return _parse_operator_resource_profile(raw.strip())
    except ValueError as exc:
        raise WorkerUnavailableError(
            "configured ruptures operator resource profile is invalid"
        ) from exc


def _operator_memory_capacity(
    profile: _OperatorResourceProfile,
) -> tuple[int | None, str]:
    """Intersect the selected operator cap with a fresh host-available observation."""
    available, source = _worker_process.observe_available_worker_memory()
    if available is None:
        return None, f"{source};operator_profile={profile.profile_id}"
    return min(available, profile.max_working_set_bytes), (
        f"{source};operator_profile={profile.profile_id}"
    )


class WorkerUnavailableError(RuntimeError):
    """Indicate the selected worker profile, interpreter, or transport is unavailable."""

    def __init__(self, message: str, *, capacity_decision: ResolvedLimit | None = None) -> None:
        self.capacity_decision = capacity_decision
        super().__init__(message)


class WorkerBindingError(ValueError):
    """Indicate that the selected worker returned an invalid or unbound result."""


class _WorkerPath(Protocol):
    """A path value returned by the worker-runtime filesystem boundary."""

    def __fspath__(self) -> str: ...


def _worker_directory() -> _WorkerPath:
    """Resolve only the packaged profile or the repository's fixed worker directory."""
    try:
        return resolve_worker_directory(
            module_file=__file__,
            packaged_directory_name="_ruptures_profile",
            profile_id=PROFILE_ID,
            required_assets=tuple(_PROFILE_REQUIRED_ASSETS),
            source_module_suffix=(
                "src/polisyos/foundry/methods/catalog/econometrics/_ruptures_worker.py"
            ),
        )
    except WorkerProfileUnavailableError as exc:
        raise WorkerUnavailableError("selected ruptures profile assets are unavailable") from exc


def _configured_interpreter() -> WorkerExecutableSelection:
    """Select the owner-fixed ruptures interpreter and record linked-path identity."""
    try:
        return select_worker_executable(_EXECUTABLE_PROFILE)
    except WorkerInterpreterUnavailableError as exc:
        raise WorkerUnavailableError(
            "configured ruptures executable profile is unavailable"
        ) from exc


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


def _read_profile(directory: _WorkerPath) -> tuple[_WorkerPath, bytes, bytes, dict[str, str]]:
    """Read and verify the selected profile's fixed source, interpreter target, and lock."""
    try:
        script = worker_asset_path(directory, "worker.py")
        source_bytes = read_worker_asset(directory, "worker.py")
        lock_bytes = read_worker_asset(directory, "uv.lock")
        pyproject = tomllib.loads(read_worker_asset(directory, "pyproject.toml").decode("utf-8"))
        python_version = read_worker_asset(directory, ".python-version").decode("utf-8").strip()
    except (
        OSError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        WorkerProfileUnavailableError,
    ) as exc:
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


def _exchange(
    executable: _WorkerPath,
    script: _WorkerPath,
    directory: _WorkerPath,
    request_bytes: bytes,
    *,
    resource_profile: _OperatorResourceProfile,
) -> bytes:
    """Exchange one bounded JSON message with the fixed worker process."""
    env = sanitized_worker_environment()
    env[_RESOURCE_PROFILE_ENV] = resource_profile.to_worker_json()
    try:
        result = run_bounded_process(
            [str(executable), "-I", "-B", str(script)],
            cwd=directory,
            env=env,
            input_bytes=request_bytes,
            timeout_s=_TIMEOUT_S,
            max_stdout_bytes=_MAX_BYTES,
            max_stderr_bytes=_MAX_BYTES,
        )
    except WorkerProcessFailure as exc:
        if exc.reason == "timeout":
            raise WorkerUnavailableError("ruptures worker exceeded its 60-second deadline") from exc
        if exc.reason == "stdout_limit":
            raise WorkerBindingError("ruptures worker response exceeds the 8-MiB limit") from exc
        if exc.reason == "stderr_limit":
            raise WorkerUnavailableError("ruptures worker stderr exceeds the 8-MiB limit") from exc
        raise WorkerUnavailableError("ruptures worker transport failed") from exc
    if result.returncode != 0:
        raise WorkerUnavailableError("ruptures worker exited unsuccessfully")
    return result.stdout


def _validate_response(
    raw: bytes,
    *,
    request_sha256: str,
    expected_versions: dict[str, str],
    signal_size: int,
    min_size: int,
    operation: str,
    breaks: int,
    model: str,
    resource_profile: _OperatorResourceProfile,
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
    fields = {
        "schema",
        "request_sha256",
        "python",
        "versions",
        "breakpoints",
        "resource_profile",
        "active_max_rows",
    }
    if not isinstance(response, dict) or set(response) != fields:
        raise WorkerBindingError("ruptures worker response has unexpected fields")
    if (
        response["schema"] != _RESPONSE_SCHEMA
        or response["request_sha256"] != request_sha256
        or not isinstance(response["request_sha256"], str)
    ):
        raise WorkerBindingError("ruptures worker response request binding mismatch")
    response_profile = response["resource_profile"]
    expected_profile = resource_profile.to_worker_mapping()
    if (
        type(response_profile) is not dict
        or set(response_profile) != set(expected_profile)
        or any(
            type(response_profile[key]) is not type(value)
            for key, value in expected_profile.items()
        )
        or response_profile != expected_profile
    ):
        raise WorkerBindingError(
            "ruptures worker resource profile does not match operator selection"
        )
    if type(response["active_max_rows"]) is not int or response[
        "active_max_rows"
    ] != resource_profile.max_rows_for_model(model):
        raise WorkerBindingError("ruptures worker active row limit does not match the model")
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
    if operation == "binseg" and breaks > len(signal_values) // min_size - 1:
        raise ValueError("Binseg break count exceeds the signal's minimum segment capacity")
    finite_signal: list[float] = []
    signal_repr_bytes = 0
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
        signal_repr_bytes += len(repr(numeric))
    request = {
        "schema": _REQUEST_SCHEMA,
        "operation": operation,
        "signal": finite_signal,
        "model": model,
        "min_size": min_size,
        "penalty": penalty_value,
        "breaks": breaks,
    }
    empty_signal_request = {**request, "signal": []}
    fixed_bytes = len(
        json.dumps(
            empty_signal_request,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    )
    request_size_estimate = fixed_bytes + signal_repr_bytes + max(0, len(finite_signal) - 1)
    if request_size_estimate > _MAX_BYTES:
        raise ValueError("ruptures request exceeds the 8-MiB protocol limit")
    try:
        raw = json.dumps(
            request, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("ruptures request is not finite JSON") from exc
    if len(raw) > _MAX_BYTES:
        raise ValueError("ruptures request exceeds the 8-MiB protocol limit")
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
    operator_profile = _selected_operator_resource_profile()
    max_rows = operator_profile.max_rows_for_model(model)
    invocation_profile = replace(operator_profile.invocation_profile, max_rows=max_rows)
    request = _request_bytes(
        operation=operation,
        signal_values=signal_values,
        model=model,
        min_size=min_size,
        penalty=penalty,
        breaks=breaks,
    )
    observed_capacity = _operator_memory_capacity(operator_profile)
    point_count = len(signal_values)
    max_breakpoints = max(0, point_count // min_size - 1)
    estimated_response_bytes = 1024 + 12 * max_breakpoints
    estimated_peak_bytes = _estimated_peak_bytes(model, point_count, len(request))
    try:
        preflight = preflight_worker_invocation(
            profile=invocation_profile,
            operation=operation,
            request_bytes=len(request),
            response_bytes_estimate=estimated_response_bytes,
            runtime_ms=int(_TIMEOUT_S * 1000),
            rows=point_count,
            columns=1,
            estimated_peak_bytes=estimated_peak_bytes,
            observed_capacity=observed_capacity,
        )
    except WorkerCapacityUnavailableError as exc:
        raise WorkerUnavailableError(
            f"ruptures worker capacity preflight refused: {exc}",
            capacity_decision=exc.decision,
        ) from exc
    request_sha256 = hashlib.sha256(request).hexdigest()
    directory = _worker_directory()
    executable_selection = _configured_interpreter()
    try:
        executable = worker_executable_launch_path(executable_selection)
        executable_identity = _worker_process.worker_executable_identity(
            executable_selection
        ).to_json()
    except WorkerInterpreterUnavailableError as exc:
        raise WorkerUnavailableError("selected ruptures executable profile is unavailable") from exc
    script, source_bytes, lock_bytes, expected_versions = _read_profile(directory)
    try:
        with reserve_worker_invocation(preflight) as reservation_receipt:
            try:
                response_bytes = _exchange(
                    executable,
                    script,
                    directory,
                    request,
                    resource_profile=operator_profile,
                )
            finally:
                try:
                    source_after = read_worker_asset(directory, "worker.py")
                    lock_after = read_worker_asset(directory, "uv.lock")
                except (OSError, WorkerProfileUnavailableError) as exc:
                    raise WorkerBindingError(
                        "ruptures worker source or lock changed during execution"
                    ) from exc
                if source_after != source_bytes or lock_after != lock_bytes:
                    raise WorkerBindingError(
                        "ruptures worker source or lock changed during execution"
                    )
                try:
                    executable_after = _worker_process.select_worker_executable(_EXECUTABLE_PROFILE)
                    executable_identity_after = _worker_process.worker_executable_identity(
                        executable_after
                    ).to_json()
                except WorkerInterpreterUnavailableError as exc:
                    raise WorkerBindingError(
                        "selected ruptures interpreter changed during execution"
                    ) from exc
                if (
                    executable_after.to_json() != executable_selection.to_json()
                    or executable_identity_after != executable_identity
                ):
                    raise WorkerBindingError(
                        "selected ruptures interpreter changed during execution"
                    )
            response = _validate_response(
                response_bytes,
                request_sha256=request_sha256,
                expected_versions=expected_versions,
                signal_size=len(signal_values),
                min_size=min_size,
                operation=operation,
                breaks=breaks,
                model=model,
                resource_profile=operator_profile,
            )
    except _worker_process.WorkerReservationUnavailableError as exc:
        raise WorkerUnavailableError(
            f"ruptures worker memory reservation refused: {exc.reason}"
        ) from exc
    preflight = replace(preflight, executable=executable_selection, reservation=reservation_receipt)
    try:
        verify_worker_invocation_receipt(
            preflight.to_json(),
            profile=invocation_profile,
            operation=operation,
            request_bytes=len(request),
            response_bytes_estimate=estimated_response_bytes,
            runtime_ms=int(_TIMEOUT_S * 1000),
            rows=point_count,
            columns=1,
            estimated_peak_bytes=estimated_peak_bytes,
            observed_capacity=observed_capacity,
            executable_profile=_EXECUTABLE_PROFILE,
            require_reservation=True,
        )
    except (_worker_process.WorkerCapacityInputError, WorkerCapacityUnavailableError) as exc:
        raise WorkerBindingError("ruptures resource preflight failed readback") from exc
    provenance = {
        "backend": "ruptures",
        "profile": PROFILE_ID,
        "operation": operation,
        "request_sha256": request_sha256,
        "interpreter": executable_selection.configured_path,
        "executable_identity": executable_identity,
        "python": response["python"],
        "versions": response["versions"],
        "operator_resource_profile": operator_profile.to_worker_mapping(),
        "active_max_rows": max_rows,
        "worker_source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "worker_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "resource_preflight": preflight.to_json(),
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
