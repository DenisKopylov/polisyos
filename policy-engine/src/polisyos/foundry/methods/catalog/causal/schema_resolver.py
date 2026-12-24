"""Resolve causal variables against legacy columns or explicit transport schemas."""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SchemaRole = Literal["source", "experimental", "target"]


class UnitConversionResolution(BaseModel):
    """Pinned multiplicative conversion verified for one role-bound field."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    raw_unit_id: str = Field(min_length=1)
    canonical_unit_id: str = Field(min_length=1)
    multiplier: str = Field(pattern=r"^[0-9]+(?:\.[0-9]+)?$")
    definition_basis_content_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    definition_content_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    transform_ref: Literal["fabric://units/fixed-multiplicative/v1"]
    executor_version: Literal["polisyos.fabric.units.fixed-multiplicative.v1"]


class SchemaResolutionReport(BaseModel):
    """Result of resolving estimand variables to one dataset schema."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    resolved_variables: dict[str, str] = Field(default_factory=dict)
    """Maps estimand variable name to the unique physical column name."""

    missing_variables: list[str] = Field(default_factory=list)
    """Required estimand variables without a unique eligible field binding."""

    type_mismatches: list[str] = Field(default_factory=list)
    """Declared type, unit, role, or schema-axis incompatibilities."""

    unit_conversions: dict[str, UnitConversionResolution] = Field(default_factory=dict)
    """Verified conversions scoped to this report's dataset role."""

    support_warnings: list[str] = Field(default_factory=list)
    """Warnings about assumptions that still require substantive checks."""

    limitations: list[str] = Field(default_factory=list)
    """Limits on what this report establishes."""

    is_feasible: bool = True
    """True when all requested variables resolve without mismatches."""


class SchemaColumn(BaseModel):
    """Foundry-local view of one physical field and its declared identity.

    ``field_id`` must be copied from the explicit source ``FieldSpec.field_id``;
    callers must pass ``None`` when it was omitted and must not use a name-derived
    fallback. The resolver does not establish scientific equivalence.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    name: str = Field(min_length=1)
    field_id: str | None = Field(default=None, min_length=1)
    unit_id: str | None = Field(default=None, min_length=1)
    dtype: str | None = Field(default=None, min_length=1)
    time_role: str | None = Field(default=None, min_length=1)


class DatasetSchema(BaseModel):
    """Explicit domain-role view over one physical dataset schema."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    role: SchemaRole
    dataset_ref: str = Field(min_length=1)
    columns: tuple[SchemaColumn, ...]
    grain_field_ids: tuple[str, ...] = ()
    time_granularity: str | None = Field(default=None, min_length=1)
    geo_granularity: str | None = Field(default=None, min_length=1)


class VariableBinding(BaseModel):
    """Expected role-specific binding and axes for one estimand variable."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    role: SchemaRole
    variable: str = Field(min_length=1)
    semantic_id: str = Field(min_length=1)
    unit_id: str | None = Field(default=None, min_length=1)
    unit_conversion_from: str | None = Field(default=None, min_length=1)
    time_role: str | None = Field(default=None, min_length=1)
    time_granularity: str | None = Field(default=None, min_length=1)
    geo_granularity: str | None = Field(default=None, min_length=1)
    grain_field_ids: tuple[str, ...] = ()


class TransportResolutionReport(BaseModel):
    """Separate source-side and target-side schema results for one transport AST."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    source: SchemaResolutionReport
    target: SchemaResolutionReport
    is_feasible: bool

    @model_validator(mode="after")
    def _feasibility_matches_sides(self) -> TransportResolutionReport:
        expected = self.source.is_feasible and self.target.is_feasible
        if self.is_feasible is not expected:
            raise ValueError("transport report feasibility must match both side reports")
        return self


_NUMERIC_DTYPES = frozenset(
    {
        "int8",
        "int16",
        "int32",
        "int64",
        "float16",
        "float32",
        "float64",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "Int64",
        "Float64",
        "number",
    }
)

