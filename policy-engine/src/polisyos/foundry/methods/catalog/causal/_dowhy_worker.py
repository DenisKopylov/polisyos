"""Launch the selected nonauthoritative DoWhy worker inside a Foundry method job.

The enclosing Scientist job owns scheduling and CAS emission. This bridge resolves
the selected source in the parent, bounds one fixed subprocess, and validates its
reply. The worker is never imported into the Python 3.14 application.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Final

import polisyos.foundry.methods.causal._worker_process as _worker_process
from polisyos.core import artifacts

_MAX_BYTES = 8 * 1024 * 1024
_TIMEOUT_S = 60.0
_REQUEST_SCHEMA = "polisyos.dowhy.request.v1"
_RESPONSE_SCHEMA = "polisyos.dowhy.response.v1"
PROFILE_ID: Final[str] = "dowhy-014"
_READINESS_TIMEOUT_S: Final[float] = 8.0
_READINESS_OUTPUT_MAX_BYTES: Final[int] = 64 * 1024
_READINESS_PROBE_CODE: Final[str] = """
import contextlib
import importlib.metadata
import json
import platform
import sys

with contextlib.redirect_stdout(sys.stderr):
    import dowhy
    import networkx
    import numpy
    import pandas
    from dowhy import gcm
    from dowhy.gcm.ml import create_linear_regressor

print(json.dumps({
    "python": platform.python_version(),
    "platform": sys.platform,
    "versions": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
}, sort_keys=True, separators=(",", ":")))
"""
_WORKER_PROFILE_REQUIRED_ASSETS: Final[frozenset[str]] = frozenset(
    {"worker.py", "protocol.py", "pyproject.toml", "uv.lock", ".python-version", "README.md"}
)
_RESOURCE_PROFILE: Final = _worker_process.WorkerInvocationProfile(
    profile_id=PROFILE_ID,
    profile_version="dowhy-014.resource.v2",
    input_form="materialized_joint_observation_rows",
    partition_strategy="whole_input_only",
    max_request_bytes=_MAX_BYTES,
    max_response_bytes=_MAX_BYTES,
    max_runtime_ms=int(_TIMEOUT_S * 1000),
)
_EXECUTABLE_PROFILE: Final = _worker_process.WorkerExecutableProfile(
    profile_id=PROFILE_ID,
    profile_version="dowhy-014.executable.v1",
    environment_name="POLISYOS_DOWHY_WORKER_PYTHON",
    expected_python_minor="3.12",
)


class WorkerUnavailableError(RuntimeError):
    """Indicate missing profile, source admission or a failed worker transport."""

    def __init__(
        self,
        message: str,
        *,
        capacity_decision: _worker_process.ResolvedLimit | None = None,
    ) -> None:
        self.capacity_decision = capacity_decision
        super().__init__(message)


class WorkerBindingError(ValueError):
    """Indicate that actual source/result content does not match the selected request."""


@dataclass(frozen=True)
class _WorkerContext:
    source_ref: artifacts.ArtifactRef
    source_sha256: str
    source_payload: dict[str, Any]


_CONTEXT: ContextVar[_WorkerContext | None] = ContextVar("dowhy_worker_context", default=None)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _gcm_response_layout_bytes(request: Mapping[str, Any]) -> int:
    """Estimate the compact wire layout when the coarse v2 projection exceeds capacity.

    Each empirical or residual vector contains one finite number per row. The
    longest round-trip binary64 JSON spelling has at most 24 ASCII bytes
    (including sign and exponent). Row IDs are resampled with replacement,
    so charge even the longest escaped ID on every draw. Keep only the empty
    vector headers in memory, independently of the number of refits.
    """
    basis = request["basis"]
    graph = request["graph"]["payload"]
    incoming: dict[str, list[str]] = {name: [] for name in graph["nodes"]}
    for parent, child in graph["edges"]:
        incoming[child].append(parent)
    number = -sys.float_info.max
    mechanisms: dict[str, Any] = {}
    for name, parents in incoming.items():
        if parents:
            mechanisms[name] = {
                "parents": parents,
                "family": "linear_additive_noise",
                "intercept": number,
                "coefficients": dict.fromkeys(parents, number),
                "residual_samples": [],
                "noise_std": number,
            }
        else:
            mechanisms[name] = {"parents": [], "family": "empirical", "observed_samples": []}

    header = {"mechanisms": mechanisms, "fit_function": "dowhy.gcm.fit", "row_ids": []}
    row_id_bytes = max((len(_json_bytes(key)) for key in basis["row_ids"]), default=0)
    # Include a separator for every item, even the last in each vector.
    per_row = row_id_bytes + 1 + len(incoming) * (len(_json_bytes(number)) + 1)
    per_model = len(_json_bytes(header)) + 1 + len(basis["rows"]) * per_row
    models = 1 + len(request["parameters"].get("bootstrap_indices", ()))
    # Keep the v2 allowance for package versions, reply metadata and binding.
    return 64 * 1024 + len(_json_bytes(request["source"])) + models * per_model


def _resource_estimates(
    request: Mapping[str, Any], request_bytes: int
) -> tuple[int, int, int, int]:
    """Estimate the selected operation's response and peak worker memory from bound input."""
    rows = len(request["basis"]["rows"])
    columns = len(request["basis"]["columns"])
    graph_payload_bytes = len(_json_bytes(request["graph"]["payload"]))
    column_name_bytes = len(_json_bytes(request["basis"]["columns"]))
    if request["operation"] == "gcm_fit":
        graph_payload = request["graph"]["payload"]
        node_count = len(graph_payload.get("nodes", ())) if isinstance(graph_payload, dict) else 0
        bootstrap_count = len(request["parameters"].get("bootstrap_indices", ()))
        row_id_bytes = len(_json_bytes(request["basis"]["row_ids"]))
        output_samples = rows * node_count * (bootstrap_count + 1)
        # Fitted arrays retain every sampled value and aligned ID until the bounded
        # response is serialized. This deliberately errs high before launching GCM.
        estimated_response_bytes = (
            64 * 1024
            + 3 * graph_payload_bytes * (bootstrap_count + 1)
            + row_id_bytes * (bootstrap_count + 1)
            + output_samples * 32
        )
        # An already admissible estimate is part of the historical receipt.
        # Only refine refusals, before either launch or persisted readback.
        if (
            estimated_response_bytes > _RESOURCE_PROFILE.max_response_bytes
            and request_bytes <= _RESOURCE_PROFILE.max_request_bytes
        ):
            estimated_response_bytes = _gcm_response_layout_bytes(request)
        estimated_peak_bytes = (
            96 * 1024 * 1024
            + request_bytes * 8
            + rows * columns * 64
            + output_samples * 64
            + rows * bootstrap_count * 32
        )
    else:
        estimated_response_bytes = 64 * 1024 + 4 * graph_payload_bytes + 2 * column_name_bytes
        estimated_peak_bytes = 96 * 1024 * 1024 + request_bytes * 8 + rows * columns * 64
    return estimated_response_bytes, estimated_peak_bytes, rows, columns


