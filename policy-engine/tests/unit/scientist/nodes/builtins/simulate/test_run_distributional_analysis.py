"""Gap-coverage and D.1 regression tests for RunDistributionalAnalysisNode."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import jax.numpy as jnp
import pytest

from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.artifacts import (
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import ArtifactRef, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.foundry import (
    ExecPlanRef,
    FoundryExecutionInputBasisRef,
    MetricsRef,
    SimulationResult,
    SimulationResultRef,
    StateSnapshotRef,
)
from polisyos.core.run.context import (
    RunContext,
    read_runtime_invocation_attempts,
)
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute import admit_execution_source
from polisyos.foundry.execute.executor import load_state_snapshot, put_state_snapshot
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    GraphType,
)
from polisyos.ir.analytics.distributional import (
    CohortDimension,
    DistributionalBoundUniformity,
    DistributionalCouplingStatus,
    DistributionalFunctional,
    DistributionalJustification,
    DistributionalProofTarget,
    load_causal_assumption_card,
    load_discrete_distribution_summary,
    load_distributional_bounds_bundle,
    load_distributional_dual_certificate,
    load_distributional_effect_bundle,
    load_distributional_proof_artifact,
    load_distributional_report,
    load_ordinal_poverty_report,
    load_subgroup_distribution_comparison,
)
from polisyos.scientist.adapters.foundry_bridge import DefaultFoundryPort
from polisyos.scientist.nodes.builtins.simulate.distributional_analysis_artifacts import (
    DistributionalMeasurementBasis,
)
from polisyos.scientist.nodes.builtins.simulate.run_distributional_analysis import (
    RunDistributionalAnalysisNode,
    _resolve_baseline_snapshot_ref,
    _selected_income_distribution_basis,
)
from polisyos.scientist.nodes.builtins.simulate.run_simulation import RunSimulationNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF,
    ARTIFACT_DISTRIBUTIONAL_REPORT_REF,
    ARTIFACT_EXEC_PLAN_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
    ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF,
    ARTIFACT_SELECTED_COUNTERFACTUAL_INCOME_DISTRIBUTION_REF,
    ARTIFACT_SIMULATION_RESULT_REF,
    INPUT_INPUT_BINDINGS_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_STATE_SNAPSHOT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
from tests._helpers.causal_graph_sources import persist_identity_reconciliation
from tests._helpers.program_graph_tax_subsidy_input import (
    prepare_program_graph_tax_subsidy_input_case,
)


def test_node_and_baseline_resolver_keep_the_canonical_module_identity() -> None:
    canonical_module = "polisyos.scientist.nodes.builtins.simulate.run_distributional_analysis"

    assert RunDistributionalAnalysisNode.__module__ == canonical_module
    assert _resolve_baseline_snapshot_ref.__module__ == canonical_module


def test_latest_simulation_attempt_controls_selected_histogram_source(
    cas_store, registry_bundle_ref, artifact_ref_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prior same-run success may not mask a subsequent incompatible attempt."""
    run = RunContext.start(
        cas_store, registry_bundle_ref, run_id="R_histogram_latest", tenant_id="tenant-histogram"
    )
    ctx = ExecutionContext(store=cas_store, run=run, logger=logging.getLogger(__name__))
    baseline = StateSnapshotRef.model_validate(
        artifact_ref_factory(kind="foundry.state_snapshot").model_dump()
    )
    simulation = SimulationResult(
        schema_version=SimulationResult.ARTIFACT_SCHEMA_VERSION,
        exec_plan_ref=ExecPlanRef.model_validate(
            artifact_ref_factory(kind="foundry.exec_plan").model_dump()
        ),
        metrics_ref=MetricsRef.model_validate(
            artifact_ref_factory(kind="foundry.metrics").model_dump()
        ),
        state_snapshot_ref=baseline,
        execution_input_basis_ref=FoundryExecutionInputBasisRef.model_validate(
            artifact_ref_factory(kind="foundry.execution_input_basis").model_dump()
        ),
        execution_source_status="single_step_basis",
    )
    selection = cas_store.put_json(
        simulation.to_artifact_payload(),
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=simulation.schema_version,
            ),
        ),
        return_selected_profile=True,
    )
    component = str(RunSimulationNode().spec.metadata.component_id)
    observation = SimpleNamespace(
        basis=SimpleNamespace(node_alias="run_simulation", component_id=component),
        outcome=SimpleNamespace(status="ok", output_refs=[selection]),
        outcome_ref=artifact_ref_factory(kind="core.run_invocation_completed"),
    )
    attempts = [observation]
    monkeypatch.setattr(run, "read_runtime_invocation_attempts", lambda: list(attempts))
    admissions = []

    def capture_selection(_store, ref):
        admissions.append(ref)
        raise ValueError("stop after source-attempt selection")

    monkeypatch.setattr(
        RunDistributionalAnalysisNode.__module__ + ".admit_execution_source", capture_selection
    )
    try:
        state = ExperimentState(
            run_id=run.run_manifest.run_id,
            artifacts_index={ARTIFACT_SIMULATION_RESULT_REF: selection},
        )
        cached = NodeOutcome(status="ok", state=state)
        assert not RunDistributionalAnalysisNode().validate_cache_hit(ctx, state, cached)
        source = {
            "run_id": run.run_manifest.run_id,
            "simulation_ref": selection,
            "simulation": simulation,
            "baseline_ref": baseline,
            "simulated_ref": baseline,
        }
        _selected_income_distribution_basis(ctx, **source)
        assert [ref.model_dump() for ref in admissions] == [selection.model_dump()]
        foreign_view = selection.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "b" * 64}
        )
        for outcome in (
            None,
            SimpleNamespace(status="skip", output_refs=[]),
            SimpleNamespace(status="fail", output_refs=[]),
            SimpleNamespace(status="ok", output_refs=[foreign_view]),
        ):
            attempts[:] = [
                observation,
                SimpleNamespace(
                    basis=observation.basis, outcome=outcome, outcome_ref=observation.outcome_ref
                ),
            ]
            assert _selected_income_distribution_basis(ctx, **source) is None
        assert len(admissions) == 1
    finally:
        run.suspend_for_resume()


