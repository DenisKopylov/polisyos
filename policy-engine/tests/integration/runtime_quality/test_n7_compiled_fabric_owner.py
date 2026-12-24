from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
from polisyos.core.contracts.control import FetchPlan
from polisyos.core.contracts.fabric import DataSnapshot, MeasurementRootDataSnapshotLineage
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.data_forge.read_api import catalog as catalog_api
from polisyos.fabric.retrieval.custody import read_captured_fetch
from polisyos.fabric.retrieval.service import RetrievalService
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionWorldSnapshot,
    RealAcquisitionOwnerGateway,
    run_acquisition_closed_loop,
)
from polisyos.runtime.quality.generation_cycle import GenerationCycleController
from polisyos.runtime.quality.substrate_registry import (
    CatalogServingSourceSelection,
    catalog_serving_source_scope,
    resolve_catalog_serving_source,
)
from tests._helpers.controlled_candidate_profile import _current_compiler_problem
from tests._helpers.generic_n4_served_replay import (
    _RECORDING_ID,
    REPO_ROOT,
    _declared_fiscal_tax_problem,
)
from tests._helpers.n7_fiscal_snapshot import (
    capture_fiscal_selected_snapshot,
    compile_fiscal_candidate_requirement,
    publish_fiscal_observation_file,
)
from tests.integration.runtime_quality.test_n7_fiscal_candidate_selected_snapshot_served import (
    _fiscal_candidate_reply,
)
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from typing import Any

    from polisyos.data_requirement import DataRequirementSpec
    from polisyos.runtime.quality.design_problem import (
        CandidateAcquisitionIntentV1,
        DesignProblem,
    )


@pytest.fixture
def fiscal_tax_recording() -> Mapping[str, object]:
    return next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row["design_problem_id"] == _RECORDING_ID
    )


@pytest.fixture
def fiscal_tax_problem(fiscal_tax_recording: Mapping[str, object]) -> DesignProblem:
    return _declared_fiscal_tax_problem(_current_compiler_problem(fiscal_tax_recording))


def _annual_balance_request(problem: DesignProblem, *, geography: str) -> dict[str, object]:
    """Declare fixture observation coordinates independently of a generated requirement."""
    year = problem.jurisdiction_time.data_time
    assert year == "2024"
    return {
        "driver": "acquire_data:government.balance",
        "scope_profile": {
            "profile_id": f"fixture:annual-balance:{geography}:{year}",
            "jurisdiction": geography,
            "time_window": {"start": year, "end": year},
            "time_role": "observation_time",
            "granularity": "annual",
        },
    }


def test_n7_compiler_routes_fiscal_scope_and_refuses_unbound_fixture_spec(
    fiscal_tax_problem: DesignProblem,
) -> None:
    controller = GenerationCycleController()
    request = _annual_balance_request(fiscal_tax_problem, geography="UKR")
    basis = controller._n7_data_requirement_basis_with_report(
        fiscal_tax_problem, acquisition_request=request
    )
    (spec,) = basis.specs
    assert spec.required_data_families == ("government.balance",)
    assert spec.scope.jurisdiction == "UKR"
    assert spec.scope.time_role == "observation_time"
    assert basis.unbound_input_fields == ()
    assert len(basis.routed_compiler_gaps) == 1
    assert "fabric_capture_mode" not in spec.metadata

    foreign = spec.model_copy(update={"required_data_families": ("metric.test",)})
    hinted = fiscal_tax_problem.model_copy(
        update={
            "runtime_hints": {
                **fiscal_tax_problem.runtime_hints,
                "n7_data_requirement_specs": (foreign.model_dump(mode="json"),),
            },
        },
    )
    refused = controller._n7_data_requirement_basis_with_report(hinted, acquisition_request=request)
    assert refused.specs == basis.specs
    assert refused.unbound_input_fields == ("runtime_hints.n7_data_requirement_specs",)
    assert refused.routed_compiler_gaps == ()


