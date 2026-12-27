"""Exercise an authored candidate compound through the actual NCM and CAS reader."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

import polisyos.runtime.quality.recursive_generation_cycle as recursive_cycle
from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, read_core_json_artifact
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.pdc import gy_artifact_self_identity_projection, gy_content_hash
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleError,
    load_joint_simulation_result,
)
from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
from tests.unit.remediation import test_cyc05_authored_relation as authored_witness

controlled_candidate_gateway = authored_witness.controlled_candidate_gateway


def _assert_declared_scope_resolutions(
    components: dict[str, list[str]], query_rows: list[list[str]]
) -> None:
    assert components == {
        "industrial_retention_tax_credit": ["firms", "rural", "sequential", "annual"],
        "procurement_distress_backstop": ["workers", "rural", "bounds_only", "annual"],
    }
    tax_constructs = {
        "budget_flow",
        "inflation",
        "macro_state",
        "regulatory_compliance_rate",
        "risk_score",
        "tax_debt",
    }
    procurement_constructs = {
        "employment_count",
        "informal_economy_indicator",
        "labor_force_participation",
    }
    assert {tuple(query) for query in query_rows} == {
        *(("firms", "rural", construct, "binding_returned") for construct in tax_constructs),
        *(
            ("workers", "rural", construct, "binding_returned")
            for construct in procurement_constructs
        ),
    }


@pytest.mark.asyncio
async def test_authored_joint_requirement_report_is_selected_before_first_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    from fastapi.testclient import TestClient

    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import generation_cycle as served_owner
    from polisyos.runtime.http.services.control_registry_providers import (
        resolve_control_registry_providers,
    )
    from polisyos.runtime.quality.acquisition_planner import (
        validate_persisted_data_requirement_compilation_report,
    )
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver
    from polisyos.runtime.quality.generation_cycle import GenerationCycleController
    from tests._helpers.authored_n4_candidate_source import (
        build_original_capture_candidate_source,
    )
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.generic_n4_served_replay import (
        _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH,
        _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
        REPO_ROOT,
        prepare_generic_n4_served_replay,
    )
    from tests._helpers.local_nl_fixture import install_local_nl_fixture
    from tests._helpers.runtime_http import _DeterministicSpanSupportClient

    identity = build_fixture_identity_claims()
    source_inputs, selected_skg_source = build_original_capture_candidate_source(
        tmp_path / "n4-candidate-source-root"
    )
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=identity.tenant_id,
        cell_id=identity.cell_id,
        recording_mode="scoped_second_capture",
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        preapprove_compiler_scope_before_request=True,
        source_root=source_inputs.root,
        selected_skg_source_override=selected_skg_source,
    )
    assert prepared.source_recording_id == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    assert prepared.source_recording_content_hash == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    assert prepared.recording["derived_from_recording_id"] == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    assert prepared.recording["derived_from_content_hash"] == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    assert prepared.source_root == source_inputs.root
    assert prepared.source_root_witness["selected_l2_skg_path"] == str(
        selected_skg_source.db_path.resolve(strict=True)
    )
    assert prepared.source_root_witness["selected_l2_source_sha256"] == selected_skg_source.sha256
    assert prepared.source_root_witness["selected_l2_version_id"] == selected_skg_source.version_id
    candidate_only_constraint = next(
        constraint
        for constraint in prepared.recorded_problem.constraints
        if constraint.constraint_id == "no_authority_without_a"
    )
    assert candidate_only_constraint.description == candidate_only_constraint.source_text
    assert candidate_only_constraint.source_text in prepared.request_json["request"]
    original_compiler = served_owner.build_design_problem_from_nl_request

    async def compile_with_scoped_span_support(**kwargs: Any) -> Any:
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(
        served_owner, "build_design_problem_from_nl_request", compile_with_scoped_span_support
    )
    providers = resolve_control_registry_providers(
        catalog_source_selection=prepared.app_kwargs["catalog_source_selection"],
        capability_resolver=RequirementToCapabilityResolver.governed_fixture(REPO_ROOT),
    )
    app = create_runtime_api_app(
        **{
            **prepared.app_kwargs,
            "container_overrides": replace(
                prepared.app_kwargs["container_overrides"], control_registry_providers=providers
            ),
        }
    )
    reports = []
    first_leaves = []
    produce = served_owner._persist_authored_joint_candidate_requirements

    def observe_report(**kwargs: Any) -> Any:
        result = produce(**kwargs)
        assert kwargs["capability_resolver"] is providers.capability_resolver
        reports.append(result)
        return result

    async def stop_at_first_leaf(_controller: Any, problem: Any, **_kwargs: Any) -> None:
        assert len(reports) == 1
        first_leaves.append(problem.design_problem_id)
        raise GenerationCycleError("authored_joint_requirements_test_pre_leaf_stop")

    def forbid_paid_stage(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("parent requirement preflight entered a paid stage")

    monkeypatch.setattr(
        served_owner, "_persist_authored_joint_candidate_requirements", observe_report
    )
    monkeypatch.setattr(GenerationCycleController, "run", stop_at_first_leaf)
    monkeypatch.setattr(
        GenerationCycleController, "_run_n7_acquisition_if_requested", forbid_paid_stage
    )
    monkeypatch.setattr(JointSimulationHorizonController, "run", forbid_paid_stage)
    candidate_intent = "authored_joint_components.v1"
    request_payload = {
        **prepared.request_json,
        "joint_interaction_candidate_intent": candidate_intent,
    }
    with (
        tenant_scope(None, tenant_id=prepared.tenant_id, cell_id=prepared.cell_id),
        TestClient(app) as client,
    ):
        service = app.state._control_service
        stop_embedded_control_worker(service)
        local_profile_id = install_local_nl_fixture(
            service,
            controlled_candidate_gateway,
            tmp_path,
            model_id=prepared.model_id,
            questions=(prepared.request_json["request"],),
            include_consolidation=False,
            simulation_profiles=prepared.app_kwargs["generic_cycle_simulation_profiles"],
            simulation_candidate_intent=candidate_intent,
        )
        request_payload["llm_profile_ids"] = [local_profile_id]
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "dc01-authored-requirements-before-leaf"},
            json=request_payload,
        )
        assert response.status_code == 200, response.text
        job_id = response.json()["job_id"]
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=job_id,
            )
            == job_id
        )
        job = service._control_store.get_job(job_id)
        assert job is not None
        assert len(first_leaves) == 1, job.error_message
        assert "compiled_recursive_generation_cycle_artifact_ref" not in job.progress

    (selected,) = reports
    assert selected.source.job_id == job_id
    assert selected.source.run_id == job.run_id
    reader = FileSystemCAS(prepared.cas_root).for_tenant(prepared.tenant_id, prepared.cell_id)
    assert not validate_persisted_data_requirement_compilation_report(
        reader, selected.binding, authored_source=selected.source
    )
    assert validate_persisted_data_requirement_compilation_report(reader, selected.binding) == (
        {"code": "authored_joint_report_not_acquisition_basis"},
    )
    foreign_source = replace(selected.source, context_job_ref=selected.source.profile_ref)
    assert validate_persisted_data_requirement_compilation_report(
        reader, selected.binding, authored_source=foreign_source
    ) == ({"code": "n7_compiler_report_selected_writer_profile_mismatch"},)
    source_path, _ = reader._paths(selected.source.n4_source_ref.artifact_id)
    held_path = source_path.with_suffix(".held-for-dc01-test")
    source_path.rename(held_path)
    try:
        assert validate_persisted_data_requirement_compilation_report(
            reader, selected.binding, authored_source=selected.source
        ) == (
            {"code": "authored_joint_requirement_report_source_unavailable", "role": "n4_source"},
        )
    finally:
        held_path.rename(source_path)
    assert not validate_persisted_data_requirement_compilation_report(
        reader, selected.binding, authored_source=selected.source
    )

    report_ref = selected.binding.compiler_report_ref
    probe = """
