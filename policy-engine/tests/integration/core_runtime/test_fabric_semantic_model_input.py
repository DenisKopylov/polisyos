"""One retained Fabric capture feeds the existing candidate Foundry port."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.control import FetchPlan
from polisyos.core.contracts.foundry import FoundryInputBindingRule
from polisyos.core.contracts.model_input_requirements import (
    ModelInputPortDeclaration,
    load_model_input_obligation,
    persist_model_input_port_declaration,
)
from polisyos.core.contracts.semantic_input_binding import (
    ResolvedInputBindingManifest,
    ResolvedMeasurementInput,
    persist_resolved_input_binding_manifest,
)
from polisyos.core.contracts.variable_binding import (
    FabricMeasurementOccurrence,
    SelectedVariableBindingRef,
    VariableRepresentationRef,
    load_scoped_measurement_occurrence,
    load_variable_representation,
    replay_fabric_measurement_value,
    variable_representation_manifest_inputs,
)
from polisyos.core.security import tenant_scope
from polisyos.data_forge.domains.catalog.batch.graph_builder import build_graph
from polisyos.data_forge.domains.catalog.knowledge.measurement_binding import _persist_occurrence
from polisyos.data_forge.domains.catalog.knowledge.types import (
    DatasetAccess,
    DatasetCoverage,
    DatasetQuality,
    DatasetRecord,
    DistributionRecord,
)
from polisyos.data_forge.read_api import catalog
from polisyos.fabric.connectors.contracts import (
    ConnectorSchemaContract,
    MeasurementObservationRoleMap,
)
from polisyos.fabric.connectors.profiles import SourceProfile, SourceProfileRegistry
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.connectors.sources import FileTabularConnector
from polisyos.fabric.connectors.sources._contracts import build_builtin_contract_registry
from polisyos.fabric.retrieval.providers import resolve_retrieval_providers
from polisyos.fabric.retrieval.service import RetrievalService
from polisyos.foundry.data_plane.bindings import (
    build_input_bindings,
    load_input_bindings,
    reconcile_semantic_input_bindings,
)
from polisyos.foundry.execute import load_state_snapshot
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.runtime.quality.data_forge_binding import (
    MeasurementRootProducer,
    build_fabric_measurement_requirement,
    persist_measurement_root_data_snapshot,
    resolve_measurement_root_evidence,
)
from tests._helpers.measurement_execution_binding import measurement_execution_binding
from tests._helpers.program_graph_tax_subsidy_input import (
    derive_selected_program_graph_input_interface,
    execute_program_graph_tax_subsidy_input_case,
    preflight_selected_program_graph_inputs,
    prepare_program_graph_tax_subsidy_input_case,
    selected_program_graph_input_context,
)
from tests.integration.core_runtime.test_registered_sql_semantic_bindings import _withheld
from tests.unit.runtime.quality.test_generation_cycle import _problem
from tests.unit.runtime.quality.test_model_input_requirements import _opening_stock_port

METRIC = "test.treasury.opening-stock"
TENANT = "fabric-candidate-model-input"
CELL = "fabric-candidate-cell"


@dataclass(frozen=True, slots=True)
class _FileMeasurement:
    catalog_id: str
    value_field: str
    opening_value: float
    next_value: float
    dataset_pattern: str | None = None

    @property
    def source_id(self) -> str:
        return self.catalog_id.replace("-", "_")

    @property
    def profile_id(self) -> str:
        return f"fabric_{self.source_id}"

    @property
    def file_name(self) -> str:
        return f"{self.catalog_id.removesuffix('-fixture')}.csv"


_OPENING_STOCK = _FileMeasurement("opening-stock-fixture", "value", 600.0, 640.0, "*")
_OPENING_CASH = _FileMeasurement("opening-cash-fixture", "open_cash", 900.0, 940.0)


def _selected(ref):
    return SelectedVariableBindingRef.model_validate(ref.model_dump(mode="python"))


def _port_declaration(store):
    port = _opening_stock_port(store)
    scope = port.scope.model_copy(
        update={"geography_ref": "UA", "jurisdiction_ref": "UA", "period_basis": "calendar_year"}
    )
    return persist_model_input_port_declaration(
        store, ModelInputPortDeclaration(ports=(port.model_copy(update={"scope": scope}),))
    )


def _representation_override(store, selected, **updates):
    value = load_variable_representation(store, selected).model_copy(update=updates)
    ref = store.put_json(
        value,
        PutOptions(
            kind=value.ARTIFACT_KIND,
            media_type=value.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=value.ARTIFACT_SCHEMA_NAME, version=value.ARTIFACT_SCHEMA_VERSION
            ),
            inputs=list(variable_representation_manifest_inputs(value)),
        ),
        return_selected_profile=True,
    )
    return VariableRepresentationRef.model_validate(ref.model_dump(mode="python"))


def _new_snapshot(tmp_path, store, monkeypatch, fetches, *, selected_source=_OPENING_STOCK):
    from polisyos.fabric.connectors.contracts import (
        DataSchema,
        FieldSpec,
        GeoGranularity,
        SchemaType,
        SchemaVersion,
        TimeGranularity,
        make_schema_id,
    )
    from polisyos.ir.kernel.units import UnitRef

    connector_id = FileTabularConnector.connector_id
    connector = ConnectorRegistry()
    connector.register(FileTabularConnector)
    profiles = SourceProfileRegistry()
    contracts = build_builtin_contract_registry()
    sources = [_OPENING_STOCK]
    if selected_source != _OPENING_STOCK:
        sources.append(selected_source)
    registry_entries = []
    records = []
    plans = {}
    for source in sources:
        path = tmp_path / source.file_name
        path.write_text(
            f"country_code,year,metric_id,{source.value_field},auxiliary,unit,cohort_code,baseline\n"
            f"UA,2022,{METRIC},{source.opening_value},{source.opening_value},"
            "usd,population:treasury,100.0\n"
            f"UA,2023,{METRIC},{source.next_value},{source.next_value},usd,population:treasury,200.0\n",
            encoding="utf-8",
        )
        registry_entries.append(
            {
                "source_id": source.source_id,
                "family": "files",
                "wave": "F1",
                "endpoint": str(path),
                "enabled": True,
                "connector_id": connector_id,
                "profile_id": source.profile_id,
                "execution_tier": "transport_ready",
                "run_lane": "empirical",
                "publish_blocking": False,
            }
        )
        distribution_id = f"{source.catalog_id}-csv"
        records.append(
            DatasetRecord(
                id=source.catalog_id,
                title="Controlled nominal opening treasury stock",
                description="Explicit annual opening-state input for the model fixture.",
                publisher="PolicyOS fixtures",
                source=source.source_id,
                source_portal="files",
                dataset_id=str(path),
                source_dataset_id=str(path),
                variables=[source.value_field],
                formats=["CSV"],
                polisyos_metrics=[METRIC],
                execution_tier="transport_ready",
                update_frequency="annual",
                coverage=DatasetCoverage(
                    countries=["UA"], time_start="2022", time_end="2023", granularity="annual"
                ),
                access=DatasetAccess(access_type="open", auth_required=False, license="CC0-1.0"),
                quality=DatasetQuality(
                    machine_readable_score=1.0,
                    parser_support_score=1.0,
                    freshness_score=1.0,
                    description_score=1.0,
                    execution_readiness_score=1.0,
                ),
                preferred_distribution_id=distribution_id,
                distributions=[
                    DistributionRecord(
                        id=distribution_id,
                        format="CSV",
                        url=path.as_uri(),
                        connector_type=connector_id,
                        source_locator=str(path),
                        profile_id=source.profile_id,
                        machine_readable=True,
                        parser_supported=True,
                        quality_score=1.0,
                    ),
                ],
            )
        )
        profiles.register(
            SourceProfile(
                profile_id=source.profile_id,
                display_name="Opening stock fixture",
                description="Controlled local nominal stock observations",
                connector_family="files",
                base_url=str(path),
                auth_policy="none",
            )
        )
        contracts.register(
            ConnectorSchemaContract(
                contract_id=f"fixture.fabric.{source.source_id.removesuffix('_fixture')}",
                connector_id=connector_id,
                dataset_id=source.dataset_pattern or str(path),
                schema=DataSchema(
                    schema_id=make_schema_id(connector_id, str(path)),
                    version=SchemaVersion(1, 0, 0),
                    fields=tuple(
                        FieldSpec(
                            name=field,
                            data_type=kind,
                            nullable=False,
                            unit=UnitRef(unit_id="usd") if field == source.value_field else None,
                        )
                        for field, kind in (
                            ("country_code", SchemaType.STRING),
                            ("year", SchemaType.INT64),
                            ("metric_id", SchemaType.STRING),
                            (source.value_field, SchemaType.FLOAT64),
                            ("auxiliary", SchemaType.FLOAT64),
                            ("unit", SchemaType.STRING),
                            ("cohort_code", SchemaType.STRING),
                            ("baseline", SchemaType.FLOAT64),
                        )
                    ),
                    primary_key=("country_code", "year", "metric_id"),
                    grain_dims=("country_code", "year", "metric_id"),
                    time_dimension="year",
                    time_granularity=TimeGranularity.ANNUAL,
                    geo_dimension="country_code",
                    geo_granularity=GeoGranularity.COUNTRY,
                    required_completeness=1.0,
                ),
                measurement_observation_roles=MeasurementObservationRoleMap(
                    value_field=source.value_field,
                    metric_field="metric_id",
                    metric_value_source="catalog_metric_id",
                    geography_code_system="iso3166_alpha2",
                    population_field="cohort_code",
                    unit_field="unit",
                    time_role="observation_time",
                    period_basis="calendar_year",
                ),
            )
        )
        plans[source.catalog_id] = FetchPlan(
            plan_id=f"fabric-{source.catalog_id}",
            metric_id=METRIC,
            connector_id=connector_id,
            dataset_id=str(path),
            profile_id=source.profile_id,
            date_start="2022-01-01",
            date_end="2023-12-31",
            quality_min=0.5,
            source_lane="fastlane",
        )

    registry_file = tmp_path / "source_registry.yaml"
    registry_file.write_text(
        json.dumps({"version": 1, "sources": registry_entries}), encoding="utf-8"
    )
    real_registry_loader = catalog.load_catalog_source_registry
    monkeypatch.setattr(
        catalog, "load_catalog_source_registry", lambda: real_registry_loader(registry_file)
    )
    catalog_path = tmp_path / "catalog.duckdb"
    build_graph(records=records, db_path=catalog_path)

    actual_fetch = FileTabularConnector.fetch

    async def observe_fetch(self, handle, request):
        fetches.append(request)
        return await actual_fetch(self, handle, request)

    monkeypatch.setattr(FileTabularConnector, "fetch", observe_fetch)
    connector.configure_contracts(contracts)
    providers = resolve_retrieval_providers(registry=connector, profiles=profiles)

    plan = plans[selected_source.catalog_id]
    binding = measurement_execution_binding(tmp_path, tenant_id=TENANT, cell_id=CELL)
    problem = _problem(selected_source.profile_id)
    state = problem.model_dump(mode="json")
    state["problem_statement"] = (
        "Use annual nominal treasury opening stock for the two-year cell fixture."
    )
    state["jurisdiction_time"]["region"] = "UA"
    state["jurisdiction_time"]["data_time"] = "2022–2023"
    state["stakeholders"] = [
        {
            "stakeholder_id": "treasury",
            "name": "population:treasury",
            "role": "measurement population",
        }
    ]
    problem = type(problem).model_validate(state)
    graph = catalog.DatasetCatalogGraph(catalog_path, tmp_path)
    try:
        catalog_bindings = {}
        for catalog_id, candidate in plans.items():
            catalog_binding = graph.bind_fetch_target(
                metric_id=candidate.metric_id,
                connector_id=candidate.connector_id,
                request_dataset_id=candidate.dataset_id,
                profile_id=candidate.profile_id,
                filters=candidate.filters,
            )
            assert catalog_binding.target.catalog_dataset_id == catalog_id
            assert catalog_binding.target.request_dataset_id == candidate.dataset_id
            assert catalog_binding.target.profile_id == candidate.profile_id
            catalog_bindings[catalog_id] = catalog_binding
        service = RetrievalService(
            curated_dir=tmp_path, dataset_catalog=graph, artifact_store=store, providers=providers
        )
        result = service.execute_fetch_plans([plan], persist_payload=True, allow_fallback=False)
        assert result.previews[0].preview.coverage_ok, result.previews[0].preview.message
        receipt = result.previews[0].fetch_receipt_ref
        assert receipt is not None
        requirement = build_fabric_measurement_requirement(
            catalog=graph,
            catalog_binding=catalog_bindings[selected_source.catalog_id],
            design_problem=problem,
        )
        root = MeasurementRootProducer(
            artifact_store=store, execution_scope_binding=binding
        ).produce_from_fabric_fetch(
            fetch_receipt_ref=receipt,
            catalog=graph,
            providers=providers,
            design_problem=problem,
            source_requirement=requirement,
        )
        evidence = resolve_measurement_root_evidence(
            store=store,
            measurement_root=root,
            catalog=graph,
            providers=providers,
            execution_scope_binding=binding,
        )
        snapshot = persist_measurement_root_data_snapshot(
            store=store, evidence=evidence, execution_scope_binding=binding
        )
    finally:
        graph.close()
    return snapshot, connector


@pytest.mark.parametrize(
    ("selected_source", "expected_ending_balance"),
    [
        pytest.param(_OPENING_STOCK, 562.5, id="original-file"),
        pytest.param(_OPENING_CASH, 862.5, id="added-file-metadata"),
    ],
)
def test_retained_fabric_measurement_reaches_stock_port_without_refetch(
    tmp_path, monkeypatch, selected_source, expected_ending_balance
):
    fetches = []
    store = FileSystemCAS(tmp_path / "cas")
    selected_dataset_id = str(tmp_path / selected_source.file_name)
    selected_source_path = f"{selected_source.value_field}.0"
    with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
        snapshot, registry = _new_snapshot(
            tmp_path, store, monkeypatch, fetches, selected_source=selected_source
        )
        assert {request.dataset_id for request in fetches} == {selected_dataset_id}
        original_count = len(fetches)
        case = prepare_program_graph_tax_subsidy_input_case(
            tmp_path / "program-graph",
            opening_balance_usd=None,
            model_input_port_declaration_builder=_port_declaration,
            store=store,
        )
        predecessor = build_input_bindings(
            store,
            data_snapshot_ref=snapshot,
            registry_bundle_ref=case.registry_bundle_ref,
            rules=[
                FoundryInputBindingRule(
                    binding_id="fabric-baseline",
                    source_path="baseline",
                    target_slot_id="agents.income",
                )
            ],
            return_selected_profile=True,
        )
        case = replace(
            case,
            data_snapshot_ref=snapshot,
            input_bindings_ref=predecessor.input_bindings_ref,
            bound_state_snapshot_ref=predecessor.bound_state_snapshot_ref,
        )
        interface = derive_selected_program_graph_input_interface(case)
        preflight = preflight_selected_program_graph_inputs(
            case,
            interface,
            selected_program_graph_input_context(case),
            steps=(0,),
        )
        (obligation_ref,) = preflight.obligation_refs
        port = load_model_input_obligation(store, obligation_ref).port
        assert port.port_id == "opening-stock"
        kwargs = {
            "data_snapshot_ref": snapshot,
            "row_index": 0,
            "source_definition_ref": port.semantic_definition_ref,
            "source_representation_ref": port.representation_ref,
            "source_scope": port.scope,
            "registry": registry,
        }
        occurrence_ref = catalog.materialize_fabric_measurement_occurrence(store, **kwargs)
        occurrence = load_scoped_measurement_occurrence(store, occurrence_ref)
        assert isinstance(occurrence, FabricMeasurementOccurrence)
        assert occurrence.canonical_value == str(selected_source.opening_value)
        assert occurrence.source_selection.source_path == selected_source_path
        receipt = load_core_json_artifact(store, occurrence.source_selection.fetch_receipt_ref)
        captured_plan = FetchPlan.model_validate(receipt["used_plan"])
        assert captured_plan.dataset_id == selected_dataset_id
        assert captured_plan.profile_id == selected_source.profile_id
        assert len(fetches) == original_count

        assessment_args = {
            "source_definition_ref": port.semantic_definition_ref,
            "source_representation_ref": port.representation_ref,
            "model_interface_ref": _selected(interface),
            "port_id": port.port_id,
        }
        correspondence = catalog.assess_selected_measurement_to_model_candidate(
            store, occurrence_ref=occurrence_ref, **assessment_args
        )
        assert correspondence.status == "candidate"
        assert correspondence.semantic_correspondence == "recomputed"
        assert correspondence.source_currentness == "not_established"
        assert correspondence.correspondence_basis_ref is not None
        manifest = ResolvedInputBindingManifest(
            data_snapshot_ref=_selected(snapshot),
            model_input_obligation_set_ref=_selected(preflight.obligation_set_ref),
            measurements=(
                ResolvedMeasurementInput(
                    binding_id="fabric-opening-stock",
                    model_input_obligation_ref=_selected(obligation_ref),
                    selected_occurrence_ref=occurrence_ref,
                    correspondence_ref=correspondence.correspondence_basis_ref,
                    source_path=selected_source_path,
                ),
            ),
            retained_binding_ids=("fabric-baseline",),
        )
        manifest_ref = persist_resolved_input_binding_manifest(store, manifest)
        bound = build_input_bindings(
            store,
            data_snapshot_ref=snapshot,
            registry_bundle_ref=case.registry_bundle_ref,
            resolved_binding_manifest_ref=manifest_ref,
            return_selected_profile=True,
        )
        bindings = load_input_bindings(store, bound.input_bindings_ref)
        bound_state = load_state_snapshot(store, snapshot_ref=bindings.bound_state_snapshot_ref)
        assert float(bound_state.government_balance) == selected_source.opening_value
        result = execute_program_graph_tax_subsidy_input_case(
            replace(case, input_bindings_ref=bound.input_bindings_ref)
        )
        fresh = FileSystemCAS.open_existing_read_only(store.root)
        verified = reconcile_semantic_input_bindings(
            fresh, load_input_bindings(fresh, bound.input_bindings_ref)
        )
        assert "semantic_input_use:candidate_simulation_input_only" in verified
        assert load_core_json_artifact(
            fresh, result.simulation_result_ref
        ) == load_core_json_artifact(store, result.simulation_result_ref)
        replayed = admit_execution_source(fresh, result.simulation_result_ref)
        assert replayed.basis.input_bindings_ref == bound.input_bindings_ref
        assert replayed.simulation_result.state_snapshot_ref is not None
        after = load_state_snapshot(
            fresh, snapshot_ref=replayed.simulation_result.state_snapshot_ref
        )
        assert float(after.government_balance) == expected_ending_balance
        assert "source_currentness_not_established" in replayed.semantic_input_limitation_codes
        assert len(fetches) == original_count

        wrong_unit = _representation_override(store, port.representation_ref, unit_id="eur")
        for update, reason in (
            ({"row_index": 1}, "fabric_measurement_row_scope_mismatch"),
            (
                {
                    "source_scope": port.scope.model_copy(
                        update={"population_ref": "population:other"}
                    )
                },
                "fabric_measurement_row_scope_mismatch",
            ),
            ({"source_representation_ref": wrong_unit}, "fabric_measurement_row_scope_mismatch"),
            (
                {
                    "data_snapshot_ref": snapshot.model_copy(
                        update={"manifest_profile_sha256": None}
                    )
                },
                "source_profile_required",
            ),
        ):
            with pytest.raises(ValueError, match=f"^{reason}$"):
                catalog.materialize_fabric_measurement_occurrence(store, **(kwargs | update))
        with (
            tenant_scope(None, tenant_id=TENANT, cell_id="foreign-cell"),
            pytest.raises(ValueError, match=r"^fabric_measurement_root_owner_mismatch$"),
        ):
            catalog.materialize_fabric_measurement_occurrence(store, **kwargs)

        wrong_axis = _representation_override(
            store, port.representation_ref, time_support="state_end"
        )
        wrong_axis_ref = catalog.materialize_fabric_measurement_occurrence(
            store, **(kwargs | {"source_representation_ref": wrong_axis})
        )
        axis_refusal = catalog.assess_selected_measurement_to_model_candidate(
            store,
            occurrence_ref=wrong_axis_ref,
            **(assessment_args | {"source_representation_ref": wrong_axis}),
        )
        assert axis_refusal.status == "refused"
        assert "required_axis_mismatch:time_support" in axis_refusal.refusal_codes
        assert axis_refusal.correspondence_basis_ref is None

        source = occurrence.source_selection
        row = {
            "country_code": "UA",
            "year": 2022,
            "metric_id": METRIC,
            selected_source.value_field: selected_source.opening_value,
            "auxiliary": selected_source.opening_value,
            "unit": "usd",
            "cohort_code": "population:treasury",
        }
        swapped = source.model_copy(
            update={"row": source.row.model_copy(update={"value_field": "auxiliary"})}
        )
        swapped_value = replay_fabric_measurement_value(row, source=swapped)
        assert swapped_value.canonical_value == occurrence.canonical_value
        role_refusal = catalog.assess_selected_measurement_to_model_candidate(
            store, occurrence_ref=_persist_occurrence(store, swapped_value), **assessment_args
        )
        assert role_refusal.status == "refused"
        assert role_refusal.refusal_codes == ("fabric_measurement_selected_roles_mismatch",)
        assert role_refusal.correspondence_basis_ref is None
        assert len(fetches) == original_count

        with pytest.raises(ValueError, match=r"^fabric_measurement_capture_not_enabled$"):
            catalog.replay_selected_scoped_measurement_facts(fresh, occurrence_ref)
        schema_ref = source.schema_contract_ref
        schema_manifest = store.get_manifest(schema_ref)
        alternative_profile = store.put_json(
            load_core_json_artifact(store, schema_ref),
            PutOptions(
                kind=schema_ref.kind,
                media_type=schema_ref.media_type,
                schema=schema_manifest.artifact_schema,
                producer=schema_manifest.producer,
                inputs=[input_ref_from_artifact_ref(source.snapshot_ref, role="measurement_root")],
            ),
            canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
            return_selected_profile=True,
        )
        assert alternative_profile.artifact_id == schema_ref.artifact_id
        assert alternative_profile.manifest_profile_sha256 != schema_ref.manifest_profile_sha256
        assert store.verify(alternative_profile).ok
        assert store.get_bytes(alternative_profile) == store.get_bytes(schema_ref)
        alternative_source = source.model_copy(
            update={"schema_contract_ref": _selected(alternative_profile)}
        )
        alternative_occurrence = _persist_occurrence(
            store, replay_fabric_measurement_value(row, source=alternative_source)
        )
        with pytest.raises(
            ValueError, match=r"^selected_occurrence_source_replay_failed$"
        ) as error:
            catalog.replay_selected_scoped_measurement_facts(
                fresh, alternative_occurrence, allow_fabric_capture=True
            )
        assert str(error.value.__cause__) == "fabric_fetch_manifest_mismatch"

        schema_profile = store._manifest_path_for_ref(
            schema_ref.artifact_id, schema_ref.manifest_profile_sha256
        )
        with _withheld(schema_profile, tmp_path / "withheld-selected-schema-profile"):
            detached = FileSystemCAS.open_existing_read_only(store.root)
            with pytest.raises(ValueError, match=r"^selected_occurrence_source_replay_failed$"):
                reconcile_semantic_input_bindings(
                    detached, load_input_bindings(detached, bound.input_bindings_ref)
                )
        restored = FileSystemCAS.open_existing_read_only(store.root)
        assert (
            reconcile_semantic_input_bindings(
                restored, load_input_bindings(restored, bound.input_bindings_ref)
            )
            == verified
        )
        assert len(fetches) == original_count