_BINARY_DTYPES = frozenset(
    {
        "int8",
        "int16",
        "int32",
        "int64",
        "uint8",
        "uint16",
        "bool",
        "boolean",
        "Int8",
        "Int16",
        "Int32",
        "Int64",
    }
)


class SchemaResolver:
    """Resolve EstimandAST variable names to table columns without inventing semantics."""

    def resolve(
        self,
        ast: object,
        df_columns: list[str],
        df_dtypes: dict[str, str],
        *,
        binary_treatment_min_prevalence: float = 0.05,
        treatment_prevalence_hint: dict[str, float] | None = None,
    ) -> SchemaResolutionReport:
        """Resolve one legacy name-only table for local diagnostics.

        This path retains historical single-table matching. It does not establish
        cross-dataset identity, units, or transport admissibility.
        """
        from polisyos.ir.analytics.estimand import EstimandAST, SideConditionKind

        if not isinstance(ast, EstimandAST):
            return SchemaResolutionReport(
                type_mismatches=["ast is not an EstimandAST instance"],
                is_feasible=False,
            )

        all_vars: set[str] = set()
        refs = ast.collect_distribution_refs()
        for ref in refs:
            all_vars.update(ref.variables)
            all_vars.update(ref.conditioning)
            all_vars.update(ref.intervention_set)

        columns_by_lower: dict[str, list[str]] = defaultdict(list)
        for column in df_columns:
            columns_by_lower[column.lower()].append(column)

        resolved: dict[str, str] = {}
        missing: list[str] = []
        type_issues: list[str] = []
        warnings: list[str] = []

        for variable in sorted(all_vars):
            exact = [column for column in df_columns if column == variable]
            if len(exact) == 1:
                column = exact[0]
            elif len(exact) > 1:
                type_issues.append(
                    f"Variable '{variable}' matches duplicate exact columns; "
                    "resolution is ambiguous"
                )
                missing.append(variable)
                continue
            else:
                candidates = columns_by_lower.get(variable.lower(), [])
                if len(candidates) == 1:
                    column = candidates[0]
                elif len(candidates) > 1:
                    type_issues.append(
                        f"Variable '{variable}' has case-insensitive column candidates "
                        f"{sorted(candidates)}; resolution is ambiguous"
                    )
                    missing.append(variable)
                    continue
                else:
                    missing.append(variable)
                    continue

            resolved[variable] = column
            dtype = df_dtypes.get(column, "")
            is_treatment = _is_treatment_var(ast, variable)
            is_outcome = _is_outcome_var(ast, variable)

            if is_outcome and dtype and not _is_numeric(dtype):
                type_issues.append(
                    f"Outcome variable '{variable}' maps to column '{column}' with dtype "
                    f"'{dtype}' (expected numeric)"
                )
            if is_treatment:
                for ref in refs:
                    for condition in ref.side_conditions:
                        if condition.kind is SideConditionKind.POSITIVITY:
                            if dtype and not _is_binary_compatible(dtype):
                                type_issues.append(
                                    f"Treatment variable '{variable}' has POSITIVITY condition "
                                    f"but column '{column}' dtype '{dtype}' is not "
                                    "binary-compatible"
                                )
                            if treatment_prevalence_hint and variable in treatment_prevalence_hint:
                                prevalence = treatment_prevalence_hint[variable]
                                if prevalence < binary_treatment_min_prevalence:
                                    warnings.append(
                                        f"Treatment '{variable}' prevalence {prevalence:.3f} is "
                                        f"below minimum {binary_treatment_min_prevalence:.3f} "
                                        "(positivity concern)"
                                    )
                            break

        for ref in refs:
            for condition in ref.side_conditions:
                if condition.kind is SideConditionKind.OVERLAP:
                    warnings.append(
                        f"OVERLAP assumption required for variables {list(ref.variables)}: "
                        "verify covariate support overlap between treatment and control groups"
                    )
                    break

        return SchemaResolutionReport(
            resolved_variables=resolved,
            missing_variables=sorted(set(missing)),
            type_mismatches=type_issues,
            support_warnings=warnings,
            is_feasible=not missing and not type_issues,
        )

    def resolve_transport(
        self,
        ast: object,
        source_schema: DatasetSchema,
        target_schema: DatasetSchema,
        *,
        variable_bindings: tuple[VariableBinding, ...],
    ) -> TransportResolutionReport:
        """Resolve an identified transport plan against explicit role-specific schemas.

        The source-side schema role must match the AST domain exactly: an
        ``experimental`` distribution referring to the physical source requires
        a source schema explicitly marked ``experimental``. No implicit alias is
        made between observational and experimental roles.

        ``dtype`` is retained in the input for the caller's table checks; this
        resolver checks identity, units, temporal/geographic axes, and grain.
        """
        from polisyos.ir.analytics.estimand import EstimandAST

        if not isinstance(ast, EstimandAST):
            invalid = SchemaResolutionReport(
                type_mismatches=["ast is not an EstimandAST instance"],
                is_feasible=False,
            )
            return TransportResolutionReport(source=invalid, target=invalid, is_feasible=False)

        if not isinstance(source_schema, DatasetSchema):
            source = SchemaResolutionReport(
                type_mismatches=["source_schema must be a DatasetSchema"],
                is_feasible=False,
            )
        else:
            source = _resolve_transport_side(
                ast,
                source_schema,
                side="source",
                variable_bindings=variable_bindings,
            )

        if not isinstance(target_schema, DatasetSchema):
            target = SchemaResolutionReport(
                type_mismatches=["target_schema must be a DatasetSchema"],
                is_feasible=False,
            )
        else:
            target = _resolve_transport_side(
                ast,
                target_schema,
                side="target",
                variable_bindings=variable_bindings,
            )

        source, target = _check_shared_variable_compatibility(
            source,
            target,
            source_schema=source_schema if isinstance(source_schema, DatasetSchema) else None,
            target_schema=target_schema if isinstance(target_schema, DatasetSchema) else None,
            variable_bindings=variable_bindings,
        )
        return TransportResolutionReport(
            source=source,
            target=target,
            is_feasible=source.is_feasible and target.is_feasible,
        )

    def resolve_multi_domain(
        self,
        ast: object,
        source_columns: list[str],
        target_columns: list[str],
        source_dtypes: dict[str, str],
        target_dtypes: dict[str, str],
        **kwargs: object,
    ) -> SchemaResolutionReport:
        """Return a limited legacy result; name-only inputs cannot resolve transport roles.

        Use :meth:`resolve_transport` when source/target identity matters. This
        compatibility method deliberately does not merge the two name maps or
        report a transport plan as feasible.
        """
        del ast, source_columns, target_columns, source_dtypes, target_dtypes, kwargs
        return SchemaResolutionReport(
            type_mismatches=[
                "Multi-domain name-only resolution cannot establish factor roles or semantic ids"
            ],
            limitations=["legacy_multi_domain_limited_use_resolve_transport"],
            is_feasible=False,
        )


