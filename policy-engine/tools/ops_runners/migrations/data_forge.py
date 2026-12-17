"""Owner-bound, per-call execution of Data Forge schema migration graphs."""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import marshal
import math
from dataclasses import dataclass
from types import FunctionType
from typing import Any

from polisyos.data_forge.kernel import DataForgeValidationError
from polisyos.data_forge.kernel.schemas.migrations import (
    RegisteredSchemaMigration,
    SchemaMigrationPlan,
    SchemaMigrationRegistry,
)
from tools.ops_runners.migrations.contracts import (
    owner_route_for,
    resolve_owner_route_implementation,
)


@dataclass(frozen=True, slots=True)
class PreparedGraphMigration:
    """A dry-run result with ordered, content-bound steps."""

    output: dict[str, Any]
    steps: tuple[str, ...]
    source_version: str
    target_version: str


def _is_version(value: object) -> bool:
    if type(value) is not str:
        return False
    parts = value.split(".")
    return len(parts) == 3 and all(part.isdigit() for part in parts)


def _stable_default(value: Any) -> Any:
    """Convert safe immutable callable defaults to canonical JSON values."""
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is tuple:
        return [_stable_default(item) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _stable_default(value[key]) for key in sorted(value)}
    raise DataForgeValidationError("schema migration callback has unbound default state")


