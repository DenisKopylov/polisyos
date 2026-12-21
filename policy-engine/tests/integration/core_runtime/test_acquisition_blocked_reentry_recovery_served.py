"""A real budget-blocked acquisition reentry advances its durable frontier."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polisyos.core import canon
from polisyos.runtime.http.services.control_plane_store import AcquisitionEvaluationFrontierKey
from polisyos.runtime.quality.acquisition_evaluation import (
    AcquisitionEvaluationBasis,
    AcquisitionEvaluationBasisV2,
    AcquisitionEvaluationDecisionV2,
    read_acquisition_basis_or_decision_artifact,
    resolve_selected_acquisition_evaluation_parts,
)
from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoopReceiptV2
from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthReceipt
from polisyos.runtime.quality.generation_cycle import (
    AcquisitionOverlayReentryReceipt,
    GenerationCycleController,
)
from polisyos.runtime.quality.n5_execution_basis import exact_n5_content_bytes
from tests._helpers import acquisition_served_history as fixture
from tests.integration.core_runtime.test_acquisition_retained_sequential_served import (
    _SequentialOracle,
)

pytest_plugins = ("tests._helpers.acquisition_served_history",)


def test_blocked_acquisition_reentry_replaces_frontier_and_survives_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_recorded_candidate_gateway: Any,
) -> None:
    """A later genuine admission may finish without inventing an N5 execution."""
    # Each cold read inventories the whole accumulated history. Keep the
    # ordinary CAS checks and allow the complete scan under concurrent load.
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "10")
    checked: list[str] = []

    def after_real_b(
        *,
        ctx: Any,
        oracle: _SequentialOracle,
        actual_b: Any,
        selected_b: Any,
        witness: Any,
        capture: Any,
        issue_equal_source: Any,
    ) -> None:
        from polisyos.runtime.quality.n5_candidate_content import CONTENT_OBSERVATION_KEY

        if CONTENT_OBSERVATION_KEY in actual_b.result.diagnostics:
            assert witness.completion.status == "recomputed"
            assert witness.profile_stability == "recomputed"
            assert witness.source_image_stability == "recomputed"
            assert witness.protected_use_allowed is False
            assert witness.independent_verification == "not_established"
        else:
            assert witness.predicate_provenance == "recomputed"
        assert actual_b.selected == selected_b
        # Bind the reviewed GDP catalog entry to the served planner's actual query.
        # Discovering a draft candidate grants no right to use it as evidence.
        gdp_resolutions = [
            resolution
            for record in ctx.closure.planner_report.acquisition_records
            for resolution in record.capability_requirement_resolutions or ()
            if resolution.query.construct == candidate_intent.construct_ref.value
        ]
        assert len(gdp_resolutions) == 1
        resolved = gdp_resolutions[0]
        assert resolved.query.source_family_alias == family_rows[0].scenario_family
        assert resolved.candidate_discovery is not None
        assert tuple(item.capability_ref for item in resolved.candidate_discovery.candidates) == (
            gdp_candidates[0].capability_id,
        )
        assert resolved.binding is not None
        assert resolved.binding.construct_ref == "construct:economic.gdp"
        assert resolved.binding.requirement_id == resolved.query.requirement_id
        assert resolved.binding.status == "blocked_rights_boundary"
        assert resolved.binding.authority_envelope_result == "blocked"
        assert resolved.binding.selected_capability_ref is None
        key = AcquisitionEvaluationFrontierKey(
            tenant_id=fixture.TENANT,
            cell_id=fixture.CELL,
            source_job_id=ctx.source_job_id,
            design_problem_ref=ctx.closure.design_problem_ref,
            candidate_id=selected_b.candidate_id,
        )
        with TestClient(ctx.app()) as client:
            control = client.app.state.runtime_container.control_service
            before = fixture._within_fixture_owner(
                control._control_store.read_acquisition_evaluation_frontier, key
            )
            assert before is not None
            assert before.selected_evaluation_witness_ref == str(
                selected_b.n5_execution_ref.artifact_id
            )
            assert before.selected_evaluation_content_hash == actual_b.execution.content_hash

        # Choose an actual, valid fixture route input below the real default
        # stage-3 estimate; no scheduler/N5 callable or receipt is replaced.
        from polisyos.runtime.quality.joint_simulation_horizon import (
            read_joint_simulation_configuration,
        )

        configuration = read_joint_simulation_configuration(capture.controller)
        assert configuration == capture.configuration
        controller = GenerationCycleController(_prepared_n5_configuration=configuration)
        estimated_cost = controller._voi_scheduler._estimated_cost_decimal(3)
        assert isinstance(estimated_cost, Decimal) and estimated_cost > 0
        budget = estimated_cost / Decimal(10)
        old_route = ctx.cases[-1].selected
        ctx.cases[-1].selected = type(old_route).model_validate(
            {**old_route.model_dump(mode="python"), "reentry_budget_usd": budget}
        )
        from tests._helpers.annual_gdp_candidate import ANNUAL_GDP_VALUE_USD

        oracle.value = float(ANNUAL_GDP_VALUE_USD + 1_000_000_000)
        # A fresh, distinct synthetic source value is consumed by the fixture's
        # ordinary WDI route; no acquired value or authority is fabricated.
        oracle.monitor.watch("reentry_cycle", GenerationCycleController._run_cycle)
        negative, positive = issue_equal_source()
        assert negative.receipt.terminal_outcome == "quarantined_no_growth"
        assert negative.job_id != positive.job_id
        terminal = positive.receipt
        assert type(terminal) is AcquisitionRouteLoopReceiptV2
        assert terminal.terminal_outcome == "reentry_completed"
        assert terminal.reentry_receipt_ref is not None
        assert terminal.current_continuation_ref is None
        assert terminal.selected_evaluation is None
        assert terminal.tenant_id == fixture.TENANT and terminal.cell_id == fixture.CELL
        assert terminal.run_id == ctx.run_id and terminal.source_job_id == ctx.source_job_id
        assert terminal.job_id == positive.job_id
        assert terminal.action_generation == negative.receipt.action_generation + 1
        assert positive.after_calls["n5"] == positive.before_calls["n5"]
        assert positive.after_calls["n5_controller"] == positive.before_calls["n5_controller"]
        assert positive.after_calls["reentry_cycle"] > positive.before_calls["reentry_cycle"]

        def inspect_reopened() -> tuple[bytes, str]:
            # A fresh app/control/store reopens the persisted terminal, basis,
            # prior B and frontier under their real scope; no receipt is made here.
            with TestClient(ctx.app()) as client:
                control = client.app.state.runtime_container.control_service
                store, events = control._artifact_store, control._diagnostic_event_log
                head = fixture._within_fixture_owner(
                    control._control_store.get_acquisition_action_head,
                    tenant_id=fixture.TENANT,
                    cell_id=fixture.CELL,
                    run_id=ctx.run_id,
                    source_job_id=ctx.source_job_id,
                    route_id=terminal.route_id,
                    action_generation=terminal.action_generation,
                )
                assert head is not None and head.receipt_phase == "terminal"
                assert head.job_id == positive.job_id
                assert head.receipt_ref == str(positive.receipt_ref.artifact_id)
                reopened = fixture._read_owned_terminal(store, head.receipt_ref)
                assert reopened == terminal
                raw_terminal = fixture._within_fixture_owner(store.get_bytes, head.receipt_ref)
                reentry = AcquisitionOverlayReentryReceipt.model_validate(
                    canon.from_canonical_bytes(
                        fixture._within_fixture_owner(store.get_bytes, terminal.reentry_receipt_ref)
                    )
                )
                assert reentry.source_run_id == ctx.closure.generation_run.run_id
                assert reentry.source_cycle_index == selected_b.cycle_index
                assert reentry.new_cycle.cycle_index == selected_b.cycle_index + 1
                assert reentry.new_cycle.simulation.status == "simulation_blocked"
                assert (
                    reentry.new_cycle.simulation.diagnostics["reason"]
                    == "budget_exhausted_for_next_level"
                )
                assert reentry.new_cycle.simulation.candidate_simulation_n5_input_ref is None
                assert "candidate_simulation_execution_selected_ref" not in (
                    reentry.new_cycle.simulation.diagnostics
                )
                decision = fixture._within_fixture_owner(
                    read_acquisition_basis_or_decision_artifact,
                    store=store,
                    event_log=events,
                    ref=terminal.evaluation_decision_ref,
                    kind="decision",
                )
                # The comparison used a completed V2 basis. Blocking the next
                # simulation selects a separate, unestablished V1 basis.
                assert type(decision) is AcquisitionEvaluationDecisionV2
                assert decision.prior_basis_ref is not None
                assert str(decision.prior_basis_ref.artifact_id) == before.basis_ref
                assert decision.current_basis_ref != terminal.selected_basis_ref
                assert decision.action_job_id == terminal.job_id
                assert decision.action_generation == terminal.action_generation
                assert decision.expected_frontier_ref == before.frontier_ref
                assert decision.expected_frontier_revision == before.revision
                assert decision.tenant_id == key.tenant_id and decision.cell_id == key.cell_id
                assert decision.source_job_id == key.source_job_id
                assert decision.run_id == ctx.run_id
                assert decision.design_problem_ref == key.design_problem_ref
                assert decision.candidate_id == key.candidate_id
                prior, current = (
                    fixture._within_fixture_owner(
                        read_acquisition_basis_or_decision_artifact,
                        store=store,
                        event_log=events,
                        ref=ref,
                        kind="basis",
                    )
                    for ref in (decision.prior_basis_ref, decision.current_basis_ref)
                )
                assert type(prior) is AcquisitionEvaluationBasisV2
                assert prior.content_hash == before.basis_content_hash
                assert type(current) is AcquisitionEvaluationBasisV2
                assert current.predicate_provenance == "recomputed"
                assert decision.comparison_result == "different"
                assert decision.predicate_provenance == "recomputed"
                growth = AcquisitionWorldGrowthReceipt.model_validate(
                    canon.from_canonical_bytes(
                        fixture._within_fixture_owner(store.get_bytes, decision.growth_receipt_ref)
                    )
                )
                assert growth.selection.epoch_id == 2 and growth.admitted_observation_delta > 0
                assert growth.selection.reentry_budget_usd == budget
                basis = fixture._within_fixture_owner(
                    read_acquisition_basis_or_decision_artifact,
                    store=store,
                    event_log=events,
                    ref=terminal.selected_basis_ref,
                    kind="basis",
                )
                assert type(basis) is AcquisitionEvaluationBasis
                for record in (prior, current, basis):
                    assert record.tenant_id == decision.tenant_id
                    assert record.cell_id == decision.cell_id
                    assert record.run_id == decision.run_id
                    assert record.source_job_id == decision.source_job_id
                    assert record.design_problem_ref == decision.design_problem_ref
                    assert record.candidate_id == decision.candidate_id
                for record in (current, basis):
                    assert record.growth_receipt_ref == decision.growth_receipt_ref
                    assert record.admitted_source_ref == decision.admitted_source_ref

                assert basis.predicate_provenance == "not_established"
                assert "acquisition_prior_execution_not_observed" in basis.reason_codes
                assert basis.evaluation is None
                frontier = fixture._within_fixture_owner(
                    control._control_store.read_acquisition_evaluation_frontier, key
                )
                assert frontier is not None and frontier.frontier_ref != before.frontier_ref
                assert frontier.revision == before.revision + 1
                assert frontier.selected_evaluation_witness_ref == terminal.reentry_receipt_ref
                assert frontier.selected_evaluation_witness_ref == str(
                    terminal.selected_evaluation_witness_ref.artifact_id
                )
                assert frontier.selected_evaluation_content_hash == reentry.content_hash
                assert frontier.basis_ref == str(terminal.selected_basis_ref.artifact_id)
                assert frontier.basis_content_hash == basis.content_hash
                assert frontier.selected_evaluation_witness_ref != str(
                    selected_b.n5_execution_ref.artifact_id
                )
                historical_b = fixture._within_fixture_owner(
                    resolve_selected_acquisition_evaluation_parts,
                    artifact_store=store,
                    control_store=control._control_store,
                    tenant_id=fixture.TENANT,
                    cell_id=fixture.CELL,
                    run_id=ctx.run_id,
                    generation_run=ctx.closure.generation_run,
                    source_cycle=ctx.closure.source_cycle,
                    design_problem_ref=ctx.closure.design_problem_ref,
                )
                assert historical_b.selected == selected_b
                assert exact_n5_content_bytes(
                    historical_b.result.content_bound_payload()
                ) == exact_n5_content_bytes(actual_b.result.content_bound_payload())
                return raw_terminal, frontier.frontier_ref

        first = inspect_reopened()
        second = inspect_reopened()
        assert second == first  # A second cold application reads the same durable commit.
        projection = oracle._fresh_projection(ctx)
        rows = [
            row
            for row in projection["acquisition_history"]
            if row["action_generation"] == terminal.action_generation
        ]
        assert len(rows) == 1 and rows[0]["terminal_outcome"] == "reentry_completed"
        row = rows[0]
        assert (
            row["schema_version"] == "policyos.runtime.run_candidate_blocked_acquisition_history.v1"
        )
        assert row["simulation_status"] == "simulation_blocked"
        assert row["scheduler_action"] == "defer"
        assert row["blocker_code"] == "budget_exhausted_for_next_level"
        assert row["numerical_result_status"] == row["currentness_status"] == "not_established"
        assert row["publication_authority"] is False
        assert "selected_n5_observation" not in row and "evaluation_provenance" not in row
        assert row["action_job_id"] == positive.job_id
        assert row["source_job_id"] == ctx.source_job_id
        assert row["candidate_id"] == selected_b.candidate_id
        assert row["source_cycle_index"] == selected_b.cycle_index
        assert row["continued_cycle_index"] == selected_b.cycle_index + 1
        assert row["evaluation_decision_ref"] == terminal.evaluation_decision_ref.model_dump(
            mode="json"
        )
        assert row["selected_basis_ref"] == terminal.selected_basis_ref.model_dump(mode="json")
        # B is the prior occurrence. Its own origin A must stay the immutable
        # root for the blocked C, even though no C input/result was admitted.
        assert actual_b.source.origin_source_ref is not None
        assert actual_b.source.origin_source_ref != selected_b.n4_source_ref
        assert row["reentry_receipt_ref"] == terminal.selected_evaluation_witness_ref.model_dump(
            mode="json"
        )
        assert row["previous_n4_source_ref"] == selected_b.n4_source_ref.model_dump(mode="json")
        assert row["expected_origin_source_ref"] == row["origin_source_ref"]
        assert row["origin_source_ref"] == actual_b.source.origin_source_ref.model_dump(mode="json")
        assert row["new_candidate_source_ref"] != row["previous_n4_source_ref"]
        assert row["new_candidate_source_ref"] != row["origin_source_ref"]

        # Withhold the selected failure basis on a cold read. A terminal receipt
        # and a valid prior N5 alone cannot establish this history entry.
        from polisyos.core.artifacts.store import FileSystemCAS

        original = FileSystemCAS.get_bytes
        missing_reads = []

        def withhold_basis(self: Any, artifact_id: Any, *args: Any, **kwargs: Any) -> bytes:
            ref = artifact_id
            if str(getattr(ref, "artifact_id", ref)) == str(
                terminal.selected_basis_ref.artifact_id
            ):
                missing_reads.append(ref)
                raise FileNotFoundError("selected basis unavailable")
            return original(self, ref, *args, **kwargs)

        with monkeypatch.context() as removal, TestClient(ctx.app()) as reader:
            removal.setattr(FileSystemCAS, "get_bytes", withhold_basis)
            response = reader.get(ctx.history_path, headers=ctx.history_headers)
            assert response.status_code == 200, response.text
            limited = response.json()["run"]["candidate_simulation"]
            assert missing_reads
            assert limited["acquisition_history_limitation_code"] == (
                "acquisition_action_history_integrity_not_established"
            )
            assert limited["acquisition_history"] == []
        assert (
            oracle._fresh_projection(ctx)["acquisition_history"]
            == projection["acquisition_history"]
        )
        checked.append(positive.job_id)

    from polisyos.data_requirement import compiler as requirement_compiler
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
        CandidateAcquisitionIntentEnvelopeV1,
        DesignProblem,
    )
    from tests._helpers import acquisition_chain, annual_gdp_candidate
    from tests._helpers.annual_gdp_candidate import annual_gdp_candidate_problem

    seed_payload = annual_gdp_candidate_problem().model_dump(mode="json")
    scope_profile = {
        "profile_id": "served_wdi_economic_gdp_usa_2024",
        "jurisdiction": "USA",
        "population": "national_economy",
        "entity_scope": "country",
        "time_window": {"start": "2024-01-01", "end": "2024-12-31"},
        "time_role": "observation_time",
        "granularity": "annual",
        "required_constructs": ["economic.gdp"],
    }
    raw_request = (
        seed_payload["nl_provenance"]["raw_request"]
        + " Use the registered economic.gdp construct and its wdi_nominal_gdp_annual "
        "source family for the global.gdp world slot at country scope for the national economy in USA, "
        "with observation time from 2024-01-01 through 2024-12-31."
    )
    seed_payload["nl_provenance"]["raw_request"] = raw_request
    runtime_hints = seed_payload["runtime_hints"]
    runtime_hints.pop("n7_scope_profile", None)
    seed_for_intent = DesignProblem.model_validate(seed_payload)
    candidate_intents = acquisition_chain._served_wdi_candidate_intent(
        seed_for_intent, scope_profile=scope_profile
    )
    intent_payload = candidate_intents.model_dump(mode="json")
    intent_payload["intents"][0]["construct_ref"] = {
        "value": "economic.gdp",
        "source_excerpt": "economic.gdp",
    }
    candidate_intents = CandidateAcquisitionIntentEnvelopeV1.model_validate(intent_payload)
    candidate_intent = candidate_intents.intents[0]
    candidate_intent.validate_request_support(raw_request)
    runtime_hints[DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY] = candidate_intents.model_dump(
        mode="json"
    )
    seed_problem = DesignProblem.model_validate(seed_payload)
    assert seed_problem.outcome_of_interest.target_variable == "global.gdp"
    assert candidate_intent.construct_ref.value == "economic.gdp"
    assert candidate_intent.to_scope_profile(design_problem_id=seed_problem.design_problem_id)[
        "required_constructs"
    ] == ["economic.gdp"]

    project_root = Path(__file__).resolve().parents[3]
    resolver = RequirementToCapabilityResolver.governed_fixture(project_root)
    gdp_candidates = tuple(
        capability
        for capability in resolver.capabilities
        if capability.construct_id == "economic.gdp"
        and capability.capability_lifecycle.state == "draft"
        and capability.identification_mode == "candidate_unverified"
        and not capability.rights_envelope.claim_evidence_use_allowed
        and any(
            asset.metadata.get("target_world_slot") == "global.gdp"
            and asset.metadata.get("indicator_id") == "NY.GDP.MKTP.CD"
            for asset in capability.source_assets
        )
    )
    assert len(gdp_candidates) == 1
    assert gdp_candidates[0].capability_id == (
        "capability:worldbank_wdi_nominal_gdp_source_candidate"
    )
    family_rows = tuple(
        row
        for row in requirement_compiler._load_governed_scenario_family_construct_rows()
        if row.construct == "economic.gdp"
    )
    assert len(family_rows) == 1
    assert family_rows[0].scenario_family == "wdi_nominal_gdp_annual"

    monkeypatch.setattr(
        annual_gdp_candidate,
        "annual_gdp_candidate_problem",
        lambda: seed_problem,
    )
    from tests.integration.core_runtime.test_acquisition_model_transition_served import (
        _run_annual_gdp_first_b,
    )

    _run_annual_gdp_first_b(
        tmp_path,
        monkeypatch,
        served_recorded_candidate_gateway,
        after_real_b,
    )
    assert len(checked) == 1, "the real blocked reentry was not reopened"