def _resolve_transport_side(
    ast: object,
    schema: DatasetSchema,
    *,
    side: Literal["source", "target"],
    variable_bindings: tuple[VariableBinding, ...],
) -> SchemaResolutionReport:
    """Resolve factors assigned to one explicit schema role."""
    refs = ast.collect_distribution_refs()
    source_domains = {"source", "experimental"}
    relevant_refs = [
        ref
        for ref in refs
        if _domain_value(ref.domain) in (source_domains if side == "source" else {"target"})
    ]
    errors: list[str] = []
    missing: set[str] = set()
    resolved: dict[str, str] = {}
    unit_conversions: dict[str, UnitConversionResolution] = {}
    warnings: set[str] = set()

    allowed_schema_roles = source_domains if side == "source" else {"target"}
    if schema.role not in allowed_schema_roles:
        errors.append(
            f"{side} schema has role '{schema.role}', which is not valid for that transport side"
        )

    matching_refs = [ref for ref in relevant_refs if _domain_value(ref.domain) == schema.role]
    for ref in relevant_refs:
        domain = _domain_value(ref.domain)
        if domain != schema.role:
            variables = _variables_in_ref(ref)
            missing.update(variables)
            errors.append(
                f"{side} schema role '{schema.role}' does not cover AST distribution role "
                f"'{domain}'"
            )

    if not relevant_refs:
        errors.append(f"AST has no required {side}-side distribution references")

    matching_dataset_refs = [ref for ref in matching_refs if ref.dataset_ref == schema.dataset_ref]
    for ref in matching_refs:
        if ref.dataset_ref != schema.dataset_ref:
            missing.update(_variables_in_ref(ref))
            errors.append(
                f"{side} schema dataset_ref '{schema.dataset_ref}' does not match AST ref "
                f"'{ref.dataset_ref}' for role '{schema.role}'"
            )

    if not matching_dataset_refs and matching_refs:
        return SchemaResolutionReport(
            missing_variables=sorted(missing),
            type_mismatches=errors,
            is_feasible=False,
        )

    required_variables: set[str] = set()
    for ref in matching_dataset_refs:
        required_variables.update(_variables_in_ref(ref))
        for condition in ref.side_conditions:
            if _condition_value(condition.kind) == "overlap":
                warnings.add(
                    f"OVERLAP assumption required for variables {list(ref.variables)}; "
                    "support overlap remains to be verified"
                )

    bindings_by_key: dict[tuple[str, str], list[VariableBinding]] = defaultdict(list)
    for binding in variable_bindings:
        if isinstance(binding, VariableBinding):
            bindings_by_key[(binding.role, binding.variable)].append(binding)

    selected_bindings: dict[str, VariableBinding] = {}
    for variable in sorted(required_variables):
        candidates = bindings_by_key.get((schema.role, variable), [])
        if not candidates:
            missing.add(variable)
            errors.append(
                f"No explicit variable binding for role '{schema.role}' and variable '{variable}'"
            )
            continue
        if len(candidates) != 1:
            missing.add(variable)
            errors.append(
                f"Variable binding for role '{schema.role}' and variable '{variable}' is ambiguous"
            )
            continue
        selected_bindings[variable] = candidates[0]

    variables_by_semantic_id: dict[str, list[str]] = defaultdict(list)
    for variable, binding in selected_bindings.items():
        variables_by_semantic_id[binding.semantic_id].append(variable)
    multiply_bound_variables: set[str] = set()
    for semantic_id, variables in variables_by_semantic_id.items():
        if len(variables) > 1:
            multiply_bound_variables.update(variables)
            missing.update(variables)
            errors.append(
                f"Field id '{semantic_id}' is assigned to multiple variables in role "
                f"'{schema.role}': {sorted(variables)}"
            )

    for variable in sorted(required_variables):
        if variable in multiply_bound_variables:
            continue
        binding = selected_bindings.get(variable)
        if binding is None:
            continue
        matching_columns = [
            column for column in schema.columns if column.field_id == binding.semantic_id
        ]
        if not matching_columns:
            missing.add(variable)
            errors.append(
                f"No explicit field_id '{binding.semantic_id}' for role '{schema.role}' "
                f"and variable '{variable}'"
            )
            continue
        if len(matching_columns) != 1:
            missing.add(variable)
            errors.append(
                f"Field id '{binding.semantic_id}' is ambiguous in role '{schema.role}' "
                f"for variable '{variable}'"
            )
            continue

        column = matching_columns[0]
        resolved[variable] = column.name
        unit_conversion, unit_issue = _resolve_declared_unit_conversion(
            schema.role, variable, binding, column.unit_id
        )
        if unit_issue is not None:
            errors.append(unit_issue)
        elif unit_conversion is not None:
            unit_conversions[variable] = unit_conversion
        _compare_declared_axis(
            errors,
            axis="time_role",
            role=schema.role,
            variable=variable,
            expected=binding.time_role,
            observed=column.time_role,
        )
        _compare_declared_axis(
            errors,
            axis="time_granularity",
            role=schema.role,
            variable=variable,
            expected=binding.time_granularity,
            observed=schema.time_granularity,
        )
        _compare_declared_axis(
            errors,
            axis="geo_granularity",
            role=schema.role,
            variable=variable,
            expected=binding.geo_granularity,
            observed=schema.geo_granularity,
        )
        if not binding.grain_field_ids or not schema.grain_field_ids:
            errors.append(
                f"Grain keys are not established for role '{schema.role}' variable '{variable}'"
            )
        elif len(set(binding.grain_field_ids)) != len(binding.grain_field_ids):
            errors.append(
                f"Expected grain keys are duplicated for role '{schema.role}' variable '{variable}'"
            )
        elif _canonical_ids(schema.grain_field_ids) != _canonical_ids(binding.grain_field_ids):
            errors.append(
                f"Grain mismatch for role '{schema.role}' variable '{variable}': "
                f"expected {_canonical_ids(binding.grain_field_ids)}, "
                f"observed {_canonical_ids(schema.grain_field_ids)}"
            )

    if len(set(schema.grain_field_ids)) != len(schema.grain_field_ids):
        errors.append(f"Declared grain field ids are duplicated in role '{schema.role}'")
    for grain_field_id in schema.grain_field_ids:
        grain_columns = [column for column in schema.columns if column.field_id == grain_field_id]
        if len(grain_columns) != 1:
            errors.append(
                f"Declared grain field_id '{grain_field_id}' must identify exactly one physical "
                f"column in role '{schema.role}'"
            )

    return SchemaResolutionReport(
        resolved_variables=resolved,
        missing_variables=sorted(missing),
        type_mismatches=errors,
        unit_conversions=unit_conversions,
        support_warnings=sorted(warnings),
        is_feasible=not missing and not errors,
    )