def _callback_digest(migration: Any) -> str:
    """Bind a function's source, bytecode, defaults, and safe closed-over values."""
    if type(migration) is not FunctionType:
        raise DataForgeValidationError("schema migration callback must be a Python function")
    try:
        source = inspect.getsource(migration).encode("utf-8")
        defaults = json.dumps(
            {
                "defaults": _stable_default(migration.__defaults__ or ()),
                "kwdefaults": _stable_default(migration.__kwdefaults__ or {}),
                "closure": _stable_default(
                    tuple(cell.cell_contents for cell in migration.__closure__ or ())
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (OSError, RecursionError, TypeError, ValueError) as exc:
        raise DataForgeValidationError("schema migration callback cannot be content-bound") from exc
    digest = hashlib.sha256()
    for part in (
        migration.__module__.encode("utf-8"),
        migration.__qualname__.encode("utf-8"),
        source,
        marshal.dumps(migration.__code__),
        defaults,
    ):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def _step_digest(plan: SchemaMigrationPlan, callback_digest: str) -> str:
    plan_bytes = json.dumps(
        plan.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256()
    digest.update(plan_bytes)
    digest.update(bytes.fromhex(callback_digest))
    return digest.hexdigest()


def _copy_object(value: dict[str, Any], *, label: str) -> dict[str, Any]:
    try:
        copied = copy.deepcopy(value)
    except Exception as exc:
        raise DataForgeValidationError(f"cannot isolate {label} object for migration") from exc
    if type(copied) is not dict:
        raise DataForgeValidationError(f"{label} migration input is not an object")
    return copied


def prepare_graph(
    data: dict[str, Any],
    *,
    target_version: str,
    registry: SchemaMigrationRegistry | None = None,
) -> PreparedGraphMigration:
    """Validate and dry-run one exact graph using a caller-owned registry instance.

    A missing registry creates an empty local instance; no default migration edges
    are installed. Registered callbacks must explicitly carry ``schema_id`` and
    ``schema_version`` to each planned target version. The input is never mutated.
    """
    route = owner_route_for("data_forge_schema_graph")
    registry_type = resolve_owner_route_implementation(route)
    if registry_type is not SchemaMigrationRegistry:
        raise DataForgeValidationError(
            "registered Data Forge owner does not match the registry class"
        )
    if type(data) is not dict:
        raise DataForgeValidationError("schema migration input must be an object")
    migrated = _copy_object(data, label="source")
    schema_id = migrated.get("schema_id")
    source_version = migrated.get("schema_version")
    if type(schema_id) is not str or not schema_id.strip():
        raise DataForgeValidationError("schema migration input requires a non-empty schema_id")
    if not _is_version(source_version):
        raise DataForgeValidationError(
            "schema migration input requires schema_version major.minor.patch"
        )
    if not _is_version(target_version):
        raise DataForgeValidationError("target_version must use major.minor.patch")
    if registry is None:
        registry = registry_type()
    elif type(registry) is not registry_type:
        raise DataForgeValidationError(
            "schema migration registry must be the exact owner registry type"
        )

    try:
        plans = registry.plan_path(
            schema_id=schema_id,
            from_version=source_version,
            to_version=target_version,
        )
    except DataForgeValidationError:
        raise
    if type(plans) is not tuple:
        raise DataForgeValidationError("schema migration plan_path returned an invalid plan")
    if source_version != target_version and not plans:
        raise DataForgeValidationError("schema migration path is empty for different versions")

    current_version = source_version
    steps: list[str] = []
    for planned in plans:
        if type(planned) is not SchemaMigrationPlan:
            raise DataForgeValidationError("schema migration path contains an invalid plan step")
        try:
            validated = SchemaMigrationPlan.model_validate(planned.model_dump(mode="python"))
        except Exception as exc:
            raise DataForgeValidationError(
                "schema migration path contains a changed plan step"
            ) from exc
        if validated != planned:
            raise DataForgeValidationError("schema migration path contains a changed plan step")
        planned = validated
        plan_snapshot = planned.model_dump(mode="python")
        if (
            planned.schema_id != schema_id
            or planned.from_version != current_version
            or planned.to_version == planned.from_version
        ):
            raise DataForgeValidationError("schema migration path has a missing or changed step")
        try:
            registered = registry.get(planned.schema_id, planned.from_version, planned.to_version)
        except DataForgeValidationError as exc:
            raise DataForgeValidationError(
                "planned schema migration step is no longer registered"
            ) from exc
        if (
            type(registered) is not RegisteredSchemaMigration
            or type(registered.plan) is not SchemaMigrationPlan
            or registered.plan.model_dump(mode="python") != plan_snapshot
        ):
            raise DataForgeValidationError(
                "registered schema migration step changed after planning"
            )
        callback_digest = _callback_digest(registered.migration)
        step_digest = _step_digest(planned, callback_digest)
        if migrated.get("schema_id") != planned.schema_id:
            raise DataForgeValidationError("schema migration input schema_id changed before a step")
        if migrated.get("schema_version") != planned.from_version:
            raise DataForgeValidationError(
                "schema migration input version does not match the planned step"
            )
        step_input = _copy_object(migrated, label="step")
        try:
            candidate = registered.migration(step_input)
        except Exception as exc:
            raise DataForgeValidationError(
                f"schema migration callback failed: {planned.migration_id}"
            ) from exc
        if _callback_digest(registered.migration) != callback_digest:
            raise DataForgeValidationError("schema migration callback changed while executing")
        try:
            current_registration = registry.get(
                planned.schema_id, planned.from_version, planned.to_version
            )
        except DataForgeValidationError as exc:
            raise DataForgeValidationError("schema migration step changed while executing") from exc
        if (
            current_registration is not registered
            or type(current_registration.plan) is not SchemaMigrationPlan
            or current_registration.plan.model_dump(mode="python") != plan_snapshot
            or _callback_digest(current_registration.migration) != callback_digest
        ):
            raise DataForgeValidationError("schema migration step changed while executing")
        if type(candidate) is not dict:
            raise DataForgeValidationError(
                f"schema migration returned non-object payload: {planned.migration_id}"
            )
        migrated = _copy_object(candidate, label="result")
        output_schema_id = migrated.get("schema_id")
        if type(output_schema_id) is not str or output_schema_id != planned.schema_id:
            raise DataForgeValidationError(
                "schema migration output schema_id does not match its plan"
            )
        output_version = migrated.get("schema_version")
        if type(output_version) is not str or output_version != planned.to_version:
            raise DataForgeValidationError(
                "schema migration output version does not match its plan"
            )
        current_version = planned.to_version
        steps.append(
            f"{planned.migration_id}@{planned.schema_id}:{planned.from_version}->"
            f"{planned.to_version}#sha256:{step_digest}"
        )

    if current_version != target_version:
        raise DataForgeValidationError("schema migration path does not reach the requested target")
    return PreparedGraphMigration(
        output=migrated,
        steps=tuple(steps),
        source_version=source_version,
        target_version=target_version,
    )


__all__ = ["PreparedGraphMigration", "prepare_graph"]
