"""Owner-built fiscal observation and snapshot fixtures for served N7 tests."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.core.contracts.control import DataResolveRequest
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.data_requirement import (
    DataRequirementCompiler,
    verify_candidate_scope_occurrence_profile,
)
from polisyos.fabric.catalog.data_requirement_adapter import (
    project_data_requirement_to_catalog_needs,
    validate_catalog_candidate_fetch_plans,
)
from polisyos.fabric.connectors.contracts import (
    ConnectorSchemaContract,
    DataSchema,
    FieldSpec,
    GeoGranularity,
    MeasurementObservationRoleMap,
    SchemaType,
    SchemaVersion,
    TimeGranularity,
    make_schema_id,
)
from polisyos.fabric.connectors.sources._contracts import build_builtin_contract_registry
from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
from polisyos.fabric.retrieval.custody import read_captured_fetch
from polisyos.fabric.retrieval.service import RetrievalService
from polisyos.ir.kernel.units import UnitRef
from polisyos.runtime.quality.data_forge_binding import (
    MeasurementRootProducer,
    build_fabric_measurement_requirement,
    persist_measurement_root_data_snapshot,
    resolve_measurement_root_evidence,
)
from polisyos.runtime.quality.substrate_registry import (
    default_substrate_catalog_paths,
    require_catalog_serving_graph_binding,
)
from tests._helpers.measurement_execution_binding import measurement_execution_binding

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.core.contracts import DataSnapshotRef
    from polisyos.core.contracts.control import FetchPlan
    from polisyos.data_forge.domains.catalog.knowledge.types import DatasetRecord
    from polisyos.data_forge.read_api.catalog import DatasetCatalogGraph
    from polisyos.data_requirement import DataRequirementCompilationReport, DataRequirementSpec
    from polisyos.fabric.connectors.base import ConnectionHandle
    from polisyos.fabric.retrieval.providers import RetrievalProviders
    from polisyos.fabric.retrieval.service import FetchCapturePreflightView
    from polisyos.ir.connectors import FetchRequest, FetchResult
    from polisyos.runtime.quality.design_problem import CandidateAcquisitionIntentV1, DesignProblem
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourcePaths
    from tests._helpers.published_catalog_fixture import PublishedFixture


@dataclass(frozen=True)
class FiscalSelectedSnapshot:
    """The exact references from one bounded local Fabric observation."""

    data_snapshot_ref: DataSnapshotRef
    fetch_receipt_ref: ArtifactRef
    catalog_binding_ref: ArtifactRef
    payload_ref: ArtifactRef
    plan: FetchPlan


def compile_fiscal_candidate_requirement(
    *, problem: DesignProblem, intent: CandidateAcquisitionIntentV1
) -> DataRequirementCompilationReport:
    """Derive an occurrence-scoped prior observation from the typed compiler input."""
    raw_request = problem.nl_provenance.raw_request
    intent.validate_request_support(raw_request)
    profile = intent.to_scope_profile(design_problem_id=problem.design_problem_id)
    assert profile is not None
    family = intent.construct_ref.value
    assert family == "economic.fiscal_balance"
    report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": problem.design_problem_id,
            "text": raw_request,
            "domain": problem.domain,
            "expected_evidence_contract": {"admissible_data_source_families": [family]},
            "scenario_profile": profile,
        }
    )
    (spec,) = report.specs
    assert spec.required_data_families == (family,)
    occurrence = verify_candidate_scope_occurrence_profile(spec.metadata["scope_profile"])
    assert occurrence is not None and occurrence.need_id == intent.need_id
    return report


def build_fiscal_csv_measurement_contract(
    csv_path: Path, *, contract_id: str = "fixture.n7.fiscal_measurement"
) -> ConnectorSchemaContract:
    """Declare the exact schema roles used to observe one country's annual fiscal balance."""
    connector_id = FileTabularConnector.connector_id
    return ConnectorSchemaContract(
        contract_id=contract_id,
        connector_id=connector_id,
        dataset_id="*",
        schema=DataSchema(
            schema_id=make_schema_id(connector_id, str(csv_path)),
            version=SchemaVersion(1, 0, 0),
            fields=(
                FieldSpec(name="country_code", data_type=SchemaType.STRING, nullable=False),
                FieldSpec(name="cohort_code", data_type=SchemaType.STRING, nullable=False),
                FieldSpec(name="year", data_type=SchemaType.INT64, nullable=False),
                FieldSpec(name="metric_id", data_type=SchemaType.STRING, nullable=False),
                FieldSpec(
                    name="value",
                    data_type=SchemaType.FLOAT64,
                    nullable=False,
                    unit=UnitRef(unit_id="usd"),
                ),
                FieldSpec(name="unit", data_type=SchemaType.STRING, nullable=False),
            ),
            primary_key=("country_code", "cohort_code", "year", "metric_id"),
            grain_dims=("country_code", "cohort_code", "year", "metric_id"),
            time_dimension="year",
            time_granularity=TimeGranularity.ANNUAL,
            geo_dimension="country_code",
            geo_granularity=GeoGranularity.COUNTRY,
            required_completeness=1.0,
        ),
        measurement_observation_roles=MeasurementObservationRoleMap(
            value_field="value",
            metric_field="metric_id",
            metric_value_source="catalog_metric_id",
            geography_code_system="iso3166_alpha2",
            population_field="cohort_code",
            unit_field="unit",
            time_role="observation_time",
            period_basis="calendar_year",
        ),
        min_completeness=0.95,
        created_by="fixture.n7",
    )