def _check_shared_variable_compatibility(
    source: SchemaResolutionReport,
    target: SchemaResolutionReport,
    *,
    source_schema: DatasetSchema | None,
    target_schema: DatasetSchema | None,
    variable_bindings: tuple[VariableBinding, ...],
) -> tuple[SchemaResolutionReport, SchemaResolutionReport]:
    """Refuse shared variables whose declared meaning or measurement axes differ."""
    if source_schema is None or target_schema is None:
        return source, target

    shared = set(source.resolved_variables) & set(target.resolved_variables)
    source_binding = {
        binding.variable: binding
        for binding in variable_bindings
        if isinstance(binding, VariableBinding) and binding.role == source_schema.role
    }
    target_binding = {
        binding.variable: binding
        for binding in variable_bindings
        if isinstance(binding, VariableBinding) and binding.role == target_schema.role
    }
    source_errors = list(source.type_mismatches)
    target_errors = list(target.type_mismatches)
    for variable in sorted(shared):
        left = source_binding.get(variable)
        right = target_binding.get(variable)
        if left is None or right is None:
            continue
        axes = (
            "semantic_id",
            "unit_id",
            "time_role",
            "time_granularity",
            "geo_granularity",
        )
        differences = [axis for axis in axes if getattr(left, axis) != getattr(right, axis)]
        if _canonical_ids(left.grain_field_ids) != _canonical_ids(right.grain_field_ids):
            differences.append("grain_field_ids")
        if differences:
            detail = (
                f"Shared variable '{variable}' has incompatible source/target axes: "
                f"{', '.join(differences)}"
            )
            source_errors.append(detail)
            target_errors.append(detail)

    source = source.model_copy(
        update={
            "type_mismatches": source_errors,
            "is_feasible": not source.missing_variables and not source_errors,
        }
    )
    target = target.model_copy(
        update={
            "type_mismatches": target_errors,
            "is_feasible": not target.missing_variables and not target_errors,
        }
    )
    return source, target


