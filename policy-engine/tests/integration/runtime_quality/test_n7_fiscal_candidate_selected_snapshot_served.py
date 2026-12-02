from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest


def _fiscal_candidate_reply(
    source_recording: Mapping[str, object],
    *,
    include_disjoint_de_intent: bool = False,
    include_same_scope_duplicate_intent: bool = False,
) -> tuple[str, Any, Any, Any]:
    """Build typed, compiler-owned fiscal observation occurrences for this test."""

    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
        NL_COMPILER_CANDIDATE_ACQUISITION_FIELD,
        CandidateAcquisitionCoordinateV1,
        CandidateAcquisitionIntentEnvelopeV1,
        CandidateAcquisitionIntentV1,
        CandidateAcquisitionTimeRoleV1,
    )
    from tests._helpers.controlled_candidate_profile import _current_compiler_problem
    from tests._helpers.generic_n4_served_replay import _declared_fiscal_tax_problem

    expected_problem = _declared_fiscal_tax_problem(
        _current_compiler_problem(source_recording),
        prior_balance_candidate_input=True,
        fiscal_comparison_candidate_input=(
            include_disjoint_de_intent or include_same_scope_duplicate_intent
        ),
    )
    raw_request = expected_problem.nl_provenance.raw_request
    intent = CandidateAcquisitionIntentV1(
        need_id="prior_balance_observation",
        construct_ref=CandidateAcquisitionCoordinateV1(
            value="economic.fiscal_balance",
            source_excerpt="economic.fiscal_balance",
        ),
        geography=CandidateAcquisitionCoordinateV1(value="UA", source_excerpt="Ukraine"),
        population=CandidateAcquisitionCoordinateV1(
            value="general government",
            source_excerpt="general government",
        ),
        time_start=CandidateAcquisitionCoordinateV1(value="2023", source_excerpt="2023"),
        time_end=CandidateAcquisitionCoordinateV1(value="2023", source_excerpt="2023"),
        time_role=CandidateAcquisitionTimeRoleV1(
            value="observation_time",
            source_excerpt="observation time",
        ),
        granularity=CandidateAcquisitionCoordinateV1(value="annual", source_excerpt="annual"),
        period_basis=CandidateAcquisitionCoordinateV1(
            value="calendar_year",
            source_excerpt="calendar year",
        ),
        measurement_unit=CandidateAcquisitionCoordinateV1(value="usd", source_excerpt="USD"),
        entity_scope=CandidateAcquisitionCoordinateV1(value="country", source_excerpt="country"),
    )
    intent.validate_request_support(raw_request)
    intents = [intent]
    if include_same_scope_duplicate_intent:
        duplicate_intent = type(intent).model_validate(
            {
                **intent.model_dump(mode="python"),
                "need_id": "comparison_balance_observation",
            }
        )
        duplicate_intent.validate_request_support(raw_request)
        intents.append(duplicate_intent)
    if include_disjoint_de_intent:
        de_intent = CandidateAcquisitionIntentV1(
            need_id="comparison_balance_observation",
            construct_ref=CandidateAcquisitionCoordinateV1(
                value="economic.fiscal_balance",
                source_excerpt="economic.fiscal_balance",
            ),
            geography=CandidateAcquisitionCoordinateV1(value="DE", source_excerpt="Germany"),
            population=CandidateAcquisitionCoordinateV1(
                value="general government",
                source_excerpt="general government",
            ),
            time_start=CandidateAcquisitionCoordinateV1(value="2023", source_excerpt="2023"),
            time_end=CandidateAcquisitionCoordinateV1(value="2023", source_excerpt="2023"),
            time_role=CandidateAcquisitionTimeRoleV1(
                value="observation_time",
                source_excerpt="observation time",
            ),
            granularity=CandidateAcquisitionCoordinateV1(value="annual", source_excerpt="annual"),
            period_basis=CandidateAcquisitionCoordinateV1(
                value="calendar_year",
                source_excerpt="calendar year",
            ),
            measurement_unit=CandidateAcquisitionCoordinateV1(
                value="usd",
                source_excerpt="USD",
            ),
            entity_scope=CandidateAcquisitionCoordinateV1(
                value="country",
                source_excerpt="country scope",
            ),
        )
        de_intent.validate_request_support(raw_request)
        intents.append(de_intent)
    envelope = CandidateAcquisitionIntentEnvelopeV1(intents=tuple(intents))
    payload = expected_problem.model_dump(mode="python")
    provenance = expected_problem.nl_provenance.model_dump(mode="python")
    provenance.update({"raw_request": raw_request, "source_surface": "runtime.control.nl_request"})
    payload.update({"problem_statement": raw_request, "nl_provenance": provenance})
    expected_problem = type(expected_problem).model_validate(payload)
    expected_problem = expected_problem.model_copy(
        update={
            "runtime_hints": {
                **expected_problem.runtime_hints,
                DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY: envelope.model_dump(mode="json"),
            }
        }
    )
    expected_problem = type(expected_problem).model_validate(
        expected_problem.model_dump(mode="python")
    )

    def compiler_reply(request_body: Mapping[str, object]) -> Mapping[str, object]:
        messages = request_body.get("messages")
        assert isinstance(messages, list)
        user_messages = [
            row.get("content")
            for row in messages
            if isinstance(row, Mapping) and row.get("role") == "user"
        ]
        assert len(user_messages) == 1 and isinstance(user_messages[0], str)
        compiler_request = json.loads(user_messages[0])
        assert isinstance(compiler_request, dict)
        assert compiler_request.get("raw_request") == raw_request
        reply = expected_problem.model_dump(mode="json")
        hints = reply.get("runtime_hints")
        assert isinstance(hints, dict)
        hints.pop(DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY, None)
        reply[NL_COMPILER_CANDIDATE_ACQUISITION_FIELD] = envelope.model_dump(mode="json")
        return reply

    return raw_request, envelope, expected_problem, compiler_reply


