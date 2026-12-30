"""Serve annual WDI candidates through acquisition, actual N5 and a fresh Runtime reader."""

from __future__ import annotations

import hashlib
import json
import os
from decimal import Decimal
from functools import partial
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

if TYPE_CHECKING:
    from tests._helpers.lane01_x03_cpi_served import AnnualWDICandidateCase

pytest_plugins = ("tests._helpers.acquisition_served_history",)


@pytest.mark.integration
def test_x03_cpi_level_reenters_fresh_served_n5_and_api_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_recorded_candidate_gateway,
) -> None:
    """Bind the real 2010=100 CPI source and distinguish its N5 response from baseline."""
    from tests._helpers.lane01_x03_cpi_served import x03_cpi_case
    from tests.integration.runtime_quality.test_lane01_x03_cpi_candidate import CPI_LEVEL_RESPONSE

    case = x03_cpi_case()
    _run_annual_x03_served_case(
        tmp_path,
        monkeypatch,
        served_recorded_candidate_gateway,
        case=case,
        response_bytes=CPI_LEVEL_RESPONSE,
        expected_observation=Decimal(str(case.source.fixture_value)),
    )


@pytest.mark.integration
def test_x03_independently_selected_wdi_row_reenters_fresh_n5_and_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_recorded_candidate_gateway,
) -> None:
    """Repeat the actual served contrast on an independently selected modeled rate row."""
    from tests._helpers.lane01_x03_cpi_served import load_x03_labor_holdout

    selection = os.environ.get("POLISYOS_E02_X03_HELDOUT_WDI")
    if not selection:
        pytest.skip("An independently selected WDI manifest is required for X03-B02")
    case, response_bytes, raw_percent = load_x03_labor_holdout(Path(selection))
    _run_annual_x03_served_case(
        tmp_path,
        monkeypatch,
        served_recorded_candidate_gateway,
        case=case,
        response_bytes=response_bytes,
        expected_observation=raw_percent / Decimal(100),
        require_distinct_result=True,
    )