def _variables_in_ref(ref: object) -> set[str]:
    variables: set[str] = set()
    variables.update(getattr(ref, "variables", ()) or ())
    variables.update(getattr(ref, "conditioning", ()) or ())
    variables.update(getattr(ref, "intervention_set", ()) or ())
    return variables


def _domain_value(value: object) -> str:
    return str(getattr(value, "value", value))


def _condition_value(value: object) -> str:
    return str(getattr(value, "value", value))


def _canonical_ids(values: tuple[str, ...]) -> tuple[str, ...]:
    """Compare declared grain identities without depending on presentation order."""
    return tuple(sorted(values))


def _resolve_declared_unit_conversion(
    role: str,
    variable: str,
    binding: VariableBinding,
    observed_unit_id: str | None,
) -> tuple[UnitConversionResolution | None, str | None]:
    """Recompute an explicitly declared, same-dimension fixed unit transform."""
    if observed_unit_id is None or binding.unit_id is None:
        return None, f"unit_id is not established for role '{role}' variable '{variable}'"
    if observed_unit_id == binding.unit_id:
        if binding.unit_conversion_from is not None:
            return None, (
                f"Unnecessary unit conversion declaration for role '{role}' variable '{variable}'"
            )
        return None, None
    if binding.unit_conversion_from != observed_unit_id:
        return (
            None,
            f"unit_id mismatch for role '{role}' variable '{variable}': expected "
            f"'{binding.unit_id}', observed '{observed_unit_id}', with no matching explicit "
            "conversion source",
        )
    from polisyos.fabric.connectors.types.fixed_units import (
        FixedUnitFactorError,
        resolve_fixed_unit_factor,
    )

    try:
        factor = resolve_fixed_unit_factor(observed_unit_id, binding.unit_id)
    except (FixedUnitFactorError, TypeError, ValueError) as exc:
        return (
            None,
            f"unit conversion is inadmissible for role '{role}' variable '{variable}': "
            f"{type(exc).__name__}",
        )
    return (
        UnitConversionResolution(
            raw_unit_id=factor.raw_unit,
            canonical_unit_id=factor.canonical_unit,
            multiplier=factor.multiplier,
            definition_basis_content_sha256=factor.definition_basis_content_sha256,
            definition_content_sha256=factor.definition_content_sha256,
            transform_ref=factor.transform_ref,
            executor_version=factor.executor_version,
        ),
        None,
    )


