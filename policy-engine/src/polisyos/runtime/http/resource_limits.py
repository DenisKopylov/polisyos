"""Runtime operational ceilings. Authority decisions stay with their owners."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.contracts import (
    ARTIFACT_PREVIEW_MAX_BYTES,
    CONSTRAINT_STORE_CAPACITY_DEFAULT,
    CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER,
    CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
    DEFAULT_ITERATION_RESUME_PAGE_SIZE,
    JSON_SAFE_INTEGER_MAX,
    MAX_NL_ITERATIONS,
    MAX_PARALLEL_MODELS,
    NL_RESOURCE_EDITION_APPROVED_V2,
    NL_RESOURCE_EDITION_V1,
    IterationResumeReadProfile,
    ResolvedLimit,
    resolve_constraint_store_capacity,
    resolve_limit,
    verify_constraint_store_capacity,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import CoreJsonReadLimits

_BODY_SETTING = "POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES"
_NL_EDITION_SETTING = "POLISYOS_RUNTIME_NL_LIMIT_EDITION"
_NL_APPROVED_ITERATIONS_SETTING = "POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS"
_NL_APPROVED_PARALLEL_SETTING = "POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS"
_NL_RESUME_HISTORY_WINDOW_SETTING = "POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW"
_NL_RESUME_PAGE_SIZE_SETTING = "POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE"
_CONSTRAINT_STORE_CAPACITY_SETTING = "POLISYOS_RUNTIME_CONSTRAINT_STORE_MAX_RECORDS"


class NLResourceEdition(BaseModel):
    """Finite, explicitly selected runtime ceilings for NL request work."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_version: Literal[
        NL_RESOURCE_EDITION_V1,
        NL_RESOURCE_EDITION_APPROVED_V2,
    ]
    max_iterations: int = Field(ge=1, le=JSON_SAFE_INTEGER_MAX)
    max_parallel_models: int = Field(ge=1, le=JSON_SAFE_INTEGER_MAX)


def _required_nl_approval(setting: str) -> int:
    """Read one finite expanded ceiling that the deployment explicitly approved."""
    raw = os.environ.get(setting)
    if raw is None:
        raise ValueError(f"{setting} is required by the approved NL resource edition")
    try:
        amount = int(raw)
    except ValueError as exc:
        raise ValueError(f"{setting} must be an integer") from exc
    if not 1 <= amount <= JSON_SAFE_INTEGER_MAX:
        raise ValueError(f"{setting} must be a positive JSON-safe integer")
    return amount


def nl_resource_edition() -> NLResourceEdition:
    """Resolve the selected NL edition without defaulting expanded capacity.

    The legacy edition remains active unless deployment explicitly selects the
    approved edition and supplies both finite ceiling values. Existing NL limit
    variables remain narrower operating settings and cannot enable expansion.
    """
    edition = os.environ.get(_NL_EDITION_SETTING, NL_RESOURCE_EDITION_V1)
    approved_settings_present = any(
        setting in os.environ
        for setting in (_NL_APPROVED_ITERATIONS_SETTING, _NL_APPROVED_PARALLEL_SETTING)
    )
    if edition == NL_RESOURCE_EDITION_V1:
        if approved_settings_present:
            raise ValueError("nl_expanded_ceilings_require_explicit_edition")
        return NLResourceEdition(
            profile_version=NL_RESOURCE_EDITION_V1,
            max_iterations=MAX_NL_ITERATIONS,
            max_parallel_models=MAX_PARALLEL_MODELS,
        )
    if edition != NL_RESOURCE_EDITION_APPROVED_V2:
        raise ValueError("nl_resource_edition_unknown")
    return NLResourceEdition(
        profile_version=NL_RESOURCE_EDITION_APPROVED_V2,
        max_iterations=_required_nl_approval(_NL_APPROVED_ITERATIONS_SETTING),
        max_parallel_models=_required_nl_approval(_NL_APPROVED_PARALLEL_SETTING),
    )


def require_nl_request_within_edition(
    max_iterations: int, max_parallel_models: int
) -> NLResourceEdition:
    """Reject an over-edition request before creating or dispatching its run.

    The older per-deployment limit settings can still lower the selected
    edition; they do not affect this request-shape check and retain their
    existing narrowing behavior in ``nl_execution_profile``.
    """
    for name, value in (
        ("max_iterations", max_iterations),
        ("max_parallel_models", max_parallel_models),
    ):
        if type(value) is not int or not 1 <= value <= JSON_SAFE_INTEGER_MAX:
            raise ValueError(f"nl_request_{name}_invalid")
    edition = nl_resource_edition()
    if max_iterations > edition.max_iterations or max_parallel_models > edition.max_parallel_models:
        raise ValueError("nl_request_exceeds_selected_resource_edition")
    return edition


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


def constraint_store_capacity_profile() -> ResolvedLimit:
    """Resolve the server-owned constraint snapshot ceiling at startup.

    The deployment setting controls the maximum population the runtime is
    configured to admit. Requests cannot provide or enlarge this ceiling.
    """
    maximum = _configured(_CONSTRAINT_STORE_CAPACITY_SETTING, CONSTRAINT_STORE_CAPACITY_DEFAULT)
    if maximum > JSON_SAFE_INTEGER_MAX:
        raise ValueError("constraint_store_capacity_not_json_safe")
    return resolve_constraint_store_capacity(
        constraints={CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER: maximum},
        profile_version=CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
    )