def _digest(value: Any) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


@contextmanager
def worker_execution_context(*, store: Any, source_ref: artifacts.ArtifactRef) -> Iterator[None]:
    """Admit one actual typed CAS source around an existing method-job invocation.

    Args:
        store: The enclosing job's already-authorized artifact store.
        source_ref: The selected observational input, never a caller-supplied hash.

    Yields:
        A content-resolved execution context; this function performs no writes.
    """
    from polisyos.core.artifacts import load_core_json_artifact

    ref = artifacts.ArtifactRef.model_validate(source_ref)
    raw = store.get_bytes(ref)
    manifest = store.get_manifest(ref)
    if manifest.kind != ref.kind or manifest.media_type != ref.media_type:
        raise WorkerBindingError("source artifact manifest/ref mismatch")
    payload = load_core_json_artifact(store, ref, raw_payload_bytes=raw)
    if not isinstance(payload, dict):
        raise WorkerBindingError("source artifact must contain a typed input object")
    if "contract_payload" in payload:
        payload = payload["contract_payload"]
    if not isinstance(payload, dict):
        raise WorkerBindingError("source contract payload must be an object")
    token = _CONTEXT.set(_WorkerContext(ref, hashlib.sha256(raw).hexdigest(), payload))
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def _worker_directory() -> _worker_process.WorkerPath:
    """Resolve fixed canonical source assets or their unpacked-wheel projection."""
    try:
        return _worker_process.resolve_worker_directory(
            module_file=str(__file__),
            packaged_directory_name="_dowhy_profile",
            profile_id=PROFILE_ID,
            required_assets=tuple(sorted(_WORKER_PROFILE_REQUIRED_ASSETS)),
            project_marker="pyproject.toml",
        )
    except (_worker_process.WorkerProfileUnavailableError, OSError) as exc:
        raise WorkerUnavailableError(
            "selected DoWhy profile assets unavailable in this installation"
        ) from exc