def _compare_declared_axis(
    errors: list[str],
    *,
    axis: str,
    role: str,
    variable: str,
    expected: str | None,
    observed: str | None,
) -> None:
    """Require both sides of a transport axis to be declared and equal."""
    if expected is None or observed is None:
        errors.append(
            f"{axis} is not established for role '{role}' variable '{variable}': "
            f"expected '{expected}', observed '{observed}'"
        )
    elif expected != observed:
        errors.append(
            f"{axis} mismatch for role '{role}' variable '{variable}': "
            f"expected '{expected}', observed '{observed}'"
        )


def _is_treatment_var(ast: object, var: str) -> bool:
    """Check whether a variable appears as the estimand treatment."""
    try:
        for ref in ast.collect_distribution_refs():
            if var in ref.intervention_set:
                return True
        if hasattr(ast, "treatment") and ast.treatment == var:
            return True
    except Exception:
        pass
    return False


def _is_outcome_var(ast: object, var: str) -> bool:
    """Check whether a variable appears as an outcome rather than a condition."""
    try:
        if hasattr(ast, "outcome") and ast.outcome == var:
            return True
        for ref in ast.collect_distribution_refs():
            if (
                var in ref.variables
                and var not in ref.conditioning
                and var not in ref.intervention_set
            ):
                return True
    except Exception:
        pass
    return False


def _is_numeric(dtype: str) -> bool:
    dtype_lower = dtype.lower()
    return any(token in dtype_lower for token in ("int", "float", "num", "double", "decimal"))


def _is_binary_compatible(dtype: str) -> bool:
    dtype_lower = dtype.lower()
    # Legacy single-table diagnostics only know the declared dtype, not observed values.
    return any(token in dtype_lower for token in ("int", "bool", "uint", "float", "double"))


__all__ = [
    "DatasetSchema",
    "SchemaColumn",
    "SchemaResolutionReport",
    "SchemaResolver",
    "TransportResolutionReport",
    "UnitConversionResolution",
    "VariableBinding",
]
