"""
Schema evolution tracking and migration support.

Handles:
- Detecting schema changes between versions
- Classifying changes (breaking vs non-breaking)
- Generating migration recommendations
- Tracking evolution history
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from polisyos.fabric.connectors.contracts._schema_core import _field_hash_payload
from polisyos.fabric.quality.safety import validate_sql_identifier

if TYPE_CHECKING:
    from polisyos.fabric.connectors.contracts.schema import DataSchema, FieldSpec


class ChangeType(str, Enum):
    """Types of schema changes."""

    # Identity changes
    SCHEMA_ID_CHANGED = "schema_id_changed"
    FIELD_RENAMED = "field_renamed"
    FIELD_ID_CHANGED = "field_id_changed"

    # Non-breaking (minor version)
    FIELD_ADDED = "field_added"
    FIELD_PRESENCE_MADE_OPTIONAL = "field_presence_made_optional"
    FIELD_MADE_NULLABLE = "field_made_nullable"
    TYPE_WIDENED = "type_widened"
    BOUNDS_RELAXED = "bounds_relaxed"
    ALLOWED_VALUES_EXPANDED = "allowed_values_expanded"
    PRECISION_WIDENED = "precision_widened"
    SCALE_WIDENED = "scale_widened"
    PATTERN_RELAXED = "pattern_relaxed"
    MAX_LENGTH_RELAXED = "max_length_relaxed"
    REQUIRED_COMPLETENESS_RELAXED = "required_completeness_relaxed"
    ALLOWED_NULL_FIELDS_EXPANDED = "allowed_null_fields_expanded"

    # Breaking (major version)
    FIELD_REMOVED = "field_removed"
    FIELD_PRESENCE_MADE_REQUIRED = "field_presence_made_required"
    FIELD_MADE_REQUIRED = "field_made_required"
    TYPE_NARROWED = "type_narrowed"
    TYPE_CHANGED = "type_changed"
    BOUNDS_TIGHTENED = "bounds_tightened"
    ALLOWED_VALUES_RESTRICTED = "allowed_values_restricted"
    PRECISION_NARROWED = "precision_narrowed"
    SCALE_NARROWED = "scale_narrowed"
    PATTERN_TIGHTENED = "pattern_tightened"
    PATTERN_CHANGED = "pattern_changed"
    MAX_LENGTH_TIGHTENED = "max_length_tightened"
    PRIMARY_KEY_CHANGED = "primary_key_changed"
    UNIT_CHANGED = "unit_changed"
    SEMANTIC_TYPE_CHANGED = "semantic_type_changed"
    ELEMENT_TYPE_CHANGED = "element_type_changed"
    NESTED_SCHEMA_CHANGED = "nested_schema_changed"
    TIME_DIMENSION_CHANGED = "time_dimension_changed"
    TIME_GRANULARITY_CHANGED = "time_granularity_changed"
    GEO_DIMENSION_CHANGED = "geo_dimension_changed"
    GEO_GRANULARITY_CHANGED = "geo_granularity_changed"
    REQUIRED_COMPLETENESS_TIGHTENED = "required_completeness_tightened"
    ALLOWED_NULL_FIELDS_RESTRICTED = "allowed_null_fields_restricted"

    # Patch-level (documentation/metadata)
    DESCRIPTION_UPDATED = "description_updated"
    SOURCE_UPDATED = "source_updated"
    TAGS_UPDATED = "tags_updated"

    def is_breaking(self) -> bool:
        """Check if this change type is breaking."""
        return self in {
            ChangeType.FIELD_REMOVED,
            ChangeType.SCHEMA_ID_CHANGED,
            ChangeType.FIELD_RENAMED,
            ChangeType.FIELD_ID_CHANGED,
            ChangeType.FIELD_PRESENCE_MADE_REQUIRED,
            ChangeType.FIELD_MADE_REQUIRED,
            ChangeType.TYPE_NARROWED,
            ChangeType.TYPE_CHANGED,
            ChangeType.BOUNDS_TIGHTENED,
            ChangeType.ALLOWED_VALUES_RESTRICTED,
            ChangeType.PRECISION_NARROWED,
            ChangeType.SCALE_NARROWED,
            ChangeType.PATTERN_TIGHTENED,
            ChangeType.PATTERN_CHANGED,
            ChangeType.MAX_LENGTH_TIGHTENED,
            ChangeType.PRIMARY_KEY_CHANGED,
            ChangeType.UNIT_CHANGED,
            ChangeType.SEMANTIC_TYPE_CHANGED,
            ChangeType.ELEMENT_TYPE_CHANGED,
            ChangeType.NESTED_SCHEMA_CHANGED,
            ChangeType.TIME_DIMENSION_CHANGED,
            ChangeType.TIME_GRANULARITY_CHANGED,
            ChangeType.GEO_DIMENSION_CHANGED,
            ChangeType.GEO_GRANULARITY_CHANGED,
            ChangeType.REQUIRED_COMPLETENESS_TIGHTENED,
            ChangeType.ALLOWED_NULL_FIELDS_RESTRICTED,
        }

    def bump_level(self) -> str:
        """Return recommended bump level for this change type."""
        if self.is_breaking():
            return "major"
        if self in {
            ChangeType.DESCRIPTION_UPDATED,
            ChangeType.SOURCE_UPDATED,
            ChangeType.TAGS_UPDATED,
        }:
            return "patch"
        return "minor"


@dataclass(frozen=True)
class SchemaChange:
    """Represents a single change between schema versions."""

    change_type: ChangeType
    field_name: str | None
    old_value: str | None
    new_value: str | None
    description: str

    @property
    def is_breaking(self) -> bool:
        return self.change_type.is_breaking()


class EvolutionReport(BaseModel):
    """Report of differences between two schema versions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_schema_id: str
    source_version: str
    target_schema_id: str
    target_version: str

    changes: tuple[SchemaChange, ...]

    is_compatible: bool = Field(description="True if target is backward-compatible with source")
    recommended_version_bump: str = Field(description="major, minor, or patch")

    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def breaking_changes(self) -> list[SchemaChange]:
        return [c for c in self.changes if c.is_breaking]

    @property
    def non_breaking_changes(self) -> list[SchemaChange]:
        return [c for c in self.changes if not c.is_breaking]


