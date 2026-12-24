"""Tests for local and role-bound SchemaResolver paths."""

import pytest

from polisyos.foundry.methods.catalog.causal.schema_resolver import (
    DatasetSchema,
    SchemaColumn,
    SchemaResolutionReport,
    SchemaResolver,
    VariableBinding,
)
from polisyos.ir.analytics.estimand import (
    make_backdoor_estimand,
    make_transport_reweight_estimand,
    make_z_transport_estimand,
)

_FIELD_IDS = {
    "X": "policy.input.treatment",
    "Y": "policy.output.outcome",
    "Z": "policy.context.age",
}
_UNIT_IDS = {"X": "unit.binary", "Y": "unit.people", "Z": "unit.index"}
_GRAIN_ID = "observation.row_key"


def _column(
    name: str,
    field_id: str | None,
    unit_id: str | None,
    *,
    dtype: str = "float64",
    time_role: str | None = "observation_time",
) -> SchemaColumn:
    return SchemaColumn(
        name=name,
        field_id=field_id,
        unit_id=unit_id,
        dtype=dtype,
        time_role=time_role,
    )


def _source_schema(*, role: str = "source", dataset_ref: str = "src") -> DatasetSchema:
    return DatasetSchema(
        role=role,
        dataset_ref=dataset_ref,
        columns=(
            _column("policy_exposure", _FIELD_IDS["X"], _UNIT_IDS["X"], dtype="int64"),
            _column("benefit_value", _FIELD_IDS["Y"], _UNIT_IDS["Y"]),
            _column("source_age_band", _FIELD_IDS["Z"], _UNIT_IDS["Z"], dtype="string"),
            _column("observation_key", _GRAIN_ID, "unit.record", dtype="string", time_role=None),
        ),
        grain_field_ids=(_GRAIN_ID,),
        time_granularity="year",
        geo_granularity="country",
    )


def _target_schema(*, dataset_ref: str = "tgt") -> DatasetSchema:
    return DatasetSchema(
        role="target",
        dataset_ref=dataset_ref,
        columns=(
            _column("population_age_band", _FIELD_IDS["Z"], _UNIT_IDS["Z"], dtype="string"),
            _column(
                "target_observation_key",
                _GRAIN_ID,
                "unit.record",
                dtype="string",
                time_role=None,
            ),
        ),
        grain_field_ids=(_GRAIN_ID,),
        time_granularity="year",
        geo_granularity="country",
    )


def _binding(role: str, variable: str) -> VariableBinding:
    return VariableBinding(
        role=role,
        variable=variable,
        semantic_id=_FIELD_IDS[variable],
        unit_id=_UNIT_IDS[variable],
        time_role="observation_time",
        time_granularity="year",
        geo_granularity="country",
        grain_field_ids=(_GRAIN_ID,),
    )


def _reweight_ast():
    return make_transport_reweight_estimand(
        treatment="X",
        outcome="Y",
        reweighting_vars=("Z",),
        source_dataset_ref="src",
        target_dataset_ref="tgt",
    )


def _reweight_bindings() -> tuple[VariableBinding, ...]:
    return (
        _binding("source", "X"),
        _binding("source", "Y"),
        _binding("source", "Z"),
        _binding("target", "Z"),
    )


class TestSchemaResolutionReport:
    def test_frozen_model(self):
        report = SchemaResolutionReport()
        with pytest.raises(Exception):
            report.is_feasible = False

    def test_extra_fields_forbidden(self):
        with pytest.raises(Exception):
            SchemaResolutionReport(nonexistent_field="oops")

    def test_defaults_are_feasible(self):
        report = SchemaResolutionReport()
        assert report.is_feasible is True
        assert report.missing_variables == []
        assert report.type_mismatches == []


def test_transport_dtos_are_frozen_and_reject_extra_fields() -> None:
    column = _column("value", "semantic.value", "unit.count")
    with pytest.raises(Exception):
        column.name = "renamed"
    with pytest.raises(Exception):
        SchemaColumn(name="value", field_id="semantic.value", extra="unexpected")


def test_legacy_single_table_resolution_keeps_name_matching_local() -> None:
    ast = make_backdoor_estimand(
        treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
    )
    report = SchemaResolver().resolve(
        ast,
        df_columns=["x", "y", "z"],
        df_dtypes={"x": "float64", "y": "float64", "z": "float64"},
    )
    assert report.is_feasible
    assert report.resolved_variables == {"X": "x", "Y": "y", "Z": "z"}