def _state_with_income(
    incomes: list[float],
    *,
    employer_ids: list[int],
) -> GlobalState:
    state = GlobalState.empty(len(incomes), 3)
    agents = replace(
        state.agents,
        income=jnp.asarray(incomes, dtype=jnp.float32),
        reported_income=jnp.asarray(incomes, dtype=jnp.float32),
        employer_id=jnp.asarray(employer_ids, dtype=jnp.int32),
    )
    market = replace(
        state.market,
        avg_wage=jnp.asarray(float(sum(incomes) / len(incomes)), dtype=jnp.float32),
    )
    return replace(state, agents=agents, market=market)


def _simulation_result_ref(cas_store, *, simulated_ref, artifact_ref_factory):
    sim_result = SimulationResult(
        schema_version=SimulationResult.ARTIFACT_SCHEMA_VERSION,
        exec_plan_ref=ExecPlanRef.model_validate(
            artifact_ref_factory(kind="foundry.exec_plan").model_dump()
        ),
        metrics_ref=MetricsRef.model_validate(
            artifact_ref_factory(kind="foundry.metrics").model_dump()
        ),
        state_snapshot_ref=StateSnapshotRef.model_validate(simulated_ref.model_dump()),
        notes=["test"],
    )
    payload = sim_result.to_artifact_payload()
    ref = cas_store.put_json(
        payload,
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=sim_result.schema_version,
            ),
        ),
        return_selected_profile=True,
    )
    manifest = cas_store.get_manifest(ref)
    assert ref.manifest_profile_sha256 is not None
    assert manifest.artifact_schema == SchemaInfo(
        name=SimulationResult.ARTIFACT_SCHEMA_NAME,
        version=sim_result.schema_version,
    )
    # Re-read from the selected CAS profile through Core's typed artifact owner.
    assert validate_core_model_json_artifact(SimulationResult, cas_store, ref) == sim_result
    return ref


def test_skip_when_no_simulation_result_ref(execution_context, minimal_state):
    """No simulation_result_ref in artifacts_index -> skip."""
    state = minimal_state.model_copy(update={"params": {}})
    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("No simulation_result_ref" in e.message for e in outcome.events)


def test_skip_when_simulation_result_invalid(
    execution_context, minimal_state, artifact_ref_factory
):
    """simulation_result_ref artifact is not a valid SimulationResult -> skip."""
    ref = artifact_ref_factory(
        kind="foundry.simulation_result",
        data={"not": "valid"},
    )
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = ref

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("Unable to load SimulationResult" in e.message for e in outcome.events)


def test_skip_when_simulation_payload_version_disagrees_with_manifest(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
) -> None:
    simulation = SimulationResult(
        exec_plan_ref=ExecPlanRef.model_validate(
            artifact_ref_factory(kind="foundry.exec_plan").model_dump(mode="python")
        ),
        metrics_ref=MetricsRef.model_validate(
            artifact_ref_factory(kind="foundry.metrics").model_dump(mode="python")
        ),
    )
    ref = cas_store.put_json(
        simulation.model_dump(mode="json"),
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=SimulationResult.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = ref

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "skip"
    assert any("Unable to load SimulationResult" in event.message for event in outcome.events)


def test_skip_when_no_state_snapshot_ref(execution_context, minimal_state, cas_store):
    """SimulationResult has no state_snapshot_ref -> skip."""
    sim_result_payload = {
        "exec_plan_ref": {
            "artifact_id": "sha256:" + "1" * 64,
            "kind": "foundry.exec_plan",
            "media_type": "application/json",
        },
        "metrics_ref": {
            "artifact_id": "sha256:" + "2" * 64,
            "kind": "foundry.metrics",
            "media_type": "application/json",
        },
        "state_snapshot_ref": None,
        "notes": [],
    }
    ref = cas_store.put_json(
        sim_result_payload,
        PutOptions(kind="foundry.simulation_result", media_type="application/json"),
    )
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = ref

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)
    assert outcome.status == "skip"