def worker_available() -> bool:
    """Return whether the configured Linux DoWhy 0.14 profile passes a read-only probe.

    The probe imports the locked backend and verifies the installed distribution inventory.
    It accepts no caller data and does not establish job admission or scientific authority.
    """
    if sys.platform != "linux":
        return False
    try:
        selection = _worker_process.select_worker_executable(_EXECUTABLE_PROFILE)
        executable = _worker_process.worker_executable_launch_path(selection)
        directory = _worker_directory()
        lock_bytes = _worker_process.read_worker_asset(directory, "uv.lock")
        lock = tomllib.loads(lock_bytes.decode("utf-8"))
        available, memory_source = _worker_process.observe_available_worker_memory()
        preflight = _worker_process.preflight_worker_invocation(
            profile=_RESOURCE_PROFILE,
            operation="readiness_probe",
            request_bytes=0,
            response_bytes_estimate=_READINESS_OUTPUT_MAX_BYTES,
            runtime_ms=int(_READINESS_TIMEOUT_S * 1000),
            rows=0,
            columns=0,
            estimated_peak_bytes=96 * 1024 * 1024,
            observed_capacity=(available, memory_source),
        )
        with _worker_process.reserve_worker_invocation(preflight):
            result = _worker_process.run_bounded_process(
                [str(executable), "-I", "-B", "-c", _READINESS_PROBE_CODE],
                cwd=directory,
                env=_worker_process.sanitized_worker_environment(),
                input_bytes=None,
                timeout_s=_READINESS_TIMEOUT_S,
                max_stdout_bytes=_READINESS_OUTPUT_MAX_BYTES,
                max_stderr_bytes=_READINESS_OUTPUT_MAX_BYTES,
            )
        if result.returncode != 0:
            return False
        response = json.loads(
            result.stdout,
            object_pairs_hook=_reject_duplicates,
            parse_constant=lambda value: (_ for _ in ()).throw(WorkerBindingError(value)),
        )
        if not isinstance(response, dict) or set(response) != {"python", "platform", "versions"}:
            return False
        if response["platform"] != "linux":
            return False
        _validate_locked_worker_inventory(response["python"], response["versions"], lock)
        return True
    except Exception:
        return False


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise WorkerBindingError(f"duplicate response field: {key}")
        value[key] = item
    return value


@contextmanager
def _refuse_malformed_binding() -> Iterator[None]:
    """Convert every structural JSON failure at either reader into one typed refusal."""
    try:
        yield
    except WorkerBindingError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
        raise WorkerBindingError(f"malformed worker binding: {exc}") from exc


def _validate_reply(response: Any, request: Mapping[str, Any], lock: Mapping[str, Any]) -> None:
    with _refuse_malformed_binding():
        _validate_reply_fields(response, request, lock)


def _finite_json_number(value: Any) -> bool:
    """Admit finite JSON numbers, never booleans or numeric-looking strings."""
    if type(value) not in {int, float}:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _validate_locked_worker_inventory(
    python_version: Any, versions: Any, lock: Mapping[str, Any]
) -> None:
    """Require the selected Python 3.12/DoWhy 0.14 lock inventory exactly."""
    if not isinstance(python_version, str) or not python_version.startswith("3.12."):
        raise WorkerBindingError("worker Python/DoWhy version mismatch")
    if not isinstance(versions, Mapping) or any(not isinstance(name, str) for name in versions):
        raise WorkerBindingError("worker distribution inventory is malformed")
    if not isinstance(lock.get("package"), list):
        raise WorkerBindingError("selected worker lock has no distribution inventory")
    installed = {name.lower().replace("_", "-"): version for name, version in versions.items()}
    locked = {package["name"]: package["version"] for package in lock["package"]}
    required = set(locked) - {"polisyos-dowhy-worker", "colorama", "tzdata"}
    if installed.get("dowhy") != "0.14":
        raise WorkerBindingError("worker Python/DoWhy version mismatch")
    if any(locked.get(name) != version for name, version in installed.items()):
        raise WorkerBindingError("worker distributions do not match the selected lock")
    if set(installed) != required:
        raise WorkerBindingError("worker installed Linux distribution inventory is incomplete")


