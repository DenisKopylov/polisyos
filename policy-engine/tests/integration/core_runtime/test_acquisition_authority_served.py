"""Integration coverage for the persisted N7 basis at served route intake."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService

from tests._helpers.acquisition_served_history import (
    REPO_ROOT,
    _produce_served_acquisition_history,
)

pytest_plugins = ("tests._helpers.acquisition_served_history",)


def _b09_semantic_basis(record: dict[str, object]) -> str:
    """Independently bind the selected rule and canonical row content.

    Observation IDs and request/event occurrence metadata are deliberately not
    part of this test oracle. The canonical row fields remain fully included.
    """
    import hashlib
    import json

    rule = record["rule_projection"]
    rows = record["rows"]
    assert isinstance(rule, dict)
    assert isinstance(rows, list)
    canonical_rows = []
    for row in rows:
        assert isinstance(row, dict)
        semantic_row = {key: value for key, value in row.items() if key != "observation_id"}
        canonical_rows.append(
            json.dumps(
                semantic_row,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        )
    payload = {
        "schema": "test-only.e02.b09.semantic-basis.v1",
        "rule": rule,
        "rows": sorted(canonical_rows),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def test_served_acquisition_binds_n7_compiler_and_planner_cas_before_reentry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_recorded_candidate_gateway: object,
) -> None:
    """The ordinary served route consumes owner-read N7 reports and re-enters N5.

    The two missing-read probes keep every ref, schema marker, and embedded
    report intact while removing only the selected planner or compiler CAS
    bytes from the actual route resolver. The B09 pair compares the real
    generation-2 reentry with the generation-3 no-growth occurrence; it does
    not claim a second source fetch.
    """

    import json
    from pathlib import Path

    from polisyos.core import canon
    from polisyos.core.artifacts import ArtifactRef, artifact_ref_identity_key
    from polisyos.core.contracts.runtime import RunCandidateSimulationAcquisitionHistoryEntry
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.data_requirement import DataRequirementCompilationReport
    from polisyos.foundry import data_plane as foundry_data_plane
    from polisyos.runtime.quality.acquisition_planner import (
        load_acquisition_planner_report,
        validate_persisted_acquisition_planner_report,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionRouteClosureError,
        AcquisitionRouteLoop,
        AcquisitionRouteLoopReceipt,
        VerifiedAcquisitionRouteClosure,
    )
    from polisyos.runtime.quality.generation_cycle import AcquisitionOverlayReentryReceipt
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository

    prospective_values_reads = []
    original_prospective_values = foundry_data_plane.prepare_json_input_binding_values

    def observe_prospective_values(*args, **kwargs):
        value = original_prospective_values(*args, **kwargs)
        prospective_values_reads.append(value)
        return value

    monkeypatch.setattr(
        foundry_data_plane, "prepare_json_input_binding_values", observe_prospective_values
    )
    from tests._helpers.acquisition_constituent_controls import (
        install_acquisition_constituent_controls,
    )

    controls = install_acquisition_constituent_controls(monkeypatch)
    reconciled_worlds = controls.reconciled_worlds
    refused_value_controls = controls.value_refusals
    model_reconciliations = controls.model_reconciliations
    model_refusals = controls.model_refusals
    reissue_reads = []
    rebound_sources = []
    original_reissue_read = GenerationSourceRepository.load_candidate_scenario_source_for_reissue
    original_source_write = GenerationSourceRepository.persist_candidate_scenario_source_v3

    def observe_prior_evaluation(repository, ref, **kwargs):
        source = original_reissue_read(repository, ref, **kwargs)
        reissue_reads.append((repository, ref, kwargs, source))
        return source

    def observe_rebound_source(repository, *, source_record):
        ref = original_source_write(repository, source_record=source_record)
        rebound_sources.append((repository, ref, source_record))
        return ref

    monkeypatch.setattr(
        GenerationSourceRepository,
        "load_candidate_scenario_source_for_reissue",
        observe_prior_evaluation,
    )
    monkeypatch.setattr(
        GenerationSourceRepository, "persist_candidate_scenario_source_v3", observe_rebound_source
    )

    resolved: list[tuple[AcquisitionRouteLoop, VerifiedAcquisitionRouteClosure]] = []
    removal_controls: set[str] = set()
    original_resolve = AcquisitionRouteLoop.resolve_current_route

    def remove_one_cas_read(
        loop: AcquisitionRouteLoop,
        *,
        run_id: str,
        route_id: str | None,
        before_action_generation: int | None,
        action_job_id: str | None,
        target_ref: ArtifactRef,
        expected_code: str,
    ) -> None:
        target_id = target_ref.artifact_id
        target_identity = artifact_ref_identity_key(target_ref)
        original_get_bytes = loop._artifact_store.get_bytes
        denied_reads = 0

        def missing_selected_artifact(selector: object) -> bytes:
            nonlocal denied_reads
            selected_identity = (
                artifact_ref_identity_key(selector)
                if isinstance(selector, ArtifactRef)
                else str(selector)
            )
            if selected_identity == target_identity or selected_identity == str(target_id):
                denied_reads += 1
                raise FileNotFoundError("controlled_missing_bound_cas_object")
            return original_get_bytes(selector)

        with monkeypatch.context() as removal_patch:
            removal_patch.setattr(
                loop._artifact_store,
                "get_bytes",
                missing_selected_artifact,
            )
            with pytest.raises(AcquisitionRouteClosureError, match=expected_code):
                original_resolve(
                    loop,
                    run_id=run_id,
                    route_id=route_id,
                    before_action_generation=before_action_generation,
                    action_job_id=action_job_id,
                )

        assert denied_reads > 0

    def capture_route(
        loop: AcquisitionRouteLoop,
        *,
        run_id: str,
        route_id: str | None = None,
        before_action_generation: int | None = None,
        action_job_id: str | None = None,
    ) -> VerifiedAcquisitionRouteClosure:
        closure = original_resolve(
            loop,
            run_id=run_id,
            route_id=route_id,
            before_action_generation=before_action_generation,
            action_job_id=action_job_id,
        )
        resolved.append((loop, closure))
        if not removal_controls:
            report = closure.planner_report
            basis_binding = report.requirement_basis_binding
            planner_ref = closure.route_source_cycle.acquisition_routing_report_ref
            assert basis_binding is not None
            assert planner_ref is not None
            assert report == closure.route_source_cycle.acquisition_routing_report

            with tenant_scope(None, tenant_id=closure.tenant_id, cell_id=closure.cell_id):
                assert (
                    validate_persisted_acquisition_planner_report(
                        loop._artifact_store,
                        planner_ref,
                        report,
                        expected_scenario_id=closure.design_problem.design_problem_id,
                        expected_compiled_requirement_ref=(
                            closure.planner_record.compiled_requirement_ref
                        ),
                    )
                    == ()
                )
                persisted_report = load_acquisition_planner_report(
                    loop._artifact_store,
                    planner_ref,
                )
                assert persisted_report == report
                compiler_report = DataRequirementCompilationReport.model_validate(
                    canon.from_canonical_bytes(
                        loop._artifact_store.get_bytes(basis_binding.compiler_report_ref)
                    )
                )

            assert type(compiler_report) is DataRequirementCompilationReport
            assert compiler_report.scenario_id == closure.design_problem.design_problem_id
            assert basis_binding.scenario_id == compiler_report.scenario_id
            assert basis_binding.producer_report_ref == compiler_report.producer_report_ref
            assert basis_binding.input_content_hash == compiler_report.input_content_hash
            assert basis_binding.resolution == compiler_report.requirement_basis
            assert f"run:{compiler_report.run_id}" in compiler_report.subject_refs
            assert f"scenario:{closure.design_problem.design_problem_id}" in (
                compiler_report.subject_refs
            )
            compiled_requirement_ids = {spec.requirement_id for spec in compiler_report.specs}
            assert closure.planner_record.compiled_requirement_ref in compiled_requirement_ids
            removal_controls.add("reports_bound_and_read_back")

            remove_one_cas_read(
                loop,
                run_id=run_id,
                route_id=route_id,
                before_action_generation=before_action_generation,
                action_job_id=action_job_id,
                target_ref=planner_ref,
                expected_code="acquisition_planner_report_readback_failed",
            )
            removal_controls.add("planner_cas_missing")
            remove_one_cas_read(
                loop,
                run_id=run_id,
                route_id=route_id,
                before_action_generation=before_action_generation,
                action_job_id=action_job_id,
                target_ref=basis_binding.compiler_report_ref,
                expected_code="n7_compiler_report_readback_failed",
            )
            removal_controls.add("compiler_cas_missing")
        return closure

    monkeypatch.setattr(AcquisitionRouteLoop, "resolve_current_route", capture_route)
    from tests._helpers import acquisition_production, generic_n4_served_replay
    from tests._helpers.annual_gdp_candidate import (
        ANNUAL_GDP_WDI_PROFILE,
        annual_gdp_candidate_problem,
        annual_gdp_catalog_source,
        build_annual_gdp_candidate_profile,
        build_annual_gdp_candidate_provider,
        install_annual_gdp_route,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )

    # B09 needs an admitted candidate source for the *observed* slot.
    # A government balance observation cannot supply a tax-rate outcome.
    seed = annual_gdp_candidate_problem()
    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "served-candidate-source-root",
        include_owner_slot_manifest=True,
        outcome_variable=seed.outcome_of_interest.target_variable,
        owner_knob_dictionary=generic_n4_served_replay._declared_generic_component_knobs(
            "served_tax_global_scalar"
        ),
    )
    install_annual_gdp_route(
        tmp_path, monkeypatch, attempt_ids=(acquisition_production._ATTEMPT_ID,)
    )
    from polisyos.runtime.quality.intervention_substrate import (
        InterventionSubstrateError,
        default_l6_bundle_paths,
        intervention_generation_registry_bundle,
        load_l6_intervention_substrate,
    )

    # Exercise the real L6 registry before the ordinary served producer. A
    # marker-preserving removal of the actual slot declarations must refuse.
    slot_manifest_path = default_l6_bundle_paths(REPO_ROOT, source_owner_root=source_inputs.root)[
        "slot_family_manifest"
    ]
    selected_slot_bytes = slot_manifest_path.read_bytes()
    selected_bundle = load_l6_intervention_substrate(
        REPO_ROOT, source_owner_root=source_inputs.root
    )
    intervention_generation_registry_bundle(substrate_bundle=selected_bundle)
    removed_slots = json.loads(selected_slot_bytes)
    for family in removed_slots["families"].values():
        family["slots"] = []
    try:
        slot_manifest_path.write_text(json.dumps(removed_slots), encoding="utf-8")
        with pytest.raises(InterventionSubstrateError, match="world_slot_manifest_missing"):
            intervention_generation_registry_bundle(
                substrate_bundle=load_l6_intervention_substrate(
                    REPO_ROOT, source_owner_root=source_inputs.root
                )
            )
    finally:
        slot_manifest_path.write_bytes(selected_slot_bytes)
    restored_bundle = load_l6_intervention_substrate(
        REPO_ROOT, source_owner_root=source_inputs.root
    )
    assert restored_bundle.content_hash == selected_bundle.content_hash
    intervention_generation_registry_bundle(substrate_bundle=restored_bundle)

    def observe_seed(**values: object) -> None:
        assert values["run_id"] and values["profile_selection_ref"]

    from polisyos.scientist.orchestration.engine import BudgetInvocationQuotaPolicy

    quota = BudgetInvocationQuotaPolicy(
        allocation_id="annual-gdp-candidate-reentry",
        total_units=5,
        protected_units=1,
    )
    from polisyos.runtime.quality.acquisition_world_growth import AcquisitionWorldGrowthBridge

    verified_refreshes = []
    resolve_budget = AcquisitionWorldGrowthBridge._ordinary_reentry_budget_profile

    def observe_budget(bridge, closure):
        profile = resolve_budget(bridge, closure)
        if profile is not None and closure.ordinary_offer is None:
            assert profile.n5.invocation_quota_policy == quota
            if not verified_refreshes:
                with monkeypatch.context() as probe:
                    probe.setattr(bridge, "_source_control_service", None)
                    with pytest.raises(
                        ValueError, match="ordinary_source_budget_profile_owner_not_established"
                    ):
                        resolve_budget(bridge, closure)
                with monkeypatch.context() as probe:
                    refresh = bridge._configured_ordinary_refresh(closure)
                    assert refresh is not None
                    changed = refresh.model_copy(
                        update={"profile_selection_ref": "sha256:" + "0" * 64}
                    )
                    probe.setattr(
                        bridge,
                        "config",
                        bridge.config.model_copy(update={"candidate_world_refreshes": (changed,)}),
                    )
                    with pytest.raises(
                        ValueError, match="candidate_simulation_profile_selection_unresolved"
                    ):
                        resolve_budget(bridge, closure)
            verified_refreshes.append(profile.profile_selection_ref)
        return profile

    monkeypatch.setattr(
        AcquisitionWorldGrowthBridge, "_ordinary_reentry_budget_profile", observe_budget
    )
    from polisyos.runtime.http.routes import runs

    project = runs._candidate_acquisition_history_projection
    missing_pair_refusals = []

    def observe_origin(**kwargs):
        history, limitation, current = project(**kwargs)
        if history and not missing_pair_refusals:
            compiled = kwargs["compiled"]
            assert compiled.n4_recursive_source_ref is None
            assert compiled.generic_cycle_simulation_handoff is None
            recursive = kwargs["recursive_run"]
            root = next(
                node for node in recursive.nodes if node.node_ref == recursive.root_node_ref
            )
            cycles = root.cycle_run.cycles
            last = cycles[-1]
            assert last.simulation.candidate_simulation_n4_source_ref is not None
            assert last.simulation.candidate_simulation_n5_input_ref is not None
            invalid = last.simulation.model_copy(update={"candidate_simulation_n5_input_ref": None})
            broken_cycle = last.model_copy(update={"simulation": invalid})
            run = root.cycle_run.model_copy(update={"cycles": (*cycles[:-1], broken_cycle)})
            broken = root.model_copy(update={"cycle_run": run})
            changed = recursive.model_copy(
                update={
                    "nodes": tuple(broken if node is root else node for node in recursive.nodes)
                }
            )
            rows, issue, _ = project(**{**kwargs, "recursive_run": changed})
            assert not rows and issue == "acquisition_action_history_integrity_not_established"
            missing_pair_refusals.append(issue)
        return history, limitation, current

    monkeypatch.setattr(runs, "_candidate_acquisition_history_projection", observe_origin)

    checked_reentry_refs: list[ArtifactRef] = []

    def verify_recovered_reader(
        control: ControlPlaneService, second_reentry_ref: ArtifactRef
    ) -> None:
        """Verify reissue and removal through the reopened, still-live HTTP owner."""
        assert reissue_reads, "ordinary acquisition never resolved its selected prior evaluation"
        repository = GenerationSourceRepository(control._artifact_store)
        for _closed_owner, prior_ref, expected, prior in tuple(reissue_reads):
            actual_new = [
                (ref, source)
                for _repo, ref, source in rebound_sources
                if source.origin_source_ref is not None
                and artifact_ref_identity_key(source.origin_source_ref)
                == artifact_ref_identity_key(prior.origin_source_ref or prior_ref)
                and (source.run_id, source.tenant_id, source.cell_id)
                == (prior.run_id, prior.tenant_id, prior.cell_id)
                and source.job_id != prior.job_id
                and source.candidate.candidate_id == prior.candidate.candidate_id
            ]
            assert actual_new, "same-candidate reissue did not cross the actual worker occurrence"
            with tenant_scope(None, tenant_id=prior.tenant_id, cell_id=prior.cell_id):
                for new_ref, source in actual_new:
                    reopened = repository.load_candidate_scenario_source_v3(
                        new_ref,
                        expected_run_id=source.run_id,
                        expected_job_id=source.job_id,
                        expected_tenant_id=source.tenant_id,
                        expected_cell_id=source.cell_id,
                    )
                    assert reopened == source
                    assert source.semantic_identity_hash == prior.semantic_identity_hash
                    assert source.candidate_occurrence_hash != prior.candidate_occurrence_hash
                    assert source.source_record.source_record.context_job_ref != (
                        prior.source_record.source_record.context_job_ref
                    )
                # A historical job is a selector for verified lineage, not a grant
                # to cross run/tenant/cell or substitute an evaluation occurrence.
                for field, replacement in (
                    ("expected_run_id", "foreign-run"),
                    ("expected_tenant_id", "foreign-tenant"),
                    ("expected_cell_id", "foreign-cell"),
                    ("expected_candidate_id", "foreign-candidate"),
                ):
                    with pytest.raises(ValueError, match=r"(identity|evaluation_binding)_mismatch"):
                        original_reissue_read(
                            repository, prior_ref, **{**expected, field: replacement}
                        )
        assert resolved
        _initial_reader, initial = next(
            (loop, closure)
            for loop, closure in resolved
            if closure.source_cycle.cycle_index == closure.route_source_cycle_index
        )
        continued = max(
            (
                closure
                for _, closure in resolved
                if closure.source_cycle.cycle_index > closure.route_source_cycle_index
            ),
            key=lambda closure: closure.source_cycle.cycle_index,
        )
        assert continued.run_id == initial.run_id
        assert continued.route_id == initial.route_id
        assert continued.route_source_cycle == initial.source_cycle
        assert continued.source_cycle.cycle_index == initial.route_source_cycle_index + 1
        assert continued.source_cycle.selected_candidate_ref == (
            initial.source_cycle.selected_candidate_ref
        )
        prior_n5 = initial.source_cycle.simulation.candidate_simulation_n5_input_ref
        continued_n5 = continued.source_cycle.simulation.candidate_simulation_n5_input_ref
        prior_context = initial.source_cycle.simulation.candidate_simulation_context_job_ref
        continued_context = continued.source_cycle.simulation.candidate_simulation_context_job_ref
        assert prior_n5 is not None
        assert continued_n5 is not None
        assert prior_context is not None
        assert continued_context is not None
        assert artifact_ref_identity_key(prior_n5) != artifact_ref_identity_key(continued_n5)
        assert artifact_ref_identity_key(prior_context) != artifact_ref_identity_key(
            continued_context
        )
        # The recovered client owns a fresh guard. Reopen both generations
        # through that same live owner before the final client shuts down.
        final_loop = resolved[-1][0]
        assert final_loop._artifact_store is control._artifact_store
        with tenant_scope(None, tenant_id=continued.tenant_id, cell_id=continued.cell_id):
            for selected_ref in (prior_n5, continued_n5, prior_context, continued_context):
                assert final_loop._artifact_store.get_bytes(selected_ref)
        # A constructed carrier and an identity callback cannot replace the owner
        # at the direct controller entry. All candidate/source markers remain real;
        # only the proof-producing owner is removed.
        from types import SimpleNamespace

        from polisyos.common.async_tools import run_coro_sync
        from polisyos.runtime.quality.generation_cycle import (
            GenerationCycleController,
            GenerationCycleError,
        )
        from polisyos.scientist.orchestration.engine.budget import BudgetState

        direct_controller = GenerationCycleController(
            artifact_store=final_loop._artifact_store,
            authority_scope="contract_testing",
            repo_root=REPO_ROOT,
        )
        forged_reader = SimpleNamespace(
            _artifact_store=final_loop._artifact_store,
            resolve_current_route=lambda **_selectors: continued,
        )

        class EmptyActionHistory:
            def action_outcomes(self, **_selectors):
                return ()

        stale_exact_reader = AcquisitionRouteLoop(
            control_store=final_loop._control_store,
            artifact_store=final_loop._artifact_store,
            event_log=final_loop._event_log,
            core_source_resolver=final_loop._core_source_resolver,
            tenant_id=continued.tenant_id,
            cell_id=continued.cell_id,
            action_outcome_reader=EmptyActionHistory(),
        )
        for unverified_owner in (
            forged_reader,
            lambda *_selectors: continued,
            stale_exact_reader,
        ):
            with pytest.raises(
                GenerationCycleError, match="acquisition_reentry_route_owner_not_established"
            ):
                run_coro_sync(
                    direct_controller.reenter_after_active_acquisition_overlay(
                        original_run=continued.generation_run,
                        source_cycle=continued.source_cycle,
                        problem=continued.design_problem_basis,
                        overlay_receipt=None,
                        observation_projection=None,
                        baseline_path=tmp_path / "unselected-baseline",
                        overlay_path=tmp_path / "unselected-overlay",
                        budget_state=BudgetState(limits={}),
                        source_control_service=unverified_owner,
                    )
                )

        # Actual action-head replay, not a caller's same-basis declaration, is the
        # source-refresh proof. Keep every history/route marker while removing the
        # selected continuation bytes from the fresh owner reader.
        with tenant_scope(None, tenant_id=continued.tenant_id, cell_id=continued.cell_id):
            assert continued.acquisition_basis_transitions
            assert continued.design_problem_basis == initial.design_problem_basis
            assert continued.source_cycle.grounding.acquisition_requirement is not None
            assert continued.source_cycle.grounding.status == "grounding_unavailable"
            assert continued.source_cycle.value_port.status == "value_pending_n8"
            # The next simulation carries the remaining requirement. The
            # persisted route still belongs to the original planner cycle.
            assert continued.route_source_cycle.acquisition_routing_report == initial.planner_report
            assert continued.planner_report == initial.planner_report
            assert continued.route_source_cycle.acquisition_routing_report_ref is not None
            assert continued.source_cycle.acquisition_routing_report is None
            assert continued.source_cycle.acquisition_routing_report_ref is None
            remove_one_cas_read(
                final_loop,
                run_id=continued.run_id,
                route_id=None,
                before_action_generation=None,
                action_job_id=None,
                target_ref=second_reentry_ref,
                # An absent CAS body fails at the history or artifact reader,
                # before a reentry with a present but invalid body is evaluated.
                expected_code=r"^(acquisition_action_history_not_verified|source_artifact_unverified)$",
            )
        checked_reentry_refs.append(second_reentry_ref)

    with annual_gdp_catalog_source(source_inputs.root, monkeypatch) as prepared:
        result = _produce_served_acquisition_history(
            tmp_path,
            monkeypatch,
            served_recorded_candidate_gateway,
            include_b09_evidence=True,
            recovered_reader_observer=verify_recovered_reader,
            source_owner_root=source_inputs.root,
            include_default_only_compiled_probe=True,
            provider_mode="synthetic_settled_candidate",
            select_local_nl_profile=True,
            invocation_quota_policy=quota,
            run_budget_usd=5.0,
            run_budget_scope="metered_paid_producers_and_bounded_candidate",
            seed_problem=seed,
            seed_continuation_observer=observe_seed,
            candidate_profile_builder=build_annual_gdp_candidate_profile,
            candidate_provider_builder=build_annual_gdp_candidate_provider,
            candidate_refresh_profile=ANNUAL_GDP_WDI_PROFILE,
            expected_intervention_value=0.0,
            prepared_catalog=prepared,
        )

    assert result is not None
    assert len(set(verified_refreshes)) == 1
    assert missing_pair_refusals
    assert prospective_values_reads, "real acquired-world consumer bypassed prospective values"
    assert all(value.applied_binding_ids for value in prospective_values_reads)
    assert reconciled_worlds, "real produced WMR never reached its value consumer"
    assert model_reconciliations, "actual context/NCM values bypassed the model consumer"
    assert model_refusals == {
        "same_source_wrong_n5_baseline",
        "same_state_wrong_declared_scm",
        "unchanged_declaration_wrong_selected_ncm_bytes",
    }
    assert refused_value_controls == {
        "same_target_changed_other_native_component",
        "same_state_wrong_actual_rule",
    }
    source_witness = json.loads(result["source_root_witness_json"])
    assert source_witness["source_root"] == str(source_inputs.root)
    assert Path(source_witness["selected_l1_dcat_path"]).is_relative_to(source_inputs.root)
    assert len(source_witness["selected_l1_dcat_sha256"]) == 64
    assert Path(source_witness["selected_l2_skg_path"]).is_relative_to(source_inputs.root)
    assert len(source_witness["selected_l2_source_sha256"]) == 64
    assert Path(source_witness["selected_l3_lex_path"]).is_relative_to(source_inputs.root)
    assert all(
        Path(source_witness["selected_l6_bundle_paths"][name]).is_relative_to(source_inputs.root)
        for name in (
            "intervention_knob_dictionary",
            "lex_intervention_map",
            "observation_to_contract_manifest",
        )
    )
    assert set(source_witness["selected_l3_row_counts"]) == {
        "lex_amendments",
        "lex_normative_ready_facts",
        "lex_reference_edges",
        "lex_rule_thresholds",
    }
    assert max(source_witness["selected_l3_row_counts"].values(), default=0) < 1000
    assert source_witness["selected_l6_bundle_content_hash"].startswith("sha256:")
    assert prepared[0].catalog_run_profile == "prod_full"
    assert (
        source_witness["catalog_selection"]["catalog_run_profile"]
        == prepared[0].catalog_run_profile
    )
    assert source_witness["catalog_selection"] == prepared[0].model_dump(mode="json")
    assert source_witness["catalog_source"]["selection_basis"] == prepared[1].selection_basis
    assert (
        source_witness["catalog_source"]["database_path"] == source_witness["selected_l1_dcat_path"]
    )
    assert not source_witness["actual_kref_reads"]
    assert rebound_sources
    for _repository, _ref, selected_source in rebound_sources:
        candidate_source = selected_source.source_record.source_record
        assert candidate_source.k_ref_limitation_code == "full_credal_reference_not_consumed"
        assert candidate_source.credal_reference_payload is None
        assert candidate_source.l2_confidence_forwarded is False
    # Source availability on the same WMR is a distinct, independent read.
    actual_kref = source_witness["independent_kref_readback"]
    assert actual_kref["actual_build_repo_root"] == str(source_inputs.root)
    actual_catalog = actual_kref["l1_catalog"]
    assert actual_catalog["selection_owner"] == "catalog_serving_source_paths"
    assert actual_catalog["selection_basis"] == prepared[1].selection_basis
    assert actual_catalog["catalog_run_profile"] == prepared[0].catalog_run_profile
    assert actual_catalog["source_database_path"] == source_witness["selected_l1_dcat_path"]
    assert actual_catalog["source_database_sha256"] == source_witness["selected_l1_dcat_sha256"]
    assert (
        actual_catalog["alignment_row_count"]
        == source_witness["selected_catalog_readback"]["alignment_row_count"]
    )
    assert (
        actual_catalog["alignment_rows_sha256"]
        == source_witness["selected_catalog_readback"]["alignment_rows_sha256"]
    )
    actual_l6 = actual_kref["l6_intervention"]
    assert actual_l6["actual_reader_witnesses"]
    assert (
        actual_l6["profile_bundle_content_hash"]
        == source_witness["selected_l6_bundle_content_hash"]
    )
    assert all(
        reader["bundle"] == source_witness["selected_l6_source_witness"]
        for reader in actual_l6["actual_reader_witnesses"]
    )
    assert all(
        reader["bundle"]["code_root"] == str(REPO_ROOT.resolve())
        and reader["bundle"]["source_owner_root"] == str(source_inputs.root)
        for reader in actual_l6["actual_reader_witnesses"]
    )
    assert set(restored_bundle.knob_dictionary) == {"tax_relief_rate"}
    assert actual_l6["candidate_input_counts"] == {
        "knob_dictionary": 1,
        "lex_intervention_map": 0,
        "observation_routes": 0,
    }
    assert (
        actual_l6["loaded_code_owner_authority"]["source_ref"]
        == (source_witness["selected_l6_source_witness"]["source_refs"]["owner_authority_bindings"])
    )
    assert actual_l6["consumption_status"] == "projected_from_selected_owner_bundle"
    assert actual_l6["kref_edge_count"] > 0
    assert actual_l6["kref_edge_versions"] == [restored_bundle.content_hash]
    assert removal_controls == {
        "reports_bound_and_read_back",
        "planner_cas_missing",
        "compiler_cas_missing",
    }
    b09 = json.loads(result["b09_evidence_json"])
    rule = b09["rule_projection"]
    rows = b09["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["canonical_var"] == ANNUAL_GDP_WDI_PROFILE.target_slot == "global.gdp"
    assert row["source_watermark"]
    assert row["dataset_version"]
    assert b09["source_time_status"] == "not_established"
    assert "new_epoch_same_content_and_actual_changed_row_reissue_unrun" in (b09["limitations"])

    reentry = b09["occurrences"]["generation_2_reentry"]
    no_growth = b09["occurrences"]["generation_3_no_growth"]
    assert reentry["action_generation"] == 2
    assert no_growth["action_generation"] == 3
    assert reentry["route_receipt_ref"] != no_growth["route_receipt_ref"]
    assert reentry["route_manifest_created_at"] != no_growth["route_manifest_created_at"]
    assert reentry["n5_input_ref"] == no_growth["retained_n5_input_ref"]
    assert no_growth["new_n5_input_ref"] is None

    history_by_generation = {
        entry.action_generation: entry
        for entry in (
            RunCandidateSimulationAcquisitionHistoryEntry.model_validate(row)
            for row in b09["history_entries"]
        )
    }
    assert set(history_by_generation) == {1, 2, 3}
    route_views = {
        2: reentry["route_receipt_view"],
        3: no_growth["route_receipt_view"],
    }
    for generation, view in route_views.items():
        entry = history_by_generation[generation]
        route_ref = entry.route_receipt_ref
        assert route_ref.manifest_profile_sha256 is not None
        assert view["manifest_profile_sha256"] == route_ref.manifest_profile_sha256
        assert view["profile_bound_ref"] == route_ref.model_dump(mode="json")
        assert view["identity"] == list(artifact_ref_identity_key(route_ref))
        assert route_ref.kind == view["manifest_kind"]
        assert route_ref.media_type == view["manifest_media_type"]
        assert view["manifest_artifact_id"] == str(route_ref.artifact_id)
        assert view["payload_sha256"] == str(route_ref.artifact_id)
        assert view["receipt_action_generation"] == generation
        assert view["receipt_action_generation"] == entry.action_generation
        assert view["receipt_terminal_outcome"] == entry.terminal_outcome
        assert view["schema_name"] == (f"polisyos.runtime.{AcquisitionRouteLoopReceipt.__name__}")
        # The evaluated reentry selects a V2 basis. The no-growth action
        # has no new evaluation and uses the original terminal family.
        expected_version = {2: "2.0", 3: "1.0"}[generation]
        assert view["schema_version"] == expected_version
        assert view["receipt_schema_version"] == f"AcquisitionRouteLoopReceipt@{expected_version}"

    second_reentry_ref = history_by_generation[2].reentry_receipt_ref
    assert second_reentry_ref is not None
    assert checked_reentry_refs == [second_reentry_ref]
    reentry_view = reentry["reentry_receipt_view"]
    assert second_reentry_ref.manifest_profile_sha256 is not None
    assert reentry_view["manifest_profile_sha256"] == (second_reentry_ref.manifest_profile_sha256)
    assert reentry_view["profile_bound_ref"] == second_reentry_ref.model_dump(mode="json")
    assert reentry_view["identity"] == list(artifact_ref_identity_key(second_reentry_ref))
    assert reentry_view["manifest_artifact_id"] == str(second_reentry_ref.artifact_id)
    assert reentry_view["payload_sha256"] == str(second_reentry_ref.artifact_id)
    assert reentry_view["manifest_kind"] == second_reentry_ref.kind
    assert reentry_view["manifest_media_type"] == second_reentry_ref.media_type
    assert reentry_view["schema_name"] == (
        f"polisyos.runtime.{AcquisitionOverlayReentryReceipt.__name__}"
    )

    assert (
        "route_profile_is_reader_materialized_selected_manifest_view_not_producer_attestation"
        in (b09["limitations"])
    )
    assert no_growth["transport_call_count"] == 0
    assert no_growth["prior_growth_receipt_ref"] != no_growth["no_growth_receipt_ref"]

    generation_2_basis_record = {
        "rule_projection": rule,
        "rows": rows,
        "data_transaction_time": b09["data_transaction_time"],
        "occurrence": reentry,
    }
    generation_3_basis_record = {
        "rule_projection": rule,
        "rows": rows,
        "data_transaction_time": b09["data_transaction_time"],
        "occurrence": no_growth,
    }
    generation_2_basis = _b09_semantic_basis(generation_2_basis_record)
    assert generation_3_basis_record["occurrence"] != generation_2_basis_record["occurrence"]
    assert _b09_semantic_basis(generation_3_basis_record) == generation_2_basis

    # Oracle-only controls: occurrence ID/time do not change the basis, while
    # actual row-content and rule changes do. These controls are not producer
    # executions and do not establish a second acquisition or new-epoch path.
    later_occurrence_control = {
        **generation_3_basis_record,
        "rows": [
            {
                **row,
                "observation_id": row["observation_id"] + "-later-occurrence",
            }
        ],
        "data_transaction_time": b09["data_transaction_time"] + "-later",
        "occurrence": {
            **no_growth,
            "route_manifest_created_at": no_growth["route_manifest_created_at"] + "-later",
        },
    }
    assert _b09_semantic_basis(later_occurrence_control) == generation_2_basis

    content_change_control = {
        **generation_2_basis_record,
        "rows": [{**row, "value": float(row["value"]) + 0.5}],
    }
    assert _b09_semantic_basis(content_change_control) != generation_2_basis

    mapping = rule["candidate_refresh_mapping"]
    changed_mapping = {**mapping, "target_slot_id": mapping["target_slot_id"] + ".changed"}
    changed_rule_control = {
        **generation_2_basis_record,
        "rule_projection": {**rule, "candidate_refresh_mapping": changed_mapping},
    }
    assert _b09_semantic_basis(changed_rule_control) != generation_2_basis


def test_fiscal_seed_without_a_compiled_gap_cannot_open_a_costed_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_recorded_candidate_gateway: object,
) -> None:
    """A local budget and a balance fixture cannot manufacture a missing tax-rate route."""
    from typing import Any

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.acquisition_planner import load_acquisition_planner_report
    from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteClosureError
    from polisyos.scientist.orchestration.engine import BudgetInvocationQuotaPolicy
    from tests._helpers import acquisition_served_history as served
    from tests._helpers.acquisition_production import resolve_completed_wdi_route
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
        complete_candidate_cycle_catalog_source,
    )

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "served-candidate-source-root",
        include_owner_slot_manifest=True,
    )
    observed: list[str] = []

    def check_refusal(**values: Any) -> None:
        job = values["job"]
        fresh = FileSystemCAS.open_existing_read_only(values["cas_root"])
        selected = ArtifactRef.model_validate(
            job.progress["compiled_recursive_generation_cycle_artifact_ref"]
        )
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            load_core_json_artifact(fresh, selected)
        )
        assert compiled.design_problem.outcome_of_interest.target_variable == "global.tax_rate"
        cycles = [
            cycle
            for leaf in compiled.recursive_run.leaf_nodes
            if leaf.cycle_run is not None
            for cycle in leaf.cycle_run.cycles
        ]
        assert len(cycles) == 1
        cycle = cycles[0]
        report_ref = cycle.acquisition_routing_report_ref
        assert report_ref is not None
        report = load_acquisition_planner_report(fresh, report_ref)
        assert report == cycle.acquisition_routing_report
        assert report.status == "blocked" and report.acquisition_records == ()
        assert report.cost_estimation_status == "not_estimated"
        assert cycle.acquisition_cost_basis_record is None
        with pytest.raises(AcquisitionRouteClosureError, match=r"^acquisition_cost_basis_missing$"):
            resolve_completed_wdi_route(
                values["control"],
                run_id=values["run_id"],
                tenant_id=served.TENANT,
                cell_id=served.CELL,
            )
        observed.append(values["run_id"])

    with complete_candidate_cycle_catalog_source(source_inputs.root, monkeypatch) as prepared:
        result = _produce_served_acquisition_history(
            tmp_path,
            monkeypatch,
            served_recorded_candidate_gateway,
            seed_only_context_observer=check_refusal,
            source_owner_root=source_inputs.root,
            include_default_only_compiled_probe=True,
            provider_mode="synthetic_settled_candidate",
            select_local_nl_profile=True,
            invocation_quota_policy=BudgetInvocationQuotaPolicy(
                allocation_id="fiscal-candidate-reentry", total_units=5, protected_units=1
            ),
            run_budget_usd=5.0,
            run_budget_scope="metered_paid_producers_and_bounded_candidate",
            candidate_acquisition_intent="bounded_experiment_voi_unknown",
            prepared_catalog=prepared,
        )
    assert result is not None and observed == [result["run_id"]]
