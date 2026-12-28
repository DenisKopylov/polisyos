"""Resolve one unit of operational capacity without granting authority."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator


class ModelStateResourceLimits(BaseModel):
    """Operator-selected ceilings for registered model-state admission and replay.

    The values are resource budgets, not policy authority. Defaults preserve the
    existing bounded snapshot posture while allowing an operator to choose larger
    limits explicitly for a selected run.
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always", strict=True
    )

    schema_version: Literal["policyos.foundry.model-state-resource-limits.v1"] = (
        "policyos.foundry.model-state-resource-limits.v1"
    )
    max_manifest_bytes: int = 64 * 1024
    max_snapshot_payload_bytes: int = 256 * 1024
    max_snapshot_json_nodes: int = 16_384
    max_layout_payload_bytes: int = 512 * 1024
    max_layout_json_nodes: int = 16_384
    max_layout_slots: int = 512
    max_seed_payload_bytes: int = 64 * 1024 * 1024
    max_seed_json_nodes: int = 16_384
    max_seed_slots: int = 512
    max_blob_bytes: int = 64 * 1024 * 1024
    max_expanded_bytes: int = 256 * 1024 * 1024
    max_archive_entries: int = 4_096
    max_array_elements: int = 32_000_000

    @model_validator(mode="after")
    def _validate_limits(self) -> ModelStateResourceLimits:
        """Require usable positive limits without a baked-in growth ceiling."""
        for name in (
            "max_manifest_bytes",
            "max_snapshot_payload_bytes",
            "max_snapshot_json_nodes",
            "max_layout_payload_bytes",
            "max_layout_json_nodes",
            "max_layout_slots",
            "max_seed_payload_bytes",
            "max_seed_json_nodes",
            "max_seed_slots",
            "max_blob_bytes",
            "max_expanded_bytes",
            "max_archive_entries",
            "max_array_elements",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"model_state_resource_limit_must_be_positive:{name}")
        return self


DEFAULT_MODEL_STATE_RESOURCE_LIMITS = ModelStateResourceLimits()


def resolve_model_state_resource_limits(
    value: object | None = None,
) -> ModelStateResourceLimits:
    """Revalidate an operator profile, including unchecked Pydantic copies."""

    candidate = DEFAULT_MODEL_STATE_RESOURCE_LIMITS if value is None else value
    if type(candidate) is not ModelStateResourceLimits:
        raise ValueError("model_state_resource_limits_type_invalid")
    try:
        return ModelStateResourceLimits.model_validate(candidate.model_dump(mode="python"))
    except Exception as exc:
        raise ValueError("model_state_resource_limits_invalid") from exc