class MigrationOperation(BaseModel):
    """One generated migration step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: str
    field_name: str | None = None
    sql: str | None = None
    safe: bool = True
    reason: str = ""


class MigrationPlan(BaseModel):
    """DuckDB/world projection migration guidance built from schema diffs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_name: str
    source_schema_id: str
    source_version: str
    target_version: str
    source_content_hash: str = ""
    target_content_hash: str = ""
    operations: tuple[MigrationOperation, ...]
    safe_to_apply: bool
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def sql_statements(self) -> tuple[str, ...]:
        return tuple(operation.sql for operation in self.operations if operation.sql)

    @property
    def evidence_id(self) -> str:
        """Stable evidence id for replay/audit payloads."""
        return (
            f"{self.source_schema_id}:{self.source_version}"
            f"->{self.target_version}:{self.source_content_hash[:16]}"
            f":{self.target_content_hash[:16]}"
        )


def _nested_constraint_payload(field: FieldSpec) -> dict[str, object]:
    """Return the exact explicit recursive constraints of one field."""
    return {
        "element_spec": (
            _field_hash_payload(field.element_spec) if field.element_spec is not None else None
        ),
        "object_fields": (
            [_field_hash_payload(item) for item in field.object_fields]
            if field.object_fields is not None
            else None
        ),
        "max_properties": field.max_properties,
    }