@pytest.mark.integration
def test_n7_compiler_requirement_reaches_current_published_catalog_and_local_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fiscal_tax_recording: Mapping[str, object],
) -> None:
    """Capture and reopen the selected candidate observation through its real owners."""
    _raw_request, envelope, problem, _reply = _fiscal_candidate_reply(
        fiscal_tax_recording, include_disjoint_de_intent=True
    )
    selected_intent, foreign_intent = envelope.intents
    metric_id = "economic.fiscal_balance"
    assert problem.outcome_of_interest.target_variable == "government.balance"
    assert selected_intent.construct_ref.value == foreign_intent.construct_ref.value == metric_id
    assert selected_intent.geography.value == "UA" and foreign_intent.geography.value == "DE"
    assert selected_intent.time_start.value == selected_intent.time_end.value == "2023"

    store_root = tmp_path / "cas"
    store = FileSystemCAS(store_root)
    owner_root = tmp_path / "fiscal-file-owner"
    with publish_fiscal_observation_file(owner_root=owner_root, monkeypatch=monkeypatch) as owner:
        source = resolve_catalog_serving_source(
            tmp_path,
            selection=CatalogServingSourceSelection(
                snapshot_root=owner.published.snapshot_root,
                source_owner_root=owner_root,
                catalog_run_profile="prod_full",
            ),
            requested_profile="prod_full",
        )
        assert source.database_path == owner.published.database_path
        assert source.read_source_identity is not None

        def reopen_graph(_db_path: Path, _index_dir: Path) -> catalog_api.DatasetCatalogGraph:
            return catalog_api.DatasetCatalogGraph(
                source.database_path, source.index_dir, overlay_path=source.overlay_path
            )

        def build_service(
            curated_dir: Path,
            artifact_store: FileSystemCAS,
            dataset_catalog: catalog_api.DatasetCatalogGraph,
        ) -> RetrievalService:
            return RetrievalService(
                curated_dir=curated_dir,
                artifact_store=artifact_store,
                dataset_catalog=dataset_catalog,
                providers=owner.providers,
            )

        gateway = RealAcquisitionOwnerGateway(
            repo_root=tmp_path,
            artifact_store=store,
            dataset_catalog_factory=reopen_graph,
            retrieval_service_factory=build_service,
            catalog_run_profile="prod_full",
            catalog_serving_source=source,
        )

        def resolve_balance(
            intent: CandidateAcquisitionIntentV1,
        ) -> tuple[DataRequirementSpec, dict[str, Any]]:
            report = compile_fiscal_candidate_requirement(problem=problem, intent=intent)
            (spec,) = report.specs
            with catalog_serving_source_scope(source):
                receipt = run_acquisition_closed_loop(
                    run_id=f"bounded-balance-{intent.need_id}",
                    acquisition_request={"driver": f"acquire_data:{metric_id}"},
                    data_requirement_specs=report.specs,
                    capability_requirement_resolutions=report.capability_requirement_resolutions,
                    world_snapshot=AcquisitionWorldSnapshot(world_ref="world://fixture/balance"),
                    owner_gateway=gateway,
                )
            assert receipt.network_call_count == 0
            assert receipt.cost_summary_usd == 0.0
            assert receipt.real_grounding_result_count == 0
            assert receipt.grown_world_before_ref == receipt.grown_world_after_ref
            assert receipt.compiled_requirement_specs == (spec.model_dump(mode="json"),)

            (selected,) = tuple(
                artifact
                for artifact in receipt.owner_artifacts
                if artifact.requirement_ref == spec.requirement_id
            )
            (unbound_diagnostic,) = tuple(
                artifact for artifact in receipt.owner_artifacts if artifact is not selected
            )
            (capability,) = report.capability_requirement_resolutions
            assert unbound_diagnostic.requirement_ref == capability.query.requirement_id
            diagnostic_response = unbound_diagnostic.payload["owner_response"]
            assert diagnostic_response["owner_response_kind"] == (
                "fabric_requirement_projection_refusal"
            )
            assert diagnostic_response["fetch_plan_count"] == 0

            assert selected.payload["candidate_bindings"] == []
            assert selected.payload["acquired_substrate_registrations"] == []
            response = selected.payload["owner_response"]
            assert response["candidate_only"] is True
            assert response["owner_response_kind"] == "fabric_catalog_resolution"
            return spec, response

        selected_spec, response = resolve_balance(selected_intent)
        assert owner.fetch_requests == []
        (need,) = response["data_needs"]
        assert (need["metric"], need["geography"], need["granularity"]) == (
            metric_id,
            "UA",
            "annual",
        )
        assert need["time_start"] == need["time_end"] == "2023"
        (raw_plan,) = response["fetch_plans"]
        plan = FetchPlan.model_validate(raw_plan)
        assert plan.dataset_id == str(owner.csv_path)
        assert plan.metric_id == metric_id
        assert plan.date_start == plan.date_end == "2023"
        assert plan.profile_id == owner.profile_id
        assert plan.connector_id == "files.tabular"
        assert plan.source_lane == "catalog"

        _foreign_spec, foreign_scope = resolve_balance(foreign_intent)
        assert foreign_scope["fetch_plan_count"] == 0
        assert any(
            warning.startswith("catalog_scope_incompatible:")
            for warning in foreign_scope["warnings"]
        )
        assert owner.fetch_requests == []

        tenant_id, cell_id = "n7-synthetic-fiscal-tenant", "n7-synthetic-fiscal-cell"
        graph = reopen_graph(source.database_path, source.index_dir)
        try:
            selected = capture_fiscal_selected_snapshot(
                approved_root=owner_root,
                binding_workspace=tmp_path / "measurement-binding",
                expected_csv_path=owner.csv_path,
                source=source,
                graph=graph,
                providers=owner.providers,
                store=store,
                problem=problem,
                spec=selected_spec,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            assert selected.plan == plan
            assert [request.page_size for request in owner.fetch_requests] == [
                max(10, min(plan.max_preview_rows, 50)),
                None,
                None,
            ]
            assert all(request.dataset_id == plan.dataset_id for request in owner.fetch_requests)

            fresh = FileSystemCAS(store_root)
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                snapshot = DataSnapshot.model_validate(
                    load_core_json_artifact(fresh, selected.data_snapshot_ref)
                )
                captured = read_captured_fetch(
                    store=fresh,
                    fetch_receipt_ref=selected.fetch_receipt_ref,
                    catalog=graph,
                    max_payload_bytes=16_384,
                    max_rows=1,
                )
            assert type(snapshot.source_lineage) is MeasurementRootDataSnapshotLineage
            assert snapshot.source_lineage.fetch_receipt_ref == selected.fetch_receipt_ref
            assert snapshot.source_lineage.catalog_binding_ref == selected.catalog_binding_ref
            assert captured.receipt.used_plan == plan
            assert captured.payload_ref == selected.payload_ref
            assert captured.catalog_binding.binding is not None
            assert captured.catalog_binding.binding.source == owner.source_id
            assert captured.catalog_binding.binding.metric_id == plan.metric_id
            assert captured.result.data.to_dict(orient="records") == [
                {
                    "country_code": "UA",
                    "cohort_code": "general government",
                    "year": 2023,
                    "metric_id": metric_id,
                    "unit": "usd",
                    "value": 17.5,
                }
            ]
            assert len(owner.fetch_requests) == 3
        finally:
            graph.close()