def test_legacy_single_table_resolution_rejects_ambiguous_casefold_match() -> None:
    ast = make_backdoor_estimand(treatment="Treat", outcome="Outcome", adjustment_set=("Context",))
    report = SchemaResolver().resolve(
        ast,
        df_columns=["treat", "TREAT", "outcome", "context"],
        df_dtypes={
            "treat": "float64",
            "TREAT": "float64",
            "outcome": "float64",
            "context": "float64",
        },
    )
    assert not report.is_feasible
    assert "Treat" in report.missing_variables
    assert any("ambiguous" in issue for issue in report.type_mismatches)


def test_legacy_single_table_resolution_reports_outcome_type_mismatch() -> None:
    ast = make_backdoor_estimand(
        treatment="X", outcome="Y", adjustment_set=("Z",), dataset_ref="ds1"
    )
    report = SchemaResolver().resolve(
        ast,
        df_columns=["X", "Y", "Z"],
        df_dtypes={"X": "int64", "Y": "object", "Z": "float64"},
    )
    assert not report.is_feasible
    assert any("Outcome variable 'Y'" in issue for issue in report.type_mismatches)


def test_legacy_multi_domain_is_explicitly_limited() -> None:
    ast = _reweight_ast()
    report = SchemaResolver().resolve_multi_domain(
        ast,
        source_columns=["X", "Y", "Z"],
        target_columns=["Z"],
        source_dtypes={"X": "int64", "Y": "float64", "Z": "string"},
        target_dtypes={"Z": "string"},
    )
    assert not report.is_feasible
    assert report.resolved_variables == {}
    assert report.limitations == ["legacy_multi_domain_limited_use_resolve_transport"]
    assert any(
        "cannot establish factor roles or semantic ids" in issue for issue in report.type_mismatches
    )


def test_transport_resolves_by_explicit_ids_and_keeps_source_target_maps_separate() -> None:
    ast = _reweight_ast()
    source = _source_schema()
    target = _target_schema()
    shuffled_source = source.model_copy(update={"columns": tuple(reversed(source.columns))})
    shuffled_target = target.model_copy(update={"columns": tuple(reversed(target.columns))})

    report = SchemaResolver().resolve_transport(
        ast,
        shuffled_source,
        shuffled_target,
        variable_bindings=_reweight_bindings(),
    )

    assert report.is_feasible
    assert report.source.resolved_variables == {
        "X": "policy_exposure",
        "Y": "benefit_value",
        "Z": "source_age_band",
    }
    assert report.target.resolved_variables == {"Z": "population_age_band"}
    assert "observation_key" not in report.source.resolved_variables.values()
    assert "X" not in report.target.resolved_variables
    assert "Y" not in report.target.resolved_variables


@pytest.mark.parametrize(
    ("role", "variable"),
    [("source", "X"), ("source", "Y"), ("source", "Z"), ("target", "Z")],
)
def test_transport_blocks_each_missing_required_x_y_z_only_on_its_side(
    role: str, variable: str
) -> None:
    ast = _reweight_ast()
    source = _source_schema()
    target = _target_schema()
    if role == "source":
        source = source.model_copy(
            update={
                "columns": tuple(
                    column for column in source.columns if column.field_id != _FIELD_IDS[variable]
                )
            }
        )
    else:
        target = target.model_copy(
            update={
                "columns": tuple(
                    column for column in target.columns if column.field_id != _FIELD_IDS[variable]
                )
            }
        )

    report = SchemaResolver().resolve_transport(
        ast,
        source,
        target,
        variable_bindings=_reweight_bindings(),
    )

    assert not report.is_feasible
    affected = report.source if role == "source" else report.target
    unaffected = report.target if role == "source" else report.source
    assert variable in affected.missing_variables
    assert unaffected.is_feasible


def test_transport_does_not_fall_back_to_same_display_name_without_field_id() -> None:
    source = _source_schema()
    source_columns = tuple(
        column.model_copy(update={"name": "X", "field_id": "other.treatment"})
        if column.field_id == _FIELD_IDS["X"]
        else column
        for column in source.columns
    )
    source = source.model_copy(update={"columns": source_columns})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not report.is_feasible
    assert "X" in report.source.missing_variables
    assert "X" not in report.source.resolved_variables


def test_transport_accepts_only_explicit_pinned_compatible_unit_conversion() -> None:
    source = _source_schema()
    source_columns = tuple(
        column.model_copy(update={"unit_id": "km"})
        if column.field_id == _FIELD_IDS["Y"]
        else column
        for column in source.columns
    )
    bindings = list(_reweight_bindings())
    bindings[1] = bindings[1].model_copy(update={"unit_id": "m", "unit_conversion_from": "km"})
    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source.model_copy(update={"columns": source_columns}),
        _target_schema(),
        variable_bindings=tuple(bindings),
    )
    assert report.is_feasible
    conversion = report.source.unit_conversions["Y"]
    assert conversion.raw_unit_id == "km"
    assert conversion.canonical_unit_id == "m"
    assert conversion.multiplier == "1000"
    assert conversion.transform_ref == "fabric://units/fixed-multiplicative/v1"
    assert report.target.unit_conversions == {}