@contextmanager
def selected_fiscal_schema_contract(
    providers: RetrievalProviders, *, csv_path: Path
) -> Iterator[ConnectorSchemaContract]:
    """Scope the fixture schema to the actual connector selected by the filing."""
    registry = providers.registry
    original_contracts = registry._contract_registry
    original_mode = registry._contract_validation_mode
    contract = build_fiscal_csv_measurement_contract(csv_path)
    fixture_contracts = build_builtin_contract_registry()
    fixture_contracts.register(contract)
    registry.configure_contracts(fixture_contracts)
    try:
        selected, _revision = registry.resolve_schema_contract(
            connector_id=FileTabularConnector.connector_id, dataset_id=str(csv_path)
        )
        assert selected == contract
        yield contract
    finally:
        registry.configure_contracts(original_contracts, validation_mode=original_mode)


def capture_fiscal_selected_snapshot(
    *,
    approved_root: Path,
    binding_workspace: Path,
    expected_csv_path: Path,
    source: CatalogServingSourcePaths,
    graph: DatasetCatalogGraph,
    providers: RetrievalProviders,
    store: FileSystemCAS,
    problem: DesignProblem,
    spec: DataRequirementSpec,
    tenant_id: str,
    cell_id: str,
) -> FiscalSelectedSnapshot:
    """Bind the actual published route, capture once, and retain verified observation custody."""
    assert source.catalog_run_profile == "prod_full"
    require_catalog_serving_graph_binding(graph, source)
    needs, projection = project_data_requirement_to_catalog_needs(
        compiled_requirement_spec=spec.model_dump(mode="json")
    )
    (need,) = needs
    service = RetrievalService(
        curated_dir=binding_workspace,
        dataset_catalog=graph,
        artifact_store=store,
        providers=providers,
    )
    result = service.resolve(
        DataResolveRequest(data_needs=[need], mode="hybrid", allow_explore_fallback=False),
        run_profile=source.catalog_run_profile,
    )
    validate_catalog_candidate_fetch_plans(
        requirement_projection=projection, fetch_plans=result.fetch_plans
    )
    (plan,) = result.fetch_plans
    assert plan.metric_id == need.metric == "economic.fiscal_balance"
    assert plan.dataset_id == str(expected_csv_path)
    assert plan.connector_id == FileTabularConnector.connector_id

    def preflight(view: FetchCapturePreflightView) -> None:
        require_catalog_serving_graph_binding(graph, source)
        service.require_bounded_capture_route(view, approved_root=approved_root)

    binding = measurement_execution_binding(binding_workspace, tenant_id=tenant_id, cell_id=cell_id)
    assert binding.authority_eligible
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        capture = service.execute_persisted_fetch_capture(
            (plan,), preflight=preflight, postflight=lambda _view: None
        )
        (preview,) = capture.previews
        fetch_ref = preview.fetch_receipt_ref
        assert fetch_ref is not None
        captured = read_captured_fetch(store=store, fetch_receipt_ref=fetch_ref, catalog=graph)
        assert captured.receipt.used_plan == plan
        requirement = build_fabric_measurement_requirement(
            catalog=graph, catalog_binding=captured.catalog_binding, design_problem=problem
        )
        envelope = MeasurementRootProducer(
            artifact_store=store, execution_scope_binding=binding
        ).produce_from_fabric_fetch(
            fetch_receipt_ref=fetch_ref,
            catalog=graph,
            providers=providers,
            design_problem=problem,
            source_requirement=requirement,
        )
        # The producer already compared the captured rows to a fresh source read.
        evidence = resolve_measurement_root_evidence(
            store=store,
            measurement_root=envelope,
            catalog=graph,
            providers=providers,
            execution_scope_binding=binding,
            replay_source=False,
        )
        snapshot_ref = persist_measurement_root_data_snapshot(
            store=store, evidence=evidence, execution_scope_binding=binding
        )
    return FiscalSelectedSnapshot(
        data_snapshot_ref=snapshot_ref,
        fetch_receipt_ref=fetch_ref,
        catalog_binding_ref=captured.catalog_binding_ref,
        payload_ref=captured.payload_ref,
        plan=plan,
    )