def verify_runtime_constraint_store_capacity_profile(profile: ResolvedLimit) -> ResolvedLimit:
    """Verify an injected server profile against the live deployment owner.

    A profile is not self-authorizing: its recorded constraints and version are
    reconciled with the runtime setting selected at the deployment boundary.
    """
    if type(profile) is not ResolvedLimit:
        raise TypeError("runtime_constraint_store_capacity_profile_must_be_resolved_limit")
    if profile.effective is None or profile.effective < 1:
        raise ValueError("runtime_constraint_store_capacity_not_established")

    expected = constraint_store_capacity_profile()
    try:
        verified = verify_constraint_store_capacity(
            profile,
            constraints=dict(expected.constraints),
            requested=expected.requested,
            profile_version=expected.profile_version,
        )
    except ValueError as exc:
        raise ValueError("runtime_constraint_store_capacity_profile_invalid") from exc
    if verified != expected:
        raise ValueError("runtime_constraint_store_capacity_profile_invalid")
    return verified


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
    """Resolve request work under one selected finite edition and its narrowing settings."""
    edition = nl_resource_edition()
    iteration_deployment = _configured("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", edition.max_iterations)
    parallel_deployment = _configured(
        "POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS", edition.max_parallel_models
    )
    if (
        edition.profile_version != NL_RESOURCE_EDITION_V1
        and max(iteration_deployment, parallel_deployment) > JSON_SAFE_INTEGER_MAX
    ):
        raise ValueError("nl_deployment_limit_not_json_safe")
    if edition.profile_version == NL_RESOURCE_EDITION_V1:
        # Preserve the original v1 profile bytes and constraint names so saved
        # iteration states continue to reconcile under legacy deployments.
        legacy_profiles = (
            resolve_limit(
                operation="nl.iterations",
                unit="iterations",
                constraints={
                    "protocol": MAX_NL_ITERATIONS,
                    "deployment": iteration_deployment,
                },
                requested=max_iterations,
                profile_version="v1",
            ),
            resolve_limit(
                operation="nl.parallel",
                unit="models",
                constraints={
                    "protocol": MAX_PARALLEL_MODELS,
                    "deployment": parallel_deployment,
                },
                requested=max_parallel_models,
                profile_version="v1",
            ),
        )
        if any(profile.effective is None or not profile.effective for profile in legacy_profiles):
            raise ValueError("operation has no capacity")
        return legacy_profiles
    return (
        resolve_limit(
            operation="nl.iterations",
            unit="iterations",
            constraints={
                "edition": edition.max_iterations,
                "deployment": iteration_deployment,
            },
            requested=max_iterations,
            profile_version=edition.profile_version,
        ),
        resolve_limit(
            operation="nl.parallel",
            unit="models",
            constraints={
                "edition": edition.max_parallel_models,
                "deployment": parallel_deployment,
            },
            requested=max_parallel_models,
            profile_version=edition.profile_version,
        ),
    )


def nl_execution_limits(max_iterations: int, max_parallel_models: int) -> tuple[int, int]:
    """Expose the same selected capacity as the execution path."""
    iterations, parallel = nl_execution_profile(max_iterations, max_parallel_models)
    if iterations.effective is None or parallel.effective is None:
        raise ValueError("unknown NL capacity")
    return iterations.effective, parallel.effective


def nl_resume_audit_read_profile() -> IterationResumeReadProfile:
    """Resolve the separately configured local audit-read window and page size."""
    history_window_size = _configured(_NL_RESUME_HISTORY_WINDOW_SETTING, 2)
    page_size = _configured(_NL_RESUME_PAGE_SIZE_SETTING, DEFAULT_ITERATION_RESUME_PAGE_SIZE)
    return IterationResumeReadProfile(
        history_window_size=history_window_size,
        page_size=page_size,
    )


def runtime_constraints() -> dict[str, int | str]:
    """Describe the selected edition and current limits without hidden expansion."""
    edition = nl_resource_edition()
    iteration_profile, parallel_profile = nl_execution_profile(
        edition.max_iterations,
        edition.max_parallel_models,
    )
    if iteration_profile.effective is None or parallel_profile.effective is None:
        raise ValueError("unknown NL capacity")
    return {
        "nl_resource_edition": edition.profile_version,
        "max_parallel_models": parallel_profile.effective,
        "max_nl_iterations": iteration_profile.effective,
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


def artifact_profile_census_limits() -> tuple[int, int, int]:
    """Bound individual manifests, cumulative metadata and scanned names."""
    return (
        _configured("POLISYOS_RUNTIME_ARTIFACT_CENSUS_MANIFEST_BYTES", 1024 * 1024),
        _configured("POLISYOS_RUNTIME_ARTIFACT_CENSUS_TOTAL_BYTES", 16 * 1024 * 1024),
        _configured("POLISYOS_RUNTIME_ARTIFACT_CENSUS_MAX_ENTRIES", 100_000),
    )


def artifact_handoff_timeout_seconds() -> float:
    """Limit one authorized local transport handoff, independently of bytes."""
    return float(_configured("POLISYOS_RUNTIME_ARTIFACT_HANDOFF_TIMEOUT_SECONDS", 15))


def decision_grade_read_limits() -> CoreJsonReadLimits:
    """Resolve one bounded complete decision-export read from runtime capacity."""
    from polisyos.core.artifacts import CoreJsonReadLimits

    max_depth, max_elements = raw_json_structure_limits()
    max_manifest_bytes, _max_total, _max_entries = artifact_profile_census_limits()
    return CoreJsonReadLimits(
        max_bytes=raw_semantic_limit(),
        max_depth=max_depth,
        max_elements=max_elements,
        max_manifest_bytes=max_manifest_bytes,
    )