class SchemaEvolution:
    """
    Analyzes and tracks schema evolution.

    Usage:
        evolution = SchemaEvolution()
        report = evolution.compare(old_schema, new_schema)

        if not report.is_compatible:
            for change in report.breaking_changes:
                print(f"Breaking: {change.description}")
    """

    def compare(self, source: DataSchema, target: DataSchema) -> EvolutionReport:
        """
        Compare two schemas and generate evolution report.

        Args:
            source: The original/older schema
            target: The new/updated schema

        Returns:
            EvolutionReport with all detected changes
        """
        changes: list[SchemaChange] = []

        if source.schema_id != target.schema_id:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.SCHEMA_ID_CHANGED,
                    field_name=None,
                    old_value=source.schema_id,
                    new_value=target.schema_id,
                    description=(
                        f"Schema id changed from {source.schema_id!r} to {target.schema_id!r}"
                    ),
                )
            )

        source_fields_by_id = {f.stable_id: f for f in source.fields}
        target_fields_by_id = {f.stable_id: f for f in target.fields}
        target_fields_by_name = {f.name: f for f in target.fields}
        matched_target_ids: set[str] = set()

        for source_id, source_field in source_fields_by_id.items():
            target_field = target_fields_by_id.get(source_id)
            if target_field is not None:
                matched_target_ids.add(target_field.stable_id)
                if source_field.name != target_field.name:
                    changes.append(
                        SchemaChange(
                            change_type=ChangeType.FIELD_RENAMED,
                            field_name=target_field.name,
                            old_value=source_field.name,
                            new_value=target_field.name,
                            description=(
                                f"Field id '{source_id}' was renamed from "
                                f"'{source_field.name}' to '{target_field.name}'"
                            ),
                        )
                    )
                changes.extend(self._compare_fields(source_field, target_field))
                continue

            same_name_target = target_fields_by_name.get(source_field.name)
            if same_name_target is not None:
                matched_target_ids.add(same_name_target.stable_id)
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.FIELD_ID_CHANGED,
                        field_name=source_field.name,
                        old_value=source_field.stable_id,
                        new_value=same_name_target.stable_id,
                        description=(
                            f"Field '{source_field.name}' stable id changed from "
                            f"'{source_field.stable_id}' to '{same_name_target.stable_id}'"
                        ),
                    )
                )
                changes.extend(self._compare_fields(source_field, same_name_target))
                continue

            changes.append(
                SchemaChange(
                    change_type=ChangeType.FIELD_REMOVED,
                    field_name=source_field.name,
                    old_value=source_field.data_type.value,
                    new_value=None,
                    description=f"Field '{source_field.name}' was removed",
                )
            )

        for target_id, target_field in target_fields_by_id.items():
            if target_id not in matched_target_ids:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.FIELD_ADDED,
                        field_name=target_field.name,
                        old_value=None,
                        new_value=target_field.data_type.value,
                        description=(
                            f"Field '{target_field.name}' was added "
                            f"({target_field.data_type.value})"
                        ),
                    )
                )

        if source.primary_key != target.primary_key:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.PRIMARY_KEY_CHANGED,
                    field_name=None,
                    old_value=str(source.primary_key),
                    new_value=str(target.primary_key),
                    description=(
                        f"Primary key changed from {source.primary_key} to {target.primary_key}"
                    ),
                )
            )

        if source.time_dimension != target.time_dimension:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.TIME_DIMENSION_CHANGED,
                    field_name=None,
                    old_value=source.time_dimension,
                    new_value=target.time_dimension,
                    description=(
                        f"Time dimension changed from {source.time_dimension} "
                        f"to {target.time_dimension}"
                    ),
                )
            )

        if source.time_granularity != target.time_granularity:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.TIME_GRANULARITY_CHANGED,
                    field_name=None,
                    old_value=str(source.time_granularity),
                    new_value=str(target.time_granularity),
                    description="Time granularity changed from "
                    f"{source.time_granularity} to {target.time_granularity}",
                )
            )

        if source.geo_dimension != target.geo_dimension:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.GEO_DIMENSION_CHANGED,
                    field_name=None,
                    old_value=source.geo_dimension,
                    new_value=target.geo_dimension,
                    description=(
                        f"Geo dimension changed from {source.geo_dimension} "
                        f"to {target.geo_dimension}"
                    ),
                )
            )

        if source.geo_granularity != target.geo_granularity:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.GEO_GRANULARITY_CHANGED,
                    field_name=None,
                    old_value=str(source.geo_granularity),
                    new_value=str(target.geo_granularity),
                    description="Geo granularity changed from "
                    f"{source.geo_granularity} to {target.geo_granularity}",
                )
            )

        if source.required_completeness != target.required_completeness:
            if target.required_completeness > source.required_completeness:
                change_type = ChangeType.REQUIRED_COMPLETENESS_TIGHTENED
            else:
                change_type = ChangeType.REQUIRED_COMPLETENESS_RELAXED
            changes.append(
                SchemaChange(
                    change_type=change_type,
                    field_name=None,
                    old_value=str(source.required_completeness),
                    new_value=str(target.required_completeness),
                    description="Required completeness changed from "
                    f"{source.required_completeness} to {target.required_completeness}",
                )
            )

        if source.allowed_null_fields != target.allowed_null_fields:
            if target.allowed_null_fields.issuperset(source.allowed_null_fields):
                change_type = ChangeType.ALLOWED_NULL_FIELDS_EXPANDED
            else:
                change_type = ChangeType.ALLOWED_NULL_FIELDS_RESTRICTED
            changes.append(
                SchemaChange(
                    change_type=change_type,
                    field_name=None,
                    old_value=str(source.allowed_null_fields),
                    new_value=str(target.allowed_null_fields),
                    description="Allowed null fields changed from "
                    f"{source.allowed_null_fields} to {target.allowed_null_fields}",
                )
            )

        if source.description != target.description:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.DESCRIPTION_UPDATED,
                    field_name=None,
                    old_value=source.description[:50] if source.description else None,
                    new_value=target.description[:50] if target.description else None,
                    description="Schema description updated",
                )
            )

        if source.source != target.source:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.SOURCE_UPDATED,
                    field_name=None,
                    old_value=source.source or None,
                    new_value=target.source or None,
                    description="Schema source updated",
                )
            )

        if source.tags != target.tags:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.TAGS_UPDATED,
                    field_name=None,
                    old_value=str(source.tags),
                    new_value=str(target.tags),
                    description="Schema tags updated",
                )
            )

        # Determine compatibility and version bump
        has_breaking = any(c.is_breaking for c in changes)
        bump_levels = {c.change_type.bump_level() for c in changes}

        if has_breaking:
            is_compatible = False
            version_bump = "major"
        elif "minor" in bump_levels:
            is_compatible = True
            version_bump = "minor"
        else:
            is_compatible = True
            version_bump = "patch"

        return EvolutionReport(
            source_schema_id=source.schema_id,
            source_version=str(source.version),
            target_schema_id=target.schema_id,
            target_version=str(target.version),
            changes=tuple(changes),
            is_compatible=is_compatible,
            recommended_version_bump=version_bump,
        )

    def _compare_fields(self, source: FieldSpec, target: FieldSpec) -> list[SchemaChange]:
        """Compare two field specs and return changes."""
        changes: list[SchemaChange] = []
        name = source.name

        if source.data_type != target.data_type:
            if source.data_type.is_compatible_with(target.data_type):
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.TYPE_WIDENED,
                        field_name=name,
                        old_value=source.data_type.value,
                        new_value=target.data_type.value,
                        description=(
                            f"Field '{name}' type widened from {source.data_type.value} "
                            f"to {target.data_type.value}"
                        ),
                    )
                )
            elif target.data_type.is_compatible_with(source.data_type):
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.TYPE_NARROWED,
                        field_name=name,
                        old_value=source.data_type.value,
                        new_value=target.data_type.value,
                        description=(
                            f"Field '{name}' type narrowed from {source.data_type.value} "
                            f"to {target.data_type.value}"
                        ),
                    )
                )
            else:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.TYPE_CHANGED,
                        field_name=name,
                        old_value=source.data_type.value,
                        new_value=target.data_type.value,
                        description=(
                            f"Field '{name}' type changed from {source.data_type.value} "
                            f"to {target.data_type.value}"
                        ),
                    )
                )

        if source.element_type != target.element_type:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.ELEMENT_TYPE_CHANGED,
                    field_name=name,
                    old_value=source.element_type.value if source.element_type else None,
                    new_value=target.element_type.value if target.element_type else None,
                    description=(
                        f"Field '{name}' element type changed from {source.element_type} "
                        f"to {target.element_type}"
                    ),
                )
            )

        source_nested = _nested_constraint_payload(source)
        target_nested = _nested_constraint_payload(target)
        if source_nested != target_nested:
            old_nested = json.dumps(source_nested, sort_keys=True, separators=(",", ":"))
            new_nested = json.dumps(target_nested, sort_keys=True, separators=(",", ":"))
            changes.append(
                SchemaChange(
                    change_type=ChangeType.NESTED_SCHEMA_CHANGED,
                    field_name=name,
                    old_value=old_nested,
                    new_value=new_nested,
                    description=f"Field '{name}' recursive schema constraints changed",
                )
            )

        if source.unit != target.unit:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.UNIT_CHANGED,
                    field_name=name,
                    old_value=source.unit.unit_id if source.unit else None,
                    new_value=target.unit.unit_id if target.unit else None,
                    description=f"Field '{name}' unit changed from {source.unit} to {target.unit}",
                )
            )

        if source.semantic_type != target.semantic_type:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.SEMANTIC_TYPE_CHANGED,
                    field_name=name,
                    old_value=source.semantic_type.value if source.semantic_type else None,
                    new_value=target.semantic_type.value if target.semantic_type else None,
                    description=(
                        f"Field '{name}' semantic type changed from {source.semantic_type} "
                        f"to {target.semantic_type}"
                    ),
                )
            )

        if source.nullable != target.nullable:
            if target.nullable:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.FIELD_MADE_NULLABLE,
                        field_name=name,
                        old_value="required",
                        new_value="nullable",
                        description=f"Field '{name}' changed from required to nullable",
                    )
                )
            else:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.FIELD_MADE_REQUIRED,
                        field_name=name,
                        old_value="nullable",
                        new_value="required",
                        description=f"Field '{name}' changed from nullable to required",
                    )
                )

        if source.presence != target.presence:
            if target.presence == "optional":
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.FIELD_PRESENCE_MADE_OPTIONAL,
                        field_name=name,
                        old_value="required",
                        new_value="optional",
                        description=f"Field '{name}' presence changed from required to optional",
                    )
                )
            else:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.FIELD_PRESENCE_MADE_REQUIRED,
                        field_name=name,
                        old_value="optional",
                        new_value="required",
                        description=f"Field '{name}' presence changed from optional to required",
                    )
                )

        if source.bounds != target.bounds:
            src_min, src_max = source.bounds
            tgt_min, tgt_max = target.bounds

            relaxed = False
            tightened = False

            if src_min is None and tgt_min is not None:
                tightened = True
            elif src_min is not None and tgt_min is None:
                relaxed = True
            elif src_min is not None and tgt_min is not None:
                if tgt_min < src_min:
                    relaxed = True
                elif tgt_min > src_min:
                    tightened = True

            if src_max is None and tgt_max is not None:
                tightened = True
            elif src_max is not None and tgt_max is None:
                relaxed = True
            elif src_max is not None and tgt_max is not None:
                if tgt_max > src_max:
                    relaxed = True
                elif tgt_max < src_max:
                    tightened = True

            if relaxed:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.BOUNDS_RELAXED,
                        field_name=name,
                        old_value=str(source.bounds),
                        new_value=str(target.bounds),
                        description=(
                            f"Field '{name}' bounds relaxed from {source.bounds} to {target.bounds}"
                        ),
                    )
                )
            if tightened:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.BOUNDS_TIGHTENED,
                        field_name=name,
                        old_value=str(source.bounds),
                        new_value=str(target.bounds),
                        description=(
                            f"Field '{name}' bounds tightened from {source.bounds} "
                            f"to {target.bounds}"
                        ),
                    )
                )

        if source.allowed_values != target.allowed_values:
            if source.allowed_values is not None and target.allowed_values is not None:
                removed = source.allowed_values - target.allowed_values
                added = target.allowed_values - source.allowed_values

                if removed:
                    changes.append(
                        SchemaChange(
                            change_type=ChangeType.ALLOWED_VALUES_RESTRICTED,
                            field_name=name,
                            old_value=str(removed),
                            new_value=None,
                            description=f"Field '{name}' removed allowed values: {removed}",
                        )
                    )
                if added:
                    changes.append(
                        SchemaChange(
                            change_type=ChangeType.ALLOWED_VALUES_EXPANDED,
                            field_name=name,
                            old_value=None,
                            new_value=str(added),
                            description=f"Field '{name}' added allowed values: {added}",
                        )
                    )
            elif target.allowed_values is None:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.ALLOWED_VALUES_EXPANDED,
                        field_name=name,
                        old_value=str(source.allowed_values),
                        new_value="any",
                        description=f"Field '{name}' allowed_values constraint removed",
                    )
                )
            else:
                changes.append(
                    SchemaChange(
                        change_type=ChangeType.ALLOWED_VALUES_RESTRICTED,
                        field_name=name,
                        old_value="any",
                        new_value=str(target.allowed_values),
                        description=f"Field '{name}' allowed_values constraint added",
                    )
                )

        if source.precision != target.precision:
            if source.precision is not None and target.precision is None:
                change_type = ChangeType.PRECISION_WIDENED
            elif source.precision is None and target.precision is not None:
                change_type = ChangeType.PRECISION_NARROWED
            elif source.precision is not None and target.precision is not None:
                if target.precision > source.precision:
                    change_type = ChangeType.PRECISION_WIDENED
                else:
                    change_type = ChangeType.PRECISION_NARROWED
            else:
                change_type = ChangeType.PRECISION_WIDENED
            changes.append(
                SchemaChange(
                    change_type=change_type,
                    field_name=name,
                    old_value=str(source.precision),
                    new_value=str(target.precision),
                    description=(
                        f"Field '{name}' precision changed from {source.precision} "
                        f"to {target.precision}"
                    ),
                )
            )

        if source.scale != target.scale:
            if source.scale is not None and target.scale is None:
                change_type = ChangeType.SCALE_WIDENED
            elif source.scale is None and target.scale is not None:
                change_type = ChangeType.SCALE_NARROWED
            elif source.scale is not None and target.scale is not None:
                if target.scale > source.scale:
                    change_type = ChangeType.SCALE_WIDENED
                else:
                    change_type = ChangeType.SCALE_NARROWED
            else:
                change_type = ChangeType.SCALE_WIDENED
            changes.append(
                SchemaChange(
                    change_type=change_type,
                    field_name=name,
                    old_value=str(source.scale),
                    new_value=str(target.scale),
                    description=(
                        f"Field '{name}' scale changed from {source.scale} to {target.scale}"
                    ),
                )
            )

        if source.pattern != target.pattern:
            if target.pattern is None and source.pattern is not None:
                change_type = ChangeType.PATTERN_RELAXED
            elif target.pattern is not None and source.pattern is None:
                change_type = ChangeType.PATTERN_TIGHTENED
            else:
                change_type = ChangeType.PATTERN_CHANGED
            changes.append(
                SchemaChange(
                    change_type=change_type,
                    field_name=name,
                    old_value=source.pattern,
                    new_value=target.pattern,
                    description=f"Field '{name}' pattern changed",
                )
            )

        if source.max_length != target.max_length:
            if source.max_length is None and target.max_length is not None:
                change_type = ChangeType.MAX_LENGTH_TIGHTENED
            elif source.max_length is not None and target.max_length is None:
                change_type = ChangeType.MAX_LENGTH_RELAXED
            elif target.max_length is not None and source.max_length is not None:
                if target.max_length > source.max_length:
                    change_type = ChangeType.MAX_LENGTH_RELAXED
                else:
                    change_type = ChangeType.MAX_LENGTH_TIGHTENED
            else:
                change_type = ChangeType.MAX_LENGTH_TIGHTENED
            changes.append(
                SchemaChange(
                    change_type=change_type,
                    field_name=name,
                    old_value=str(source.max_length),
                    new_value=str(target.max_length),
                    description=(
                        f"Field '{name}' max_length changed from {source.max_length} "
                        f"to {target.max_length}"
                    ),
                )
            )

        if source.description != target.description:
            changes.append(
                SchemaChange(
                    change_type=ChangeType.DESCRIPTION_UPDATED,
                    field_name=name,
                    old_value=source.description[:50] if source.description else None,
                    new_value=target.description[:50] if target.description else None,
                    description=f"Field '{name}' description updated",
                )
            )

        return changes

    def can_migrate(self, source: DataSchema, target: DataSchema) -> bool:
        """Check if data can be safely migrated between schemas."""
        report = self.compare(source, target)
        return report.is_compatible

    def generate_migration_sql(
        self,
        source: DataSchema,
        target: DataSchema,
        table_name: str,
    ) -> list[str]:
        """
        Generate DuckDB SQL statements for schema migration.

        Note: This generates ALTER TABLE statements. Review carefully
        before executing as some changes may require data transformation.
        """
        return list(self.build_migration_plan(source, target, table_name).sql_statements)

    def build_migration_plan(
        self,
        source: DataSchema,
        target: DataSchema,
        table_name: str,
    ) -> MigrationPlan:
        """Build a structured migration plan for DuckDB/world tables."""

        report = self.compare(source, target)
        operations: list[MigrationOperation] = []
        table_sql = validate_sql_identifier(
            table_name,
            what="schema migration table",
            allow_dotted=True,
        )

        for change in report.changes:
            if change.change_type == ChangeType.FIELD_ADDED:
                field = target.get_field(change.field_name) if change.field_name else None
                if field is None:
                    continue
                operations.append(
                    MigrationOperation(
                        action="add_column",
                        field_name=change.field_name,
                        sql=f"ALTER TABLE {table_sql} ADD COLUMN {field.to_duckdb_column_def()};",
                        safe=True,
                        reason=change.description,
                    )
                )
            elif change.change_type == ChangeType.FIELD_RENAMED:
                old_field_sql = validate_sql_identifier(
                    change.old_value or "",
                    what="schema migration old field",
                )
                new_field_sql = validate_sql_identifier(
                    change.new_value or "",
                    what="schema migration new field",
                )
                operations.append(
                    MigrationOperation(
                        action="rename_column",
                        field_name=change.field_name,
                        sql=(
                            f"ALTER TABLE {table_sql} RENAME COLUMN "
                            f"{old_field_sql} TO {new_field_sql};"
                        ),
                        safe=False,
                        reason=change.description,
                    )
                )
            elif change.change_type == ChangeType.FIELD_REMOVED:
                field_sql = validate_sql_identifier(
                    change.field_name or "",
                    what="schema migration field",
                )
                operations.append(
                    MigrationOperation(
                        action="drop_column",
                        field_name=change.field_name,
                        sql=f"ALTER TABLE {table_sql} DROP COLUMN {field_sql};",
                        safe=False,
                        reason=change.description,
                    )
                )
            elif change.change_type == ChangeType.TYPE_WIDENED:
                field = target.get_field(change.field_name) if change.field_name else None
                if field is None:
                    continue
                field_sql = validate_sql_identifier(
                    change.field_name or "", what="schema migration field"
                )
                operations.append(
                    MigrationOperation(
                        action="alter_column_type",
                        field_name=change.field_name,
                        sql=(
                            f"ALTER TABLE {table_sql} ALTER COLUMN "
                            f"{field_sql} "
                            f"TYPE {field.data_type.to_duckdb_type()};"
                        ),
                        safe=True,
                        reason=change.description,
                    )
                )
            elif change.change_type == ChangeType.FIELD_MADE_NULLABLE:
                field_sql = validate_sql_identifier(
                    change.field_name or "", what="schema migration field"
                )
                operations.append(
                    MigrationOperation(
                        action="drop_not_null",
                        field_name=change.field_name,
                        sql=(f"ALTER TABLE {table_sql} ALTER COLUMN {field_sql} DROP NOT NULL;"),
                        safe=True,
                        reason=change.description,
                    )
                )
            elif change.change_type in {
                ChangeType.DESCRIPTION_UPDATED,
                ChangeType.SOURCE_UPDATED,
                ChangeType.TAGS_UPDATED,
                ChangeType.BOUNDS_RELAXED,
                ChangeType.ALLOWED_VALUES_EXPANDED,
                ChangeType.FIELD_PRESENCE_MADE_OPTIONAL,
                ChangeType.PRECISION_WIDENED,
                ChangeType.SCALE_WIDENED,
                ChangeType.PATTERN_RELAXED,
                ChangeType.MAX_LENGTH_RELAXED,
                ChangeType.REQUIRED_COMPLETENESS_RELAXED,
                ChangeType.ALLOWED_NULL_FIELDS_EXPANDED,
            }:
                operations.append(
                    MigrationOperation(
                        action="metadata_or_constraint_relaxation",
                        field_name=change.field_name,
                        safe=True,
                        reason=change.description,
                    )
                )
            else:
                operations.append(
                    MigrationOperation(
                        action="manual_review",
                        field_name=change.field_name,
                        safe=not change.is_breaking,
                        reason=change.description,
                    )
                )

        return MigrationPlan(
            table_name=table_name,
            source_schema_id=source.schema_id,
            source_version=str(source.version),
            target_version=str(target.version),
            source_content_hash=source.content_hash,
            target_content_hash=target.content_hash,
            operations=tuple(operations),
            safe_to_apply=all(operation.safe for operation in operations),
        )