def _run_annual_x03_served_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_recorded_candidate_gateway,
    *,
    case: AnnualWDICandidateCase,
    response_bytes: bytes,
    expected_observation: Decimal,
    require_distinct_result: bool = False,
) -> None:
    from dataclasses import replace

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.contracts import DataSnapshot
    from polisyos.core.contracts.fabric import CandidateAcquisitionSourceDataSnapshotLineage
    from polisyos.core.contracts.runtime import (
        RunCandidateSimulationAcquisitionHistoryEntryV5,
        RunDetailsResponse,
    )
    from polisyos.fabric.connectors.profiles import SourceProfileRegistry
    from polisyos.foundry.execute.executor import get_state_path, load_state_snapshot
    from polisyos.runtime.quality import generation_cycle
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedExperimentPolicyTemplate,
        read_candidate_unpriced_policy,
        resolve_current_candidate_unpriced_policy,
    )
    from polisyos.runtime.quality.candidate_acquisition_source import (
        CANDIDATE_ACQUISITION_SOURCE_SCHEMA_V3,
        _selected_compiler_candidate,
    )
    from polisyos.runtime.quality.candidate_experiment_policy_issuer import (
        prepare_candidate_experiment_policies_for_completed_job,
    )
    from polisyos.runtime.quality.capability_resolver import (
        GOVERNED_CAPABILITY_ROWS_PATH,
        RequirementToCapabilityResolver,
    )
    from polisyos.runtime.quality.data_snapshot_lineage import (
        DataSnapshotSourceRowNotEstablishedError,
        validate_data_snapshot_owner_lineage,
    )
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views
    from polisyos.scientist.orchestration.engine import BudgetInvocationQuotaPolicy
    from tests._helpers import acquisition_served_history as served
    from tests._helpers import generic_n4_served_replay
    from tests._helpers.annual_gdp_candidate import annual_gdp_catalog_source
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )
    from tests._helpers.candidate_experiment_served_execution import (
        annual_source_time_limits,
        bind_candidate_test_execution_port_factory,
        run_candidate_experiment_served_execution,
    )
    from tests._helpers.lane01_candidate_action_served import (
        build_candidate_experiment_issuer_port,
    )
    from tests._helpers.lane01_x03_cpi_served import (
        build_x03_annual_candidate_profile,
        build_x03_annual_candidate_provider,
        build_x03_annual_design_problem,
    )
    from tests.integration.core_runtime.test_candidate_experiment_action_served import (
        run_candidate_experiment_action_oracle,
    )

    source = case.source
    outcome = source.target_slot
    observation = float(expected_observation)
    unit = source.canonical_unit
    allocation_id = f"lane01-x03-{case.key}-candidate-experiment"
    monkeypatch.setattr(generation_cycle, "_N7_SOURCE_SEMANTIC_EMISSION_ENABLED", True)
    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / f"x03-{case.key}-source",
        outcome_variable=outcome,
        include_owner_slot_manifest=True,
        owner_knob_dictionary=generic_n4_served_replay._declared_generic_component_knobs(
            "controlled_overlay"
        ),
    )
    problem = build_x03_annual_design_problem(case)
    quota = BudgetInvocationQuotaPolicy(
        allocation_id=allocation_id,
        total_units=5,
        protected_units=1,
    )
    observed: dict[str, Any] = {}
    resolver_loads: list[dict[str, Any]] = []
    original_resolver_loader = RequirementToCapabilityResolver.governed_fixture

    def observe_governed_resolver(
        cls: type[RequirementToCapabilityResolver], repo_root: Path | None = None
    ) -> RequirementToCapabilityResolver:
        started = perf_counter()
        resolver = original_resolver_loader(repo_root)
        resolver_loads.append(
            {
                "capabilities": len(resolver.capabilities),
                "index_ref": resolver.capability_index_ref,
                "source_bytes": (
                    (repo_root / GOVERNED_CAPABILITY_ROWS_PATH).stat().st_size
                    if repo_root is not None
                    else None
                ),
                "elapsed_seconds": perf_counter() - started,
            }
        )
        return resolver

    monkeypatch.setattr(
        RequirementToCapabilityResolver, "governed_fixture", classmethod(observe_governed_resolver)
    )

    def serve_action(**values: Any) -> None:
        control = values["control"]
        run_id = str(values["run_id"])
        assert values["job"].kind == "natural_language_run"
        assert values["job"].state == "completed"
        issuer = build_candidate_experiment_issuer_port(
            tmp_path=tmp_path / f"x03-{case.key}-issuer",
            artifact_store=control._artifact_store,
            source_profile=source,
        )
        quota_snapshot = control._llm_producer_settlement_store.snapshot_safe()
        quota_profile = quota_snapshot.invocation_profiles[run_id]
        assert quota_profile.allocation_id == quota.allocation_id
        assert any(
            reservation.run_id == run_id
            and reservation.profile_digest == quota_profile.profile_digest
            and reservation.purpose == "standard"
            and reservation.status == "completed"
            for reservation in quota_snapshot.invocation_reservations.values()
        )
        template = CandidateUnpricedExperimentPolicyTemplate(
            tenant_id=served.TENANT,
            cell_id=served.CELL,
            authority_entry_id=issuer.entry.entry_id,
            authority_registry_sha256=issuer.registry.content_sha256,
            authority_provision_sha256=issuer.authority.provision_content_sha256,
            attempt_id=issuer.port._provision.live_harness_receipts[0].attempt_id,
            max_http_response_bytes=65_536,
            max_http_decompressed_bytes=65_536,
            max_http_timeout_seconds=15.0,
            max_standard_n5_invocations=quota_profile.total_units - quota_profile.protected_units,
            max_metered_reentry_usd=Decimal("1.00"),
        )
        policy_owner = SimpleNamespace(
            issuer=issuer,
            template=template,
            source_profiles=SourceProfileRegistry.get_instance(),
        )
        original_providers = control._registry_providers
        control._registry_providers = replace(
            original_providers,
            source_profiles=policy_owner.source_profiles,
            candidate_unpriced_policy_bindings=(),
            candidate_unpriced_policy_templates=(template,),
        )
        try:
            with monkeypatch.context() as scoped:
                bind_candidate_test_execution_port_factory(
                    monkeypatch=scoped,
                    control_service=control,
                    fixture_port=issuer.port,
                )
                refs = prepare_candidate_experiment_policies_for_completed_job(
                    control_service=control,
                    source_job_id=values["job"].job_id,
                )
                assert len(refs) == 1
                _, policy = resolve_current_candidate_unpriced_policy(
                    control_service=control,
                    scope=read_candidate_unpriced_policy(
                        store=control._artifact_store,
                        event_log=control._diagnostic_event_log,
                        ref=refs[0],
                    ).scope,
                )
                assert policy.observed_admission is False
                assert policy.publication_authority is False
                assert policy.information_value == policy.monetary_cost == "not_established"

                def fresh_numeric_reader(**reader_values: Any) -> None:
                    reader_control = reader_values["control"]
                    history = reader_values["history"]
                    assert reader_control is not control
                    assert reader_control._artifact_store is not control._artifact_store
                    assert history.terminal.terminal_outcome == "candidate_reentry_completed"
                    assert history.action.observed_admission is False
                    assert history.action.publication_authority is False
                    assert history.action.admitted_observation_delta == 0
                    assert history.source.schema_version == CANDIDATE_ACQUISITION_SOURCE_SCHEMA_V3
                    assert history.source.observation_class == source.source_provenance_class
                    assert history.source.status == "candidate_only"
                    assert history.source.source_currentness == "source_currentness_not_established"
                    assert history.source.observation == pytest.approx(
                        observation, rel=0, abs=1e-12
                    )
                    assert history.source.year == source.year
                    assert history.source.country_code == source.country_code
                    assert history.source.canonical_unit == unit
                    assert history.source.target_slot_id == outcome
                    assert history.source.denominator == source.denominator
                    assert (
                        reader_control._artifact_store.get_bytes(history.source.raw_source_ref)
                        == response_bytes
                    )

                    selected = _selected_compiler_candidate(
                        reader_control._artifact_store,
                        binding=history.source.requirement_basis_binding,
                        compiler_report_ref=history.source.compiler_report_ref,
                        requirement_id=history.source.requirement_id,
                        candidate_digest=history.source.candidate_digest,
                    )[-1]
                    descriptor_metadata = selected.source_assets[0]["metadata"]
                    assert selected.content_digest == history.source.candidate_digest
                    assert descriptor_metadata["indicator_id"] == source.indicator_id
                    assert descriptor_metadata.get("index_base_year") == source.index_base_year
                    assert descriptor_metadata["population_scope"] == source.population
                    assert descriptor_metadata.get("denominator") == source.denominator
                    assert descriptor_metadata["target_world_slot"] == outcome
                    assert descriptor_metadata["canonical_unit"] == unit
                    expected_raw_units = (
                        source.raw_unit,
                        f"{source.raw_unit}_of_{source.denominator}",
                    )
                    assert descriptor_metadata["raw_unit"] in expected_raw_units

                    evaluation = history.evaluation or history.reentry_evaluation
                    assert evaluation is not None
                    n5_input = evaluation.input_record
                    world = n5_input.profile.context_inputs.world_model_record
                    binding = world.slot_binding(outcome)
                    assert binding is not None and binding.state_path == case.state_path
                    assert binding.unit == unit
                    assert n5_input.outcome_variable == outcome
                    assert n5_input.profile.profile_id == case.profile_id
                    assert n5_input.profile.n5.baseline_state[outcome] == pytest.approx(
                        observation, rel=0, abs=1e-5
                    )
                    assert n5_input.profile.n5.baseline_state[outcome] != 0.0
                    assert n5_input.profile.rule.operator_kind == "tax_relief_rate"
                    assert n5_input.profile.rule.parameter_id == "rate"
                    assert n5_input.profile.rule.target_world_slot == "global.tax_rate"
                    assert n5_input.profile.rule.unit_id == "ratio"
                    assert (
                        n5_input.profile.n5.baseline_state["global.tax_rate"]
                        == case.target_baseline
                    )
                    assert n5_input.materialization.value == 0.0

                    views = world_model_artifact_views(world)
                    assert views.bound_state_snapshot_ref is not None
                    state = load_state_snapshot(
                        reader_control._artifact_store,
                        snapshot_ref=views.bound_state_snapshot_ref,
                    )
                    physical_outcome = np.asarray(get_state_path(state, binding.state_path))
                    assert physical_outcome.size == 1
                    assert float(physical_outcome.item()) == pytest.approx(
                        observation, rel=0, abs=1e-5
                    )
                    snapshot = DataSnapshot.model_validate(
                        load_core_json_artifact(
                            reader_control._artifact_store, views.data_snapshot_ref
                        )
                    )
                    assert (
                        type(snapshot.source_lineage)
                        is CandidateAcquisitionSourceDataSnapshotLineage
                    )
                    payload = load_core_json_artifact(
                        reader_control._artifact_store, snapshot.data_ref
                    )
                    selected_source = payload["acquisition"]["selected"]
                    assert selected_source["canonical_variable_id"] == outcome
                    assert selected_source["value"] == pytest.approx(observation, rel=0, abs=1e-12)
                    assert selected_source["canonical_unit"] == unit
                    with pytest.raises(DataSnapshotSourceRowNotEstablishedError):
                        validate_data_snapshot_owner_lineage(
                            reader_control._artifact_store,
                            views.data_snapshot_ref,
                            snapshot,
                        )

                    api_started = perf_counter()
                    if history.evaluation is None:
                        assert history.reentry is not None
                        assert history.reentry.n5_result_ref is not None
                        assert history.selected_basis is not None
                        assert history.selected_basis.basis_role == "blocked"
                        assert history.terminal.selected_evaluation is None
                        assert history.frontier_after == history.frontier_before
                        from polisyos.runtime.http.services.acquisition_action_service import (
                            CandidateExperimentRouteProjection,
                        )

                        source_job = reader_control._control_store.get_job(
                            history.origin.source_job_id
                        )
                        assert source_job is not None
                        assert source_job.run_id == history.origin.run_id
                        response = reader_values["client"].get(
                            f"/api/v1/runs/{history.origin.run_id}"
                            "/candidate-acquisition-experiment",
                            headers=reader_values["headers"],
                        )
                        assert response.status_code == 200, response.text
                        action = CandidateExperimentRouteProjection.model_validate(
                            response.json()
                        ).current_action
                        assert action.status == "completed"
                        assert action.candidate_n5_result is not None
                        result_ref = history.reentry.n5_result_ref
                        result = action.candidate_n5_result
                        assert result.authority_purpose == "candidate_observation_only"
                        body = result.result_body
                        assert body.artifact_ref == result_ref
                        assert body.authority_purpose == "candidate_scenario_n5_only"
                        assert body.publication_authority is False
                        assert body.outcome_units == {outcome: unit}
                        assert body.unit_provenance == "declared_candidate_model"
                    else:
                        result_ref = history.evaluation.selected.n5_result_ref
                        source_job = reader_control._control_store.get_job(
                            history.origin.source_job_id
                        )
                        assert source_job is not None
                        response = reader_values["client"].get(
                            f"/api/v1/runs/{source_job.progress['core_run_id']}",
                            headers=reader_values["headers"],
                        )
                        assert response.status_code == 200, response.text
                        projection = RunDetailsResponse.model_validate_json(
                            response.content
                        ).run.candidate_simulation
                        assert projection is not None and projection.artifact_status == "resolved"
                        assert projection.publication_authority is False
                        entries = tuple(
                            entry
                            for entry in projection.acquisition_history
                            if type(entry) is RunCandidateSimulationAcquisitionHistoryEntryV5
                            and entry.candidate_source_ref == history.action.candidate_source_ref
                            and entry.selected_evaluation is not None
                            and entry.selected_evaluation.n5_result_ref == result_ref
                        )
                        assert len(entries) == 1
                        body = entries[0].selected_n5_observation.result_body
                        assert body is not None and body.artifact_ref == result_ref
                        assert body.publication_authority is False

                    observed["fresh_selected_get"] = {
                        "status": response.status_code,
                        "response_bytes": len(response.content),
                        "elapsed_seconds": perf_counter() - api_started,
                    }
                    expected_effect = float(
                        Decimal("0.5") * (0 - Decimal(str(case.target_baseline)))
                    )
                    expected_outcome = np.float32(float(physical_outcome.item()) + expected_effect)
                    tolerance = 2.0 * float(np.spacing(np.float32(physical_outcome.item())))
                    assert expected_effect < -100 * tolerance
                    assert np.float32(float(physical_outcome.item())) != expected_outcome
                    assert any(row.run_level == "joint" for row in body.trajectories)
                    for trajectory in body.trajectories:
                        assert len(trajectory.points) == 1
                        point = trajectory.points[0]
                        assert point.step == 0
                        assert point.outcomes[outcome] == pytest.approx(
                            float(expected_outcome), rel=0, abs=tolerance
                        )
                        assert point.effects[outcome] == pytest.approx(
                            expected_effect, rel=0, abs=tolerance
                        )
                    observed["fresh_numeric_body"] = body

                def execute_after_replay(**execution_values: Any) -> None:
                    origin = execution_values["origin"]
                    report = origin.planner_report
                    routing = origin.source_cycle.value_port.candidate_n5_l1_routing
                    assert report.schema_version == "policyos.runtime.acquisition_planner.v2"
                    assert origin.source_cycle.acquisition_routing_report == report
                    assert origin.source_cycle.acquisition_cost_basis_record is None
                    assert report.candidate_lineage is not None
                    assert routing is not None
                    gap = routing.requirement_gap
                    assert gap.metadata["availability"]["variable_id"] == outcome
                    assert origin.planner_record in report.acquisition_records
                    assert origin.planner_record.requirement_gap_ref == gap.requirement_gap_id
                    seed_ref = routing.n5_result_ref
                    seed_bytes = (
                        control._artifact_store.get_bytes(seed_ref)
                        if require_distinct_result
                        else None
                    )
                    execution = run_candidate_experiment_served_execution(
                        time_limits=annual_source_time_limits(),
                        values=execution_values["values"],
                        origin=origin,
                        request=execution_values["request"],
                        decision_ref=execution_values["decision_ref"],
                        policy_owner=policy_owner,
                        monkeypatch=scoped,
                        source_profile=source,
                        wdi_response_bytes=response_bytes,
                        fresh_reader_observer=fresh_numeric_reader,
                    )
                    history = execution.terminal_history
                    assert history.terminal.terminal_outcome == "candidate_reentry_completed"
                    assert execution.current_action.status == "completed"
                    if seed_bytes is not None:
                        current_ref = observed["fresh_numeric_body"].artifact_ref
                        assert current_ref.artifact_id != seed_ref.artifact_id
                        assert control._artifact_store.get_bytes(seed_ref) == seed_bytes
                        observed["retained_seed_n5"] = seed_ref.model_dump(mode="json")
                    assert history.action.admitted_observation_delta == 0
                    assert history.action.observed_admission is False
                    assert history.action.publication_authority is False
                    assert history.source.observation == pytest.approx(
                        observation, rel=0, abs=1e-12
                    )
                    assert execution.execution_owner.transport_calls == [
                        (
                            "GET",
                            f"https://api.worldbank.org/v2/country/{source.country_code}"
                            f"/indicator/{source.indicator_id}",
                            {
                                "date": f"{source.year}:{source.year}",
                                "format": "json",
                                "page": "1",
                                "per_page": "1000",
                            },
                        )
                    ]
                    observed["execution"] = execution

                observed.update(
                    run_candidate_experiment_action_oracle(
                        tmp_path=tmp_path,
                        values=values,
                        policy_ref=refs[0],
                        monkeypatch=scoped,
                        idempotency_key=allocation_id,
                        after_replay=execute_after_replay,
                    )
                )
        finally:
            control._registry_providers = original_providers

    with annual_gdp_catalog_source(source_inputs.root, monkeypatch) as prepared:
        observed["substrate_registry_entries"] = len(prepared[2].entries)
        result = served._produce_served_acquisition_history(
            tmp_path,
            monkeypatch,
            served_recorded_candidate_gateway,
            source_owner_root=source_inputs.root,
            prepared_catalog=prepared,
            provider_mode="synthetic_settled_candidate",
            seed_only_context_observer=serve_action,
            run_budget_usd=5.0,
            run_budget_scope="metered_paid_producers_and_bounded_candidate",
            candidate_acquisition_intent="bounded_experiment_voi_unknown",
            select_local_nl_profile=True,
            invocation_quota_policy=quota,
            seed_problem=problem,
            candidate_profile_builder=partial(build_x03_annual_candidate_profile, case=case),
            candidate_provider_builder=partial(build_x03_annual_candidate_provider, case=case),
        )
    assert result is not None
    assert "fresh_numeric_body" in observed and "execution" in observed
    execution = observed["execution"]
    assert execution.standard_invocation_units_after > execution.standard_invocation_units_before
    assert resolver_loads and all(row["capabilities"] for row in resolver_loads)
    body = observed["fresh_numeric_body"]
    joint = next(row for row in body.trajectories if row.run_level == "joint")
    (point,) = joint.points
    (tmp_path / "x03-observation.json").write_text(
        json.dumps(
            {
                "scenario_profile": case.profile_id,
                "country": source.country_code,
                "year": source.year,
                "source_sha256": hashlib.sha256(response_bytes).hexdigest(),
                "source_indicator": source.indicator_id,
                "source_provenance_class": source.source_provenance_class,
                "source_replay_calls": len(execution.execution_owner.transport_calls),
                "canonical_baseline": str(expected_observation),
                "outcome": point.outcomes[outcome],
                "effect": point.effects[outcome],
                "fresh_selected_get": observed["fresh_selected_get"],
                "governed_resolver_loads": resolver_loads,
                "substrate_registry_entries": observed["substrate_registry_entries"],
                "unit": unit,
                "target_baseline": case.target_baseline,
                "candidate_digest": execution.terminal_history.source.candidate_digest,
                "selected_result": body.artifact_ref.model_dump(mode="json"),
                **(
                    {"retained_seed_n5": observed["retained_seed_n5"]}
                    if require_distinct_result
                    else {}
                ),
                "standard_n5_before": execution.standard_invocation_units_before,
                "standard_n5_after": execution.standard_invocation_units_after,
                "publication_authority": body.publication_authority,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _write_labor_preflight_selection(tmp_path: Path, *, row_update: dict[str, object]) -> Path:
    from tests._helpers.lane01_wdi_profiles import UNEMPLOYMENT_PROFILE, fixture_wdi_response

    # The existing development fixture is never used by the held-out selector.
    profile = UNEMPLOYMENT_PROFILE
    body = json.loads(fixture_wdi_response(profile))
    body[1][0].update(row_update)
    response_path = tmp_path / "development-response.json"
    response_path.write_text(json.dumps(body), encoding="utf-8")
    selection = tmp_path / "development-selection.json"
    selection.write_text(
        json.dumps(
            {
                "country_code": profile.country_code,
                "country_id": profile.country_id,
                "year": profile.year,
                "response_path": response_path.name,
                "response_sha256": hashlib.sha256(response_path.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    return selection


@pytest.mark.parametrize(
    ("row_update", "reason"),
    [
        ({"countryiso3code": "ZZZ"}, "response_scope_mismatch"),
        ({"date": "1900"}, "response_scope_mismatch"),
        ({"indicator": {"id": "FP.CPI.TOTL"}}, "response_scope_mismatch"),
        ({"unit": "index"}, "response_unit_mismatch"),
        ({"value": None}, "response_outside_candidate_envelope"),
        ({"value": 0}, "response_outside_candidate_envelope"),
        ({"value": 101}, "response_outside_candidate_envelope"),
    ],
)
def test_x03_labor_holdout_refuses_incompatible_rows_before_runtime(
    tmp_path: Path, row_update: dict[str, object], reason: str
) -> None:
    from tests._helpers.lane01_x03_cpi_served import load_x03_labor_holdout

    selection = _write_labor_preflight_selection(tmp_path, row_update=row_update)
    with pytest.raises(ValueError, match=f"^x03_holdout_{reason}$"):
        load_x03_labor_holdout(selection)


def test_x03_labor_holdout_refuses_raw_bytes_changed_after_selection(tmp_path: Path) -> None:
    from tests._helpers.lane01_x03_cpi_served import load_x03_labor_holdout

    selection = _write_labor_preflight_selection(tmp_path, row_update={"unit": ""})
    path = tmp_path / "development-response.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match=r"^x03_holdout_response_bytes_mismatch$"):
        load_x03_labor_holdout(selection)


def test_x03_labor_development_row_binds_stock_compiler_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preflight the declared envelope and stock source seam without executing N5."""
    from tests._helpers.lane01_candidate_source import (
        Lane01CandidateCompilerInput,
        build_lane01_candidate_source,
    )
    from tests._helpers.lane01_x03_cpi_served import (
        build_x03_annual_design_problem,
        load_x03_labor_holdout,
    )

    selection = _write_labor_preflight_selection(tmp_path, row_update={"unit": ""})
    case, raw, percent = load_x03_labor_holdout(selection)
    source = case.source
    assert source.transform == "fixed_multiplicative"
    assert source.population == source.denominator == "total_labor_force"
    assert source.raw_unit == "percent"
    assert source.canonical_unit == "ratio"
    assert source.valid_min == 0 and source.valid_max == 1
    assert case.state_path == "market.unemployment_rate"
    assert case.target_baseline == 0.01
    model_problem = build_x03_annual_design_problem(case)
    scope = model_problem.runtime_hints["n7_scope_profile"]
    assert scope["profile_id"] == case.scope_profile_id
    assert scope["jurisdiction"] == source.country_code
    assert scope["population"] == source.population
    assert scope["required_constructs"] == [source.construct]
    assert model_problem.outcome_of_interest.target_variable == source.target_slot
    assert model_problem.candidate_lever_space.candidate_levers[0].target_slot == "global.tax_rate"
    compiler_input = Lane01CandidateCompilerInput(
        scenario_id=model_problem.design_problem_id,
        text=model_problem.nl_provenance.raw_request,
        domain=model_problem.domain,
        profile_id=scope["profile_id"],
        jurisdiction=scope["jurisdiction"],
        population=scope["population"],
        entity_scope=scope["entity_scope"],
        time_start=scope["time_window"]["start"],
        time_end=scope["time_window"]["end"],
        time_role=scope["time_role"],
        granularity=scope["granularity"],
        required_constructs=tuple(scope["required_constructs"]),
    )
    result = build_lane01_candidate_source(
        tmp_path / "actual-compiler-and-fabric",
        monkeypatch,
        profile=source,
        compiler_input=compiler_input,
        response_body=raw,
    )
    assert result.source.observation_class == "model_output"
    assert result.source.observation == pytest.approx(float(percent / 100), rel=0, abs=1e-12)
    assert result.source.candidate_digest == result.candidate_digest
    assert result.source.denominator == "total_labor_force"
    assert result.source.canonical_unit == "ratio"
    assert result.source.status == "candidate_only"
    assert result.store.get_bytes(result.source.raw_source_ref) == raw