def test_happy_path_writes_report_and_effect_bundle(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        [10, 12, 15, 18, 20, 22, 24, 26, 28, 30, 35, 40, 45, 50, 55, 60, 65, 72, 80, 90],
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        [12, 14, 18, 20, 23, 25, 27, 30, 32, 34, 40, 46, 52, 58, 64, 70, 77, 84, 92, 101],
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert ARTIFACT_DISTRIBUTIONAL_REPORT_REF in outcome.state.artifacts_index
    assert ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF in outcome.state.artifacts_index
    report = load_distributional_report(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_REPORT_REF],
    )
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )

    assert bundle.justification is DistributionalJustification.SCENARIO
    assert bundle.readiness_cap == "simulation_ready"
    assert len(bundle.subgroup_distribution_refs) == 7
    assert ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF not in outcome.state.artifacts_index
    assert (
        ARTIFACT_SELECTED_COUNTERFACTUAL_INCOME_DISTRIBUTION_REF
        not in outcome.state.artifacts_index
    )
    assert (
        "measurement_basis"
        not in load_discrete_distribution_summary(
            _ensure_ir_artifact_store(cas_store), bundle.baseline_distribution_ref
        ).metadata
    )
    node = RunDistributionalAnalysisNode()
    assert node.validate_cache_hit(execution_context, state, outcome)
    cached = outcome.model_copy(deep=True)
    cached.state.artifacts_index[ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF] = (
        ArtifactRef.model_validate(bundle.baseline_distribution_ref.model_dump())
    )
    assert not node.validate_cache_hit(execution_context, state, cached)
    assert not node.validate_cache_hit(execution_context, cached.state, outcome)
    assert report.metadata["geography_breakdown_status"] == "included"
    assert report.metadata["geography_group_ids"] == ["region_0", "region_1"]
    assert report.get_breakdown(CohortDimension.GEOGRAPHY) is not None
    assert report.winners_losers.total_winners_share >= 0.0


