"""Runtime operational ceilings. Authority decisions stay with their owners."""

from __future__ import annotations

import os

from polisyos.core.contracts import (
    ARTIFACT_PREVIEW_MAX_BYTES,
    MAX_NL_ITERATIONS,
    MAX_PARALLEL_MODELS,
    ResolvedLimit,
    resolve_limit,
)

_BODY_SETTING = "POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES"


def _configured(setting: str, default: int) -> int:
    raw = os.environ.get(setting)
    try:
        amount = default if raw is None else int(raw)
    except ValueError as exc:
        raise ValueError(f"{setting} must be an integer") from exc
    if amount <= 0:
        raise ValueError(f"{setting} must be positive")
    return amount


def authorization_body_limit(configured: int | None = None) -> int:
    """Read the process setting once or use a ceiling bound by the middleware."""
    if configured is not None:
        if type(configured) is not int or configured <= 0:
            raise ValueError("max_body_bytes must be positive")
        return configured
    return _configured(_BODY_SETTING, 1024 * 1024)


def mutation_response_limits() -> tuple[int, int]:
    """Return separate wire and decoded byte ceilings for mutation replay."""
    return (
        _configured("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", 8 * 1024 * 1024),
        _configured("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", 32 * 1024 * 1024),
    )


def _bound(
    operation: str, unit: str, maximum: int, setting: str, requested: int | None = None
) -> ResolvedLimit:
    decision = resolve_limit(
        operation=operation,
        unit=unit,
        constraints={"protocol": maximum, "deployment": _configured(setting, maximum)},
        requested=requested,
    )
    if not decision.effective:
        raise ValueError("operation has no capacity")
    return decision


def preview_limit(requested: int | None = None) -> int:
    """Cap preview independently of full object readers."""
    bound = _bound(
        "artifact.preview",
        "bytes",
        ARTIFACT_PREVIEW_MAX_BYTES,
        "POLISYOS_RUNTIME_PREVIEW_MAX_BYTES",
        requested,
    )
    maximum = bound.effective
    if maximum is None or maximum < 1024:
        raise ValueError("preview capacity below protocol minimum")
    return maximum


def nl_execution_profile(
    max_iterations: int, max_parallel_models: int
) -> tuple[ResolvedLimit, ResolvedLimit]:
    """Resolve permitted work and concurrency on the same path as capabilities."""
    return (
        _bound(
            "nl.iterations",
            "iterations",
            MAX_NL_ITERATIONS,
            "POLISYOS_RUNTIME_NL_MAX_ITERATIONS",
            max_iterations,
        ),
        _bound(
            "nl.parallel",
            "models",
            MAX_PARALLEL_MODELS,
            "POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS",
            max_parallel_models,
        ),
    )


def nl_execution_limits(max_iterations: int, max_parallel_models: int) -> tuple[int, int]:
    """Expose the same selected capacity as the execution path."""
    iterations, parallel = nl_execution_profile(max_iterations, max_parallel_models)
    if iterations.effective is None or parallel.effective is None:
        raise ValueError("unknown NL capacity")
    return iterations.effective, parallel.effective


def runtime_constraints() -> dict[str, int]:
    """Describe currently applicable limits without widening the wire contract."""
    iterations, parallel = nl_execution_limits(MAX_NL_ITERATIONS, MAX_PARALLEL_MODELS)
    return {
        "max_parallel_models": parallel,
        "max_nl_iterations": iterations,
        "artifact_preview_max_bytes": preview_limit(),
    }


def mutation_json_limits() -> tuple[int, int]:
    """Return the depth and lexical-node ceilings for one captured response."""
    return (
        _configured("POLISYOS_RUNTIME_MUTATION_JSON_MAX_DEPTH", 128),
        _configured("POLISYOS_RUNTIME_MUTATION_JSON_MAX_ELEMENTS", 1_000_000),
    )


def mutation_record_limit() -> int:
    """Return the separately configured bound for one durable replay record."""
    return _configured("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", 64 * 1024 * 1024)


def mutation_record_reservation() -> int:
    """Return the default physical reservation for one mutation receipt."""
    return _configured("POLISYOS_RUNTIME_MUTATION_RESERVATION_BYTES", 1024 * 1024)


def mutation_minimum_free_bytes() -> int:
    """Return deployment-specific disk space that must remain unallocated."""
    setting = "POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES"
    try:
        value = int(os.environ.get(setting, "0"))
    except ValueError as exc:
        raise ValueError(f"{setting} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{setting} must be non-negative")
    return value


def raw_semantic_limit() -> int:
    """Bound raw bytes requiring whole-object semantic surface admission.

    The deployment can adjust this separately from preview and transport
    staging. A larger value does not authorize bypassing semantic checks.
    """
    return _configured("POLISYOS_RUNTIME_RAW_ADMISSION_BYTES", 16 * 1024 * 1024)


def protected_staging_limit() -> int:
    """Bound encoded bytes withheld for one protected response before release."""
    return _configured("POLISYOS_RUNTIME_PROTECTED_STAGING_BYTES", 16 * 1024 * 1024)


def raw_json_structure_limits() -> tuple[int, int]:
    """Bound JSON depth and lexical elements before raw semantic admission."""
    return (
        _configured("POLISYOS_RUNTIME_RAW_JSON_MAX_DEPTH", 128),
        _configured("POLISYOS_RUNTIME_RAW_JSON_MAX_ELEMENTS", 100_000),
    )
