"""Exercise a persisted policy candidate through the ordinary Foundry path."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import (
    CompileRequest,
    ExecuteRequest,
    FoundryCompileConfig,
    SimulationResult,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.foundry._internal.quickstart import (
    build_trivial_trinity_bundle,
    prepare_trivial_input_bindings,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot
from polisyos.ir.governance import InterventionSpec
from polisyos.ir.kernel import MoneyValue
from polisyos.ir.linker import LinkIssueCode, LinkReport
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.policy_design import (
    BudgetAllocationEntry,
    BudgetPeriodCapacity,
    FallbackVariant,
    HarmEnvelope,
    PolicyCandidateSchema,
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
    persist_policy_candidate_trinity_bundle,
)


@pytest.mark.integration
def test_persisted_policy_candidate_compiles_and_changes_the_world(tmp_path: Path) -> None:
    """Retain candidate lineage while compiling and executing its Trinity program."""
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    bindings_ref = prepare_trivial_input_bindings(
        store,
        registry.bundle_ref,
        n_agents=2,
        n_firms=1,
        agent_income=100,
    )
    bindings = load_input_bindings(store, bindings_ref)
    authored_bundle = build_trivial_trinity_bundle(str(registry.bundle_ref.artifact_id))
    authored_bundle = authored_bundle.model_copy(
        update={
            "model_spec": authored_bundle.model_spec.model_copy(
                update={"data_snapshot_ref": str(bindings.data_snapshot_ref.artifact_id)}
            )
        }
    )
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        authored_bundle,
        candidate_id="candidate_tax_cut",
        metadata={"fixture_id": "persisted-policy-candidate-foundry-integration"},
    )
    no_action_bundle = authored_bundle.model_copy(
        update={"policy_spec": authored_bundle.policy_spec.model_copy(update={"interventions": []})}
    )
    candidate = PolicyCandidateSchema.model_validate(
        {
            **candidate.model_dump(mode="python"),
            "schema_version": "1.1",
            "budget_allocation": [
                BudgetAllocationEntry(
                    allocation_id="tax_cut_week_0",
                    intervention_id="tax_cut",
                    amount=MoneyValue(
                        amount=Decimal("4"),
                        currency="USD",
                        nominal_year=2026,
                    ),
                    cost_category="administration",
                    party_ref="treasury",
                    source_ref=registry.bundle_ref,
                    period_unit="week",
                    period_start=0,
                    period_count=1,
                )
            ],
            "period_capacity_schedule": [
                BudgetPeriodCapacity(
                    capacity_id="treasury_week_0",
                    party_ref="treasury",
                    period_unit="week",
                    period_index=0,
                    amount=MoneyValue(
                        amount=Decimal("10"),
                        currency="USD",
                        nominal_year=2026,
                    ),
                )
            ],
            "fallback_variants": [
                FallbackVariant(
                    variant_id="fallback_no_action",
                    trinity_bundle=no_action_bundle,
                    notes=["Use the no-action baseline when the measure is not selected."],
                )
            ],
            "expected_harm_envelope": HarmEnvelope(
                max_expected_harm_score=0.2,
                at_risk_groups=["small_retailers"],
                rollback_triggers=["unexpected income loss"],
            ),
            "implementation_notes": ["Validate capacity before the first scheduled week."],
        }
    )
    candidate_ref = persist_policy_candidate_schema(
        store,
        candidate,
        inputs=[
            input_ref_from_artifact_ref(
                bindings.data_snapshot_ref,
                role="world_model_data_snapshot",
            ),
            input_ref_from_artifact_ref(
                registry.bundle_ref,
                role="world_model_registry",
            ),
        ],
        return_selected_profile=True,
    )

    loaded_candidate = load_policy_candidate_schema(store, candidate_ref)
    assert loaded_candidate == candidate
    assert loaded_candidate.candidate_hash() == candidate.candidate_hash()
    assert loaded_candidate.budget_allocation[0].period_count == 1
    assert loaded_candidate.period_capacity_schedule[0].amount.amount == Decimal("10")
    assert loaded_candidate.fallback_variants[0].variant_id == "fallback_no_action"
    assert loaded_candidate.expected_harm_envelope.at_risk_groups == ["small_retailers"]
    assert loaded_candidate.trinity_bundle.policy_spec.policy_id == "demo_policy"
    trinity_ref = persist_policy_candidate_trinity_bundle(store, candidate_ref)
    assert trinity_ref.kind == TrinityBundle.ARTIFACT_KIND
    manifest = store.get_manifest(trinity_ref)
    assert any(
        edge.role == "policy_candidate"
        and edge.artifact_id == candidate_ref.artifact_id
        and edge.manifest_profile_sha256 == candidate_ref.manifest_profile_sha256
        for edge in manifest.inputs
    )

    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(trinity_ref.model_dump(mode="python")),
            registry_bundle_ref=registry.bundle_ref,
            compile_config=FoundryCompileConfig(
                jit=False,
                estimate_n_agents=2,
                estimate_time_steps=1,
            ),
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes

    executed = execute_foundry(
        store,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            registry_bundle_ref=registry.bundle_ref,
            input_bindings_ref=bindings_ref,
            return_selected_profile=True,
        ),
    )
    assert executed.ok and executed.simulation_result_ref is not None, executed.notes
    simulation = validate_core_model_json_artifact(
        SimulationResult,
        store,
        executed.simulation_result_ref,
    )
    assert simulation.exec_plan_ref == compiled.exec_plan_ref
    assert simulation.state_snapshot_ref is not None
    world = load_state_snapshot(store, snapshot_ref=simulation.state_snapshot_ref)
    assert float(world.government_balance) == pytest.approx(20.0)
    consumer_candidate = load_policy_candidate_schema(
        FileSystemCAS(tmp_path / "cas"), candidate_ref
    )
    assert consumer_candidate == candidate

    # Keep the data, registry, horizon, and input bindings fixed while removing
    # the candidate action. The ordinary compiler and Foundry executor must
    # return a different world outcome for this semantic removal control.
    no_action_candidate = PolicyCandidateSchema.from_trinity_bundle(
        no_action_bundle,
        candidate_id="candidate_no_action",
        metadata={"fixture_id": "persisted-policy-candidate-foundry-integration"},
    )
    no_action_candidate_ref = persist_policy_candidate_schema(
        store,
        no_action_candidate,
        inputs=[
            input_ref_from_artifact_ref(
                bindings.data_snapshot_ref,
                role="world_model_data_snapshot",
            ),
            input_ref_from_artifact_ref(
                registry.bundle_ref,
                role="world_model_registry",
            ),
        ],
        return_selected_profile=True,
    )
    no_action_trinity_ref = persist_policy_candidate_trinity_bundle(
        store,
        no_action_candidate_ref,
    )
    no_action_compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(no_action_trinity_ref.model_dump(mode="python")),
            registry_bundle_ref=registry.bundle_ref,
            compile_config=FoundryCompileConfig(
                jit=False,
                estimate_n_agents=2,
                estimate_time_steps=1,
            ),
            return_selected_profile=True,
        ),
    )
    assert no_action_compiled.ok and no_action_compiled.exec_plan_ref is not None
    no_action_executed = execute_foundry(
        store,
        ExecuteRequest(
            exec_plan_ref=no_action_compiled.exec_plan_ref,
            registry_bundle_ref=registry.bundle_ref,
            input_bindings_ref=bindings_ref,
            return_selected_profile=True,
        ),
    )
    assert no_action_executed.ok and no_action_executed.simulation_result_ref is not None, (
        no_action_executed.notes
    )
    no_action_simulation = validate_core_model_json_artifact(
        SimulationResult,
        store,
        no_action_executed.simulation_result_ref,
    )
    assert no_action_simulation.exec_plan_ref == no_action_compiled.exec_plan_ref
    assert no_action_simulation.state_snapshot_ref is not None
    no_action_world = load_state_snapshot(
        store,
        snapshot_ref=no_action_simulation.state_snapshot_ref,
    )
    assert float(no_action_world.government_balance) != float(world.government_balance)

    unsupported_bundle = authored_bundle.model_copy(
        update={
            "policy_spec": authored_bundle.policy_spec.model_copy(
                update={
                    "interventions": [
                        authored_bundle.policy_spec.interventions[0].model_copy(
                            update={"kind": "unknown_mechanism"}
                        )
                    ],
                    "mechanism_bindings": [],
                }
            )
        }
    )
    unsupported_candidate = PolicyCandidateSchema.from_trinity_bundle(
        unsupported_bundle,
        candidate_id="candidate_unknown_mechanism",
    )
    unsupported_candidate_ref = persist_policy_candidate_schema(
        store,
        unsupported_candidate,
        inputs=[
            input_ref_from_artifact_ref(
                bindings.data_snapshot_ref,
                role="world_model_data_snapshot",
            ),
            input_ref_from_artifact_ref(
                registry.bundle_ref,
                role="world_model_registry",
            ),
        ],
        return_selected_profile=True,
    )
    unsupported_trinity_ref = persist_policy_candidate_trinity_bundle(
        store,
        unsupported_candidate_ref,
    )
    unsupported_compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=unsupported_trinity_ref,
            registry_bundle_ref=registry.bundle_ref,
            compile_config=FoundryCompileConfig(
                jit=False,
                estimate_n_agents=2,
                estimate_time_steps=1,
            ),
            return_selected_profile=True,
        ),
    )
    assert not unsupported_compiled.ok
    assert unsupported_compiled.exec_plan_ref is None
    unsupported_link_ref = next(
        item.ref for item in unsupported_compiled.derived_refs if item.role == "link_report"
    )
    unsupported_link_report = validate_core_model_json_artifact(
        LinkReport,
        FileSystemCAS(tmp_path / "cas"),
        unsupported_link_ref,
    )
    assert any(
        issue.code is LinkIssueCode.UNKNOWN_MECHANISM
        and issue.ids.get("intervention_id") == "tax_cut"
        for issue in unsupported_link_report.issues
    )

    missing_candidate_ref = ArtifactRef.model_validate(
        {
            **candidate_ref.model_dump(mode="python"),
            "artifact_id": "sha256:" + "f" * 64,
        }
    )
    with pytest.raises(FileNotFoundError):
        persist_policy_candidate_trinity_bundle(store, missing_candidate_ref)

    unselected_candidate_ref = candidate_ref.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(ValueError, match="policy_candidate_selected_profile_required"):
        persist_policy_candidate_trinity_bundle(store, unselected_candidate_ref)

    with pytest.raises(ValueError, match="policy_candidate_artifact_ref_kind_mismatch"):
        persist_policy_candidate_trinity_bundle(store, registry.bundle_ref)


@pytest.mark.integration
def test_period_capacity_controls_candidate_to_foundry_handoff(tmp_path: Path) -> None:
    """Individually feasible measures can exceed the same period capacity together."""
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    bindings = prepare_trivial_input_bindings(
        store, registry.bundle_ref, n_agents=2, n_firms=1, agent_income=100
    )
    snapshot = load_input_bindings(store, bindings).data_snapshot_ref
    bundle = build_trivial_trinity_bundle(str(registry.bundle_ref.artifact_id))
    bundle = bundle.model_copy(
        update={
            "model_spec": bundle.model_spec.model_copy(
                update={"data_snapshot_ref": str(snapshot.artifact_id)}
            )
        }
    )
    (first,) = bundle.policy_spec.interventions
    second = first.model_copy(
        update={"intervention_id": "surcharge", "params": {"rate": Decimal("0.2")}}
    )
    source_inputs = [
        input_ref_from_artifact_ref(snapshot, role="world_model_data_snapshot"),
        input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
    ]
    capacity = BudgetPeriodCapacity(
        capacity_id="treasury_week_0",
        party_ref="treasury",
        period_unit="week",
        period_index=0,
        amount=MoneyValue(amount=Decimal("10"), currency="USD", nominal_year=2026),
    )

    def write_candidate(
        actions: tuple[InterventionSpec, ...],
        capacities: list[BudgetPeriodCapacity],
        *,
        party_ref: str = "treasury",
        each: Decimal = Decimal("6"),
    ) -> ArtifactRef:
        action_bundle = bundle.model_copy(
            update={
                "policy_spec": bundle.policy_spec.model_copy(
                    update={"interventions": list(actions)}
                )
            }
        )
        candidate = PolicyCandidateSchema.from_trinity_bundle(action_bundle)
        candidate = PolicyCandidateSchema.model_validate(
            {
                **candidate.model_dump(mode="python"),
                "schema_version": "1.1",
                "budget_allocation": [
                    BudgetAllocationEntry(
                        allocation_id=f"cost_{action.intervention_id}",
                        intervention_id=action.intervention_id,
                        amount=MoneyValue(
                            amount=each,
                            currency="USD",
                            nominal_year=2026,
                        ),
                        party_ref=party_ref,
                        period_unit="week",
                        period_start=0,
                        period_count=1,
                    )
                    for action in actions
                ],
                "period_capacity_schedule": capacities,
            }
        )
        return persist_policy_candidate_schema(
            store,
            candidate,
            inputs=source_inputs,
            return_selected_profile=True,
        )

    for action, expected_balance in ((first, 20.0), (second, 40.0)):
        candidate_ref = write_candidate((action,), [capacity])
        trinity_ref = persist_policy_candidate_trinity_bundle(store, candidate_ref)
        assert (
            input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")
            in store.get_manifest(trinity_ref).inputs
        )
        compiled = compile_foundry(
            store,
            CompileRequest(
                policy_ref=trinity_ref,
                registry_bundle_ref=registry.bundle_ref,
                compile_config=FoundryCompileConfig(jit=False),
                return_selected_profile=True,
            ),
        )
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        executed = execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=compiled.exec_plan_ref,
                registry_bundle_ref=registry.bundle_ref,
                input_bindings_ref=bindings,
                return_selected_profile=True,
            ),
        )
        assert executed.ok and executed.simulation_result_ref is not None, executed.notes
        fresh = FileSystemCAS(tmp_path / "cas")
        simulation = validate_core_model_json_artifact(
            SimulationResult, fresh, executed.simulation_result_ref
        )
        assert simulation.exec_plan_ref == compiled.exec_plan_ref
        assert simulation.state_snapshot_ref is not None
        world = load_state_snapshot(fresh, snapshot_ref=simulation.state_snapshot_ref)
        assert float(world.government_balance) == pytest.approx(expected_balance)

    rejected = (
        (write_candidate((first, second), [capacity]), "program_period_capacity_exceeded"),
        (write_candidate((first,), []), "period_capacity_missing"),
        (
            write_candidate((first,), [capacity], party_ref="another_party"),
            "period_capacity_missing",
        ),
        (
            write_candidate((first,), [capacity], each=Decimal("10.000000000000000001")),
            "program_period_capacity_exceeded",
        ),
    )
    for candidate_ref, reason in rejected:
        # The candidate remains readable, with its declared inputs and scope.
        fresh = FileSystemCAS(tmp_path / "cas")
        restored = load_policy_candidate_schema(fresh, candidate_ref)
        assert restored.budget_allocation[0].period_unit == "week"
        with pytest.raises(ValueError, match=reason):
            persist_policy_candidate_trinity_bundle(fresh, candidate_ref)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_draft_formalizer_candidate_keeps_task_action_and_fresh_foundry_lineage(
    tmp_path: Path,
) -> None:
    """Carry a deterministic local draft into the exact selected Foundry consumer."""
    from polisyos.scientist.agent.formalizer import MockFormalizerAgent
    from polisyos.scientist.agent.protocols import DraftResult

    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    input_bindings_ref = prepare_trivial_input_bindings(
        store, registry.bundle_ref, n_agents=2, n_firms=1, agent_income=100
    )
    input_bindings = load_input_bindings(store, input_bindings_ref)
    data_snapshot_ref = input_bindings.data_snapshot_ref
    source_inputs = [
        input_ref_from_artifact_ref(data_snapshot_ref, role="world_model_data_snapshot"),
        input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
    ]

    task_text = (
        "Compare the modelled average income after one step when every active participant "
        "faces a stated income-tax rate. Keep the fiscal rate and modeled period visible."
    )
    rationale = (
        "Deterministic local candidate scenario. Its output describes only the supplied "
        "simulation inputs and does not establish external effects, legal authority, or release."
    )

    def draft(draft_id: str, rate: str | None) -> DraftResult:
        interventions = (
            []
            if rate is None
            else [
                {
                    "intervention_id": "participant_income_tax",
                    "kind": "income_tax",
                    "description": "Apply the declared income-tax rate to all active participants.",
                    "target": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "==",
                        "value": "all",
                    },
                    "schedule": {"start_step": 0, "duration_steps": 1},
                    "params": {"rate": rate},
                }
            ]
        )
        return DraftResult(
            draft_id=draft_id,
            problem_frame_ref="problem_income_tax_sensitivity",
            narrative=task_text,
            rationale=rationale,
            interventions=interventions,
        )

    formalizer = MockFormalizerAgent()
    source_drafts = {
        "no_action": draft("draft_income_tax_no_action", None),
        "rate_010": draft("draft_income_tax_rate_010", "0.1"),
        "rate_020": draft("draft_income_tax_rate_020", "0.2"),
    }
    formalized = {
        name: await formalizer.formalize(source, schema_version="1.0")
        for name, source in source_drafts.items()
    }

    no_action_bundle = formalized["no_action"]
    low_rate_bundle = formalized["rate_010"]
    high_rate_bundle = formalized["rate_020"]
    assert low_rate_bundle.problem_frame.problem_id == "problem_income_tax_sensitivity"
    assert low_rate_bundle.problem_frame.narrative == source_drafts["rate_010"].narrative
    assert low_rate_bundle.problem_frame.objectives[0].metric_id == "avg_income"
    assert (
        no_action_bundle.problem_frame
        == low_rate_bundle.problem_frame
        == high_rate_bundle.problem_frame
    )
    assert no_action_bundle.policy_spec.interventions == []

    (low_rate_action,) = low_rate_bundle.policy_spec.interventions
    (high_rate_action,) = high_rate_bundle.policy_spec.interventions
    assert low_rate_action.intervention_id == "participant_income_tax"
    assert low_rate_action.kind == "income_tax"
    assert Decimal(str(low_rate_action.params["rate"])) == Decimal("0.1")
    assert Decimal(str(high_rate_action.params["rate"])) == Decimal("0.2")
    assert low_rate_action.target.model_dump(mode="json") == {
        "kind": "predicate",
        "field": "id",
        "operator": "==",
        "value": "all",
    }
    assert low_rate_action.schedule.start_step == 0
    assert low_rate_action.schedule.duration_steps == 1
    assert high_rate_action.schedule == low_rate_action.schedule

    # Bind real input and registry refs without replacing the formalizer's task or action.
    def bind_model_inputs(bundle: TrinityBundle) -> TrinityBundle:
        bound = bundle.model_copy(
            update={
                "model_spec": bundle.model_spec.model_copy(
                    update={
                        "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                        "registry_bundle_ref": str(registry.bundle_ref.artifact_id),
                    }
                )
            }
        )
        assert bound.problem_frame == bundle.problem_frame
        assert bound.policy_spec == bundle.policy_spec
        return bound

    bundles = {
        "no_action": bind_model_inputs(no_action_bundle),
        "rate_010": bind_model_inputs(low_rate_bundle),
        "rate_020": bind_model_inputs(high_rate_bundle),
    }

    def make_candidate(name: str) -> PolicyCandidateSchema:
        bundle = bundles[name]
        candidate = PolicyCandidateSchema.from_trinity_bundle(
            bundle,
            candidate_id=f"candidate_income_tax_{name}",
            metadata={
                "fixture_id": "deterministic-formalizer-foundry-candidate",
                "authority_purpose": "candidate_only",
            },
        )
        assert candidate.trinity_bundle.problem_frame == formalized[name].problem_frame
        assert candidate.trinity_bundle.policy_spec == formalized[name].policy_spec
        if name == "no_action":
            return candidate
        return PolicyCandidateSchema.model_validate(
            {
                **candidate.model_dump(mode="python"),
                "schema_version": "1.1",
                "budget_allocation": [
                    BudgetAllocationEntry(
                        allocation_id=f"administration_{name}",
                        intervention_id="participant_income_tax",
                        amount=MoneyValue(amount=Decimal("4"), currency="USD", nominal_year=2026),
                        cost_category="administration",
                        party_ref="treasury",
                        source_ref=registry.bundle_ref,
                        period_unit="week",
                        period_start=0,
                        period_count=1,
                        notes=["Declared fixture cost, not an observed expenditure."],
                    )
                ],
                "period_capacity_schedule": [
                    BudgetPeriodCapacity(
                        capacity_id=f"treasury_capacity_{name}",
                        party_ref="treasury",
                        period_unit="week",
                        period_index=0,
                        amount=MoneyValue(amount=Decimal("10"), currency="USD", nominal_year=2026),
                    )
                ],
                "implementation_notes": [
                    "Candidate-only simulation; one declared budget week and one model step "
                    "are fixture inputs, not a calendar conversion."
                ],
            }
        )

    result_by_scenario: dict[str, tuple[float, float]] = {}
    candidate_refs: dict[str, ArtifactRef] = {}
    for name in ("no_action", "rate_010", "rate_020"):
        candidate = make_candidate(name)
        candidate_ref = persist_policy_candidate_schema(
            store,
            candidate,
            inputs=source_inputs,
            return_selected_profile=True,
        )
        candidate_refs[name] = candidate_ref
        saved_candidate = load_policy_candidate_schema(
            FileSystemCAS(tmp_path / "cas"), candidate_ref
        )
        assert saved_candidate == candidate
        assert saved_candidate.candidate_hash() == candidate.candidate_hash()
        if name != "no_action":
            (budget,) = saved_candidate.budget_allocation
            assert budget.party_ref == "treasury"
            assert budget.period_unit == "week"
            assert budget.period_start == 0 and budget.period_count == 1
            assert budget.intervention_id == "participant_income_tax"
            assert saved_candidate.period_capacity_schedule[0].party_ref == budget.party_ref

        candidate_manifest = store.get_manifest(candidate_ref)
        expected_input_edges = {
            role: (str(ref.artifact_id), ref.manifest_profile_sha256)
            for role, ref in (
                ("world_model_data_snapshot", data_snapshot_ref),
                ("world_model_registry", registry.bundle_ref),
            )
        }
        actual_input_edges = {
            edge.role: (str(edge.artifact_id), edge.manifest_profile_sha256)
            for edge in candidate_manifest.inputs
        }
        assert actual_input_edges == expected_input_edges

        trinity_ref = persist_policy_candidate_trinity_bundle(store, candidate_ref)
        trinity_manifest = store.get_manifest(trinity_ref)
        (candidate_edge,) = trinity_manifest.inputs
        assert candidate_edge.role == "policy_candidate"
        assert candidate_edge.artifact_id == candidate_ref.artifact_id
        assert candidate_edge.manifest_profile_sha256 == candidate_ref.manifest_profile_sha256

        compiled = compile_foundry(
            store,
            CompileRequest(
                input_kind="trinity",
                policy_ref=ArtifactRef.model_validate(trinity_ref.model_dump(mode="python")),
                registry_bundle_ref=registry.bundle_ref,
                compile_config=FoundryCompileConfig(
                    jit=False,
                    estimate_n_agents=2,
                    estimate_time_steps=1,
                ),
                return_selected_profile=True,
            ),
        )
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        executed = execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=compiled.exec_plan_ref,
                registry_bundle_ref=registry.bundle_ref,
                input_bindings_ref=input_bindings_ref,
                return_selected_profile=True,
            ),
        )
        assert executed.ok and executed.simulation_result_ref is not None, executed.notes

        fresh = FileSystemCAS(tmp_path / "cas")
        simulation = validate_core_model_json_artifact(
            SimulationResult, fresh, executed.simulation_result_ref
        )
        assert simulation.exec_plan_ref == compiled.exec_plan_ref
        (graph_ref,) = [item.ref for item in compiled.derived_refs if item.role == "program_graph"]
        for consumer, source, role in (
            (simulation.exec_plan_ref, graph_ref, "program_graph"),
            (graph_ref, trinity_ref, "ir"),
            (trinity_ref, candidate_ref, "policy_candidate"),
        ):
            (edge,) = [item for item in fresh.get_manifest(consumer).inputs if item.role == role]
            assert source.manifest_profile_sha256 is not None
            assert edge == input_ref_from_artifact_ref(source, role=role)
        assert simulation.state_snapshot_ref is not None
        world = load_state_snapshot(fresh, snapshot_ref=simulation.state_snapshot_ref)
        result_by_scenario[name] = (
            float(world.agents.income.mean()),
            float(world.government_balance),
        )

    no_action_income, no_action_balance = result_by_scenario["no_action"]
    low_rate_income, low_rate_balance = result_by_scenario["rate_010"]
    high_rate_income, high_rate_balance = result_by_scenario["rate_020"]
    assert no_action_income > low_rate_income > high_rate_income
    assert no_action_balance < low_rate_balance < high_rate_balance

    for field, value, reason in (
        ("party_ref", "municipality", "period_capacity_missing"),
        (
            "amount",
            MoneyValue(amount=Decimal("3.99"), currency="USD", nominal_year=2026),
            "program_period_capacity_exceeded",
        ),
    ):
        original = load_policy_candidate_schema(store, candidate_refs["rate_010"])
        capacity = original.period_capacity_schedule[0].model_copy(update={field: value})
        limited = PolicyCandidateSchema.model_validate(
            {
                **original.model_dump(mode="python"),
                "period_capacity_schedule": [capacity],
            }
        )
        limited_ref = persist_policy_candidate_schema(
            store,
            limited,
            inputs=source_inputs,
            return_selected_profile=True,
        )
        fresh = FileSystemCAS(tmp_path / "cas")
        assert (
            load_policy_candidate_schema(fresh, limited_ref).trinity_bundle
            == original.trinity_bundle
        )
        with pytest.raises(ValueError, match=reason):
            persist_policy_candidate_trinity_bundle(fresh, limited_ref)

    missing_selected_ref = candidate_refs["rate_010"].model_copy(
        update={"artifact_id": "sha256:" + "f" * 64}
    )
    with pytest.raises(FileNotFoundError):
        persist_policy_candidate_trinity_bundle(store, missing_selected_ref)