@pytest.mark.integration
def test_selected_income_histograms_bind_real_simulation_scope_and_unit(tmp_path: Path) -> None:
    """Publish real marginal bins only from the same run's profiled Foundry execution."""
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    run_id = "R_fg42_selected_income"
    core_runs_root = tmp_path / "runs"
    opening_income = tuple(range(80, 801, 80))
    root_store = FileSystemCAS(tmp_path / "cas")
    store = root_store.for_tenant(tenant_id, cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        case = prepare_program_graph_tax_subsidy_input_case(
            tmp_path,
            opening_balance_usd=10000,
            income_values=opening_income,
            subsidy_rate=0.125,
            store=store,
        )
        run = RunContext.start(
            store,
            case.registry_bundle_ref,
            run_dir=core_runs_root / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(__name__),
            foundry=DefaultFoundryPort(),
        )
        node = RunDistributionalAnalysisNode()
        simulation_node = RunSimulationNode(return_selected_profile=True)
        registry = NodeRegistry()
        registry.register(simulation_node)
        registry.register(node)
        initial = ExperimentState(
            run_id=run_id,
            inputs={
                INPUT_INPUT_BINDINGS_REF: case.input_bindings_ref,
                INPUT_REGISTRY_BUNDLE_REF: case.registry_bundle_ref,
            },
            artifacts_index={ARTIFACT_EXEC_PLAN_REF: case.exec_plan_ref},
        )
        workflow = WorkflowSpec(
            workflow_id="selected_income_histograms",
            nodes=[
                NodeInvocation(
                    alias="run_simulation", node_id=simulation_node.spec.metadata.component_id
                ),
                NodeInvocation(
                    alias="run_distributional_analysis",
                    node_id=node.spec.metadata.component_id,
                    depends_on=["run_simulation"],
                ),
            ],
        )
        selected_keys = (
            ARTIFACT_SELECTED_BASELINE_INCOME_DISTRIBUTION_REF,
            ARTIFACT_SELECTED_COUNTERFACTUAL_INCOME_DISTRIBUTION_REF,
        )
        foreign_opening_checked = False

        class CheckOpeningProfile:
            def on_node_complete(
                self, *, state: ExperimentState, alias: str, **_checkpoint: object
            ) -> None:
                nonlocal foreign_opening_checked
                if alias != "run_simulation":
                    return
                opening = case.bound_state_snapshot_ref
                manifest = store.get_manifest(opening)
                alternate = store.put_bytes(
                    store.get_bytes(opening),
                    PutOptions(
                        kind=opening.kind,
                        media_type=opening.media_type,
                        schema=manifest.artifact_schema,
                        canon=manifest.canon,
                        inputs=list(manifest.inputs),
                        producer=ProducerInfo(component="fixture.alternate_opening", version="1.0"),
                    ),
                    return_selected_profile=True,
                )
                assert alternate.artifact_id == opening.artifact_id
                assert alternate.manifest_profile_sha256 != opening.manifest_profile_sha256
                alternate_snapshot = StateSnapshotRef.model_validate(alternate.model_dump())
                assert load_state_snapshot(
                    store, snapshot_ref=alternate_snapshot
                ).agents.income.tolist() == list(opening_income)
                mismatched = state.model_copy(deep=True)
                mismatched.inputs[INPUT_STATE_SNAPSHOT_REF] = alternate_snapshot
                outcome = node.execute(ctx, mismatched)
                assert outcome.status == "ok", outcome.error
                assert all(key not in outcome.state.artifacts_index for key in selected_keys)
                assert all(
                    ref.kind != "ir.discrete_distribution_summary" for ref in outcome.artifacts
                )
                old_bundle = load_distributional_effect_bundle(
                    _ensure_ir_artifact_store(store),
                    outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
                )
                assert (
                    "measurement_basis"
                    not in load_discrete_distribution_summary(
                        _ensure_ir_artifact_store(store), old_bundle.baseline_distribution_ref
                    ).metadata
                )
                foreign_opening_checked = True

        result = WorkflowExecutor(ctx, registry, checkpoint_hook=CheckOpeningProfile()).execute(
            workflow, initial
        )
        assert result.report.status == "ok", result.report.nodes
        assert foreign_opening_checked

        imported_run_id = "R_fg42_income_without_own_producer"
        imported_run = RunContext.start(
            store,
            case.registry_bundle_ref,
            run_dir=core_runs_root / imported_run_id,
            run_id=imported_run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        try:
            imported_state = result.state.model_copy(deep=True, update={"run_id": imported_run_id})
            imported_outcome = node.execute(replace(ctx, run=imported_run), imported_state)
            assert imported_outcome.status == "ok", imported_outcome.error
            assert all(key not in imported_outcome.state.artifacts_index for key in selected_keys)
            assert not imported_run.read_runtime_invocation_attempts()
        finally:
            imported_run.suspend_for_resume()

    selected = _read_selected_income_histograms(
        root_store.root, core_runs_root, run_id=run_id, tenant_id=tenant_id, cell_id=cell_id
    )
    assert tuple(result.state.artifacts_index[key] for key in selected_keys) == selected


def _read_selected_income_histograms(
    cas_root: Path,
    core_runs_root: Path,
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
) -> tuple[ArtifactRef, ArtifactRef]:
    from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
    from polisyos.runtime.http.services.run_index import RunIndexService

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        reader = FileSystemCAS(cas_root)
        sealed = load_terminal_core_run_source(
            store=reader, core_runs_root=core_runs_root, run_id=run_id
        )
        assert sealed.manifest.status == "ok"
        assert sealed.workflow_finalization_ref is not None
        attempts = read_runtime_invocation_attempts(
            reader,
            sealed.trace_path,
            run_id=run_id,
            terminal_manifest_ref=sealed.manifest_ref,
            workflow_finalization_ref=sealed.workflow_finalization_ref,
        )
        (invocation,) = (
            attempt for attempt in attempts if attempt.basis.node_alias == "run_simulation"
        )
        assert invocation.outcome_ref is not None
        assert invocation.outcome is not None and invocation.outcome.status == "ok"
        (simulation_root,) = (
            ref for ref in sealed.manifest.outputs if ref.kind == "foundry.simulation_result"
        )
        assert simulation_root in invocation.outcome.output_refs
        simulation_ref = SimulationResultRef.model_validate(simulation_root.model_dump())
        admission = admit_execution_source(reader, simulation_ref)
        assert admission.basis is not None and admission.basis_ref is not None
        final_snapshot = admission.simulation_result.state_snapshot_ref
        assert final_snapshot is not None
        baseline_snapshot = admission.basis.base_state_snapshot_ref
        fresh_index = RunIndexService(store=reader, core_runs_root=core_runs_root)
        indexed = fresh_index.get_run(run_id)
        assert indexed.details.manifest_ref == sealed.manifest_ref
        assert indexed.details.tenant_id == tenant_id and indexed.details.cell_id == cell_id
        (effect_ref,) = (
            ref
            for ref in indexed.details.root_artifacts
            if ref.kind == "ir.distributional_effect_bundle"
        )
        ir_reader = _ensure_ir_artifact_store(reader)
        bundle = load_distributional_effect_bundle(ir_reader, effect_ref)
        unit_members = admission.basis.runtime_registry_members
        assert unit_members.units_registry is not None
        expected_refs = {
            "simulation_result": simulation_ref,
            "baseline_state_snapshot": baseline_snapshot,
            "simulated_state_snapshot": final_snapshot,
            "execution_input_basis": admission.basis_ref,
            "simulation_invocation_outcome": invocation.outcome_ref,
            "outcome_slot_registry": unit_members.slot_registry,
            "outcome_units_registry": unit_members.units_registry,
        }
        baseline_result = ArtifactRef.model_validate(bundle.baseline_distribution_ref.model_dump())
        counterfactual_result = ArtifactRef.model_validate(
            bundle.counterfactual_distribution_ref.model_dump()
        )
        for role, selected_ref, bundle_ref, source_snapshot, counts in (
            (
                "baseline",
                baseline_result,
                bundle.baseline_distribution_ref,
                baseline_snapshot,
                [3, 2, 2, 2, 1],
            ),
            (
                "counterfactual",
                counterfactual_result,
                bundle.counterfactual_distribution_ref,
                final_snapshot,
                [2, 2, 2, 2, 2],
            ),
        ):
            assert selected_ref in indexed.details.root_artifacts
            assert fresh_index.get_artifact_tenants(str(selected_ref.artifact_id)) == frozenset(
                {tenant_id}
            )
            summary = load_discrete_distribution_summary(ir_reader, bundle_ref)
            basis = DistributionalMeasurementBasis.model_validate_json(
                json.dumps(summary.metadata["measurement_basis"])
            )
            assert (basis.run_id, basis.tenant_id, basis.cell_id, basis.role) == (
                run_id,
                tenant_id,
                cell_id,
                role,
            )
            assert (basis.slot_id, basis.unit_id, basis.unit.currency) == (
                "agents.income",
                "usd",
                "USD",
            )
            assert basis.source_snapshot_ref.model_dump() == source_snapshot.model_dump()
            assert summary.sample_size == 10
            assert [bin_.sample_count for bin_ in summary.bins] == counts
            assert [bin_.probability for bin_ in summary.bins] == pytest.approx(
                [count / 10 for count in counts]
            )
            assert [bin_.lower_edge for bin_ in summary.bins] == pytest.approx(
                [80, 244, 408, 572, 736]
            )
            assert summary.bins[-1].upper_edge == pytest.approx(900)
            manifest = reader.get_manifest(selected_ref)
            refs = {
                edge.role: (edge.artifact_id, edge.manifest_profile_sha256)
                for edge in manifest.inputs
            }
            assert refs == {
                role: (ref.artifact_id, ref.manifest_profile_sha256)
                for role, ref in expected_refs.items()
            }
    return baseline_result, counterfactual_result


def test_ordinal_poverty_config_persists_report_and_summary(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        [10, 12, 15, 18, 20, 22, 24, 26, 28, 30, 35, 40, 45, 50, 55, 60, 65, 72, 80, 90],
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        [12, 14, 18, 20, 23, 25, 27, 30, 32, 34, 40, 46, 52, 58, 64, 70, 77, 84, 92, 101],
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    baseline_categories = [
        [1, 1, 1],
        [2, 2, 2],
        [1, 3, 1],
        [3, 1, 2],
        [4, 2, 1],
        [3, 4, 3],
        [1, 2, 1],
        [2, 1, 1],
        [3, 2, 2],
        [4, 4, 3],
        [1, 1, 1],
        [2, 2, 1],
        [1, 2, 2],
        [3, 3, 2],
        [4, 2, 1],
        [2, 4, 3],
        [1, 2, 1],
        [2, 3, 2],
        [3, 1, 1],
        [4, 4, 3],
    ]
    counterfactual_categories = [
        [2, 2, 2],
        [3, 3, 2],
        [2, 3, 2],
        [3, 2, 2],
        [4, 3, 2],
        [3, 4, 3],
        [2, 2, 2],
        [3, 2, 2],
        [3, 3, 2],
        [4, 4, 3],
        [2, 2, 2],
        [3, 3, 2],
        [2, 3, 2],
        [3, 3, 2],
        [4, 3, 2],
        [3, 4, 3],
        [2, 2, 2],
        [3, 3, 2],
        [3, 2, 2],
        [4, 4, 3],
    ]

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.params["ordinal_poverty"] = {
        "enabled": True,
        "category_orders": [[1, 2, 3, 4], [1, 2, 3, 4], [1, 2, 3]],
        "deprivation_cutoffs": [2, 2, 1],
        "dimension_names": ["health", "education", "housing"],
        "poverty_cutoff_K": 2 / 3,
        "baseline_category_matrix": baseline_categories,
        "counterfactual_category_matrix": counterfactual_categories,
        "comparator_recodings": [
            {
                "name": "stretched",
                "category_orders": [[1, 2, 10, 100], [1, 4, 10, 100], [1, 9, 20]],
            }
        ],
    }

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    report = load_distributional_report(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_REPORT_REF],
    )

    assert bundle.ordinal_poverty_ref is not None
    ordinal_report = load_ordinal_poverty_report(
        _ensure_ir_artifact_store(cas_store), bundle.ordinal_poverty_ref
    )
    assert ordinal_report.counterfactual is not None
    assert ordinal_report.baseline.n_dimensions == 3
    assert report.ordinal_poverty_summary["status"] == "included"
    assert (
        report.ordinal_poverty_summary["counterfactual"]["ordinal_adjusted_headcount_q"]
        < report.ordinal_poverty_summary["baseline"]["ordinal_adjusted_headcount_q"]
    )
    assert bundle.metadata["ordinal_poverty_status"] == "included"
    assert any(
        "Ordinal multidimensional poverty report generated" in event.message
        for event in outcome.events
    )


def test_geography_subgroups_require_aligned_employer_ids(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    incomes_before = list(range(10, 30))
    incomes_after = list(range(12, 32))
    baseline = _state_with_income(incomes_before, employer_ids=[0] * 10 + [1] * 10)
    simulated = _state_with_income(incomes_after, employer_ids=[0] * 8 + [1] * 12)
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    report = load_distributional_report(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_REPORT_REF],
    )
    subgroup_items = [
        load_subgroup_distribution_comparison(_ensure_ir_artifact_store(cas_store), ref)
        for ref in bundle.subgroup_distribution_refs
    ]
    assert all(
        item.subgroup_dimension is CohortDimension.INCOME_QUINTILE for item in subgroup_items
    )
    assert report.get_breakdown(CohortDimension.GEOGRAPHY) is None
    assert report.metadata["geography_breakdown_status"] == "skipped"
    assert any(
        "employer_id not aligned" in reason
        for reason in report.metadata["geography_breakdown_skipped_reasons"]
    )
    assert any("employer_id not aligned" in event.message for event in outcome.events)


def test_undersized_geography_groups_emit_warning_without_failing(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    incomes_before = list(range(10, 30))
    incomes_after = list(range(11, 31))
    baseline = _state_with_income(incomes_before, employer_ids=[0] * 11 + [1] * 9)
    simulated = _state_with_income(incomes_after, employer_ids=[0] * 11 + [1] * 9)
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    report = load_distributional_report(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_REPORT_REF],
    )
    assert len(bundle.subgroup_distribution_refs) == 5
    assert report.get_breakdown(CohortDimension.GEOGRAPHY) is None
    assert report.metadata["geography_breakdown_status"] == "skipped"
    assert any(
        "fewer than two sufficiently sized aligned regions" in reason
        for reason in report.metadata["geography_breakdown_skipped_reasons"]
    )


def test_uses_proof_kernel_for_distribution_law_when_graph_and_treatment_available(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        [10, 12, 15, 18, 20, 22, 24, 26, 28, 30, 35, 40, 45, 50, 55, 60, 65, 72, 80, 90],
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        [11, 13, 17, 20, 23, 25, 28, 31, 33, 36, 42, 48, 54, 60, 66, 72, 79, 86, 94, 103],
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )
    graph_ref = persist_identity_reconciliation(
        _ensure_ir_artifact_store(cas_store),
        CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["policy_shock", "income"],
            edges=[
                CausalEdge(
                    src="policy_shock",
                    dst="income",
                    mark_src=EdgeMark.TAIL,
                    mark_dst=EdgeMark.ARROW,
                )
            ],
        ),
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF] = graph_ref
    state.params["distributional_treatment_variable"] = "policy_shock"

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )

    assert bundle.justification is DistributionalJustification.SCENARIO
    assert bundle.distributional_query_kind == "interventional_law"
    assert bundle.marginal_justification is DistributionalJustification.IDENTIFIED
    assert bundle.marginal_law_justification is DistributionalJustification.IDENTIFIED
    assert bundle.coupling_justification is DistributionalJustification.SCENARIO
    assert "distributional_estimand_not_proof_kernel_identified" not in bundle.causal_assumptions
    assert (
        bundle.metadata["marginal_law_justification"]
        == DistributionalJustification.IDENTIFIED.value
    )
    assert bundle.metadata["distributional_query_kind"] == "interventional_law"
    assert bundle.metadata["coupling_justification"] == DistributionalJustification.SCENARIO.value
    assert bundle.metadata["proof_kernel"]["status"] == "identified"
    assert bundle.metadata["proof_kernel"]["query_kind"] == "distribution_law"
    assert bundle.metadata["proof_kernel"]["distributional_query_kind"] == "interventional_law"
    assert bundle.marginal_law_proof_ref == bundle.distributional_proof_ref
    assert bundle.distributional_proof_ref is not None
    assert bundle.coupling_proof_ref is not None
    assert bundle.causal_assumption_refs

    marginal_proof = load_distributional_proof_artifact(
        _ensure_ir_artifact_store(cas_store),
        bundle.distributional_proof_ref,
    )
    coupling_proof = load_distributional_proof_artifact(
        _ensure_ir_artifact_store(cas_store),
        bundle.coupling_proof_ref,
    )
    assumption_cards = [
        load_causal_assumption_card(_ensure_ir_artifact_store(cas_store), ref)
        for ref in bundle.causal_assumption_refs
    ]

    assert marginal_proof.target is DistributionalProofTarget.CDF
    assert coupling_proof.target is DistributionalProofTarget.COUPLING
    assert coupling_proof.coupling_status is DistributionalCouplingStatus.SCENARIO_ONLY
    assert any(card.scope == "coupling" for card in assumption_cards)
    assert any(card.scope == "estimation" for card in assumption_cards)
    assert bundle.distributional_bounds_refs == []