def _validate_reply_fields(
    response: Any, request: Mapping[str, Any], lock: Mapping[str, Any]
) -> None:
    fields = {
        "schema",
        "profile",
        "request_id",
        "request_sha256",
        "operation",
        "source",
        "data_sha256",
        "row_sha256",
        "graph_sha256",
        "python",
        "versions",
        "authority",
        "result",
    }
    if not isinstance(response, dict) or set(response) != fields:
        raise WorkerBindingError("unexpected worker response fields")
    bound = {
        "schema": _RESPONSE_SCHEMA,
        "profile": PROFILE_ID,
        "request_id": request["request_id"],
        "request_sha256": request["request_sha256"],
        "operation": request["operation"],
        "source": request["source"],
        "data_sha256": request["basis"]["data_sha256"],
        "row_sha256": request["basis"]["row_sha256"],
        "graph_sha256": request["graph"]["sha256"],
        "authority": "candidate_computation_only",
    }
    if any(response.get(key) != value for key, value in bound.items()):
        raise WorkerBindingError("worker response source/request/content binding mismatch")
    _validate_locked_worker_inventory(response["python"], response["versions"], lock)
    if request["operation"] != "linear_ate":
        return  # GCM owner validates the fitted mechanism schema and its consumer.
    result = response["result"]
    expected = {
        "point",
        "interval",
        "inference_status",
        "standard_error",
        "effective_confidence_level",
        "identified_estimand",
        "adjustment_set",
        "estimand_type",
        "method_name",
        "control_value",
        "treatment_value",
        "target_units",
        "estimator_class",
    }
    if not isinstance(result, dict) or set(result) != expected:
        raise WorkerBindingError("unexpected ATE result fields")
    p = request["parameters"]
    for key in ("estimand_type", "method_name", "control_value", "treatment_value", "target_units"):
        if result[key] != p[key]:
            raise WorkerBindingError(f"worker effective {key} mismatch")
    if sorted(result["adjustment_set"]) != sorted(p["adjustment_set"]):
        raise WorkerBindingError("worker adjustment binding mismatch")
    if (
        not _finite_json_number(result["point"])
        or any(not _finite_json_number(result[key]) for key in ("control_value", "treatment_value"))
        or (
            result["standard_error"] is not None
            and (not _finite_json_number(result["standard_error"]) or result["standard_error"] < 0)
        )
    ):
        raise WorkerBindingError("nonfinite scalar estimate/error")
    if (
        result["estimator_class"]
        != "dowhy.causal_estimators.linear_regression_estimator.LinearRegressionEstimator"
    ):
        raise WorkerBindingError("unexpected actual estimator class")
    ci = result["interval"]
    if ci is None:
        if (
            result["inference_status"] != "point_only"
            or result["effective_confidence_level"] is not None
        ):
            raise WorkerBindingError("point-only result must not assert an interval/level")
    else:
        if (
            not isinstance(ci, list)
            or len(ci) != 2
            or not all(_finite_json_number(value) for value in ci)
            or not ci[0] <= result["point"] <= ci[1]
            or not _finite_json_number(result["effective_confidence_level"])
            or result["effective_confidence_level"] != 0.95
            or result["inference_status"] != "confidence_interval"
        ):
            raise WorkerBindingError("unsupported confidence interval/level")