def build_fiscal_catalog_record(
    *,
    csv_path: Path,
    profile_id: str,
    record_id: str,
    countries: tuple[str, ...] = ("UA", "CA"),
    source_id: str = "files",
) -> DatasetRecord:
    """Declare one bounded annual fixture row in the real published Catalog."""

    from polisyos.data_forge.domains.catalog.knowledge.types import (
        DatasetAccess,
        DatasetCoverage,
        DatasetQuality,
        DatasetRecord,
        DistributionRecord,
    )

    distribution_id = f"dist-{record_id}"
    return DatasetRecord(
        id=record_id,
        title="Controlled annual fiscal-balance fixture",
        description="One declared prior observation for general government.",
        publisher="PolicyOS bounded fixture inputs",
        keywords=["economic.fiscal_balance", "annual observation", "local fixture"],
        variables=["value", "cohort_code"],
        formats=["CSV"],
        distributions=[
            DistributionRecord(
                id=distribution_id,
                url=csv_path.as_uri(),
                format="CSV",
                name="Controlled local fiscal measurement",
                connector_type=FileTabularConnector.connector_id,
                source_locator=str(csv_path),
                profile_id=profile_id,
                media_type="text/csv",
                machine_readable=True,
                parser_supported=True,
                quality_score=1.0,
            )
        ],
        polisyos_metrics=["economic.fiscal_balance"],
        source_portal=source_id,
        source=source_id,
        dataset_id=str(csv_path),
        source_dataset_id=str(csv_path),
        execution_tier="transport_ready",
        update_frequency="annual",
        coverage=DatasetCoverage(
            countries=list(countries),
            time_start="2023",
            time_end="2023",
            granularity="annual",
        ),
        access=DatasetAccess(access_type="open", license="CC0-1.0", auth_required=False),
        quality=DatasetQuality(
            description_score=0.95,
            machine_readable_score=1.0,
            parser_support_score=1.0,
            freshness_score=0.9,
            execution_readiness_score=0.95,
        ),
        preferred_distribution_id=distribution_id,
    )


@dataclass(frozen=True)
class PublishedFiscalObservationFile:
    """Current Catalog publication and the one recorded fixture file it names."""

    published: PublishedFixture
    providers: RetrievalProviders
    csv_path: Path
    source_id: str
    profile_id: str
    fetch_requests: list[FetchRequest]