def test_lee_distributional_bounds_are_wired_into_production_bundle(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        list(range(10, 30)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        list(range(12, 32)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.params["distributional_bounds"] = {
        "enabled": True,
        "requests": [
            {
                "theorem_family": "lee_trimming_distributional",
                "assumptions": ["monotone_selection_S1_ge_S0"],
                "outcome": [10, 11, 12, 13, 14, 15, 16, 17],
                "treatment": [0, 0, 0, 0, 1, 1, 1, 1],
                "selected": [1, 1, 0, 0, 1, 1, 1, 0],
                "tail_thresholds": [14.0],
                "quantiles": [0.5],
            }
        ],
    }

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    assert bundle.marginal_law_justification is DistributionalJustification.BOUNDED
    assert bundle.coupling_justification is DistributionalJustification.SCENARIO
    assert bundle.justification is DistributionalJustification.SCENARIO
    assert bundle.distributional_bounds_refs
    assert bundle.distributional_proof_ref is not None
    assert bundle.metadata["bounded_functionals"] == [
        DistributionalFunctional.TAIL_DELTA.value,
        DistributionalFunctional.QUANTILE_SHIFT.value,
    ]
    assert bundle.metadata["bounds_theorem_families"] == ["lee_trimming_distributional"]

    proof = load_distributional_proof_artifact(
        _ensure_ir_artifact_store(cas_store), bundle.distributional_proof_ref
    )
    assert proof.target is DistributionalProofTarget.CDF
    assert proof.bounded_curve_ref is not None
    assert proof.bounded_curve_ref.artifact_id == bundle.distributional_bounds_refs[0].artifact_id
    assert proof.bound_uniformity is DistributionalBoundUniformity.POINTWISE_ONLY


def test_makarov_distributional_bounds_require_licensed_marginals_and_warn_pointwise(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        list(range(10, 30)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        list(range(11, 31)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.params["distributional_bounds"] = {
        "enabled": True,
        "requests": [
            {
                "theorem_family": "makarov_pointwise",
                "marginal_law_status": "identified",
                "treated_outcome": [12, 14, 15, 18, 20, 22],
                "control_outcome": [10, 11, 13, 14, 16, 17],
                "harm_thresholds": [0.0, 1.0],
                "quantiles": [0.25, 0.5],
            }
        ],
    }

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    assert bundle.marginal_law_justification is DistributionalJustification.BOUNDED
    assert bundle.coupling_justification is DistributionalJustification.SCENARIO
    assert bundle.distributional_bounds_refs
    assert bundle.distributional_proof_ref is not None
    assert bundle.metadata["bound_uniformity"] == DistributionalBoundUniformity.POINTWISE_ONLY.value
    assert bundle.metadata["distributional_bounds"]["pointwise_warning"] is True

    bounds = [
        load_distributional_bounds_bundle(_ensure_ir_artifact_store(cas_store), ref)
        for ref in bundle.distributional_bounds_refs
    ]
    assert {item.functional for item in bounds} == {
        DistributionalFunctional.ITE_TAIL_RISK,
        DistributionalFunctional.QUANTILE,
    }
    proof = load_distributional_proof_artifact(
        _ensure_ir_artifact_store(cas_store), bundle.distributional_proof_ref
    )
    assert proof.target is DistributionalProofTarget.MARGINAL_PAIR
    assert proof.bound_uniformity is DistributionalBoundUniformity.POINTWISE_ONLY


def test_mtr_headcount_distributional_bounds_persist_dual_certificate(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        list(range(10, 30)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        list(range(11, 31)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.params["distributional_bounds"] = {
        "enabled": True,
        "requests": [
            {
                "theorem_family": "mtr_headcount",
                "assumptions": ["monotone_treatment_response_y1_ge_y0"],
                "outcome": [1.0, 3.0, 2.0, 4.0],
                "treatment": [1.0, 1.0, 0.0, 0.0],
                "poverty_lines": [2.5],
                "target_potential_outcome": "y1",
            }
        ],
    }

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    assert bundle.distributional_bounds_refs
    bounds = load_distributional_bounds_bundle(
        _ensure_ir_artifact_store(cas_store), bundle.distributional_bounds_refs[0]
    )
    assert bounds.functional is DistributionalFunctional.POVERTY_HEADCOUNT
    assert bounds.dual_certificate_ref is not None
    certificate = load_distributional_dual_certificate(
        _ensure_ir_artifact_store(cas_store), bounds.dual_certificate_ref
    )
    assert certificate.theorem_family == "mtr_headcount"
    assert certificate.assumption_class == "mtr"


def test_sd_headcount_distributional_bounds_persist_dual_certificate(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        list(range(10, 30)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        list(range(11, 31)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.params["distributional_bounds"] = {
        "enabled": True,
        "requests": [
            {
                "theorem_family": "sd_headcount",
                "assumptions": ["first_order_stochastic_dominance_y1_ge_y0"],
                "outcome": [1.0, 3.0, 2.0, 4.0],
                "treatment": [1.0, 1.0, 0.0, 0.0],
                "poverty_lines": [2.5],
                "target_potential_outcome": "y1",
            }
        ],
    }

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    assert bundle.marginal_law_justification is DistributionalJustification.BOUNDED
    assert bundle.distributional_bounds_refs
    bounds = load_distributional_bounds_bundle(
        _ensure_ir_artifact_store(cas_store), bundle.distributional_bounds_refs[0]
    )
    assert bounds.functional is DistributionalFunctional.POVERTY_HEADCOUNT
    assert bounds.dual_certificate_ref is not None
    certificate = load_distributional_dual_certificate(
        _ensure_ir_artifact_store(cas_store), bounds.dual_certificate_ref
    )
    assert certificate.theorem_family == "sd_headcount"
    assert certificate.assumption_class == "stochastic_dominance_fosd"


def test_mtr_gini_distributional_bounds_persist_outer_uniform_certificate(
    execution_context,
    minimal_state,
    cas_store,
    artifact_ref_factory,
):
    baseline = _state_with_income(
        list(range(10, 30)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    simulated = _state_with_income(
        list(range(11, 31)),
        employer_ids=[0] * 10 + [1] * 10,
    )
    baseline_ref = put_state_snapshot(cas_store, state=baseline)
    simulated_ref = put_state_snapshot(cas_store, state=simulated)
    sim_result_ref = _simulation_result_ref(
        cas_store,
        simulated_ref=simulated_ref,
        artifact_ref_factory=artifact_ref_factory,
    )

    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = baseline_ref
    state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF] = sim_result_ref
    state.params["distributional_bounds"] = {
        "enabled": True,
        "requests": [
            {
                "theorem_family": "mtr_gini_lorenz",
                "assumptions": ["monotone_treatment_response_y1_ge_y0"],
                "outcome": [1.0, 4.0, 2.0, 6.0],
                "treatment": [1.0, 1.0, 0.0, 0.0],
                "support_ceiling": 8.0,
                "target_potential_outcome": "y1",
            }
        ],
    }

    outcome = RunDistributionalAnalysisNode().execute(execution_context, state)

    assert outcome.status == "ok"
    bundle = load_distributional_effect_bundle(
        _ensure_ir_artifact_store(cas_store),
        outcome.state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF],
    )
    assert bundle.marginal_law_justification is DistributionalJustification.BOUNDED
    assert bundle.distributional_bounds_refs
    bounds = load_distributional_bounds_bundle(
        _ensure_ir_artifact_store(cas_store), bundle.distributional_bounds_refs[0]
    )
    assert bounds.functional is DistributionalFunctional.GINI
    assert bounds.sharpness_status == "outer_approx"
    assert bounds.dual_certificate_ref is not None
    certificate = load_distributional_dual_certificate(
        _ensure_ir_artifact_store(cas_store), bounds.dual_certificate_ref
    )
    assert certificate.theorem_family == "mtr_gini_lorenz"
    assert certificate.bound_uniformity is DistributionalBoundUniformity.UNIFORM_OUTER


def test_resolve_baseline_snapshot_ref_assertion_is_not_swallowed(
    execution_context,
    minimal_state,
    artifact_ref_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    state = minimal_state.model_copy(deep=True)
    state.inputs[INPUT_STATE_SNAPSHOT_REF] = artifact_ref_factory(kind="foundry.state_snapshot")

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("state snapshot invariant")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_distributional_analysis.StateSnapshotRef.model_validate",
        _boom,
    )

    with pytest.raises(AssertionError, match="state snapshot invariant"):
        _resolve_baseline_snapshot_ref(execution_context, state)