def _bound_request(
    *, operation: str, state: Any, payload: Mapping[str, Any], seed: int
) -> dict[str, Any]:
    context = _CONTEXT.get()
    if context is None:
        raise WorkerUnavailableError("DoWhy worker requires a source-resolved method-job context")
    try:
        source_state = type(state).model_validate(context.source_payload)
    except (TypeError, ValueError) as exc:
        raise WorkerBindingError(
            "resolved source does not satisfy the selected input contract"
        ) from exc
    if _digest(source_state.model_dump(mode="json")) != _digest(state.model_dump(mode="json")):
        raise WorkerBindingError("actual method input differs from the resolved source rows/graph")
    columns = list(state.column_names)
    parameters = dict(payload)
    if operation == "linear_ate":
        graph = {"representation": "dot", "payload": state.graph_dot}
        if not isinstance(state.graph_dot, str) or not state.graph_dot.strip():
            raise WorkerBindingError("selected DoWhy profile requires an explicit bound DOT graph")
        if (
            state.treatment == state.outcome
            or parameters.get("treatment", state.treatment) != state.treatment
            or parameters.get("outcome", state.outcome) != state.outcome
        ):
            raise WorkerBindingError("selected contrast differs from the bound treatment/outcome")
        # This profile estimates a 0-to-1 contrast. Keep the shared graph type
        # general and reject unsupported data before materializing worker rows.
        seen_control = seen_treated = False
        for value in state.data[:, columns.index(state.treatment)]:
            if value == 0:
                seen_control = True
            elif value == 1:
                seen_treated = True
            else:
                raise WorkerBindingError("both binary treatment arms required (0 and 1 only)")
        if not (seen_control and seen_treated):
            raise WorkerBindingError("both binary treatment arms required (0 and 1 only)")
    elif operation == "gcm_fit":
        graph = {"representation": "dag", "payload": parameters.pop("graph")}
    else:
        raise WorkerBindingError("unsupported worker operation")
    graph["sha256"] = _digest(graph["payload"])
    matrix = state.data.tolist()
    rows = [f"{context.source_ref.artifact_id}:{i}" for i in range(len(matrix))]
    request = {
        "schema": _REQUEST_SCHEMA,
        "profile": PROFILE_ID,
        "operation": operation,
        "source": {
            "artifact_ref": context.source_ref.model_dump(mode="json"),
            "content_sha256": context.source_sha256,
        },
        "basis": {
            "columns": columns,
            "rows": matrix,
            "row_ids": rows,
            "data_sha256": _digest({"columns": columns, "rows": matrix}),
            "row_sha256": _digest(rows),
        },
        "graph": graph,
        "parameters": parameters,
        "seed": seed,
    }
    request["request_id"] = _digest(request)
    request["request_sha256"] = _digest(request)
    return request