def test_transport_refuses_incompatible_explicit_unit_conversion() -> None:
    source = _source_schema()
    source_columns = tuple(
        column.model_copy(update={"unit_id": "hour"})
        if column.field_id == _FIELD_IDS["Y"]
        else column
        for column in source.columns
    )
    bindings = list(_reweight_bindings())
    bindings[1] = bindings[1].model_copy(update={"unit_id": "m", "unit_conversion_from": "hour"})
    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source.model_copy(update={"columns": source_columns}),
        _target_schema(),
        variable_bindings=tuple(bindings),
    )
    assert not report.is_feasible
    assert report.source.unit_conversions == {}
    assert any(
        "unit conversion is inadmissible" in issue for issue in report.source.type_mismatches
    )


def test_transport_rejects_unit_mismatch_even_when_field_id_matches() -> None:
    source = _source_schema()
    source_columns = tuple(
        column.model_copy(update={"unit_id": "unit.usd"})
        if column.field_id == _FIELD_IDS["Y"]
        else column
        for column in source.columns
    )
    source = source.model_copy(update={"columns": source_columns})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not report.is_feasible
    assert report.source.resolved_variables["Y"] == "benefit_value"
    assert any("unit_id mismatch" in issue for issue in report.source.type_mismatches)


def test_transport_rejects_shared_variable_unit_disagreement_across_roles() -> None:
    bindings = list(_reweight_bindings())
    bindings[-1] = bindings[-1].model_copy(update={"unit_id": "unit.people"})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        _source_schema(),
        _target_schema(),
        variable_bindings=tuple(bindings),
    )

    assert not report.is_feasible
    assert any("Shared variable 'Z'" in issue for issue in report.source.type_mismatches)
    assert any("Shared variable 'Z'" in issue for issue in report.target.type_mismatches)


def test_transport_requires_explicit_experimental_role_for_z_transport() -> None:
    ast = make_z_transport_estimand(
        treatment="X",
        outcome="Y",
        z_vars=("Z",),
        source_dataset_ref="src",
        target_dataset_ref="tgt",
    )
    bindings = (
        _binding("experimental", "X"),
        _binding("experimental", "Y"),
        _binding("experimental", "Z"),
        _binding("target", "Z"),
    )
    accepted = SchemaResolver().resolve_transport(
        ast,
        _source_schema(role="experimental"),
        _target_schema(),
        variable_bindings=bindings,
    )
    refused_alias = SchemaResolver().resolve_transport(
        ast,
        _source_schema(role="source"),
        _target_schema(),
        variable_bindings=bindings,
    )

    assert accepted.is_feasible
    assert not refused_alias.is_feasible
    assert {"X", "Y", "Z"}.issubset(refused_alias.source.missing_variables)
    assert any(
        "does not cover AST distribution role 'experimental'" in issue
        for issue in refused_alias.source.type_mismatches
    )


@pytest.mark.parametrize(
    ("axis", "missing_side"),
    [
        ("unit_id", "expected"),
        ("unit_id", "observed"),
        ("time_role", "expected"),
        ("time_role", "observed"),
        ("time_granularity", "expected"),
        ("time_granularity", "observed"),
        ("geo_granularity", "expected"),
        ("geo_granularity", "observed"),
    ],
)
def test_transport_never_treats_missing_axes_as_equal(axis: str, missing_side: str) -> None:
    bindings = list(_reweight_bindings())
    source = _source_schema()
    expected_binding = next(
        binding for binding in bindings if binding.role == "source" and binding.variable == "X"
    )
    if missing_side == "expected":
        bindings[0] = expected_binding.model_copy(update={axis: None})
    elif axis in {"unit_id", "time_role"}:
        source_columns = tuple(
            column.model_copy(update={axis: None}) if column.field_id == _FIELD_IDS["X"] else column
            for column in source.columns
        )
        source = source.model_copy(update={"columns": source_columns})
    else:
        source = source.model_copy(update={axis: None})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source,
        _target_schema(),
        variable_bindings=tuple(bindings),
    )

    assert not report.is_feasible
    assert any(f"{axis} is not established" in issue for issue in report.source.type_mismatches)


@pytest.mark.parametrize(
    ("axis", "observed"),
    [
        ("time_role", "valid_time"),
        ("time_granularity", "quarter"),
        ("geo_granularity", "region"),
        ("grain_field_ids", ("other.row_key",)),
    ],
)
def test_transport_rejects_declared_axis_mismatches(axis: str, observed: object) -> None:
    source = _source_schema()
    if axis == "time_role":
        columns = tuple(
            column.model_copy(update={axis: observed})
            if column.field_id == _FIELD_IDS["X"]
            else column
            for column in source.columns
        )
        source = source.model_copy(update={"columns": columns})
    else:
        source = source.model_copy(update={axis: observed})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not report.is_feasible
    mismatch_name = "Grain mismatch" if axis == "grain_field_ids" else f"{axis} mismatch"
    assert any(mismatch_name in issue for issue in report.source.type_mismatches)


