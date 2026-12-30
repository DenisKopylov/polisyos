"""Run a supplied transport formula against each table in its own role."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import numpy as np
import pytest

from polisyos.core.artifacts import FileSystemCAS, ensure_ir_artifact_store
from polisyos.fabric.connectors.contracts import (
    DataSchema,
    FieldSpec,
    SchemaType,
    SchemaVersion,
)
from polisyos.fabric.connectors.contracts._schema_types import GeoGranularity, TimeGranularity
from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine
from polisyos.foundry.methods.catalog.causal.causal_engine.transport_inputs import (
    TransportInputs,
    TransportTable,
    prepare_transport_inputs,
)
from polisyos.foundry.methods.catalog.causal.density_ratio import DensityRatioEstimator
from polisyos.foundry.methods.catalog.causal.id_engine import (
    IdentificationResult,
    IdentificationStatus,
)
from polisyos.foundry.methods.catalog.causal.schema_resolver import VariableBinding
from polisyos.ir.analytics.estimand import (
    DistributionDomain,
    DistributionRef,
    EstimandAST,
    ProductNode,
    SumNode,
)
from polisyos.ir.analytics.evidence_bundle import (
    load_causal_evidence_bundle,
    persist_causal_evidence_bundle,
)
from polisyos.ir.analytics.negative_certificate import BlockingType
from polisyos.ir.kernel.units import UnitRef
from tests.unit.foundry.methods.test_causal_engine_integration import make_dag

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from polisyos.ir.analytics.evidence_bundle import EvidenceBundle
    from polisyos.ir.analytics.negative_certificate import NegativeCertificate

_GRAPH = make_dag([("Z", "X"), ("X", "Y"), ("Z", "Y")])
_Z = frozenset({"Z"})
_MEANING = {"X": "measure.treated", "Y": "measure.output", "Z": "measure.size"}
_UNITS = {"X": "binary", "Y": "count", "Z": "persons"}
_GRAIN = ("row.event", "row.period", "row.region")


def _transport_estimand() -> EstimandAST:
    # Given the same conditional response mechanism at each Z, standardize
    # the observational source response over the target's covariate law.
    return EstimandAST(
        query_str="P*(Y|do(X))",
        root=SumNode(
            summation_vars=("Z",),
            operand=ProductNode(
                factors=(
                    DistributionRef(
                        variables=("Y",),
                        conditioning=("X", "Z"),
                        domain=DistributionDomain.SOURCE,
                        dataset_ref="source",
                    ),
                    DistributionRef(
                        variables=("Z",),
                        domain=DistributionDomain.TARGET,
                        dataset_ref="target",
                    ),
                )
            ),
        ),
        treatment="X",
        outcome="Y",
        all_variables=("X", "Y", "Z"),
        identification_method="transport_reweight",
    )


def _run_from_transport_formula(
    engine: CausalEngine,
    *,
    transport_inputs: TransportInputs | None,
    data_dict: dict[str, Any] | None = None,
) -> tuple[Any, EvidenceBundle, NegativeCertificate | None]:
    # Supply the post-identification fixture at the boundary. The native
    # identifier does not currently produce this two-population formula.
    ast = _transport_estimand()
    supplied = IdentificationResult(
        status=IdentificationStatus.IDENTIFIED,
        estimand_ast=ast,
        hedge_certificate=None,
        trace=["Test supplied the observational transport formula."],
        required_distributions=ast.collect_distribution_refs(),
        query_str=ast.query_str,
    )
    with patch.object(engine, "identify", return_value=supplied):
        return engine.run("X", "Y", _GRAPH, transport_inputs=transport_inputs, data_dict=data_dict)


def _observations(*, experimental_source: bool = False) -> TransportInputs:
    common = (
        FieldSpec(name="event_id", field_id=_GRAIN[0], data_type=SchemaType.INT64),
        FieldSpec(name="period", field_id=_GRAIN[1], data_type=SchemaType.DATE),
        FieldSpec(name="region", field_id=_GRAIN[2], data_type=SchemaType.STRING),
    )

    source_role = "experimental" if experimental_source else "source"

    def table(is_source: bool) -> TransportTable:
        names = {"X": "treated", "Y": "output", "Z": "size"} if is_source else {"Z": "workers"}
        columns = tuple(
            FieldSpec(name=col, field_id=_MEANING[v], unit=_UNITS[v], data_type=SchemaType.INT64)
            for v, col in names.items()
        )
        schema = DataSchema(
            schema_id="test.panel",
            version=SchemaVersion(1, 0, 0),
            fields=(*common, *columns),
            primary_key=("event_id",),
            grain_dims=("event_id", "period", "region"),
            time_dimension="period",
            time_granularity=TimeGranularity.ANNUAL,
            geo_dimension="region",
            geo_granularity=GeoGranularity.REGION,
        )
        rows = []
        for i in range(6 if is_source else 4):
            row = {"event_id": i, "period": "2025-01-01", "region": "UA-30"}
            if is_source:
                row.update(treated=i % 2, output=30 + i, size=1 + i // 2)
            else:
                row.update(workers=2 + i // 2)
            rows.append(row)
        return TransportTable(
            role=source_role if is_source else "target",
            dataset_ref="source" if is_source else "target",
            rows=tuple(rows),
            data_schema=schema,
            time_role="observation_time",
        )

    bindings = tuple(
        VariableBinding(
            role=role,
            variable=v,
            semantic_id=_MEANING[v],
            unit_id=_UNITS[v],
            time_role="observation_time",
            time_granularity="annual",
            geo_granularity="region",
            grain_field_ids=_GRAIN,
        )
        for role, variables in ((source_role, "XYZ"), ("target", "Z"))
        for v in variables
    )
    return TransportInputs(source=table(True), target=table(False), variable_bindings=bindings)


def test_transport_formula_projects_each_population_and_reopens_scope(tmp_path: Path) -> None:
    inputs = _observations()
    engine = CausalEngine(registry=None)
    projection, state = prepare_transport_inputs(_transport_estimand(), inputs, "X", "Y")
    assert state is not None and projection.is_feasible
    assert state["outcome"].tolist() == [30, 31, 32, 33, 34, 35]
    assert state["treatment"].tolist() == [0, 1, 0, 1, 0, 1]
    assert state["X_source"].tolist() == [[1], [1], [2], [2], [3], [3]]
    assert state["X_target"].tolist() == [[2], [2], [3], [3]]
    from polisyos.foundry.methods.catalog.causal.kernel_methods import FitDensityRatio

    assert state["target_covariates"] is state["X_target"]
    shifted = FitDensityRatio.pure_step(
        state,
        {
            "kernel_spec": {
                "estimand_hash": projection.source.projected_sha256,
                "variable_roles": {"treatment": ("X",), "outcome": ("Y",), "covariates": ("Z",)},
                "template": "transport_cme",
                "target_representation": "mean_embedding",
                "output_kernel": {"name": "rbf"},
            }
        },
    )["density_ratio_weights"]
    assert len(shifted) == 6 and not np.allclose(shifted, 1.0)
    assert shifted[-1] > shifted[0]
    weights = DensityRatioEstimator.pure_step(state, {})
    assert len(weights["weights"]) == 6 and np.isfinite(weights["weights"]).all()
    assert (weights["diagnostics"]["n_source"], weights["diagnostics"]["n_target"]) == (6, 4)
    reordered = inputs.model_copy(
        update={
            k: t.model_copy(update={"rows": tuple(reversed(t.rows))})
            for k, t in (("source", inputs.source), ("target", inputs.target))
        }
    )
    _, bundle, negative = _run_from_transport_formula(engine, transport_inputs=reordered)
    assert negative is None and bundle.compilation_steps
    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas"))
    ref = persist_causal_evidence_bundle(store, bundle)
    reopened = load_causal_evidence_bundle(store, ref)
    assert reopened.method_config["schema_resolution"] == projection.model_dump(mode="json")
    assert reopened.method_config["schema_resolution"]["target"]["columns"] == {"Z": "workers"}
    assert {p.dataset_ref: p.n_obs for p in reopened.data_provenance} == {"source": 6, "target": 4}
    assert reopened.diagnostic_scores["schema_feasible"] == 1.0


def test_covariate_experiment_cannot_supply_a_two_population_transport_plan() -> None:
    engine = CausalEngine(registry=None)
    result = engine.identify("X", "Y", _GRAPH, z_interventions=_Z)
    assert isinstance(result, IdentificationResult)
    assert result.status is IdentificationStatus.IDENTIFIED
    assert result.required_distributions
    assert {ref.domain for ref in result.required_distributions} == {DistributionDomain.SOURCE}
    assert all(not ref.intervention_set for ref in result.required_distributions)

    effect, bundle, negative = engine.run(
        "X",
        "Y",
        _GRAPH,
        z_interventions=_Z,
        transport_inputs=_observations(experimental_source=True),
    )
    assert effect is None and negative is not None
    assert negative.blocking_type == BlockingType.MISSING_DISTRIBUTION
    assert not bundle.compilation_steps and not bundle.estimation_steps
    assert negative.quantitative_diagnostics["type_mismatches"] == [
        "Transport requires two role-bound tables without alternate arrays."
    ]


def test_experimental_table_cannot_supply_the_observational_source_law() -> None:
    effect, bundle, negative = _run_from_transport_formula(
        CausalEngine(registry=None), transport_inputs=_observations(experimental_source=True)
    )
    assert effect is None and negative is not None
    assert not bundle.compilation_steps and not bundle.estimation_steps
    assert (
        "source schema role 'experimental' does not cover AST distribution role 'source'"
        in bundle.method_config["schema_resolution"]["source_resolution"]["type_mismatches"]
    )


def test_transport_applies_source_and_target_unit_maps_before_real_estimator() -> None:
    inputs = _observations()
    source_fields = tuple(
        field.model_copy(update={"unit": UnitRef(unit_id="km")}) if field.name == "size" else field
        for field in inputs.source.data_schema.fields
    )
    target_fields = tuple(
        field.model_copy(update={"unit": UnitRef(unit_id="m")})
        if field.name == "workers"
        else field
        for field in inputs.target.data_schema.fields
    )
    source = inputs.source.model_copy(
        update={
            "data_schema": inputs.source.data_schema.model_copy(update={"fields": source_fields})
        }
    )
    target = inputs.target.model_copy(
        update={
            "data_schema": inputs.target.data_schema.model_copy(update={"fields": target_fields})
        }
    )
    bindings = tuple(
        binding.model_copy(update={"unit_id": "m", "unit_conversion_from": "km"})
        if binding.role == "source" and binding.variable == "Z"
        else binding.model_copy(update={"unit_id": "m"})
        if binding.role == "target" and binding.variable == "Z"
        else binding
        for binding in inputs.variable_bindings
    )
    converted = inputs.model_copy(
        update={"source": source, "target": target, "variable_bindings": bindings}
    )
    report, state = prepare_transport_inputs(_transport_estimand(), converted, "X", "Y")
    assert state is not None and report.is_feasible
    assert report.source is not None and report.target is not None
    assert report.source.unit_conversions["Z"].multiplier == "1000"
    assert report.target.unit_conversions == {}
    assert state["X_source"].tolist() == [[1000], [1000], [2000], [2000], [3000], [3000]]
    assert state["X_target"].tolist() == [[2], [2], [3], [3]]
    from polisyos.foundry.methods.catalog.causal.kernel_methods import FitDensityRatio

    shifted = FitDensityRatio.pure_step(
        state,
        {
            "kernel_spec": {
                "estimand_hash": report.source.projected_sha256,
                "variable_roles": {
                    "treatment": ("X",),
                    "outcome": ("Y",),
                    "covariates": ("Z",),
                },
                "template": "transport_cme",
                "target_representation": "mean_embedding",
                "output_kernel": {"name": "rbf"},
            }
        },
    )["density_ratio_weights"]
    assert len(shifted) == 6
    assert np.isfinite(shifted).all()
    assert report.source.schema_hash != report.target.schema_hash
    assert "size" in report.source.columns.values()
    assert "workers" in report.target.columns.values()


@pytest.mark.parametrize(
    "change",
    [
        "treated",
        "output",
        "size",
        "workers",
        "region",
        "missing",
        "unit",
        "meaning",
        "grain",
        "role",
        "time",
        "duplicate",
        "alternate",
        "absent",
    ],
)
def test_transport_refuses_only_affected_query(change: str) -> None:
    inputs = _observations()
    engine = CausalEngine(registry=None)
    target = inputs.target
    schema = target.data_schema
    if change in {"treated", "output", "size", "workers", "region", "missing", "duplicate"}:
        on_source = change in {"treated", "output", "size"}
        selected = inputs.source if on_source else inputs.target
        rows = [dict(row) for row in selected.rows]
        if change == "duplicate":
            rows.append(dict(rows[0]))
        elif change == "missing":
            rows[0]["workers"] = None
        else:
            rows[0].pop(change)
        replacement = selected.model_copy(update={"rows": tuple(rows)})
        inputs = inputs.model_copy(update={"source" if on_source else "target": replacement})
    else:
        if change in {"unit", "meaning"}:
            update = {"unit": "hours"} if change == "unit" else {"field_id": "measure.turnover"}
            old = schema.fields[-1]
            field = FieldSpec.model_validate({**old.model_dump(), **update})
            schema = schema.model_copy(update={"fields": (*schema.fields[:-1], field)})
        if change == "grain":
            schema = schema.model_copy(update={"time_granularity": TimeGranularity.QUARTERLY})
        target = target.model_copy(update={"data_schema": schema})
        if change == "time":
            target = target.model_copy(update={"time_role": "publication_time"})
        if change == "role":
            target = target.model_copy(update={"role": "source"})
        inputs = inputs.model_copy(update={"target": target})
    effect, bundle, negative = _run_from_transport_formula(
        engine,
        transport_inputs=None if change == "absent" else inputs,
        data_dict={"X_source": np.ones((6, 1)), "X_target": np.ones((4, 1))}
        if change == "alternate"
        else None,
    )
    assert effect is None and negative is not None
    assert negative.blocking_type == BlockingType.MISSING_DISTRIBUTION
    assert not bundle.compilation_steps and not bundle.estimation_steps
    assert bundle.diagnostic_scores["schema_feasible"] == 0.0
    _, other, refusal = engine.run("X", "Y", make_dag([("X", "Y")]))
    assert refusal is None and other.compilation_steps


def test_schema_refusal_closes_persisted_readiness_for_large_samples(tmp_path: Path) -> None:
    from polisyos.ir.analytics.causal import load_data_readiness_report

    store = FileSystemCAS(tmp_path / "cas")
    engine = CausalEngine(registry=None, artifact_store=store)
    _, bundle, cert = engine.run(
        "X",
        "Y",
        _GRAPH,
        n_obs=1_000,
        df_columns=["X", "Y"],
        df_dtypes={"X": "int64", "Y": "float64"},
    )
    assert cert is not None and bundle.negative_certificate_ref is not None
    assert bundle.data_readiness_report_ref is not None
    readiness = load_data_readiness_report(
        ensure_ir_artifact_store(store),
        bundle.data_readiness_report_ref,
    )
    assert readiness.decision == "block"
    assert not readiness.can_compile_estimation and not readiness.can_run_estimation
    assert "required_observations_unavailable" in readiness.blocking_reasons


@pytest.mark.parametrize(
    "mutation",
    ["precision", "duplicate_grain", "swap_role", "swap_id", "unknown_region", "undeclared_time"],
)
def test_role_and_value_identity_before_estimator(mutation: str) -> None:
    inputs = _observations()
    target = inputs.target
    schema = target.data_schema
    rows = [dict(r) for r in target.rows]
    if mutation == "precision":
        rows[0]["workers"] = 2**53 + 1
    elif mutation == "swap_role":
        schema = schema.model_copy(update={"time_dimension": "region", "geo_dimension": "period"})
    elif mutation == "swap_id":
        event, time, place, size = schema.fields
        schema = schema.model_copy(
            update={
                "fields": (
                    event,
                    time.model_copy(update={"field_id": place.field_id}),
                    place.model_copy(update={"field_id": time.field_id}),
                    size,
                )
            }
        )
    elif mutation == "unknown_region":
        rows[0]["region"] = "unknown"
    elif mutation == "undeclared_time":
        target = target.model_copy(update={"time_role": "unknown"})
    else:
        # Distinct row IDs are insufficient when a table declares one row per region/year.
        source = inputs.source
        schema = schema.model_copy(update={"grain_dims": ("period", "region")})
        inputs = inputs.model_copy(
            update={
                "source": source.model_copy(
                    update={
                        "data_schema": source.data_schema.model_copy(
                            update={"grain_dims": schema.grain_dims}
                        )
                    }
                ),
                "variable_bindings": tuple(
                    b.model_copy(update={"grain_field_ids": _GRAIN[1:]})
                    for b in inputs.variable_bindings
                ),
            }
        )
    target = target.model_copy(update={"data_schema": schema, "rows": tuple(rows)})
    engine = CausalEngine(registry=None)
    _, bundle, negative = _run_from_transport_formula(
        engine,
        transport_inputs=inputs.model_copy(update={"target": target}),
    )
    assert negative is not None and not bundle.compilation_steps
    if mutation == "duplicate_grain":
        assert (
            "Duplicate observation at the declared grain"
            in bundle.method_config["schema_resolution"]["type_mismatches"]
        )


@pytest.mark.parametrize("separated", [False, True])
def test_observed_overlap_controls_transport_formula_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separated: bool
) -> None:
    from polisyos.ir.analytics.causal import load_data_readiness_report

    observations = _observations()

    def expand(table: TransportTable) -> TransportTable:
        rows = []
        for sample in range(120):
            for row in table.rows:
                copy = dict(row, event_id=sample * 10 + row["event_id"])
                if separated and "treated" in row:
                    copy["treated"] = int(row["size"] > 1)
                rows.append(copy)
        return table.model_copy(update={"rows": tuple(rows)})

    inputs = observations.model_copy(
        update={"source": expand(observations.source), "target": expand(observations.target)}
    )
    executed: list[tuple[int, int]] = []
    calculate = DensityRatioEstimator.pure_step

    def watch(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        result = calculate(state, params)
        diagnostic = result["diagnostics"]
        executed.append((diagnostic["n_source"], diagnostic["n_target"]))
        return result

    class Registry:
        def get(self, method: str) -> type[DensityRatioEstimator]:
            if method == "causal.transport.density_ratio@1.0.0":
                return DensityRatioEstimator
            raise KeyError(method)

    monkeypatch.setattr(DensityRatioEstimator, "pure_step", staticmethod(watch))
    store = FileSystemCAS(tmp_path / "cas")
    engine = CausalEngine(registry=Registry(), artifact_store=store)
    effect, bundle, negative = _run_from_transport_formula(engine, transport_inputs=inputs)
    assert negative is None
    assert bundle.data_readiness_report_ref is not None
    readiness = load_data_readiness_report(
        ensure_ir_artifact_store(store), bundle.data_readiness_report_ref
    )
    assert "positivity_parse_failed" not in readiness.warnings
    assert readiness.positivity is not None and readiness.positivity.n_obs == 720
    if separated:
        assert readiness.decision == "block" and "low_overlap_score" in readiness.blocking_reasons
        assert not readiness.can_run_estimation and not executed and effect is None
    else:
        assert readiness.can_run_estimation and not readiness.blocking_reasons
        assert executed and set(executed) == {(720, 480)}
        assert "measurement_quality_unknown" in readiness.warnings


@pytest.mark.parametrize("broken", ["source", "target"])
def test_refused_query_retains_other_population_in_persisted_provenance(
    tmp_path: Path, broken: str
) -> None:
    inputs = _observations()
    table = inputs.source if broken == "source" else inputs.target
    rows = [dict(row) for row in table.rows]
    rows[0].pop("size" if broken == "source" else "workers")
    inputs = inputs.model_copy(update={broken: table.model_copy(update={"rows": tuple(rows)})})
    _, bundle, negative = _run_from_transport_formula(
        CausalEngine(registry=None), transport_inputs=inputs
    )
    assert negative is not None and not bundle.compilation_steps
    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas"))
    reopened = load_causal_evidence_bundle(store, persist_causal_evidence_bundle(store, bundle))
    observed = {p.dataset_ref: (p.availability_status, p.n_obs) for p in reopened.data_provenance}
    other = "target" if broken == "source" else "source"
    assert observed[broken] == ("unavailable", None)
    assert observed[other] == ("available", 4 if broken == "source" else 6)
    report = reopened.method_config["schema_resolution"]
    assert not report[broken + "_resolution"]["is_feasible"]
    assert report[other + "_resolution"]["is_feasible"]