def run_worker(
    *, operation: str, state: Any, payload: Mapping[str, Any], seed: int
) -> dict[str, Any]:
    """Execute one selected worker operation on source-resolved aligned input rows.

    Args:
        operation: The finite linear_ate or gcm_fit protocol operation.
        state: The parent-validated GraphCausalData or SCMFitData.
        payload: Operation-specific parameters and, for GCM, projected DAG nodes/edges.
        seed: The enclosing method job's deterministic seed.

    Returns:
        Validated candidate response with parent-observed code, lock and interpreter identity.
    """
    request = _bound_request(operation=operation, state=state, payload=payload, seed=seed)
    raw = _json_bytes(request)
    estimated_response_bytes, estimated_peak_bytes, rows, columns = _resource_estimates(
        request, len(raw)
    )
    available, memory_source = _worker_process.observe_available_worker_memory()
    try:
        preflight = _worker_process.preflight_worker_invocation(
            profile=_RESOURCE_PROFILE,
            operation=operation,
            request_bytes=len(raw),
            response_bytes_estimate=estimated_response_bytes,
            runtime_ms=int(_TIMEOUT_S * 1000),
            rows=rows,
            columns=columns,
            estimated_peak_bytes=estimated_peak_bytes,
            observed_capacity=(available, memory_source),
        )
    except _worker_process.WorkerCapacityUnavailableError as exc:
        raise WorkerUnavailableError(
            f"DoWhy worker capacity preflight refused: {exc}",
            capacity_decision=exc.decision,
        ) from exc
    try:
        executable_selection = _worker_process.select_worker_executable(_EXECUTABLE_PROFILE)
        executable = _worker_process.worker_executable_launch_path(executable_selection)
        executable_identity = _worker_process.worker_executable_identity(
            executable_selection
        ).to_json()
    except _worker_process.WorkerInterpreterUnavailableError as exc:
        raise WorkerUnavailableError("configured DoWhy executable profile is unavailable") from exc
    directory = _worker_directory()
    try:
        script = _worker_process.worker_asset_path(directory, "worker.py")
        script_bytes = _worker_process.read_worker_asset(directory, "worker.py")
        protocol_bytes = _worker_process.read_worker_asset(directory, "protocol.py")
        lock_bytes = _worker_process.read_worker_asset(directory, "uv.lock")
    except (_worker_process.WorkerProfileUnavailableError, OSError) as exc:
        raise WorkerUnavailableError("selected DoWhy profile assets unavailable") from exc
    lock = tomllib.loads(lock_bytes.decode("utf-8"))
    code_hash = hashlib.sha256(script_bytes + protocol_bytes).hexdigest()
    try:
        with _worker_process.reserve_worker_invocation(preflight) as reservation_receipt:
            result = _worker_process.run_bounded_process(
                [str(executable), "-I", str(script)],
                cwd=directory,
                env=_worker_process.sanitized_worker_environment(),
                input_bytes=raw,
                timeout_s=_TIMEOUT_S,
                max_stdout_bytes=_MAX_BYTES,
                max_stderr_bytes=_MAX_BYTES,
            )
    except _worker_process.WorkerReservationUnavailableError as exc:
        raise WorkerUnavailableError(
            f"DoWhy worker memory reservation refused: {exc.reason}"
        ) from exc
    except _worker_process.WorkerProcessFailure as exc:
        if exc.reason == "timeout":
            raise WorkerUnavailableError("DoWhy worker exceeded selected profile deadline") from exc
        if exc.reason == "stdout_limit":
            raise WorkerBindingError(
                "DoWhy worker response exceeds selected profile byte limit"
            ) from exc
        if exc.reason == "stderr_limit":
            raise WorkerUnavailableError(
                "DoWhy worker diagnostics exceed selected profile byte limit"
            ) from exc
        if exc.reason == "launch":
            detail = exc.__cause__ or exc
            raise WorkerUnavailableError(f"DoWhy worker launch unavailable: {detail}") from exc
        raise WorkerUnavailableError("DoWhy worker transport unavailable") from exc
    if result.returncode:
        raise WorkerUnavailableError(
            f"DoWhy worker rejected/failed request: {result.stderr.decode()[-4000:]}"
        )
    try:
        current_selection = _worker_process.select_worker_executable(_EXECUTABLE_PROFILE)
        current_identity = _worker_process.worker_executable_identity(current_selection).to_json()
    except _worker_process.WorkerInterpreterUnavailableError as exc:
        raise WorkerBindingError("selected DoWhy interpreter changed during invocation") from exc
    if (
        current_selection.to_json() != executable_selection.to_json()
        or current_identity != executable_identity
    ):
        raise WorkerBindingError("selected DoWhy interpreter changed during invocation")
    stdout = result.stdout
    try:
        response = json.loads(
            stdout,
            object_pairs_hook=_reject_duplicates,
            parse_constant=lambda x: (_ for _ in ()).throw(WorkerBindingError(x)),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerBindingError("malformed DoWhy worker JSON response") from exc
    _validate_reply(response, request, lock)
    preflight = replace(preflight, executable=executable_selection, reservation=reservation_receipt)
    try:
        _worker_process.verify_worker_invocation_receipt(
            preflight.to_json(),
            profile=_RESOURCE_PROFILE,
            operation=operation,
            request_bytes=len(raw),
            response_bytes_estimate=estimated_response_bytes,
            runtime_ms=int(_TIMEOUT_S * 1000),
            rows=rows,
            columns=columns,
            estimated_peak_bytes=estimated_peak_bytes,
            observed_capacity=(available, memory_source),
            executable_profile=_EXECUTABLE_PROFILE,
            require_reservation=True,
        )
    except (
        _worker_process.WorkerCapacityInputError,
        _worker_process.WorkerCapacityUnavailableError,
    ) as exc:
        raise WorkerBindingError("DoWhy resource preflight failed readback") from exc
    return {
        **response,
        "parent_observed": {
            "worker_code_sha256": code_hash,
            "worker_lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
            "interpreter": str(executable),
            "executable_identity": executable_identity,
            "timeout_s": _TIMEOUT_S,
            "max_message_bytes": _MAX_BYTES,
            "resource_preflight": preflight.to_json(),
            "request_binding": {"seed": seed, "payload": dict(payload)},
        },
    }


def validate_persisted_worker_response(
    *, response: Mapping[str, Any], state: Any, store: Any, source_ref: artifacts.ArtifactRef
) -> None:
    """Revalidate a persisted candidate against actual reopened source content.

    Args:
        response: The persisted worker response and parent-observed binding.
        state: The typed input reconstructed by the consumer from actual source bytes.
        store: The consumer's authorized CAS.
        source_ref: The selected actual source reference.

    This verifies candidate provenance and supported numerical shape, never causal
    assumptions, verifier authority or permission to publish. It launches no worker.
    """
    with _refuse_malformed_binding():
        _validate_persisted_binding(
            response=response, state=state, store=store, source_ref=source_ref
        )


def _validate_persisted_binding(
    *, response: Mapping[str, Any], state: Any, store: Any, source_ref: artifacts.ArtifactRef
) -> None:
    observed = response["parent_observed"]
    binding = observed["request_binding"]
    with worker_execution_context(store=store, source_ref=source_ref):
        request = _bound_request(
            operation=response["operation"],
            state=state,
            payload=binding["payload"],
            seed=binding["seed"],
        )
    resource_receipt = observed.get("resource_preflight")
    if not isinstance(resource_receipt, Mapping):
        raise WorkerBindingError("persisted worker resource preflight is missing")
    available_bytes = resource_receipt.get("available_bytes")
    memory_source = resource_receipt.get("memory_source")
    if type(available_bytes) is not int or not isinstance(memory_source, str):
        raise WorkerBindingError("persisted worker memory observation is malformed")
    executable_receipt = resource_receipt.get("executable_profile")
    if not isinstance(executable_receipt, Mapping):
        raise WorkerBindingError("persisted worker executable selection is inconsistent")
    try:
        current_executable = _worker_process.select_worker_executable(_EXECUTABLE_PROFILE)
        _worker_process.worker_executable_launch_path(current_executable)
        executable_identity = _worker_process.worker_executable_identity(
            current_executable
        ).to_json()
    except _worker_process.WorkerInterpreterUnavailableError as exc:
        raise WorkerBindingError(
            "persisted worker executable selection is no longer available"
        ) from exc
    if (
        dict(executable_receipt) != current_executable.to_json()
        or observed.get("interpreter") != current_executable.configured_path
        or observed.get("executable_identity") != executable_identity
    ):
        raise WorkerBindingError("persisted worker executable selection is inconsistent")
    raw = _json_bytes(request)
    response_bytes, peak_bytes, rows, columns = _resource_estimates(request, len(raw))
    try:
        _worker_process.verify_worker_invocation_receipt(
            resource_receipt,
            profile=_RESOURCE_PROFILE,
            operation=request["operation"],
            request_bytes=len(raw),
            response_bytes_estimate=response_bytes,
            runtime_ms=int(_TIMEOUT_S * 1000),
            rows=rows,
            columns=columns,
            estimated_peak_bytes=peak_bytes,
            # This archived value was parent-observed before launch; worker code cannot set it.
            # It is replayable evidence of that preflight, not an external memory attestation.
            observed_capacity=(available_bytes, memory_source),
            executable_profile=_EXECUTABLE_PROFILE,
            require_reservation=True,
        )
    except (
        _worker_process.WorkerCapacityUnavailableError,
        ValueError,
        TypeError,
    ) as exc:
        raise WorkerBindingError("persisted worker resource preflight failed readback") from exc
    directory = _worker_directory()
    try:
        lock_bytes = _worker_process.read_worker_asset(directory, "uv.lock")
        code_bytes = _worker_process.read_worker_asset(
            directory, "worker.py"
        ) + _worker_process.read_worker_asset(directory, "protocol.py")
    except (_worker_process.WorkerProfileUnavailableError, OSError) as exc:
        raise WorkerBindingError("selected DoWhy profile assets unavailable") from exc
    if (
        observed["worker_lock_sha256"] != hashlib.sha256(lock_bytes).hexdigest()
        or observed["worker_code_sha256"] != hashlib.sha256(code_bytes).hexdigest()
    ):
        raise WorkerBindingError("persisted worker source/lock identity mismatch")
    _validate_reply(
        {key: value for key, value in response.items() if key != "parent_observed"},
        request,
        tomllib.loads(lock_bytes.decode()),
    )