import json, sys
from pathlib import Path
from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.data_requirement import DataRequirementCompilationReport
root, tenant, cell, ref = sys.argv[1:]
store = FileSystemCAS(Path(root)).for_tenant(tenant, cell)
selected_ref = ArtifactRef.model_validate_json(ref)
report = DataRequirementCompilationReport.model_validate(load_core_json_artifact(store, selected_ref))
manifest = store.get_manifest(selected_ref)
components = report.metadata['policy_design_case']['components']
print(json.dumps({
    'purpose': report.metadata['authority_purpose'],
    'closure': manifest.same_input_closure.model_dump(mode='json'),
    'inputs': [[item.role, str(item.artifact_id), item.manifest_profile_sha256]
               for item in manifest.inputs],
    'components': {item['component_id']: [item['facets'][name]['value'] for name in (
                    'population_predicate', 'geography_predicate', 'method_need', 'time_predicate')]
                   for item in components},
    'queries': sorted({(row.query.population_filter['type'], row.query.geography,
                        row.query.construct_id, row.state)
                       for row in report.capability_requirement_resolutions}),
}))
"""
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            probe,
            str(prepared.cas_root),
            prepared.tenant_id,
            prepared.cell_id,
            report_ref.model_dump_json(),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=40,
    )
    assert completed.returncode == 0, completed.stderr
    actual = json.loads(completed.stdout.splitlines()[-1])
    assert actual["purpose"] == "candidate_only"
    assert actual["closure"]["status"] == "candidate_only"
    assert actual["closure"]["job_id"] == selected.source.job_id
    assert actual["closure"]["run_id"] == selected.source.run_id
    assert actual["closure"]["tenant_id"] == prepared.tenant_id
    assert actual["closure"]["cell_id"] == prepared.cell_id
    assert actual["inputs"] == [
        [role, str(ref.artifact_id), ref.manifest_profile_sha256]
        for role, ref in selected.source.inputs()
    ]
    _assert_declared_scope_resolutions(actual["components"], actual["queries"])


def test_compound_frontier_with_equal_scopes_keeps_unlinked_global_rows() -> None:
    from polisyos.data_requirement import (
        DataRequirementCompiler,
        PolicyGrammarConceptSpineRefs,
        PolicyGrammarIntent,
        UniversalAuthorityProfile,
    )
    from polisyos.ir.governance import PolicyLayerLevel, PolicySpec
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver
    from polisyos.runtime.quality.workspace.foundry_consumption import (
        _claim_decomposition_input_from_selected_graph,
    )
    from polisyos.scientist.policy_design import compile_claim_decomposition
    from tests._helpers import generic_n4_served_replay as replay

    source = next(
        row
        for row in replay.n4_contract._load_recordings(replay.REPO_ROOT)
        if row.get("design_problem_id") == replay._RECORDING_ID
    )
    problem = replay._current_compiler_problem(source)
    selected = replay._two_child_recording(
        source,
        outcome_variable=problem.outcome_of_interest.target_variable,
        declared_component_scopes=True,
    )
    policy_fields = json.loads(selected["responses"][8]["raw_response"])["policy_spec"]
    for component in policy_fields["interventions"]:
        component["target_region_ids"] = ["rural"]
    run_id = "dc01_equal_declared_component_scopes"
    authority = UniversalAuthorityProfile(
        profile_id="dc01_equal_scope_compilation", authority_type=PolicyLayerLevel.ORGANIZATIONAL
    )
    concepts = PolicyGrammarConceptSpineRefs(
        concept_spine_ref="concept-spine://dc01-equal-scopes",
        jurisdiction_spine_ref="jurisdiction-spine://dc01-equal-scopes",
        canonical_concept_refs=("concept://dc01-equal-scopes",),
    )
    compiler = DataRequirementCompiler(
        capability_resolver=RequirementToCapabilityResolver.governed_fixture(replay.REPO_ROOT)
    )
    basis = compiler.compile_obligation_basis(
        intent=PolicyGrammarIntent.from_problem_policy(
            intent_id=run_id,
            problem_frame=problem.to_ir_problem_frame(),
            policy_spec=PolicySpec.model_validate(policy_fields),
        ),
        authority_profile=authority,
        concept_spine_refs=concepts,
        run_id=run_id,
        generated_at=datetime(2026, 12, 1, tzinfo=UTC),
        intent_text=problem.problem_statement,
    )
    assert basis.obligation_graph is not None and basis.facets is not None
    assert len(basis.case.components) == 2
    assert {row["scope"] for row in basis.facets} == {"workers:rural"}
    assert any(
        item.bundle_key.component_id is None
        and any(
            len(row.get("selected_case_facet_refs", ())) == 22
            for row in item.metadata.get("candidate_metadata_refs", {}).values()
        )
        for item in basis.obligation_graph.blocking_frontier
    )
    payload = _claim_decomposition_input_from_selected_graph(
        run_id=run_id,
        intent=problem.problem_statement,
        graph=basis.obligation_graph,
        concept_spine_refs=concepts.canonical_concept_refs,
        authority_profile_refs=(authority.profile_id,),
    )
    global_ids = {
        row.frontier_id
        for row in basis.obligation_graph.blocking_frontier
        if row.bundle_key.component_id is None
    }
    assert global_ids and all(
        not row.facet_refs for row in payload.obligations if row.obligation_id in global_ids
    )
    ledger = compile_claim_decomposition(payload)
    report = compiler.compile_for_claim_ledger(
        run_id=run_id,
        scenario_id=run_id,
        claim_ledger=ledger,
        facet_snapshots=basis.facets,
        obligation_graph=basis.obligation_graph,
    )
    assert report.capability_requirement_resolutions
    assert {row.query.geography for row in report.capability_requirement_resolutions} == {"rural"}
    assert all(row.state == "binding_returned" for row in report.capability_requirement_resolutions)
    claims_by_query_id = {claim.claim_id.replace("_", "-"): claim for claim in ledger.claims}
    facet_owners = {
        facet.facet_id: (
            facet.metadata["component_id"],
            facet.metadata["source_intervention_sha256"],
        )
        for facet in basis.obligation_graph.facets
    }
    frontier = {item.frontier_id: item for item in basis.obligation_graph.blocking_frontier}
    obligation_owners = {
        item.frontier_id: (item.bundle_key.component_id, item.bundle_key.source_intervention_sha256)
        for item in frontier.values()
    }
    unscoped_context_ids = {
        claim.obligation_refs[0]
        for claim in ledger.claims
        if "obligation_scope_not_established" in claim.blocked_reasons
        and not claim.facet_refs
        and len(claim.obligation_refs) == 1
    }
    assert unscoped_context_ids == global_ids
    declared_constructs = {
        (obligation_owners[item.frontier_id], construct.removeprefix("construct:"))
        for item in frontier.values()
        for construct in item.metadata.get("required_evidence_constructs", ())
    }
    observed_owners = set()
    for resolution in report.capability_requirement_resolutions:
        assert resolution.query.population_filter["type"] == "workers"
        claim = claims_by_query_id[resolution.query.requirement_id.split(":")[2]]
        source_kind, _, source_ref = (
            claim.metadata["source_label"].removeprefix("claim_decomposition.").partition(".")
        )
        contexts = claim.metadata["source_facet_contexts"]
        context_refs = {ctx["facet_ref"] for ctx in contexts}
        assert context_refs == set(claim.facet_refs)
        assert len(context_refs) == len(contexts) > 0
        if source_kind == "facet":
            owner = facet_owners[source_ref]
            assert source_ref in context_refs
        else:
            assert source_kind == "obligation"
            owner = obligation_owners[source_ref]
            assert context_refs == set(frontier[source_ref].metadata["component_facet_refs"])
        assert owner[0] and owner[1]
        assert {facet_owners[ref] for ref in context_refs} == {owner}
        assert {
            (ctx["metadata"]["component_id"], ctx["metadata"]["source_intervention_sha256"])
            for ctx in contexts
        } == {owner}
        assert all(
            obligation_owners[ref] == owner or ref in unscoped_context_ids
            for ref in claim.obligation_refs
        )
        assert (owner, resolution.query.construct_id) in declared_constructs
        observed_owners.add(owner)
    assert observed_owners == {
        (component.component_id, component.source_intervention_sha256)
        for component in basis.case.components
    }


def _declared_joint_polynomial_profile(**kwargs: Any) -> dict[str, Any]:
    """Construct a selected candidate model using the existing artifact owners.

    The polynomial is y=baseline+u+0.4*d+1.6*d², d=a+1.25*b. For binary
    interventions it has the SIM-03 single/joint effects 2, 3 and 9. It also
    has a 4*a*b cross-term for the actual source-selected scalar values.
    """
    from polisyos.core.artifacts import ArtifactRef, ensure_ir_artifact_store
    from polisyos.ir.analytics.ncm import (
        ExogenousSpec,
        NCMSpec,
        StructuralEquation,
        persist_ncm_spec,
    )
    from polisyos.runtime.quality.generic_simulation_admission import GenericCycleN5RequestProfileV3
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views
    from tests._helpers.controlled_candidate_profile import (
        _controlled_direct_ncm_outcome_state_paths,
        _materialize_controlled_world_model_build,
    )

    profiles = kwargs["child_profiles"]
    assert len(profiles) == 2
    first = profiles[0]
    rules = tuple(rule for profile in profiles for rule in profile.n5.component_rules)
    targets = tuple(rule.target_world_slot for rule in rules)
    assert len(targets) == len(set(targets)) == 2
    outcomes = set.intersection(*(set(profile.n5.baseline_state) for profile in profiles)) - set(
        targets
    )
    assert len(outcomes) == 1
    outcome = next(iter(outcomes))
    baseline = dict.fromkeys(targets, 0.0)
    baseline[outcome] = float(first.n5.baseline_state[outcome])
    expression = (
        f"u + {baseline[outcome]!r} + 0.4*(deterministic - {baseline[outcome]!r}) "
        f"+ 1.6*(deterministic - {baseline[outcome]!r})**2"
    )
    spec = NCMSpec(
        endogenous_vars=[*targets, outcome],
        exogenous_specs=[
            ExogenousSpec(
                variable=f"U_{variable}",
                associated_endogenous=variable,
                distribution_params={"mean": 0.0, "std": 0.01 if variable == outcome else 0.0},
            )
            for variable in (*targets, outcome)
        ],
        structural_equations=[
            StructuralEquation(
                variable=target,
                exogenous=f"U_{target}",
                equation_type="linear",
                equation_params={"intercept": 0.0, "coefficients": {}},
            )
            for target in targets
        ]
        + [
            StructuralEquation(
                variable=outcome,
                parents=list(targets),
                exogenous=f"U_{outcome}",
                equation_type="nonlinear",
                equation_params={
                    "intercept": baseline[outcome],
                    "coefficients": {targets[0]: 1.0, targets[1]: 1.25},
                    "noise_expression": expression,
                },
            )
        ],
        is_acyclic=True,
        fit_method="declared_joint_polynomial_candidate_fixture_not_empirical",
    )
    with tenant_scope(None, tenant_id=kwargs["tenant_id"], cell_id=kwargs["cell_id"]):
        ncm_ref = ArtifactRef.model_validate(
            persist_ncm_spec(ensure_ir_artifact_store(kwargs["store"]), spec).model_dump(
                mode="python"
            )
        )
    source_model = first.context_inputs.world_model_record
    views = world_model_artifact_views(source_model)
    units = {slot.slot_id: slot.unit for slot in source_model.policy_slot_map}
    declared_units = {rule.target_world_slot: rule.unit_id for rule in rules}
    declared_units[outcome] = units[outcome]
    built = _materialize_controlled_world_model_build(
        source_world_model_record=source_model,
        artifact_store=kwargs["store"],
        tmp_path=kwargs["tmp_path"] / "declared-polynomial-joint-model",
        source_root=kwargs["source_root"],
        substrate_registry=first.context_inputs.substrate_registry,
        selected_registry_entry_hashes=first.context_inputs.selected_registry_entry_hashes,
        substrate_registry_ref=views.substrate_registry_ref,
        policy_slot_ids=tuple(
            dict.fromkeys(
                [*(slot.slot_id for slot in source_model.policy_slot_map), *targets, outcome]
            )
        ),
        selected_skg_source=kwargs["selected_skg_source"],
        tenant_id=kwargs["tenant_id"],
        cell_id=kwargs["cell_id"],
        ncm_view_refs=(ncm_ref,),
        candidate_baseline_state=baseline,
        candidate_outcome_state_paths=_controlled_direct_ncm_outcome_state_paths(outcome),
        candidate_model_unit_ids=declared_units,
    )
    n5_fields = first.n5.model_dump(
        mode="python", exclude={"schema_version", "component_rules", "ncm_plan_refs"}
    )
    n5_fields["baseline_state"] = baseline
    return {
        **kwargs["root_fields"],
        "world_model_record_ref": built.record_ref,
        "selected_ncm_ref": ncm_ref,
        "context_inputs": first.context_inputs.model_copy(
            update={"world_model_record": built.record}
        ),
        "n5": GenericCycleN5RequestProfileV3(
            **n5_fields, ncm_plan_refs=(ncm_ref,), component_rules=rules
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("declared_component_scope", [False, True], ids=["legacy", "declared"])
async def test_authored_compound_runs_real_joint_ncm_and_fresh_selected_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    declared_component_scope: bool,
) -> None:
    """A source-selected two-component candidate runs its declared additive SCM.

    This reuses the real NL worker, relation writer, and source/selection
    controls. The observers call the unmodified numerical owner and persistence
    path. The declared model is a toy candidate, not empirical coupling.
    """
    from fastapi.testclient import TestClient

    from polisyos.data_requirement import DataRequirementCompilationReport
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.capability_resolver import (
        GOVERNED_CAPABILITY_ROWS_PATH,
        RequirementToCapabilityResolver,
    )
    from polisyos.runtime.quality.credal_reference import CredalReferenceCatalogSourceProfile
    from polisyos.runtime.quality.recursive_generation_cycle import (
        ParentJointCandidateSelectionV3,
    )
    from tests._helpers import generic_n4_served_replay
    from tests._helpers.authored_joint_relationship_order import (
        verify_authored_joint_relationship_order_consumer,
    )
    from tests._helpers.authored_n4_candidate_source import (
        build_original_capture_candidate_source,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        candidate_cycle_catalog_source_readback,
    )

    authored_inputs: list[dict[str, Any]] = []
    writes: list[tuple[Any, Any, Any]] = []
    served: list[tuple[str, dict[str, Any]]] = []
    scoped_replays: list[generic_n4_served_replay.PreparedGenericN4ServedReplay] = []
    source_bound_replays: list[generic_n4_served_replay.PreparedGenericN4ServedReplay] = []
    index_reads: list[tuple[Path, str, str]] = []
    original_authored = recursive_cycle.persist_authored_joint_components
    original_persist = recursive_cycle.persist_joint_simulation_result
    original_get = TestClient.get
    original_prepare = generic_n4_served_replay.prepare_generic_n4_served_replay
    source_inputs, selected_skg_source = build_original_capture_candidate_source(
        tmp_path / "n4-candidate-source-root"
    )

    async def prepare_with_adjudicated_source(**kwargs: Any) -> Any:
        kwargs["source_root"] = source_inputs.root
        kwargs["selected_skg_source_override"] = selected_skg_source
        prepared = await original_prepare(**kwargs)
        source_bound_replays.append(prepared)
        return prepared

    def observe_authored(**kwargs: Any) -> Any:
        result = original_authored(**kwargs)
        authored_inputs.append(kwargs)
        return result

    def observe_persist(result: Any, **kwargs: Any) -> Any:
        ref = original_persist(result, **kwargs)
        writes.append((result, ref, kwargs["store"]))
        return ref

    def observe_get(client: Any, *args: Any, **kwargs: Any) -> Any:
        response = original_get(client, *args, **kwargs)
        if args and str(args[0]).startswith("/api/v1/runs/") and response.status_code == 200:
            served.append((str(args[0]), response.json()))
        return response

    monkeypatch.setattr(recursive_cycle, "persist_authored_joint_components", observe_authored)
    monkeypatch.setattr(recursive_cycle, "persist_joint_simulation_result", observe_persist)
    monkeypatch.setattr(TestClient, "get", observe_get)
    monkeypatch.setattr(
        generic_n4_served_replay,
        "_declared_additive_joint_root_fields",
        _declared_joint_polynomial_profile,
    )
    index_path = generic_n4_served_replay.REPO_ROOT / GOVERNED_CAPABILITY_ROWS_PATH
    if declared_component_scope:
        prepare = prepare_with_adjudicated_source
        load_governed = RequirementToCapabilityResolver.governed_fixture

        async def prepare_declared(**kwargs: Any) -> Any:
            kwargs["recording_mode"] = "scoped_second_capture"
            # Reissue each child against its own scoped response and exact
            # selected atom, never the unmodified parent capture.
            kwargs["condition_synthetic_provider_on_child_sources"] = True
            prepared = await prepare(**kwargs)
            assert prepared.source_root is not None
            selected_index = prepared.source_root / GOVERNED_CAPABILITY_ROWS_PATH
            selected_index.parent.mkdir(parents=True, exist_ok=True)
            selected_index.symlink_to(index_path)
            scoped_replays.append(prepared)
            return prepared

        def load_selected_governed_index(
            _cls: type[RequirementToCapabilityResolver], repo_root: Path | None = None
        ) -> RequirementToCapabilityResolver:
            resolver = load_governed(repo_root)
            if scoped_replays and repo_root == scoped_replays[0].source_root:
                source = repo_root / GOVERNED_CAPABILITY_ROWS_PATH
                assert source.samefile(index_path)
                index_reads.append(
                    (
                        repo_root,
                        hashlib.sha256(source.read_bytes()).hexdigest(),
                        resolver.capability_index_ref,
                    )
                )
            return resolver

        monkeypatch.setattr(
            generic_n4_served_replay, "prepare_generic_n4_served_replay", prepare_declared
        )
        monkeypatch.setattr(
            RequirementToCapabilityResolver,
            "governed_fixture",
            classmethod(load_selected_governed_index),
        )
    else:
        monkeypatch.setattr(
            generic_n4_served_replay,
            "prepare_generic_n4_served_replay",
            prepare_with_adjudicated_source,
        )
    await (
        authored_witness.test_authored_joint_relation_replays_real_source_request_and_selected_cas(
            tmp_path, monkeypatch, controlled_candidate_gateway
        )
    )
    assert len(source_bound_replays) == 1
    (source_bound_replay,) = source_bound_replays
    assert source_bound_replay.source_recording_id == (
        generic_n4_served_replay._ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    assert source_bound_replay.source_recording_content_hash == (
        generic_n4_served_replay._ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    )
    if declared_component_scope:
        assert source_bound_replay.recording["derived_from_recording_id"] == (
            generic_n4_served_replay._ORIGINAL_SECOND_CAPTURE_RECORDING_ID
        )
        assert source_bound_replay.recording["derived_from_content_hash"] == (
            generic_n4_served_replay._ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
        )
    else:
        assert source_bound_replay.recording["recording_id"] == (
            generic_n4_served_replay._ORIGINAL_SECOND_CAPTURE_RECORDING_ID
        )
        assert source_bound_replay.recording["recording_content_hash"] == (
            generic_n4_served_replay._ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
        )
    assert source_bound_replay.source_root == source_inputs.root
    assert source_bound_replay.source_root_witness["selected_l2_skg_path"] == str(
        selected_skg_source.db_path.resolve(strict=True)
    )
    assert source_bound_replay.source_root_witness["selected_l2_source_sha256"] == (
        selected_skg_source.sha256
    )
    assert source_bound_replay.source_root_witness["selected_l2_version_id"] == (
        selected_skg_source.version_id
    )

    assert len(authored_inputs) == 1
    (selected_inputs,) = authored_inputs
    request = selected_inputs["request"]
    requested_atoms = tuple(atom.intervention_id for atom in request.intervention_atoms)
    selected_writes = [
        (result, ref, store) for result, ref, store in writes if result.atom_ids == requested_atoms
    ]
    assert len(selected_writes) == 1
    produced, ref, writer = selected_writes[0]
    assert ref.manifest_profile_sha256
    ((run_url, served_payload),) = served
    projection = served_payload["run"]["generic_cycle_simulation"]
    parent_rows = [
        row
        for row in projection["joint_parent_observations"]
        if row.get("n8_selected_member_relationship") == "joint_components"
    ]
    assert len(parent_rows) == 1
    parent = parent_rows[0]
    assert parent["n8_source_candidate_relationship"] == "alternatives"
    assert parent["n8_policy_composition_status"] == "authored_candidate"
    assert parent["n8_child_to_parent_refinement_status"] == "not_established"
    assert parent["n8_policy_composition_limitation_code"] == (
        "authored_candidate_coupling_not_established"
    )

    claims = build_fixture_identity_claims()
    with tenant_scope(None, tenant_id=claims.tenant_id, cell_id=claims.cell_id):
        reader = FileSystemCAS(tmp_path / ".polisyos")
        assert reader is not writer
        reopened = load_joint_simulation_result(ref, store=reader, expected_request=request)
        compiled_ref = ArtifactRef.model_validate(projection["source_ref"])
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            read_core_json_artifact(reader, compiled_ref).value
        )
        (requirements_edge,) = tuple(
            edge
            for edge in reader.get_manifest(compiled_ref).inputs
            if edge.role == "authored_joint_candidate_requirements"
        )
        report_ref = ArtifactRef(
            artifact_id=requirements_edge.artifact_id,
            kind="runtime.data_requirement_compilation_report",
            media_type="application/json",
            manifest_profile_sha256=requirements_edge.manifest_profile_sha256,
        )
        candidate_requirements = read_core_json_artifact(reader, report_ref).value
        assert candidate_requirements["metadata"]["authority_purpose"] == "candidate_only"
        assert candidate_requirements["specs"] == []
        if declared_component_scope:
            (prepared,) = scoped_replays
            index_bytes = index_path.read_bytes()
            index_ref = json.loads(index_bytes)["capability_index_ref"]
            assert set(index_reads) == {
                (prepared.source_root, hashlib.sha256(index_bytes).hexdigest(), index_ref)
            }
            metadata = candidate_requirements["metadata"]
            assert metadata["declared_component_scope"] == "present"
            assert metadata["capability_index_refs"] == [index_ref]
            typed_report = DataRequirementCompilationReport.model_validate(candidate_requirements)
            assert typed_report.requirement_basis.state == "not_established"
            resolutions = typed_report.capability_requirement_resolutions
            assert resolutions is not None
            assert len({row.query.requirement_id for row in resolutions}) == len(resolutions) == 72
            assert all(row.binding is not None for row in resolutions)
            assert {
                (row.binding.capability_index_ref, row.binding.status)
                for row in resolutions
                if row.binding is not None
            } == {(index_ref, "blocked_construct_not_observed")}
            _assert_declared_scope_resolutions(
                {
                    row["component_id"]: [
                        row["facets"][name]["value"]
                        for name in (
                            "population_predicate",
                            "geography_predicate",
                            "method_need",
                            "time_predicate",
                        )
                    ]
                    for row in metadata["policy_design_case"]["components"]
                },
                [
                    [
                        row.query.population_filter["type"],
                        row.query.geography,
                        row.query.construct_id,
                        row.state,
                    ]
                    for row in resolutions
                ],
            )
            assert compiled.n4_recursive_source_ref is not None
            n4_payload = read_core_json_artifact(reader, compiled.n4_recursive_source_ref).value
            kref = n4_payload["credal_reference_payload"]
            catalog = CredalReferenceCatalogSourceProfile.model_validate(
                kref["data_forge_catalog_source_profile"]
            )
            expected_catalog = prepared.source_root_witness["actual_kref"]["l1_catalog"]
            readback = candidate_cycle_catalog_source_readback(Path(catalog.source_database_path))
            assert readback == {name: expected_catalog[name] for name in readback}
            assert catalog.selection_basis == "explicit_path_candidate_only"
            assert catalog.catalog_run_profile == prepared.app_kwargs["catalog_run_profile"]
            assert (
                catalog.content_hash
                == kref["component_versions"]["DATA_FORGE_CATALOG_SOURCE_PROFILE"]
            )
            assert catalog.alignment_row_count == readback["alignment_row_count"] == 0
        else:
            assert (
                candidate_requirements["metadata"]["declared_component_scope"] == "not_established"
            )
    assert reopened.model_dump(mode="json") == produced.model_dump(mode="json")

    if declared_component_scope:
        writes_before_read = len(writes)
        fresh_context = build_runtime_api_context(
            cas_root=prepared.cas_root, core_runs_root=prepared.runtime_api_context.core_runs_root
        )
        assert fresh_context.store is not prepared.runtime_api_context.store
        fresh_app = create_runtime_api_app(
            **{
                **prepared.app_kwargs,
                "container_overrides": RuntimeContainerOverrides(runtime_api_context=fresh_context),
                "generic_cycle_simulation_profiles": (),
                "generic_cycle_simulation_root_profile_id": None,
            }
        )
        with (
            tenant_scope(None, tenant_id=claims.tenant_id, cell_id=claims.cell_id),
            TestClient(fresh_app) as fresh,
        ):
            fresh_response = original_get(fresh, run_url)
            assert fresh_response.status_code == 200, fresh_response.text
            fresh_projection = fresh_response.json()["run"]["generic_cycle_simulation"]
            assert fresh_projection == projection
            fresh_compiled_ref = ArtifactRef.model_validate(fresh_projection["source_ref"])
            assert requirements_edge in fresh_context.store.get_manifest(fresh_compiled_ref).inputs
            assert (
                read_core_json_artifact(fresh_context.store, report_ref).value
                == candidate_requirements
            )
        assert len(writes) == writes_before_read

    # Full-run validation rechecks the embedded node before folding: a supported
    # candidate lacking coupling cannot be relabeled as unsupported.
    run = compiled.recursive_run
    parent_node = next(node for node in run.nodes if node.joint_candidate_selection is not None)
    assert parent_node.node_ref == run.root_node_ref
    parent_selection = parent_node.joint_candidate_selection
    parent_request = parent_node.joint_simulation_request
    handoff = compiled.generic_cycle_simulation_handoff
    assert type(parent_selection) is ParentJointCandidateSelectionV3
    assert parent_request is not None and handoff is not None
    verify_authored_joint_relationship_order_consumer(
        store=reader,
        relation_ref=parent_selection.relation_ref,
        request=parent_request,
        parent_handoff=handoff,
        selection=parent_selection,
        tenant_id=claims.tenant_id,
        cell_id=claims.cell_id,
    )
    assert "observed_coupling_evidence_missing" in parent_node.terminal.blocking_obligations
    wrong_terminal = recursive_cycle._blocked_parent_terminal("unsupported_coupling_gated")
    wrong_parent = parent_node.model_copy(update={"terminal": wrong_terminal})
    assert recursive_cycle._fold_uncertified_joint_terminal(parent_node) == parent_node.terminal
    assert recursive_cycle._fold_uncertified_joint_terminal(wrong_parent) == parent_node.terminal
    wrong_nodes = tuple(wrong_parent if node is parent_node else node for node in run.nodes)
    wrong_run = run.model_copy(update={"nodes": wrong_nodes, "terminal": wrong_terminal})
    identity = gy_artifact_self_identity_projection(wrong_run)
    identity.pop("leaf_nodes", None)
    wrong_fields = {name: getattr(wrong_run, name) for name in type(wrong_run).model_fields}
    wrong_fields["content_hash"] = gy_content_hash(identity)
    with pytest.raises(
        ValueError, match="recursive_parent_joint_candidate_requires_blocked_composition"
    ):
        type(run).model_validate(wrong_fields)

    # The actual request observes both roots at zero and the outcome at its
    # baseline, so NCM abduction selects u=0. Independent rational arithmetic
    # checks the declared polynomial; it is not a statement about real causality.
    assert len(request.intervention_atoms) == 2
    materializations = selected_inputs["component_materializations"]
    assert tuple(item.derived_n5_atom for item in materializations) == request.intervention_atoms
    for materialization in materializations:
        slot = request.world_model_record.slot_binding(materialization.target_world_slot)
        assert slot is not None and slot.unit == materialization.unit_id
    (plan,) = request.engine_plan
    assert plan.engine_kind == "ncm_parallel_worlds"
    assert plan.ncm_spec is not None
    (outcome,) = request.selected_outcomes
    outcome_variable = plan.variable_map.get(outcome, outcome)
    equation = next(e for e in plan.ncm_spec.structural_equations if e.variable == outcome_variable)
    assignments: list[tuple[str, Fraction]] = []
    for atom in request.intervention_atoms:
        (assignment,) = atom.causal_do_expr.assignments
        assert assignment.value is not None
        variable = plan.variable_map.get(assignment.variable, assignment.variable)
        assignments.append((variable, Fraction(str(assignment.value))))
    assert len({variable for variable, _ in assignments}) == 2
    assert set(equation.parents) == {variable for variable, _ in assignments}
    assert equation.equation_type == "nonlinear"
    assert equation.equation_params["coefficients"] == {
        assignments[0][0]: 1.0,
        assignments[1][0]: 1.25,
    }
    baseline = float(request.baseline_state[outcome])
    assert float(equation.equation_params["intercept"]) == baseline
    assert all(float(request.baseline_state[variable]) == 0.0 for variable, _ in assignments)
    assert request.evidence_state is None  # The existing legacy baseline-evidence profile.

    atom_ids = tuple(atom.intervention_id for atom in request.intervention_atoms)
    expected_seeds = tuple(range(request.seed, request.seed + request.replications))
    a, b = (value for _, value in assignments)
    assert a != 0 and b != 0
    effect_a = Fraction(2, 5) * a + Fraction(8, 5) * a * a
    effect_b = Fraction(1, 2) * b + Fraction(5, 2) * b * b
    interaction = 4 * a * b
    # Cover this small binary64 fixture even when its declared baseline is zero.
    magnitude = max(1.0, abs(baseline), abs(baseline + float(effect_a + effect_b + interaction)))
    tolerance = 8 * math.ulp(magnitude)
    for level, ids, expected_delta in (
        ("individual", atom_ids[:1], effect_a),
        ("individual", atom_ids[1:], effect_b),
        ("joint", atom_ids, effect_a + effect_b + interaction),
    ):
        trajectory = reopened.trajectory_for(level, ids)
        (point,) = trajectory.points
        assert point.replication_sampling is not None
        assert point.replication_sampling.seeds == expected_seeds
        for sample in point.replication_sampling.samples:
            assert math.isclose(
                sample.outcomes[outcome],
                baseline + float(expected_delta),
                rel_tol=0.0,
                abs_tol=tolerance,
            )

    pair = reopened.trajectory_for("pairwise", atom_ids)
    joint = reopened.trajectory_for("joint", atom_ids)
    assert pair.diagnostics["physical_run_ref"] == joint.diagnostics["physical_run_ref"]
    (interaction_term,) = reopened.interaction_terms
    assert set(interaction_term.atom_ids) == set(atom_ids)
    assert math.isclose(
        interaction_term.by_step[request.horizon.start],
        float(interaction),
        rel_tol=0.0,
        abs_tol=tolerance,
    )
    assert reopened.feedback_classification.numeric_interaction == "unsupported"
    assert reopened.diagnostics["effect_basis_status"] == "not_established"

    # Removing one selected component must change the actual numerical case;
    # the fresh selected reader must not bind the old compound to that case.
    one_component = type(request).model_validate(
        {**request.model_dump(mode="python"), "intervention_atoms": request.intervention_atoms[:1]}
    )
    removed = JointSimulationHorizonController().run(one_component)
    (point,) = removed.trajectory_for("joint", atom_ids[:1]).points
    assert math.isclose(
        point.outcomes[outcome],
        baseline + float(effect_a),
        rel_tol=0.0,
        abs_tol=tolerance,
    )
    assert not math.isclose(
        point.outcomes[outcome],
        joint.points[0].outcomes[outcome],
        rel_tol=0.0,
        abs_tol=tolerance,
    )
    with (
        tenant_scope(None, tenant_id=claims.tenant_id, cell_id=claims.cell_id),
        pytest.raises(
            GenerationCycleError, match="joint_simulation_result_execution_binding_invalid"
        ),
    ):
        load_joint_simulation_result(ref, store=reader, expected_request=one_component)