def _filetabular_record(
    *,
    csv_path: Path,
    profile_id: str,
    record_id: str,
    countries: tuple[str, ...] = ("UA", "CA"),
    source_id: str = "files",
) -> Any:
    """Declare one bounded annual fixture row in the real published Catalog."""

    from polisyos.data_forge.domains.catalog.knowledge.types import (
        DatasetAccess,
        DatasetCoverage,
        DatasetQuality,
        DatasetRecord,
        DistributionRecord,
    )
    from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector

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


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_limit", "candidate_scope_case"),
    [(1, "disjoint"), (5, "disjoint"), (1, "same_scope_duplicate")],
)
async def test_fiscal_candidate_snapshot_is_consumed_by_ordinary_nl_worker_and_fresh_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    candidate_limit: int,
    candidate_scope_case: str,
) -> None:
    """A typed fiscal input reaches retained N7 through the normal worker and fresh reader."""

    pytest.importorskip("fastapi.testclient")

    import asyncio

    from fastapi.testclient import TestClient

    from polisyos.core import canon
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.contracts.control import DataResolveRequest
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.data_requirement import (
        DataRequirementCompiler,
        verify_candidate_scope_occurrence_profile,
    )
    from polisyos.fabric import project_data_requirement_to_catalog_needs
    from polisyos.fabric.catalog import FastLaneResolutionPolicy, FastLaneResolver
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
    from polisyos.fabric.connectors.profiles import SourceProfile
    from polisyos.fabric.connectors.sources._contracts import build_builtin_contract_registry
    from polisyos.fabric.connectors.sources.file_tabular import FileTabularConnector
    from polisyos.fabric.retrieval.providers import RetrievalProviders
    from polisyos.fabric.retrieval.service import RetrievalService
    from polisyos.ir.kernel.units import UnitRef
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import generation_cycle as control_generation_cycle
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        AcquisitionReceipt,
        RealAcquisitionOwnerGateway,
    )
    from polisyos.runtime.quality.data_forge_binding import (
        MeasurementRootProducer,
        bind_measurement_root_execution_scope,
        build_fabric_measurement_requirement,
        persist_measurement_root_data_snapshot,
        resolve_measurement_root_evidence,
    )
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
    )
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourceSelection,
        catalog_serving_source_scope,
        default_substrate_catalog_paths,
        resolve_catalog_serving_source,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )
    from tests._helpers.catalog_source_admission import _write_substrate_catalog_fixture
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.controlled_candidate_profile import (
        ControlledCandidateGateway,
    )
    from tests._helpers.generic_n4_served_replay import (
        _RECORDING_ID,
        REPO_ROOT,
        _declared_generic_component_knobs,
        _require_catalog_selection_source_path,
        prepare_generic_n4_served_replay,
    )
    from tests._helpers.measurement_execution_binding import measurement_execution_binding
    from tests._helpers.published_catalog_fixture import build_published_catalog_fixture
    from tests._helpers.runtime_http import _DeterministicSpanSupportClient
    from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

    identity = build_fixture_identity_claims()
    tenant_id, cell_id = identity.tenant_id, identity.cell_id
    assert tenant_id and cell_id
    fixture_id = uuid4().hex
    fixture_root = REPO_ROOT / "_cache" / "e02" / f"n7-fiscal-selected-{fixture_id}"
    csv_path = fixture_root / "observations.csv"
    de_csv_path = fixture_root / "de_observations.csv"
    profile_id = f"n7_fiscal_local_{fixture_id[:8]}"
    de_profile_id = f"n7_fiscal_de_{fixture_id[:8]}"
    fixture_root.mkdir(parents=True, exist_ok=True)
    request.addfinalizer(lambda: shutil.rmtree(fixture_root, ignore_errors=True))
    ua_csv = (
        "country_code,cohort_code,year,metric_id,value,unit\n"
        "UA,general government,2023,economic.fiscal_balance,17.5,usd\n"
    )
    canada_csv = ua_csv.replace("\nUA,", "\nCA,")
    germany_csv = (
        "country_code,cohort_code,year,metric_id,value,unit\n"
        "DE,general government,2023,economic.fiscal_balance,23.0,usd\n"
    )
    csv_path.write_text(ua_csv, encoding="utf-8")
    de_csv_path.write_text(germany_csv, encoding="utf-8")
    local_profile = SourceProfile(
        profile_id=profile_id,
        display_name="N7 selected fiscal CSV",
        description="Bounded annual candidate-only fixture.",
        connector_family="files",
        base_url=str(csv_path),
        auth_policy="none",
    )
    de_profile = SourceProfile(
        profile_id=de_profile_id,
        display_name="N7 selected fiscal CSV for Germany",
        description="Bounded annual candidate-only comparison fixture.",
        connector_family="files",
        base_url=str(de_csv_path),
        auth_policy="none",
    )

    source_recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    raw_request, candidate_envelope, expected_problem, compiler_reply = _fiscal_candidate_reply(
        source_recording,
        include_disjoint_de_intent=candidate_scope_case == "disjoint",
        include_same_scope_duplicate_intent=candidate_scope_case == "same_scope_duplicate",
    )
    intent = candidate_envelope.intents[0]
    scope_profile = intent.to_scope_profile(design_problem_id=expected_problem.design_problem_id)
    assert scope_profile is not None
    compiler_report = DataRequirementCompiler().compile_for_scenario(
        {
            "scenario_id": expected_problem.design_problem_id,
            "text": raw_request,
            "domain": expected_problem.domain,
            "expected_evidence_contract": {
                "admissible_data_source_families": ["economic.fiscal_balance"]
            },
            "scenario_profile": scope_profile,
        }
    )
    source_specs = tuple(
        spec
        for spec in compiler_report.specs
        if spec.required_data_families == ("economic.fiscal_balance",)
    )
    assert len(source_specs) == 1
    first_occurrence = verify_candidate_scope_occurrence_profile(
        source_specs[0].metadata["scope_profile"]
    )
    assert first_occurrence is not None
    data_needs, _projection = project_data_requirement_to_catalog_needs(
        compiled_requirement_spec=source_specs[0].model_dump(mode="python")
    )
    assert len(data_needs) == 1
    assert data_needs[0].metric == "economic.fiscal_balance"
    assert data_needs[0].geography == "UA"
    if candidate_scope_case == "same_scope_duplicate":
        second_intent = candidate_envelope.intents[1]
        first_scope_profile = intent.to_scope_profile(
            design_problem_id=expected_problem.design_problem_id
        )
        second_scope_profile = second_intent.to_scope_profile(
            design_problem_id=expected_problem.design_problem_id
        )
        assert first_scope_profile is not None
        assert second_scope_profile is not None
        assert {
            key: value
            for key, value in first_scope_profile.items()
            if key not in {"profile_id", "candidate_occurrence"}
        } == {
            key: value
            for key, value in second_scope_profile.items()
            if key not in {"profile_id", "candidate_occurrence"}
        }
        second_report = DataRequirementCompiler().compile_for_scenario(
            {
                "scenario_id": expected_problem.design_problem_id,
                "text": raw_request,
                "domain": expected_problem.domain,
                "expected_evidence_contract": {
                    "admissible_data_source_families": ["economic.fiscal_balance"]
                },
                "scenario_profile": second_scope_profile,
            }
        )
        duplicate_specs = tuple(
            spec
            for spec in second_report.specs
            if spec.required_data_families == ("economic.fiscal_balance",)
        )
        assert len(duplicate_specs) == 1
        duplicate_occurrence = verify_candidate_scope_occurrence_profile(
            duplicate_specs[0].metadata["scope_profile"]
        )
        assert duplicate_occurrence is not None
        assert duplicate_occurrence.need_id == "comparison_balance_observation"
        assert duplicate_occurrence.scope_content_sha256 != first_occurrence.scope_content_sha256

    source_registry_path = tmp_path / "source_registry.yaml"
    source_registry_payload = {
        "version": 1,
        "sources": [
            {
                "source_id": "files",
                "family": "files",
                "wave": "F1",
                "endpoint": str(csv_path),
                "enabled": True,
                "connector_id": FileTabularConnector.connector_id,
                "profile_id": profile_id,
                "execution_tier": "transport_ready",
                "run_lane": "empirical",
                "publish_blocking": False,
            },
            {
                "source_id": "files_de",
                "family": "files",
                "wave": "F1",
                "endpoint": str(de_csv_path),
                "enabled": True,
                "connector_id": FileTabularConnector.connector_id,
                "profile_id": de_profile_id,
                "execution_tier": "transport_ready",
                "run_lane": "empirical",
                "publish_blocking": False,
            },
        ],
    }
    source_registry_bytes = (
        json.dumps(
            source_registry_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    source_registry_path.write_bytes(source_registry_bytes)
    source_registry_digest = "sha256:" + hashlib.sha256(source_registry_bytes).hexdigest()
    canonical_registry_loader = catalog_read_api.load_catalog_source_registry

    def load_fixture_source_registry(path: str | Path | None = None) -> Any:
        selected_path = source_registry_path if path is None else Path(path)
        resolved_path = selected_path.resolve(strict=True)
        assert resolved_path == source_registry_path.resolve(strict=True)
        assert "sha256:" + hashlib.sha256(resolved_path.read_bytes()).hexdigest() == (
            source_registry_digest
        )
        return canonical_registry_loader(resolved_path)

    source_registry = load_fixture_source_registry(source_registry_path)
    assert source_registry.source_by_id("files") is not None
    assert source_registry.source_by_id("files_de") is not None
    monkeypatch.setattr(
        catalog_read_api,
        "load_catalog_source_registry",
        load_fixture_source_registry,
    )

    csv_record = _filetabular_record(
        csv_path=csv_path,
        profile_id=profile_id,
        record_id=f"n7-fiscal-{fixture_id}",
        countries=("UA",),
    )
    de_csv_record = _filetabular_record(
        csv_path=de_csv_path,
        profile_id=de_profile_id,
        record_id=f"n7-fiscal-de-{fixture_id}",
        countries=("DE",),
        source_id="files_de",
    )
    catalog_owner_root = tmp_path / "catalog-fixture-owner"
    _write_substrate_catalog_fixture(catalog_owner_root)
    owner_paths = default_substrate_catalog_paths(REPO_ROOT, source_owner_root=catalog_owner_root)
    owner_paths.schema_regime_registry_path.write_text('{"regimes": {}}\n', encoding="utf-8")
    published = await asyncio.to_thread(
        build_published_catalog_fixture,
        catalog_owner_root / "primary-published-catalog",
        monkeypatch,
        additional_profiles=(local_profile, de_profile),
        additional_records=(csv_record, de_csv_record),
    )
    request.addfinalizer(published.close)
    request.addfinalizer(published.producer_graph.close)
    assert published.report_basis_state == "current"
    assert published.publish_receipt_state == "current"
    assert profile_id in published.profile_ids
    assert de_profile_id in published.profile_ids

    catalog_selection = CatalogServingSourceSelection(
        snapshot_root=published.snapshot_root,
        source_owner_root=catalog_owner_root,
        catalog_run_profile="prod_full",
    )
    selected_source_root = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "generic-v3-selected-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("served_tax_global_scalar"),
    ).root
    source_context = resolve_catalog_serving_source(
        selected_source_root,
        selection=catalog_selection,
        requested_profile="prod_full",
    )
    _require_catalog_selection_source_path(catalog_selection, source_context)

    original_compiler = control_generation_cycle.build_design_problem_from_nl_request

    def compile_with_span_support(*args: object, **kwargs: object) -> object:
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return original_compiler(*args, **kwargs)

    monkeypatch.setattr(
        control_generation_cycle,
        "build_design_problem_from_nl_request",
        compile_with_span_support,
    )

    fetch_calls: list[Any] = []
    actual_fetch = FileTabularConnector.fetch

    async def count_fetches(owner: Any, handle: Any, request: Any) -> Any:
        fetch_calls.append(request)
        return await actual_fetch(owner, handle, request)

    monkeypatch.setattr(FileTabularConnector, "fetch", count_fetches)
    candidate_scope_assessments: list[tuple[str | None, str, str, str | None]] = []
    original_scope_assessment = (
        RealAcquisitionOwnerGateway._assess_candidate_scope_against_selected_snapshot
    )

    def observe_scope_assessment(
        owner: RealAcquisitionOwnerGateway,
        *,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> Any:
        assessment = original_scope_assessment(
            owner,
            compiled_requirement_spec=compiled_requirement_spec,
        )
        metadata = compiled_requirement_spec.get("metadata")
        scope = metadata.get("scope_profile") if isinstance(metadata, Mapping) else None
        occurrence = scope.get("candidate_occurrence") if isinstance(scope, Mapping) else None
        need_id = occurrence.get("need_id") if isinstance(occurrence, Mapping) else None
        scope_digest = (
            occurrence.get("scope_content_sha256") if isinstance(occurrence, Mapping) else None
        )
        candidate_scope_assessments.append(
            (
                need_id if isinstance(need_id, str) else None,
                assessment.disposition,
                assessment.reason,
                scope_digest if isinstance(scope_digest, str) else None,
            )
        )
        return assessment

    monkeypatch.setattr(
        RealAcquisitionOwnerGateway,
        "_assess_candidate_scope_against_selected_snapshot",
        observe_scope_assessment,
    )
    owner_acquisition_calls: list[tuple[Any, Mapping[str, Any]]] = []
    original_owner_acquire = RealAcquisitionOwnerGateway.acquire

    def observe_owner_acquire(
        owner: RealAcquisitionOwnerGateway,
        *,
        record: Any,
        compiled_requirement_spec: Mapping[str, Any],
    ) -> Any:
        owner_acquisition_calls.append((record, compiled_requirement_spec))
        return original_owner_acquire(
            owner,
            record=record,
            compiled_requirement_spec=compiled_requirement_spec,
        )

    monkeypatch.setattr(RealAcquisitionOwnerGateway, "acquire", observe_owner_acquire)
    selected_database_path = (
        catalog_selection.snapshot_root / catalog_selection.database_relative_path
    ).resolve(strict=True)
    app: Any | None = None
    client: Any | None = None
    client_started = False
    control_service: Any | None = None
    registry: Any | None = None
    previous_contract_registry: Any | None = None
    previous_contract_validation_mode: str | None = None
    fixture_contract_registry: Any | None = None
    fixture_contract_registry_configured = False
    try:
        with ControlledCandidateGateway() as candidate_gateway:
            for key, value in candidate_gateway.environment().items():
                monkeypatch.setenv(key, value)
            monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
            prepared = await prepare_generic_n4_served_replay(
                tmp_path=tmp_path,
                controlled_candidate_gateway=candidate_gateway,
                monkeypatch=monkeypatch,
                tenant_id=tenant_id,
                cell_id=cell_id,
                child_count=1,
                recording_mode="served_tax_global_scalar",
                materialize_source_parameters=True,
                synthetic_settled_provider=True,
                runtime_hints_overlay={
                    DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY: candidate_envelope.model_dump(
                        mode="json"
                    )
                },
                compiler_reply_factory=compiler_reply,
                source_root=selected_source_root,
                catalog_serving_source=source_context,
                catalog_source_selection=catalog_selection,
                raw_request_override=raw_request,
                fiscal_prior_balance_candidate_input=True,
                fiscal_comparison_candidate_input=candidate_scope_case
                in {"disjoint", "same_scope_duplicate"},
            )
            runtime_api_context = prepared.runtime_api_context
            assert prepared.recorded_problem.design_problem_id == expected_problem.design_problem_id
            assert prepared.app_kwargs["catalog_source_selection"] == catalog_selection

            graph = catalog_read_api.DatasetCatalogGraph(
                source_context.database_path,
                source_context.index_dir,
                overlay_path=source_context.overlay_path,
            )
            try:
                service = RetrievalService(
                    curated_dir=REPO_ROOT / "production_data",
                    artifact_store=runtime_api_context.store,
                    dataset_catalog=graph,
                    profiles=published.profile_registry,
                )
                registry = service._registry
                previous_contract_registry = registry._contract_registry
                previous_contract_validation_mode = registry._contract_validation_mode
                contract = ConnectorSchemaContract(
                    contract_id="fixture.n7.fiscal_measurement",
                    connector_id=FileTabularConnector.connector_id,
                    dataset_id="*",
                    schema=DataSchema(
                        schema_id=make_schema_id(
                            FileTabularConnector.connector_id,
                            str(csv_path),
                        ),
                        version=SchemaVersion(1, 0, 0),
                        fields=(
                            FieldSpec(
                                name="country_code", data_type=SchemaType.STRING, nullable=False
                            ),
                            FieldSpec(
                                name="cohort_code", data_type=SchemaType.STRING, nullable=False
                            ),
                            FieldSpec(name="year", data_type=SchemaType.INT64, nullable=False),
                            FieldSpec(
                                name="metric_id", data_type=SchemaType.STRING, nullable=False
                            ),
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
                de_contract = contract.model_copy(
                    update={
                        "contract_id": "fixture.n7.fiscal_measurement.de",
                        "schema": contract.schema.model_copy(
                            update={
                                "schema_id": make_schema_id(
                                    FileTabularConnector.connector_id,
                                    str(de_csv_path),
                                )
                            }
                        ),
                    }
                )
                fixture_contract_registry = build_builtin_contract_registry()
                fixture_contract_registry.register(contract)
                fixture_contract_registry.register(de_contract)
                service._registry.configure_contracts(fixture_contract_registry)
                fixture_contract_registry_configured = True
                assert service._profiles.get(profile_id) == local_profile
                assert service._profiles.get(de_profile_id) == de_profile
                providers = RetrievalProviders(
                    registry=service._registry,
                    profiles=service._profiles,
                    tracer=service._tracer,
                    metrics=service._metrics,
                )
                resolved = service.resolve(
                    DataResolveRequest(
                        data_needs=list(data_needs),
                        mode="hybrid",
                        allow_explore_fallback=False,
                    ),
                    run_profile="prod_full",
                )
                assert len(resolved.fetch_plans) == 1
                plan = resolved.fetch_plans[0]
                assert plan.metric_id == "economic.fiscal_balance"
                assert plan.connector_id == FileTabularConnector.connector_id
                assert plan.profile_id == profile_id
                fetch_count_before_scope_resolution = len(fetch_calls)
                if candidate_scope_case == "disjoint":
                    de_intent = candidate_envelope.intents[1]
                    de_scope_profile = de_intent.to_scope_profile(
                        design_problem_id=expected_problem.design_problem_id
                    )
                    assert de_scope_profile is not None
                    de_compiler_report = DataRequirementCompiler().compile_for_scenario(
                        {
                            "scenario_id": expected_problem.design_problem_id,
                            "text": raw_request,
                            "domain": expected_problem.domain,
                            "expected_evidence_contract": {
                                "admissible_data_source_families": ["economic.fiscal_balance"]
                            },
                            "scenario_profile": de_scope_profile,
                        }
                    )
                    de_source_specs = tuple(
                        spec
                        for spec in de_compiler_report.specs
                        if spec.required_data_families == ("economic.fiscal_balance",)
                    )
                    assert len(de_source_specs) == 1
                    de_data_needs, _de_projection = project_data_requirement_to_catalog_needs(
                        compiled_requirement_spec=de_source_specs[0].model_dump(mode="python")
                    )
                    assert len(de_data_needs) == 1
                    assert de_data_needs[0].geography == "DE"
                    de_resolved = service.resolve(
                        DataResolveRequest(
                            data_needs=list(de_data_needs),
                            mode="hybrid",
                            allow_explore_fallback=False,
                        ),
                        run_profile="prod_full",
                    )
                    assert len(de_resolved.fetch_plans) == 1
                    de_plan = de_resolved.fetch_plans[0]
                    assert de_plan.metric_id == "economic.fiscal_balance"
                    assert de_plan.connector_id == FileTabularConnector.connector_id
                    assert de_plan.profile_id == de_profile_id
                    assert de_plan.dataset_id != plan.dataset_id
                else:
                    duplicate_data_needs, _duplicate_projection = (
                        project_data_requirement_to_catalog_needs(
                            compiled_requirement_spec=duplicate_specs[0].model_dump(mode="python")
                        )
                    )
                    assert len(duplicate_data_needs) == 1
                    assert duplicate_data_needs[0] == data_needs[0]
                    duplicate_resolved = service.resolve(
                        DataResolveRequest(
                            data_needs=list(duplicate_data_needs),
                            mode="hybrid",
                            allow_explore_fallback=False,
                        ),
                        run_profile="prod_full",
                    )
                    assert len(duplicate_resolved.fetch_plans) == 1
                    duplicate_plan = duplicate_resolved.fetch_plans[0]
                    assert duplicate_plan.profile_id == profile_id
                    assert duplicate_plan.dataset_id == plan.dataset_id
                assert len(fetch_calls) == fetch_count_before_scope_resolution
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    capture = service.execute_persisted_fetch_capture(
                        resolved.fetch_plans,
                        preflight=lambda view: RetrievalService.require_bounded_capture_route(
                            service,
                            view,
                            approved_root=REPO_ROOT,
                        ),
                        postflight=lambda _view: None,
                    )
                assert len(capture.previews) == 1
                fetch_receipt_ref = capture.previews[0].fetch_receipt_ref
                assert fetch_receipt_ref is not None
                preview_page_size = max(10, min(plan.max_preview_rows, 50))
                assert tuple(request.page_size for request in fetch_calls) == (
                    preview_page_size,
                    None,
                )
                catalog_binding = graph.bind_fetch_target(
                    metric_id=plan.metric_id,
                    connector_id=plan.connector_id,
                    request_dataset_id=plan.dataset_id,
                    profile_id=plan.profile_id,
                    filters=plan.filters,
                )
                assert catalog_binding is not None
                source_requirement = build_fabric_measurement_requirement(
                    catalog=graph,
                    catalog_binding=catalog_binding,
                    design_problem=prepared.recorded_problem,
                )
                producer_binding = measurement_execution_binding(
                    tmp_path / "measurement-root-binding",
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
                assert producer_binding.authority_eligible
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    measurement_root = MeasurementRootProducer(
                        artifact_store=runtime_api_context.store,
                        execution_scope_binding=producer_binding,
                    ).produce_from_fabric_fetch(
                        fetch_receipt_ref=fetch_receipt_ref,
                        catalog=graph,
                        providers=providers,
                        design_problem=prepared.recorded_problem,
                        source_requirement=source_requirement,
                    )
                    evidence = resolve_measurement_root_evidence(
                        store=runtime_api_context.store,
                        measurement_root=measurement_root,
                        catalog=graph,
                        providers=providers,
                        execution_scope_binding=producer_binding,
                    )
                    snapshot_ref = persist_measurement_root_data_snapshot(
                        store=runtime_api_context.store,
                        evidence=evidence,
                        execution_scope_binding=producer_binding,
                    )

                    canada_problem_payload = prepared.recorded_problem.model_dump(mode="json")
                    jurisdiction_time = canada_problem_payload["jurisdiction_time"]
                    assert isinstance(jurisdiction_time, dict)
                    jurisdiction_time["region"] = "Canada"
                    canada_problem = type(prepared.recorded_problem).model_validate(
                        canada_problem_payload
                    )
                    csv_path.write_text(canada_csv, encoding="utf-8")
                    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                        canada_capture = service.execute_persisted_fetch_capture(
                            resolved.fetch_plans,
                            preflight=lambda view: RetrievalService.require_bounded_capture_route(
                                service,
                                view,
                                approved_root=REPO_ROOT,
                            ),
                            postflight=lambda _view: None,
                        )
                    canada_receipt_ref = canada_capture.previews[0].fetch_receipt_ref
                    assert canada_receipt_ref is not None
                    canada_requirement = build_fabric_measurement_requirement(
                        catalog=graph,
                        catalog_binding=catalog_binding,
                        design_problem=canada_problem,
                    )
                    canada_root = MeasurementRootProducer(
                        artifact_store=runtime_api_context.store,
                        execution_scope_binding=producer_binding,
                    ).produce_from_fabric_fetch(
                        fetch_receipt_ref=canada_receipt_ref,
                        catalog=graph,
                        providers=providers,
                        design_problem=canada_problem,
                        source_requirement=canada_requirement,
                    )
                    canada_evidence = resolve_measurement_root_evidence(
                        store=runtime_api_context.store,
                        measurement_root=canada_root,
                        catalog=graph,
                        providers=providers,
                        execution_scope_binding=producer_binding,
                    )
                    canada_snapshot_ref = persist_measurement_root_data_snapshot(
                        store=runtime_api_context.store,
                        evidence=canada_evidence,
                        execution_scope_binding=producer_binding,
                    )
                csv_path.write_text(ua_csv, encoding="utf-8")
            finally:
                graph.close()

            capture_fetch_count = len(fetch_calls)
            assert capture_fetch_count == 8

            runtime_resolution_policy = FastLaneResolutionPolicy(
                max_candidates_per_need=candidate_limit,
                max_fallbacks=2,
            )
            prepared.app_kwargs["fastlane_resolution_policy"] = runtime_resolution_policy
            fastlane_observations: list[tuple[int, int, dict[str, object]]] = []
            original_fastlane_resolve = FastLaneResolver.resolve

            def observe_fastlane_resolve(
                resolver: FastLaneResolver,
                data_needs: list[Any],
                **kwargs: Any,
            ) -> Any:
                policy = resolver.resolution_policy
                fastlane_observations.append(
                    (
                        policy.max_candidates_per_need,
                        policy.max_fallbacks,
                        dict(kwargs),
                    )
                )
                return original_fastlane_resolve(resolver, data_needs, **kwargs)

            monkeypatch.setattr(FastLaneResolver, "resolve", observe_fastlane_resolve)
            retrieval_requests: list[tuple[bool, int, int]] = []
            original_retrieval_resolve = RetrievalService.resolve

            def observe_retrieval_resolve(
                service: RetrievalService,
                resolve_request: Any,
                **kwargs: Any,
            ) -> Any:
                policy = service._fastlane.resolution_policy
                retrieval_requests.append(
                    (
                        resolve_request.allow_explore_fallback,
                        policy.max_candidates_per_need,
                        policy.max_fallbacks,
                    )
                )
                return original_retrieval_resolve(service, resolve_request, **kwargs)

            monkeypatch.setattr(RetrievalService, "resolve", observe_retrieval_resolve)
            app = create_runtime_api_app(**prepared.app_kwargs)
            client = TestClient(app)
            client.__enter__()
            client_started = True
            control_service = app.state._control_service
            stop_embedded_control_worker(control_service)
            worker_bindings: list[Any] = []
            original_compile_and_run = control_service.compile_and_run_recursive_generation_cycle

            async def observe_worker_binding(**kwargs: Any) -> Any:
                worker_bindings.append(kwargs.get("measurement_root_execution_binding"))
                return await original_compile_and_run(**kwargs)

            control_service.compile_and_run_recursive_generation_cycle = observe_worker_binding

            unsupported_policy_response = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": f"n7-fiscal-policy-{fixture_id}"},
                json={
                    **prepared.request_json,
                    "fastlane_resolution_policy": {
                        "max_candidates_per_need": 50,
                        "max_fallbacks": 50,
                    },
                },
            )
            assert unsupported_policy_response.status_code == 422

            accepted_response = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": f"n7-fiscal-selected-{fixture_id}"},
                json={
                    **prepared.request_json,
                    "max_iterations": 1,
                    "data_source": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
                },
            )
            assert accepted_response.status_code == 200, accepted_response.text
            accepted = accepted_response.json()
            assert (
                dispatch_one_control_job(
                    store=control_service._control_store,
                    handler=control_service._process_control_job,
                    expected_job_id=accepted["job_id"],
                )
                == accepted["job_id"]
            )
            job = control_service._control_store.get_job(accepted["job_id"])
            assert job is not None and job.state == "completed"
            assert len(fetch_calls) == capture_fetch_count
            assert len(worker_bindings) == 1
            if candidate_scope_case == "disjoint":
                assert fastlane_observations
                assert retrieval_requests
                assert all(
                    observed_limit == candidate_limit
                    and observed_fallback_limit == 2
                    and overrides == {}
                    for observed_limit, observed_fallback_limit, overrides in fastlane_observations
                )
                assert all(
                    allow_explore_fallback is False
                    and observed_limit == candidate_limit
                    and observed_fallback_limit == 2
                    for allow_explore_fallback, observed_limit, observed_fallback_limit in (
                        retrieval_requests
                    )
                )
                assert [item[:2] for item in candidate_scope_assessments] == [
                    ("prior_balance_observation", "matched"),
                    ("comparison_balance_observation", "different"),
                    ("prior_balance_observation", "matched"),
                    ("comparison_balance_observation", "different"),
                ]
            worker_binding = worker_bindings[0]
            assert worker_binding is not None and worker_binding.authority_eligible
            assert worker_binding.selected_data_snapshot_ref == snapshot_ref
            assert worker_binding.admission.job.job_id == accepted["job_id"]
            assert worker_binding.admission.job.run_id == job.run_id
            assert worker_binding.admission.scope.tenant_id == tenant_id
            assert worker_binding.admission.scope.cell_id == cell_id

            compiled_ref = job.progress.get("compiled_recursive_generation_cycle_ref")
            assert compiled_ref is not None
            compiled_artifact_ref = ArtifactRef.model_validate(
                job.progress.get("compiled_recursive_generation_cycle_artifact_ref")
            )
            assert str(compiled_artifact_ref.artifact_id) == compiled_ref
            assert compiled_artifact_ref.manifest_profile_sha256 is not None
            core_run_id = job.progress.get("core_run_id")
            assert isinstance(core_run_id, str) and core_run_id and core_run_id != job.run_id
            same_job = client.get(f"/api/v1/control/jobs/{accepted['job_id']}")
            same_run = client.get(f"/api/v1/runs/{core_run_id}")
            assert same_job.status_code == 200, same_job.text
            assert same_run.status_code == 200, same_run.text

            fresh_context = build_runtime_api_context(
                cas_root=prepared.cas_root,
                core_runs_root=prepared.cas_root / "runs",
            )
            assert fresh_context is not runtime_api_context
            fresh_app = create_runtime_api_app(
                cas_root=prepared.cas_root,
                core_runs_root=prepared.cas_root / "runs",
                repo_root=selected_source_root,
                enable_security_middlewares=False,
                allow_fixture_identity=True,
                catalog_source_selection=catalog_selection,
                catalog_run_profile="prod_full",
                container_overrides=RuntimeContainerOverrides(
                    runtime_api_context=fresh_context,
                ),
            )
            with TestClient(fresh_app) as fresh_client:
                fresh_control_service = fresh_app.state._control_service
                assert json.dumps(app.openapi(), sort_keys=True, separators=(",", ":")).encode(
                    "utf-8"
                ) == json.dumps(fresh_app.openapi(), sort_keys=True, separators=(",", ":")).encode(
                    "utf-8"
                )
                stop_embedded_control_worker(fresh_control_service)
                fresh_job = fresh_client.get(f"/api/v1/control/jobs/{accepted['job_id']}")
                fresh_run = fresh_client.get(f"/api/v1/runs/{core_run_id}")
                assert fresh_job.status_code == 200, fresh_job.text
                assert fresh_run.status_code == 200, fresh_run.text
                assert {key: value for key, value in fresh_job.json().items() if key != "meta"} == {
                    key: value for key, value in same_job.json().items() if key != "meta"
                }
                assert fresh_run.json()["run"] == same_run.json()["run"]
                fresh_progress = fresh_job.json()["progress"]
                assert (
                    ArtifactRef.model_validate(
                        fresh_progress["compiled_recursive_generation_cycle_artifact_ref"]
                    )
                    == compiled_artifact_ref
                )
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    raw_compiled = fresh_context.store.get_bytes(compiled_artifact_ref)

            from polisyos.runtime.http.services.control.generation_cycle import (
                CompiledRecursiveGenerationCycleRun,
            )

            compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                canon.from_canonical_bytes(raw_compiled)
            )
            if candidate_scope_case == "same_scope_duplicate":
                need_ids = tuple(
                    need.need_id
                    for need in compiled.design_problem.evidence_acquisition_needs.needs
                )
                assert need_ids[-2:] == (
                    "prior_balance_observation",
                    "comparison_balance_observation",
                )
                from polisyos.runtime.quality.design_problem import (
                    DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
                    CandidateAcquisitionIntentEnvelopeV1,
                )

                persisted_envelope = CandidateAcquisitionIntentEnvelopeV1.model_validate(
                    compiled.design_problem.runtime_hints[
                        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY
                    ]
                )
                recursive_run = compiled.recursive_run
                selected_leaves = tuple(
                    node for node in recursive_run.leaf_nodes if node.cycle_run is not None
                )
                selected_cycle_run = (
                    selected_leaves[0].cycle_run if len(selected_leaves) == 1 else None
                )
                selected_cycles = (
                    selected_cycle_run.cycles if selected_cycle_run is not None else ()
                )
                selected_counterexample = next(
                    (cycle.counterexample for cycle in selected_cycles if cycle.counterexample),
                    None,
                )
                selected_diagnostic = (
                    selected_counterexample.diagnostic
                    if selected_counterexample is not None
                    else None
                )
                snapshot = {
                    "candidate_scope_assessments": [
                        {
                            "need_id": need_id,
                            "disposition": disposition,
                            "reason": reason,
                            "scope_content_sha256": scope_digest,
                        }
                        for need_id, disposition, reason, scope_digest in candidate_scope_assessments
                    ],
                    "candidate_intent_ids": [
                        intent.need_id for intent in persisted_envelope.intents
                    ],
                    "compiled_need_ids": list(need_ids),
                    "core_run_id": core_run_id,
                    "fastlane_observations": [
                        {
                            "max_candidates_per_need": observed_limit,
                            "max_fallbacks": observed_fallback_limit,
                            "override_keys": sorted(overrides),
                        }
                        for observed_limit, observed_fallback_limit, overrides in (
                            fastlane_observations
                        )
                    ],
                    "filetabular_fetch_count_after_worker": len(fetch_calls),
                    "filetabular_fetch_count_before_worker": capture_fetch_count,
                    "fresh_job_state": fresh_job.json().get("state"),
                    "fresh_job_status_code": fresh_job.status_code,
                    "fresh_run_status_code": fresh_run.status_code,
                    "owner_gateway_acquire_count": len(owner_acquisition_calls),
                    "retrieval_requests": [
                        {
                            "allow_explore_fallback": allow_explore_fallback,
                            "max_candidates_per_need": observed_limit,
                            "max_fallbacks": observed_fallback_limit,
                        }
                        for allow_explore_fallback, observed_limit, observed_fallback_limit in (
                            retrieval_requests
                        )
                    ],
                    "cycle_terminal_kind": (
                        selected_cycles[0].terminal_kind if len(selected_cycles) == 1 else None
                    ),
                    "cycle_terminal_status": (
                        selected_cycle_run.terminal_status
                        if selected_cycle_run is not None
                        else None
                    ),
                    "diagnostic_code": (
                        selected_diagnostic.code if selected_diagnostic is not None else None
                    ),
                    "diagnostic_message": (
                        selected_diagnostic.message if selected_diagnostic is not None else None
                    ),
                    "acquisition_receipt_count": sum(
                        cycle.acquisition_receipt is not None for cycle in selected_cycles
                    ),
                    "acquisition_routing_report_count": sum(
                        cycle.acquisition_routing_report is not None
                        or cycle.acquisition_routing_report_ref is not None
                        for cycle in selected_cycles
                    ),
                    "acquisition_action_count": len(owner_acquisition_calls),
                    "snapshot_path": str(tmp_path / "f2-same-scope-observation.json"),
                }
                (tmp_path / "f2-same-scope-observation.json").write_text(
                    json.dumps(snapshot, sort_keys=True, indent=2) + "\n",
                    encoding="utf-8",
                )

                # The snapshot captures the full deciding observation before assertions
                # so a mismatch retains both occurrence and no-dispatch evidence.
                assert need_ids[-2:] == (
                    "prior_balance_observation",
                    "comparison_balance_observation",
                ), snapshot
                assert tuple(intent.need_id for intent in persisted_envelope.intents) == (
                    "prior_balance_observation",
                    "comparison_balance_observation",
                ), snapshot
                assert [item[:2] for item in candidate_scope_assessments] == [
                    ("prior_balance_observation", "matched"),
                    ("comparison_balance_observation", "matched"),
                ], snapshot
                first_digest = candidate_scope_assessments[0][3]
                duplicate_digest = candidate_scope_assessments[1][3]
                assert first_digest is not None and duplicate_digest is not None, snapshot
                assert duplicate_digest != first_digest, snapshot
                assert len(fastlane_observations) == 2, snapshot
                assert all(
                    observed_limit == candidate_limit
                    and observed_fallback_limit == 2
                    and overrides == {}
                    for observed_limit, observed_fallback_limit, overrides in fastlane_observations
                ), snapshot
                assert len(retrieval_requests) == 2, snapshot
                assert all(
                    allow_explore_fallback is False
                    and observed_limit == candidate_limit
                    and observed_fallback_limit == 2
                    for allow_explore_fallback, observed_limit, observed_fallback_limit in (
                        retrieval_requests
                    )
                ), snapshot
                assert len(fetch_calls) == capture_fetch_count, snapshot
                assert owner_acquisition_calls == [], snapshot
                assert selected_cycle_run is not None, snapshot
                assert selected_cycle_run.terminal_status == "blocked", snapshot
                assert len(selected_cycles) == 1, snapshot
                assert selected_cycles[0].terminal_kind == "search_ceiling_repair_required", (
                    snapshot
                )
                assert selected_cycles[0].acquisition_routing_report is None, snapshot
                assert selected_cycles[0].acquisition_routing_report_ref is None, snapshot
                assert selected_cycles[0].acquisition_receipt is None, snapshot
                assert selected_diagnostic is not None, snapshot
                assert (
                    selected_diagnostic.code == "n6.value.simulation_effect_basis_not_established"
                ), snapshot
                assert "candidate_acquisition_intent_snapshot_selection_ambiguous" in (
                    selected_diagnostic.message
                ), snapshot
                return
            recursive_run = compiled.recursive_run
            root_node = next(
                node for node in recursive_run.nodes if node.node_ref == recursive_run.root_node_ref
            )
            assert root_node.cycle_run is None
            assert len(root_node.child_refs) == 1
            selected_leaf = next(
                node for node in recursive_run.leaf_nodes if node.cycle_run is not None
            )
            assert selected_leaf.parent_ref == root_node.node_ref
            assert selected_leaf.node_ref == root_node.child_refs[0]
            selected_cycle_run = selected_leaf.cycle_run
            assert selected_cycle_run is not None
            assert selected_cycle_run.terminal_status == "blocked"
            assert selected_cycle_run.blocked_reason == "generic_cycle_simulation_candidate_only"
            assert recursive_run.terminal.kind == "recursive_blocked"
            cycles = tuple(
                cycle
                for cycle in selected_cycle_run.cycles
                if cycle.acquisition_receipt is not None
            )
            assert len(cycles) == 1
            receipt = AcquisitionReceipt.model_validate(cycles[0].acquisition_receipt)
            assert receipt.compiled_spec_count == 1
            assert receipt.compiled_requirement_specs[0]["required_data_families"] == [
                "economic.fiscal_balance"
            ]
            assert receipt.status == "completed_no_results"
            assert receipt.network_call_count == 0
            assert receipt.real_grounding_result_count == 0
            assert receipt.grown_world_before_ref == receipt.grown_world_after_ref
            assert receipt.grown_world_added_slots == ()
            assert len(receipt.owner_artifacts) == 1
            owner_artifact = receipt.owner_artifacts[0]
            owner_response = owner_artifact.payload["owner_response"]
            assert owner_artifact.owner_component == "fabric.retrieval"
            assert (
                owner_response["owner_response_kind"] == "fabric_selected_measurement_root_snapshot"
            )
            assert owner_response["candidate_only"] is True
            assert owner_response["source_agreement_status"] == "not_replayed_at_n7_consumption"
            assert owner_response["selected_data_snapshot_ref"]["artifact_id"] == str(
                snapshot_ref.artifact_id
            )
            assert owner_response["consumer_binding"]["job_id"] == accepted["job_id"]
            assert owner_response["consumer_binding"]["run_id"] == job.run_id
            assert owner_response["consumer_binding"]["tenant_id"] == tenant_id
            assert owner_response["consumer_binding"]["cell_id"] == cell_id
            assert owner_artifact.payload["acquired_substrate_registrations"] == []
            assert owner_artifact.payload["candidate_bindings"] == []
            assert len(fetch_calls) == capture_fetch_count

            from polisyos.core.contracts import DataSnapshotRef

            canada_binding = bind_measurement_root_execution_scope(
                admission=producer_binding.admission,
                job=producer_binding.admission.job,
                execution_scope=producer_binding.admission.scope,
                selected_data_snapshot_ref=DataSnapshotRef.model_validate(
                    canada_snapshot_ref.model_dump(mode="python")
                ),
            )
            negative_gateway = RealAcquisitionOwnerGateway(
                repo_root=selected_source_root,
                artifact_store=runtime_api_context.store,
                catalog_run_profile="prod_full",
                catalog_serving_source=source_context,
                selected_data_snapshot_ref=canada_snapshot_ref,
                measurement_root_execution_binding=canada_binding,
            )
            with (
                catalog_serving_source_scope(source_context),
                tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id),
                pytest.raises(AcquisitionPlannerBindingError) as refused,
            ):
                negative_gateway.acquire(
                    record=receipt.planner_report.acquisition_records[0],
                    compiled_requirement_spec=receipt.compiled_requirement_specs[0],
                )
            assert refused.value.source_refusal_code == "measurement_requirement_scope_mismatch"
            assert len(fetch_calls) == capture_fetch_count

            assert registry is not None and previous_contract_registry is not None
            registry.configure_contracts(
                previous_contract_registry,
                validation_mode=previous_contract_validation_mode or "strict",
            )
            fixture_contract_registry_configured = False
            missing_contract_gateway = RealAcquisitionOwnerGateway(
                repo_root=selected_source_root,
                artifact_store=runtime_api_context.store,
                catalog_run_profile="prod_full",
                catalog_serving_source=source_context,
                selected_data_snapshot_ref=snapshot_ref,
                measurement_root_execution_binding=worker_binding,
            )
            with (
                catalog_serving_source_scope(source_context),
                tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id),
                pytest.raises(AcquisitionPlannerBindingError) as missing_contract,
            ):
                missing_contract_gateway.acquire(
                    record=receipt.planner_report.acquisition_records[0],
                    compiled_requirement_spec=receipt.compiled_requirement_specs[0],
                )
            assert (
                missing_contract.value.source_refusal_code
                == "n7_selected_measurement_root_contract_not_current"
            )
            assert len(fetch_calls) == capture_fetch_count
    finally:
        if client is not None:
            if client_started:
                client.__exit__(None, None, None)
            else:
                client.close()
        if control_service is not None:
            stop_embedded_control_worker(control_service)
        if fixture_contract_registry_configured and registry is not None:
            registry.configure_contracts(
                previous_contract_registry,
                validation_mode=previous_contract_validation_mode or "strict",
            )
