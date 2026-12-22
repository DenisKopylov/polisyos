"""Versioned entrypoints for migrating canonical policy IR payloads between schema releases."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from polisyos.ir.migrations.base import (
    CompatibilityMode,
    MigrationFn,
    SchemaCompatibilityDecision,
    can_read_schema,
    get_schema_rule,
    migrate_artifact,
    negotiate_schema_version,
    register_schema_version,
)
from polisyos.ir.migrations.base import register_migration as _register_migration
from polisyos.ir.migrations.policy_ir import POLICY_IR_CURRENT_VERSION as IR_CURRENT_VERSION
from polisyos.ir.migrations.policy_ir import POLICY_IR_CURRENT_VERSION as POLICY_IR_CURRENT_VERSION
from polisyos.ir.trinity import TrinityBundle

# Install the compatibility rules after the Policy IR baseline is registered.
# isort: split
import polisyos.ir.migrations.schema_registry as _schema_registry  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Callable

IR_ARTIFACT = "policy_ir"

_VERSION_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)$")


def parse_version(version: str) -> tuple[int, int]:
    """Parse a schema version string into ``(major, minor)`` for migration comparisons."""
    match = _VERSION_RE.match(version)
    if not match:
        raise ValueError(f"Invalid schema version '{version}'. Expected MAJOR.MINOR.")
    return int(match.group("major")), int(match.group("minor"))


def is_major_bump(from_version: str, to_version: str) -> bool:
    """Return whether is major bump."""
    from_major, _ = parse_version(from_version)
    to_major, _ = parse_version(to_version)
    return to_major != from_major


def register_migration(
    from_version: str,
    to_version: str,
    *,
    compatibility: CompatibilityMode | str = CompatibilityMode.BACKWARD,
) -> Callable[[MigrationFn], MigrationFn]:
    """Register policy IR migration in shared registry."""
    parse_version(from_version)
    parse_version(to_version)
    return _register_migration(
        IR_ARTIFACT,
        from_version,
        to_version,
        compatibility=compatibility,
    )


def validate_policy_ir_versions(
    data: dict[str, object],
    target_version: str | None = None,
    *,
    allow_major: bool = False,
) -> tuple[str, str]:
    """Check the Trinity version boundary without running a conversion."""
    if "schema_version" not in data:
        raise ValueError("Missing schema_version for policy IR")

    current_version = str(data["schema_version"])
    if current_version.startswith("2.") or "semantic" in data:
        raise ValueError("Legacy non-Trinity payloads are not supported by runtime migrations.")

    target = target_version or IR_CURRENT_VERSION
    parse_version(current_version)
    parse_version(target)

    if not allow_major and is_major_bump(current_version, target):
        raise ValueError(
            f"Major version change requires allow_major=True: {current_version} -> {target}"
        )

    return current_version, target


def migrate_policy_ir(
    data: dict[str, object],
    target_version: str | None = None,
    *,
    allow_major: bool = False,
) -> dict[str, object]:
    """Migrate canonical Trinity payload versions."""
    current_version, target = validate_policy_ir_versions(
        data, target_version, allow_major=allow_major
    )
    if current_version == target:
        # The shared engine returns its no-op result before looking up edges.
        # Validate the canonical payload at this public boundary before
        # returning the unchanged mapping so a version field is never mistaken
        # for Trinity admission.
        TrinityBundle.model_validate(data)
        return data

    return migrate_artifact(data, IR_ARTIFACT, target)


__all__ = [
    "IR_ARTIFACT",
    "IR_CURRENT_VERSION",
    "CompatibilityMode",
    "SchemaCompatibilityDecision",
    "can_read_schema",
    "get_schema_rule",
    "is_major_bump",
    "migrate_policy_ir",
    "negotiate_schema_version",
    "parse_version",
    "register_migration",
    "register_schema_version",
]
