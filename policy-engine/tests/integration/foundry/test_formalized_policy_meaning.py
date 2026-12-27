"""Prove that intervention meaning survives formalization and Foundry execution."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import jax.numpy as jnp
import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts import DataSnapshot, FoundryInputBindings, FoundryInputBindingsRef
from polisyos.core.contracts.foundry import (
    CompileRequest,
    ExecuteRequest,
    FoundryCompileConfig,
    SimulationResult,
    StateSnapshotRef,
)
from polisyos.core.registry import build_default_registry_bundle, load_registry_bundle_content
from polisyos.foundry._internal.quickstart import prepare_trivial_input_bindings
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot, put_state_snapshot
from polisyos.ir.linker import LinkIssueCode, LinkReport
from polisyos.scientist.agent.critic import create_mock_problem_frame
from polisyos.scientist.agent.drafter_clients import LLMDrafterAgent, MockDrafterAgent
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    LLMFormalizerAgent,
    MockFormalizerAgent,
    create_mock_draft,
)
from polisyos.scientist.policy_design import (
    PolicyCandidateSchema,
    load_policy_candidate_schema,
    persist_policy_candidate_schema,
    persist_policy_candidate_trinity_bundle,
)
from tests.unit.scientist.agent.test_response_healing import _FakeJSONLLMClient

_TARGET = {"kind": "predicate", "field": "id", "operator": "==", "value": "all"}
_SCHEDULE = {"start_step": 0, "duration_steps": 1}
_RATE = {"rate": "0.2"}


def _intervention(
    kind: str,
    intervention_id: str,
    notes: list[str],
    *,
    target: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    params = dict(_RATE)
    if extra_params:
        params.update(extra_params)
    return {
        "intervention_id": intervention_id,
        "kind": kind,
        "target": dict(target or _TARGET),
        "schedule": dict(_SCHEDULE),
        "params": params,
        "notes": list(notes),
    }


async def _formalize(
    *,
    path: str,
    kind: str | None,
    intervention_id: str,
    notes: list[str],
    target: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
):
    actions = (
        []
        if kind is None
        else [
            _intervention(
                kind,
                intervention_id,
                notes,
                target=target,
                extra_params=extra_params,
            )
        ]
    )
    draft_actions = [
        {
            **action,
            "description": " ".join(notes),
        }
        for action in actions
    ]
    draft = create_mock_draft(
        draft_id="draft_meaning_survives_formalization",
        narrative="Compare the one step modeled income under a declared rate.",
        interventions=draft_actions,
    )
    if path == "structured":
        return await MockFormalizerAgent().formalize(draft)

    payload = (await MockFormalizerAgent().formalize(draft)).model_dump(mode="json")
    response = _FakeJSONLLMClient(payload)
    bundle = await LLMFormalizerAgent(response).formalize(draft)
    assert len(response.calls) == (1 if kind is not None else 0)
    return bundle


def _prepare_asymmetric_input_bindings(
    store: FileSystemCAS,
    registry_ref: ArtifactRef,
) -> FoundryInputBindingsRef:
    """Persist a two-agent input with distinct incomes through the ordinary CAS path."""
    state = GlobalState.empty(n_agents=2, n_firms=1)
    income = jnp.asarray([60.0, 140.0], dtype=jnp.float32)
    state = state.replace(agents=state.agents.replace(income=income, reported_income=income))
    return _persist_pair_inputs(store, registry_ref, state)


def _persist_pair_inputs(
    store: FileSystemCAS, registry_ref: ArtifactRef, state: GlobalState
) -> FoundryInputBindingsRef:
    state_ref = put_state_snapshot(store, state=state, step=0, return_selected_profile=True)
    state_snapshot_ref = StateSnapshotRef.model_validate(state_ref.model_dump(mode="python"))
    data_snapshot_ref = store.put_json(
        DataSnapshot(data_ref=state_snapshot_ref),
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(state_snapshot_ref, role="data_ref")],
        ),
        return_selected_profile=True,
    )
    bindings_ref = store.put_json(
        FoundryInputBindings(
            data_snapshot_ref=data_snapshot_ref,
            registry_bundle_ref=registry_ref,
            rules=[],
            bound_state_snapshot_ref=state_snapshot_ref,
        ),
        PutOptions(
            kind=FoundryInputBindings.ARTIFACT_KIND,
            media_type=FoundryInputBindings.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=FoundryInputBindings.ARTIFACT_SCHEMA_NAME,
                version=FoundryInputBindings.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[
                input_ref_from_artifact_ref(data_snapshot_ref, role="input.data_snapshot_ref"),
                input_ref_from_artifact_ref(registry_ref, role="input.registry_bundle_ref"),
                input_ref_from_artifact_ref(
                    state_snapshot_ref, role="artifact.bound_state_snapshot_ref"
                ),
            ],
        ),
        return_selected_profile=True,
    )
    return FoundryInputBindingsRef.model_validate(bindings_ref.model_dump(mode="python"))


def _bind_inputs(bundle, *, data_snapshot_ref, registry_ref):
    return bundle.model_copy(
        update={
            "model_spec": bundle.model_spec.model_copy(
                update={
                    "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                    "registry_bundle_ref": str(registry_ref.artifact_id),
                }
            )
        }
    )


def _compile_candidate(
    *,
    store: FileSystemCAS,
    registry_ref,
    input_bindings_ref,
    data_snapshot_ref,
    bundle,
    candidate_id: str,
) -> tuple[FileSystemCAS, ArtifactRef, ArtifactRef, Any]:
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        _bind_inputs(bundle, data_snapshot_ref=data_snapshot_ref, registry_ref=registry_ref),
        candidate_id=candidate_id,
        metadata={
            "fixture_id": "formalized-policy-meaning-foundry",
            "authority_purpose": "candidate_only",
        },
    )
    candidate_ref = persist_policy_candidate_schema(
        store,
        candidate,
        inputs=[
            input_ref_from_artifact_ref(data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    fresh = FileSystemCAS(Path(store.root))
    reopened_candidate = load_policy_candidate_schema(fresh, candidate_ref)
    assert reopened_candidate == candidate
    trinity_ref = persist_policy_candidate_trinity_bundle(fresh, candidate_ref)
    compiled = compile_foundry(
        fresh,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(trinity_ref.model_dump(mode="python")),
            registry_bundle_ref=registry_ref,
            compile_config=FoundryCompileConfig(
                jit=False,
                estimate_n_agents=2,
                estimate_time_steps=1,
            ),
            return_selected_profile=True,
        ),
    )
    return fresh, candidate_ref, trinity_ref, compiled


def _simulate_candidate(
    *,
    store: FileSystemCAS,
    registry_ref,
    input_bindings_ref,
    data_snapshot_ref,
    bundle,
    candidate_id: str,
    has_action: bool,
) -> tuple[float, float, tuple[float, ...]]:
    fresh, candidate_ref, trinity_ref, compiled = _compile_candidate(
        store=store,
        registry_ref=registry_ref,
        input_bindings_ref=input_bindings_ref,
        data_snapshot_ref=data_snapshot_ref,
        bundle=bundle,
        candidate_id=candidate_id,
    )
    reopened = load_policy_candidate_schema(fresh, candidate_ref)
    persisted_actions = tuple(reopened.trinity_bundle.policy_spec.interventions)
    assert persisted_actions == tuple(bundle.policy_spec.interventions)
    assert bool(persisted_actions) is has_action
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
    executed = execute_foundry(
        fresh,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            registry_bundle_ref=registry_ref,
            input_bindings_ref=input_bindings_ref,
            return_selected_profile=True,
        ),
    )
    assert executed.ok and executed.simulation_result_ref is not None, executed.notes
    simulation = validate_core_model_json_artifact(
        SimulationResult,
        FileSystemCAS(Path(store.root)),
        executed.simulation_result_ref,
    )
    assert simulation.exec_plan_ref == compiled.exec_plan_ref
    graph_ref = next(item.ref for item in compiled.derived_refs if item.role == "program_graph")
    for sink, source, role in (
        (simulation.exec_plan_ref, graph_ref, "program_graph"),
        (graph_ref, trinity_ref, "ir"),
        (trinity_ref, candidate_ref, "policy_candidate"),
    ):
        (edge,) = [item for item in fresh.get_manifest(sink).inputs if item.role == role]
        assert edge == input_ref_from_artifact_ref(source, role=role)
    assert simulation.state_snapshot_ref is not None
    world = load_state_snapshot(
        FileSystemCAS(Path(store.root)), snapshot_ref=simulation.state_snapshot_ref
    )
    incomes = tuple(float(value) for value in world.agents.income.tolist())
    return float(world.agents.income.mean()), float(world.government_balance), incomes


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ordinary_problem_request_reaches_foundry_without_action_override(
    tmp_path: Path,
) -> None:
    """Carry a request through the standard drafter and executor without replacing its actions."""
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    input_bindings_ref = prepare_trivial_input_bindings(
        store,
        registry.bundle_ref,
        n_agents=2,
        n_firms=1,
        agent_income=100,
    )
    input_bindings = load_input_bindings(store, input_bindings_ref)
    problem = create_mock_problem_frame(
        frame_id="ordinary_request_progressive_support",
        domain="economic",
        problem_statement="Improve household income while keeping transfers within the budget.",
    )

    draft = await MockDrafterAgent().draft_policy(problem)
    assert [item["kind"] for item in draft.interventions] == ["tax_subsidy", "income_tax"]
    bundle = await MockFormalizerAgent().formalize(draft)
    assert [action.kind for action in bundle.policy_spec.interventions] == [
        item["kind"] for item in draft.interventions
    ]
    assert tuple(
        Decimal(str(action.params["rate"])) for action in bundle.policy_spec.interventions
    ) == (Decimal("0.15"), Decimal("0.25"))

    observed = _simulate_candidate(
        store=store,
        registry_ref=registry.bundle_ref,
        input_bindings_ref=input_bindings_ref,
        data_snapshot_ref=input_bindings.data_snapshot_ref,
        bundle=bundle,
        candidate_id="candidate_ordinary_economic_request",
        has_action=True,
    )

    assert observed[:2] == pytest.approx((115.0, -30.0))
    assert observed[2] == pytest.approx((115.0, 115.0))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_explicit_prerequisite_survives_draft_formalization_and_execution(
    tmp_path: Path,
) -> None:
    """Resolve draft aliases once and preserve the selected predecessor through Foundry."""
    from polisyos.core.contracts.foundry import LoweredIR, MethodExecutionBundle, ProgramGraph

    problem = create_mock_problem_frame(
        frame_id="ordinary_request_ordered_actions",
        domain="economic",
        problem_statement="Apply the first measure before the income threshold measure.",
    )
    draft_client = _FakeJSONLLMClient(
        {
            "draft_id": "draft_ordered_actions",
            "problem_frame_ref": problem.frame_id,
            "narrative": "Apply the first measure before the income threshold measure.",
            "interventions": [
                {
                    "intervention_id": "seed-action",
                    "name": "Seed action",
                    "description": "Apply the first subsidy.",
                    "mechanism_type": "tax_subsidy",
                    "target": {
                        "kind": "predicate",
                        "field": "id",
                        "operator": "==",
                        "value": 0,
                    },
                    "parameters": {"rate": "0.125"},
                    "execution_prerequisites": [],
                    "unsupported_composition": [],
                },
                {
                    "intervention_id": "follow-action",
                    "name": "Follow action",
                    "description": "Apply the second subsidy after the first action.",
                    "mechanism_type": "tax_subsidy",
                    "target": {
                        "kind": "predicate",
                        "field": "income",
                        "operator": ">=",
                        "value": 110,
                    },
                    "parameters": {"rate": "0.25"},
                    "execution_prerequisites": ["seed-action"],
                    "unsupported_composition": [],
                },
            ],
        }
    )
    draft = await LLMDrafterAgent(draft_client).draft_policy(problem)
    assert len(draft_client.calls) == 1

    expected_bundle = await MockFormalizerAgent().formalize(draft)
    actions = expected_bundle.policy_spec.interventions
    assert expected_bundle.policy_spec.schema_version == "1.1"
    assert [(action.intervention_id, action.execution_prerequisites) for action in actions] == [
        ("seed_action", []),
        ("follow_action", ["seed_action"]),
    ]

    formalizer_client = _FakeJSONLLMClient(expected_bundle.model_dump(mode="json"))
    bundle = await LLMFormalizerAgent(formalizer_client).formalize(draft)
    assert len(formalizer_client.calls) == 1

    flattened_payload = expected_bundle.model_dump(mode="json")
    flattened_payload["policy_spec"]["interventions"][1]["execution_prerequisites"] = []
    with pytest.raises(FormalizerSchemaValidationError):
        await LLMFormalizerAgent(_FakeJSONLLMClient(flattened_payload)).formalize(draft)

    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    input_bindings_ref = prepare_trivial_input_bindings(
        store,
        registry.bundle_ref,
        n_agents=2,
        n_firms=1,
        agent_income=100,
    )
    input_bindings = load_input_bindings(store, input_bindings_ref)
    fresh, candidate_ref, _trinity_ref, compiled = _compile_candidate(
        store=store,
        registry_ref=registry.bundle_ref,
        input_bindings_ref=input_bindings_ref,
        data_snapshot_ref=input_bindings.data_snapshot_ref,
        bundle=bundle,
        candidate_id="candidate_ordered_actions",
    )
    persisted = load_policy_candidate_schema(fresh, candidate_ref)
    assert persisted.trinity_bundle.policy_spec.schema_version == "1.1"
    assert [
        (action.intervention_id, action.execution_prerequisites)
        for action in persisted.trinity_bundle.policy_spec.interventions
    ] == [("seed_action", []), ("follow_action", ["seed_action"])]
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes

    graph_ref = next(item.ref for item in compiled.derived_refs if item.role == "program_graph")
    lowering_ref = next(item.ref for item in compiled.derived_refs if item.role == "lowered_ir")
    graph = validate_core_model_json_artifact(ProgramGraph, fresh, graph_ref)
    lowering = validate_core_model_json_artifact(LoweredIR, fresh, lowering_ref)
    assert lowering.composition_rule == "priority_and_preconditions.v1"
    binding_for = {row.intervention_ids[0]: row.binding_id for row in lowering.mechanisms}
    apply_node_for = {
        node.op.params["binding_id"]: node.node_id
        for node in graph.nodes
        if node.op is not None and node.op.op_kind == "apply_mechanism"
    }
    seed_node = apply_node_for[binding_for["seed_action"]]
    follow_node = apply_node_for[binding_for["follow_action"]]
    assert any(
        (edge.src, edge.dst, edge.relation) == (seed_node, follow_node, "execution_precondition")
        for edge in graph.edges
    )

    executed = execute_foundry(
        fresh,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            registry_bundle_ref=registry.bundle_ref,
            input_bindings_ref=input_bindings_ref,
            return_selected_profile=True,
        ),
    )
    assert executed.ok and executed.simulation_result_ref is not None, executed.notes
    assert executed.method_execution_bundle_ref is not None, executed.notes
    occurrence = validate_core_model_json_artifact(
        MethodExecutionBundle, fresh, executed.method_execution_bundle_ref
    )
    called = [
        row.node_id
        for row in occurrence.occurrences
        if row.node_id in {seed_node, follow_node} and row.status == "succeeded"
    ]
    assert called == [seed_node, follow_node]
    simulation = validate_core_model_json_artifact(
        SimulationResult, fresh, executed.simulation_result_ref
    )
    assert simulation.state_snapshot_ref is not None
    state = load_state_snapshot(fresh, snapshot_ref=simulation.state_snapshot_ref)
    assert state.agents.income.tolist() == pytest.approx([140.625, 100.0])

    invalid_updates = (
        {"execution_prerequisites": ["missing-action"]},
        {"alternatives": ["seed-action", "follow-action"]},
        {"must_together": ["seed-action", "follow-action"]},
        {"guard": {"queue": ">10"}},
        {"one_of": ["seed-action", "follow-action"]},
        {"all_of": ["seed-action", "follow-action"]},
        {"if": {"queue": ">10"}},
        {"unsupported_composition": ["A or B"]},
    )
    for index, update in enumerate(invalid_updates):
        invalid_items = [dict(item) for item in draft.interventions]
        invalid_items[1].update(update)
        invalid_draft = create_mock_draft(
            draft_id=f"draft_invalid_relation_{index}",
            narrative=draft.narrative,
            interventions=invalid_items,
        )
        invalid_client = _FakeJSONLLMClient({})
        with pytest.raises(FormalizerSchemaValidationError):
            await LLMFormalizerAgent(invalid_client).formalize(invalid_draft)
        assert invalid_client.calls == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_declared_tax_or_subsidy_survives_formalizers_and_foundry(tmp_path: Path) -> None:
    """Keep the declared operation stable through both formalizers and simulation."""
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    input_bindings_ref = prepare_trivial_input_bindings(
        store,
        registry.bundle_ref,
        n_agents=2,
        n_firms=1,
        agent_income=100,
    )
    input_bindings = load_input_bindings(store, input_bindings_ref)
    asymmetric_bindings_ref = _prepare_asymmetric_input_bindings(store, registry.bundle_ref)
    asymmetric_inputs = load_input_bindings(store, asymmetric_bindings_ref)

    scenarios = (
        (None, "baseline", []),
        ("income_tax", "households", []),
        ("income_tax", "migrant_households", []),
        ("income_tax", "households", ["No grant is being proposed."]),
        ("tax_subsidy", "households", []),
        ("income_tax", "cohort_north", ["Нових субсидій немає."]),
        ("income_tax", "residentes", ["No se propone una subvención."]),
    )
    outputs: dict[tuple[str, str], tuple[float, float, tuple[float, ...]]] = {}
    for path in ("structured", "fixed_response"):
        for index, (kind, intervention_id, notes) in enumerate(scenarios):
            bundle = await _formalize(
                path=path,
                kind=kind,
                intervention_id=intervention_id,
                notes=notes,
            )
            has_action = kind is not None
            if has_action:
                (action,) = bundle.policy_spec.interventions
                assert action.kind == kind
                assert action.intervention_id == intervention_id
                assert Decimal(str(action.params["rate"])) == Decimal("0.2")
                if notes:
                    assert notes[0] in action.notes
            else:
                assert bundle.policy_spec.interventions == []

            label = f"{kind or 'no_action'}_{intervention_id}_{index}"
            outputs[(path, label)] = _simulate_candidate(
                store=store,
                registry_ref=registry.bundle_ref,
                input_bindings_ref=input_bindings_ref,
                data_snapshot_ref=input_bindings.data_snapshot_ref,
                bundle=bundle,
                candidate_id=f"candidate_{path}_{label}",
                has_action=has_action,
            )

    for path in ("structured", "fixed_response"):
        baseline = outputs[(path, "no_action_baseline_0")]
        tax = outputs[(path, "income_tax_households_1")]
        tax_renamed = outputs[(path, "income_tax_migrant_households_2")]
        tax_noted = outputs[(path, "income_tax_households_3")]
        subsidy = outputs[(path, "tax_subsidy_households_4")]
        assert baseline[:2] == pytest.approx((100.0, 0.0))
        assert baseline[2] == pytest.approx((100.0, 100.0))
        assert tax[:2] == pytest.approx((80.0, 40.0))
        assert tax[2] == pytest.approx((80.0, 80.0))
        assert tax_renamed == tax
        assert tax_noted == tax
        assert subsidy[:2] == pytest.approx((120.0, -40.0))
        assert subsidy[2] == pytest.approx((120.0, 120.0))
        assert subsidy != tax
        assert outputs[(path, "income_tax_cohort_north_5")] == tax
        assert outputs[(path, "income_tax_residentes_6")] == tax

        assert asymmetric_inputs.bound_state_snapshot_ref is not None
        source_state = load_state_snapshot(
            store, snapshot_ref=asymmetric_inputs.bound_state_snapshot_ref
        )
        # `id` selects by the stable position in this vector in the ordinary executor.
        assert tuple(float(value) for value in source_state.agents.income.tolist()) == (
            60.0,
            140.0,
        )
        for recipient, expected in (
            (0, (94.0, 12.0, (48.0, 140.0))),
            (1, (86.0, 28.0, (60.0, 112.0))),
        ):
            addressed_tax = await _formalize(
                path=path,
                kind="income_tax",
                intervention_id="households",
                notes=[],
                target={
                    "kind": "predicate",
                    "field": "id",
                    "operator": "==",
                    "value": recipient,
                },
            )
            (addressed_action,) = addressed_tax.policy_spec.interventions
            assert addressed_action.kind == "income_tax"
            assert addressed_action.target.value == recipient
            addressed = _simulate_candidate(
                store=store,
                registry_ref=registry.bundle_ref,
                input_bindings_ref=asymmetric_bindings_ref,
                data_snapshot_ref=asymmetric_inputs.data_snapshot_ref,
                bundle=addressed_tax,
                candidate_id=f"candidate_{path}_income_tax_recipient_{recipient}",
                has_action=True,
            )
            assert addressed[:2] == pytest.approx(expected[:2])
            assert addressed[2] == pytest.approx(expected[2])


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["structured", "fixed_response"])
async def test_unimplemented_tax_exemption_is_retained_and_blocks_foundry(
    tmp_path: Path,
    path: str,
) -> None:
    """Preserve an unsupported condition through CAS and refuse its execution."""
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    input_bindings_ref = prepare_trivial_input_bindings(
        store,
        registry.bundle_ref,
        n_agents=2,
        n_firms=1,
        agent_income=100,
    )
    bindings = load_input_bindings(store, input_bindings_ref)
    bundle = await _formalize(
        path=path,
        kind="income_tax",
        intervention_id="households",
        notes=[],
        extra_params={"exemptions": ["students"]},
    )
    (action,) = bundle.policy_spec.interventions
    assert action.kind == "income_tax"
    assert action.params["exemptions"] == ["students"]

    fresh, candidate_ref, _, compiled = _compile_candidate(
        store=store,
        registry_ref=registry.bundle_ref,
        input_bindings_ref=input_bindings_ref,
        data_snapshot_ref=bindings.data_snapshot_ref,
        bundle=bundle,
        candidate_id="candidate_tax_exemption_unimplemented",
    )
    reopened = load_policy_candidate_schema(fresh, candidate_ref)
    (persisted_action,) = reopened.trinity_bundle.policy_spec.interventions
    assert persisted_action.params["exemptions"] == ["students"]
    assert not compiled.ok
    assert compiled.exec_plan_ref is None
    link_ref = next(item.ref for item in compiled.derived_refs if item.role == "link_report")
    report = validate_core_model_json_artifact(LinkReport, fresh, link_ref)
    assert any(
        issue.code is LinkIssueCode.UNKNOWN_PARAM
        and issue.ids.get("intervention_id") == "households"
        for issue in report.issues
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("relation", ["one_of", "all_of"])
@pytest.mark.parametrize("from_review", [False, True])
async def test_closed_program_group_reopens_selects_and_executes_exact_members(
    tmp_path: Path, relation: str, from_review: bool
) -> None:
    """Separate choice and joint action at the caller, CAS and native boundaries."""
    from polisyos.scientist.agent.formalizer_composition import (
        ExactSourceSpan,
        formalize_candidate_group,
    )
    from polisyos.scientist.policy_design import (
        persist_program_group,
        read_program_options,
        select_program_for_analysis,
    )

    members = ("north", "south", "east")
    phrase = (" or " if relation == "one_of" else " and ").join(members)
    source = f"Evaluate support for {phrase}."
    start = source.index(phrase)
    span = ExactSourceSpan(start=start, end=start + len(phrase), text=phrase)
    draft = create_mock_draft(
        draft_id="regional_support",
        narrative=source,
        interventions=[
            {
                **_intervention(
                    "tax_subsidy",
                    member,
                    [],
                    target={"kind": "predicate", "field": "id", "operator": "==", "value": index},
                ),
                "description": f"Model a common subsidy for {member}.",
            }
            for index, member in enumerate(members)
        ],
    )
    basis = {
        "original_source": source,
        "draft": draft,
        "source_span": span,
        "relation": relation,
        "member_ids": members,
    }
    store = FileSystemCAS(tmp_path / "cas")
    if from_review:
        from polisyos.scientist.agent.formalizer_composition import formalize_draft_composition
        from polisyos.scientist.agent.protocols import DraftCompositionProposal
        from polisyos.scientist.policy_design import (
            bind_reviewed_program_group,
            persist_program_review,
            prepare_reviewed_program_for_analysis,
            read_program_review,
        )

        draft.composition_proposal = DraftCompositionProposal(
            status="candidate_relation", source_quote=phrase, member_ids=members, relation=relation
        )
        proposal = await formalize_draft_composition(source, draft, MockFormalizerAgent())
        assert proposal is not None
        review_ref = persist_program_review(
            store, original_source=source, draft=draft, group=proposal
        )
        cold = FileSystemCAS(store.root)
        review = read_program_review(cold, review_ref, original_source=source)
        assert review.status == "selection_required"
        assert review.group == proposal
        with pytest.raises(ValueError):
            read_program_review(cold, review_ref, original_source=source + " (changed)")
    else:
        proposal = await formalize_candidate_group(**basis, agent=MockFormalizerAgent())
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    inputs = prepare_trivial_input_bindings(
        store, registry.bundle_ref, n_agents=3, n_firms=1, agent_income=100
    )
    snapshot = load_input_bindings(store, inputs).data_snapshot_ref
    proposal = proposal.model_copy(
        update={
            "bundles": tuple(
                _bind_inputs(bundle, data_snapshot_ref=snapshot, registry_ref=registry.bundle_ref)
                for bundle in proposal.bundles
            )
        }
    )

    def bind_world(ref):
        if from_review:
            return bind_reviewed_program_group(
                cold,
                review_ref,
                original_source=source,
                data_snapshot_ref=ref,
                registry_bundle_ref=registry.bundle_ref,
            )
        return persist_program_group(
            store,
            proposal,
            original_source=source,
            draft=draft,
            data_snapshot_ref=ref,
            registry_bundle_ref=registry.bundle_ref,
        )

    with pytest.raises(ValueError, match="world_input_not_verified"):
        bind_world(snapshot.model_copy(update={"manifest_profile_sha256": None}))
    group_ref = bind_world(snapshot)
    if from_review:
        with pytest.raises(ValueError, match="review_basis_required"):
            persist_program_group(
                store,
                proposal,
                original_source=source,
                draft=draft,
                data_snapshot_ref=snapshot,
                registry_bundle_ref=registry.bundle_ref,
            )
        assert any(
            edge.artifact_id == review_ref.artifact_id
            and edge.manifest_profile_sha256 == review_ref.manifest_profile_sha256
            for edge in store.get_manifest(group_ref).inputs
        )
        # A concrete snapshot already selected at review cannot be reassigned.
        assigned_review = persist_program_review(
            store, original_source=source, draft=draft, group=proposal
        )
        different_inputs = prepare_trivial_input_bindings(
            store, registry.bundle_ref, n_agents=4, n_firms=1, agent_income=101
        )
        other = load_input_bindings(store, different_inputs).data_snapshot_ref
        assert other.artifact_id != snapshot.artifact_id
        with pytest.raises(ValueError, match="world_data_binding_conflict"):
            bind_reviewed_program_group(
                cold,
                assigned_review,
                original_source=source,
                data_snapshot_ref=other,
                registry_bundle_ref=registry.bundle_ref,
            )
    fresh = FileSystemCAS(tmp_path / "cas")
    options = read_program_options(fresh, group_ref, **basis)
    expected_groups = tuple((member,) for member in members) if relation == "one_of" else (members,)
    assert tuple(option.member_ids for option in options) == expected_groups
    assert len({option.candidate.candidate_hash() for option in options}) == len(expected_groups)
    for option in options:
        actions = option.candidate.trinity_bundle.policy_spec.interventions
        assert tuple(row.intervention_id for row in actions) == option.member_ids
        assert all(Decimal(str(row.params["rate"])) == Decimal("0.2") for row in actions)
    for partial in ((), members[:2], (members[1], members[1]), ("unlisted",)):
        with pytest.raises(ValueError, match="not_a_complete_option"):
            select_program_for_analysis(fresh, group_ref, **basis, selected_members=partial)
    with pytest.raises(ValueError, match="declaration_mismatch"):
        read_program_options(fresh, group_ref, **{**basis, "member_ids": members[1:]})
    with pytest.raises(ValueError, match="declaration_mismatch"):
        read_program_options(
            fresh,
            group_ref,
            **{**basis, "relation": "all_of" if relation == "one_of" else "one_of"},
        )
    with pytest.raises(ValueError, match="selected_profile_required"):
        read_program_options(
            fresh, group_ref.model_copy(update={"manifest_profile_sha256": None}), **basis
        )

    # Select a non-first alternative. The group path cannot select a partial package.
    selected = ("south",) if relation == "one_of" else members
    if from_review:
        assert review.complete_options() == expected_groups
        for invalid in ((), members[:2], ("other",)):
            with pytest.raises(ValueError, match="not_a_complete_option"):
                prepare_reviewed_program_for_analysis(
                    fresh,
                    review_ref,
                    original_source=source,
                    selected_members=invalid,
                    data_snapshot_ref=snapshot,
                    registry_bundle_ref=registry.bundle_ref,
                )
        resumed = prepare_reviewed_program_for_analysis(
            fresh,
            review_ref,
            original_source=source,
            selected_members=selected,
            data_snapshot_ref=snapshot,
            registry_bundle_ref=registry.bundle_ref,
        )
        assert resumed.review_ref == review_ref and resumed.group_ref == group_ref
        assert resumed.authority_purpose == "candidate_comparison_only"
        candidate_ref = resumed.candidate_ref
    else:
        candidate_ref = select_program_for_analysis(
            fresh, group_ref, **basis, selected_members=selected
        )
    reader = FileSystemCAS(tmp_path / "cas")
    expected_edges = [
        input_ref_from_artifact_ref(group_ref, role="formalized_program_group"),
        input_ref_from_artifact_ref(snapshot, role="world_model_data_snapshot"),
        input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
    ]
    if from_review:
        expected_edges.append(input_ref_from_artifact_ref(review_ref, role="program_review_basis"))
    assert reader.get_manifest(candidate_ref).inputs == expected_edges
    candidate = load_policy_candidate_schema(reader, candidate_ref)
    assert candidate.metadata["authority_purpose"] == "candidate_comparison_only"
    assert candidate.metadata["member_ids"] == list(selected)
    trinity_ref = (
        resumed.trinity_ref
        if from_review
        else persist_policy_candidate_trinity_bundle(reader, candidate_ref)
    )
    compiled = compile_foundry(
        reader,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=registry.bundle_ref,
            compile_config=FoundryCompileConfig(
                jit=False, estimate_n_agents=3, estimate_time_steps=1
            ),
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
    execution = execute_foundry(
        reader,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            registry_bundle_ref=registry.bundle_ref,
            input_bindings_ref=inputs,
            return_selected_profile=True,
        ),
    )
    assert execution.ok and execution.simulation_result_ref is not None, execution.notes
    result = validate_core_model_json_artifact(
        SimulationResult, reader, execution.simulation_result_ref
    )
    assert result.state_snapshot_ref is not None
    final_state = load_state_snapshot(reader, snapshot_ref=result.state_snapshot_ref)
    assert final_state.agents.income.tolist() == pytest.approx(
        [120 if member in selected else 100 for member in members]
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["structured", "fixed_response"])
async def test_registered_tax_target_follows_status_at_equal_income(
    tmp_path: Path, path: str
) -> None:
    """Only the controlled employment flag changes between these two input states."""
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    content = load_registry_bundle_content(store, registry.bundle_ref)
    assert content.selector_field_registry is not None
    field = content.selector_field_registry.fields["employment_status"]
    assert field.state_path == "agents.is_employed"
    policy = await _formalize(
        path=path,
        kind="income_tax",
        intervention_id="tax_employed",
        notes=[],
        target={
            "kind": "predicate",
            "field": "employment_status",
            "operator": "==",
            "value": True,
        },
    )
    (action,) = policy.policy_spec.interventions
    assert action.target.field == "employment_status" and action.target.value is True
    income = jnp.asarray([100.0, 100.0])
    for flags, expected in (((True, False), [80.0, 100.0]), ((False, True), [100.0, 80.0])):
        initial = GlobalState.empty(n_agents=2, n_firms=1)
        state = initial.replace(
            agents=initial.agents.replace(
                active=jnp.asarray([True, True]),
                income=income,
                reported_income=income,
                is_employed=jnp.asarray(flags),
            )
        )
        inputs = _persist_pair_inputs(store, registry.bundle_ref, state)
        bindings = load_input_bindings(store, inputs)
        fresh, _, _, compiled = _compile_candidate(
            store=store,
            registry_ref=registry.bundle_ref,
            input_bindings_ref=inputs,
            data_snapshot_ref=bindings.data_snapshot_ref,
            bundle=policy,
            candidate_id=f"candidate_{path}_employment",
        )
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        executed = execute_foundry(
            fresh,
            ExecuteRequest(
                exec_plan_ref=compiled.exec_plan_ref,
                registry_bundle_ref=registry.bundle_ref,
                input_bindings_ref=inputs,
                return_selected_profile=True,
            ),
        )
        assert executed.ok and executed.simulation_result_ref is not None, executed.notes
        reader = FileSystemCAS(store.root)
        admitted = admit_execution_source(reader, executed.simulation_result_ref)
        assert admitted.basis is not None and admitted.basis.input_bindings_ref == inputs
        final = admitted.simulation_result.state_snapshot_ref
        assert final is not None
        result = load_state_snapshot(reader, snapshot_ref=final)
        assert result.agents.income.tolist() == expected
        assert result.agents.reported_income.tolist() == [100.0, 100.0]
        assert result.agents.is_employed.tolist() == list(flags)
        assert float(result.government_balance) == 20.0