@contextmanager
def publish_fiscal_observation_file(
    *, owner_root: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PublishedFiscalObservationFile]:
    """Publish one bounded, synthetic fiscal observation through the existing owner."""
    from hashlib import sha256

    from polisyos.data_forge.domains.catalog.registry import (
        CatalogSourceRegistryEntry,
        CatalogSourceRegistrySpec,
    )
    from polisyos.data_forge.read_api import catalog as catalog_api
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.connectors.profiles import SourceProfile, SourceProfileRegistry
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.fabric.retrieval.providers import resolve_retrieval_providers
    from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture
    from tests._helpers.published_catalog_fixture import build_published_catalog_fixture

    owner_root.mkdir(parents=True, exist_ok=False)
    _write_substrate_catalog_fixture(owner_root)
    paths = default_substrate_catalog_paths(owner_root)
    paths.schema_regime_registry_path.write_text('{"regimes": {}}\n', encoding="utf-8")
    csv_path = owner_root / "observations.csv"
    csv_path.write_text(
        "country_code,cohort_code,year,metric_id,value,unit\n"
        "UA,general government,2023,economic.fiscal_balance,17.5,usd\n",
        encoding="utf-8",
    )
    source_id = "files"
    profile_id = "n7_selected_annual_fiscal"
    profile = SourceProfile(
        profile_id=profile_id,
        display_name="Recorded annual fiscal fixture",
        description="Controlled local fiscal observation for candidate measurement.",
        connector_family="files",
        base_url=str(csv_path),
        auth_policy="none",
    )
    source_registry_path = owner_root / "registered_local_source.json"
    registry = CatalogSourceRegistrySpec(
        sources=(
            CatalogSourceRegistryEntry(
                source_id=source_id,
                family="files",
                wave="F1",
                endpoint=str(csv_path),
                connector_id=FileTabularConnector.connector_id,
                profile_id=profile_id,
                execution_tier="transport_ready",
                run_lane="empirical",
                publish_blocking=False,
            ),
        ),
    )
    source_bytes = (registry.model_dump_json() + "\n").encode("utf-8")
    source_registry_path.write_bytes(source_bytes)
    expected_digest = sha256(source_bytes).hexdigest()
    load_registry = catalog_api.load_catalog_source_registry

    def load_declared_source_registry(path: str | Path | None = None):
        selected = source_registry_path if path is None else Path(path).resolve(strict=True)
        assert selected == source_registry_path
        assert sha256(selected.read_bytes()).hexdigest() == expected_digest
        return load_registry(selected)

    with monkeypatch.context() as selected:
        selected.setattr(catalog_api, "load_catalog_source_registry", load_declared_source_registry)
        published = build_published_catalog_fixture(
            owner_root / "published",
            selected,
            additional_profiles=(profile,),
            additional_records=(
                build_fiscal_catalog_record(
                    csv_path=csv_path,
                    profile_id=profile_id,
                    record_id="n7-fiscal-selected-annual-ua",
                    countries=("UA",),
                    source_id=source_id,
                ),
            ),
        )
        try:
            assert published.report_basis_state == published.publish_receipt_state == "current"
            assert profile_id in published.profile_ids
            connectors = ConnectorRegistry()
            connectors.register(FileTabularConnector, config=ConnectionConfig(url=str(csv_path)))
            selected.setattr(ConnectorRegistry, "_instance", connectors)
            selected.setattr(SourceProfileRegistry, "_instance", published.profile_registry)
            providers = resolve_retrieval_providers(
                registry=connectors, profiles=published.profile_registry
            )
            fetch_requests: list[FetchRequest] = []
            actual_fetch = FileTabularConnector.fetch

            async def observe_fetch(
                connector: FileTabularConnector,
                handle: ConnectionHandle,
                request: FetchRequest,
            ) -> FetchResult:
                fetch_requests.append(request)
                return await actual_fetch(connector, handle, request)

            selected.setattr(FileTabularConnector, "fetch", observe_fetch)
            with selected_fiscal_schema_contract(providers, csv_path=csv_path):
                yield PublishedFiscalObservationFile(
                    published=published,
                    providers=providers,
                    csv_path=csv_path,
                    source_id=source_id,
                    profile_id=profile_id,
                    fetch_requests=fetch_requests,
                )
        finally:
            try:
                published.producer_graph.close()
            finally:
                published.close()