def _amount(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("capacity must be a non-negative integer")
    return value


def _decision(
    constraints: tuple[tuple[str, int | None], ...], requested: int | None
) -> tuple[int | None, tuple[str, ...], Literal["unknown", "exhausted", "bounded"]]:
    values = dict(constraints)
    if not values or len(values) != len(constraints) or "request" in values:
        raise ValueError("missing, duplicate or reserved resource owner")
    missing: list[str] = []
    for owner, amount in constraints:
        if amount is None:
            missing.append(owner)
        else:
            _amount(amount)
    if requested is not None:
        values["request"] = _amount(requested)
    if missing:
        return None, tuple(sorted(missing)), "unknown"
    minimum = min(amount for amount in values.values() if amount is not None)
    owners = tuple(sorted(key for key, amount in values.items() if amount == minimum))
    return minimum, owners, "exhausted" if minimum == 0 else "bounded"


class ResolvedLimit(BaseModel):
    """Replayable decision for a single dimension of an operation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["policyos.resource.limit.v1"] = "policyos.resource.limit.v1"
    operation: str
    # Unit identity belongs to the operation owner. Historical units stay readable.
    unit: str
    profile_version: str
    constraints: tuple[tuple[str, int | None], ...]
    requested: int | None
    effective: int | None
    limiting_sources: tuple[str, ...]
    reason: Literal["unknown", "exhausted", "bounded"]

    @model_validator(mode="after")
    def _check_decision(self) -> Self:
        for name in (
            self.operation,
            self.unit,
            self.profile_version,
            *(k for k, _ in self.constraints),
        ):
            if not name or name != name.strip():
                raise ValueError("invalid resource identifier")
        if self.constraints != tuple(sorted(self.constraints, key=lambda item: item[0])):
            raise ValueError("noncanonical constraint ordering")
        if _decision(self.constraints, self.requested) != (
            self.effective,
            self.limiting_sources,
            self.reason,
        ):
            raise ValueError("capacity decision does not match inputs")
        return self


def resolve_limit(
    *,
    operation: str,
    unit: str,
    constraints: Mapping[str, int | None],
    requested: int | None = None,
    profile_version: str = "v1",
) -> ResolvedLimit:
    """Intersect trusted same-unit ceilings. A request can only narrow them."""
    values = tuple(sorted(constraints.items()))
    amount, owners, reason = _decision(values, requested)
    return ResolvedLimit(
        operation=operation,
        unit=unit,
        profile_version=profile_version,
        constraints=values,
        requested=requested,
        effective=amount,
        limiting_sources=owners,
        reason=reason,
    )


def verify_limit(
    record: ResolvedLimit,
    *,
    operation: str,
    unit: str,
    constraints: Mapping[str, int | None],
    profile_version: str,
    requested: int | None,
) -> ResolvedLimit:
    """Reconcile a readback against the owner's selected inputs, never its payload.

    For historical replay the caller supplies the archived profile. Authorization
    to do fresh work requires a separate resolution against current constraints.
    """
    expected = resolve_limit(
        operation=operation,
        unit=unit,
        constraints=constraints,
        requested=requested,
        profile_version=profile_version,
    )
    if type(record) is not ResolvedLimit or ResolvedLimit.model_validate(vars(record)) != expected:
        raise ValueError("resource profile or capacity decision mismatch")
    return expected


CONSTRAINT_STORE_CAPACITY_OPERATION = "constraint_store_snapshot"
CONSTRAINT_STORE_CAPACITY_UNIT = "constraint_records"
CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION = "policyos.gy.constraint_store_capacity.v1"
CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER = "constraint_store_owner"
CONSTRAINT_STORE_CAPACITY_DEFAULT = 40


def resolve_constraint_store_capacity(
    *,
    constraints: Mapping[str, int | None] | None = None,
    requested: int | None = None,
    profile_version: str = CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
) -> ResolvedLimit:
    """Resolve the shared row ceiling for constraint snapshots.

    Both workspace and PDC producers use this operation, unit and profile
    version. A caller can add independently owned ceilings or ask for a lower
    limit. The request never raises the owner supplied limits.
    """
    return resolve_limit(
        operation=CONSTRAINT_STORE_CAPACITY_OPERATION,
        unit=CONSTRAINT_STORE_CAPACITY_UNIT,
        constraints=(
            {CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER: CONSTRAINT_STORE_CAPACITY_DEFAULT}
            if constraints is None
            else constraints
        ),
        requested=requested,
        profile_version=profile_version,
    )


def verify_constraint_store_capacity(
    record: ResolvedLimit,
    *,
    constraints: Mapping[str, int | None],
    requested: int | None,
    profile_version: str = CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
) -> ResolvedLimit:
    """Recompute a constraint snapshot ceiling from the current owner inputs."""
    return verify_limit(
        record,
        operation=CONSTRAINT_STORE_CAPACITY_OPERATION,
        unit=CONSTRAINT_STORE_CAPACITY_UNIT,
        constraints=constraints,
        profile_version=profile_version,
        requested=requested,
    )


def next_window(
    *,
    current: int,
    capacity: int | None,
    stable_samples: int,
    grow_after: int = 3,
    pressured: bool = False,
) -> int:
    """Shrink promptly and grow at stable checkpoints within known capacity."""
    _amount(current)
    _amount(stable_samples)
    if _amount(grow_after) == 0 or type(pressured) is not bool:
        raise ValueError("invalid window feedback")
    if capacity is None or _amount(capacity) == 0:
        return 0
    if pressured:
        return min(capacity, current // 2)
    if stable_samples < grow_after:
        return min(capacity, current)
    return min(capacity, current + max(1, current // 2))


# Versioned wire maxima. A deployment can choose a narrower operating profile.
MAX_PARALLEL_MODELS = 16
MAX_NL_ITERATIONS = 10
# JSON numbers are consumed by generated TypeScript clients as JavaScript numbers.
# Keep request values inside the largest exactly representable integer; the
# selected runtime edition supplies the actual operational ceiling.
JSON_SAFE_INTEGER_MAX = 9_007_199_254_740_991
NL_RESOURCE_EDITION_V1 = "policyos.nl.resource.v1"
NL_RESOURCE_EDITION_APPROVED_V2 = "policyos.nl.resource.approved.v2"
ARTIFACT_PREVIEW_MAX_BYTES = 2_000_000
EFFECTIVE_INDEPENDENCE_PAIR_DETAILS = 4096