def test_transport_rejects_missing_observed_grain_keys() -> None:
    source = _source_schema().model_copy(update={"grain_field_ids": ()})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not report.source.is_feasible
    assert any("Grain keys are not established" in issue for issue in report.source.type_mismatches)


def test_transport_rejects_duplicated_expected_grain_keys() -> None:
    bindings = list(_reweight_bindings())
    bindings[0] = bindings[0].model_copy(update={"grain_field_ids": (_GRAIN_ID, _GRAIN_ID)})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        _source_schema(),
        _target_schema(),
        variable_bindings=tuple(bindings),
    )

    assert not report.source.is_feasible
    assert any(
        "Expected grain keys are duplicated" in issue for issue in report.source.type_mismatches
    )


def test_transport_requires_grain_keys_to_exist_as_physical_fields() -> None:
    source = _source_schema()
    source = source.model_copy(
        update={
            "columns": tuple(column for column in source.columns if column.field_id != _GRAIN_ID)
        }
    )

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        source,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not report.is_feasible
    assert any(
        "grain field_id 'observation.row_key'" in issue for issue in report.source.type_mismatches
    )
    assert "observation_key" not in report.source.resolved_variables.values()
    assert "observation.row_key" not in report.source.missing_variables


def test_transport_rejects_missing_or_duplicated_declared_grain_keys() -> None:
    bindings = list(_reweight_bindings())
    bindings[0] = bindings[0].model_copy(update={"grain_field_ids": ()})
    missing_expected = SchemaResolver().resolve_transport(
        _reweight_ast(),
        _source_schema(),
        _target_schema(),
        variable_bindings=tuple(bindings),
    )
    duplicated = _source_schema().model_copy(update={"grain_field_ids": (_GRAIN_ID, _GRAIN_ID)})
    duplicate_report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        duplicated,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not missing_expected.source.is_feasible
    assert any(
        "Grain keys are not established" in issue
        for issue in missing_expected.source.type_mismatches
    )
    assert not duplicate_report.source.is_feasible
    assert any(
        "grain field ids are duplicated" in issue
        for issue in duplicate_report.source.type_mismatches
    )


def test_transport_rejects_one_field_id_assigned_to_two_variables() -> None:
    bindings = list(_reweight_bindings())
    bindings[1] = bindings[1].model_copy(update={"semantic_id": _FIELD_IDS["X"]})

    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        _source_schema(),
        _target_schema(),
        variable_bindings=tuple(bindings),
    )

    assert not report.source.is_feasible
    assert {"X", "Y"}.issubset(report.source.missing_variables)
    assert any("assigned to multiple variables" in issue for issue in report.source.type_mismatches)


def test_transport_rejects_ambiguous_bindings_and_duplicate_schema_fields() -> None:
    conflicting_binding = _binding("source", "X").model_copy(update={"semantic_id": "policy.other"})
    bindings = (*_reweight_bindings(), conflicting_binding)
    ambiguous_binding_report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        _source_schema(),
        _target_schema(),
        variable_bindings=bindings,
    )
    source = _source_schema()
    duplicate_x = next(column for column in source.columns if column.field_id == _FIELD_IDS["X"])
    duplicate_field_schema = source.model_copy(update={"columns": (*source.columns, duplicate_x)})
    duplicate_field_report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        duplicate_field_schema,
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not ambiguous_binding_report.source.is_feasible
    assert "X" in ambiguous_binding_report.source.missing_variables
    assert any(
        "binding for role 'source' and variable 'X' is ambiguous" in issue
        for issue in ambiguous_binding_report.source.type_mismatches
    )
    assert not duplicate_field_report.source.is_feasible
    assert "X" in duplicate_field_report.source.missing_variables
    assert any(
        "Field id 'policy.input.treatment' is ambiguous" in issue
        for issue in duplicate_field_report.source.type_mismatches
    )


def test_transport_requires_exact_dataset_refs() -> None:
    report = SchemaResolver().resolve_transport(
        _reweight_ast(),
        _source_schema(dataset_ref="other-source"),
        _target_schema(),
        variable_bindings=_reweight_bindings(),
    )

    assert not report.is_feasible
    assert {"X", "Y", "Z"}.issubset(report.source.missing_variables)
    assert any("does not match AST ref 'src'" in issue for issue in report.source.type_mismatches)
