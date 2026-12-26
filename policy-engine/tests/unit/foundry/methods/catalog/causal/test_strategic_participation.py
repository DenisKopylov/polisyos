"""Candidate-only participation scenarios through the selected finite-game owner."""

from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    InputRef,
    PutOptions,
    ensure_ir_artifact_store,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal.strategic import (
    persist_strategic_solve_artifacts,
    solve_strategic_response,
)
from polisyos.ir.analytics.strategic import (
    FiniteStrategicPayoffTable,
    StrategicEquilibriumConcept,
    StrategicFallbackMode,
    StrategicSCM,
    encode_action_profile,
    load_equilibrium_selection_summary,
    load_post_adaptation_policy_value_summary,
    load_strategic_closure_summary,
    load_strategic_payoff_table,
    load_strategic_response_bundle,
    load_strategic_scm,
    persist_strategic_payoff_table,
    persist_strategic_scm,
)
from polisyos.ir.registry.refs import ArtifactRefModel, StrategicPayoffTableRef
from polisyos.scientist.orchestration.kernel.budgets import ComputeBudget

_PARTICIPANTS = ("resident_1", "resident_2", "resident_3", "resident_4", "resident_5")
_THRESHOLDS = dict(zip(_PARTICIPANTS, (1.0, 2.0, 4.0, 5.0, 6.0), strict=True))
_AGENTS = _PARTICIPANTS
_ACTIONS = dict.fromkeys(_PARTICIPANTS, ("accept", "decline"))


def _scenario_artifact(
    store: FileSystemCAS, *, kind: str, payload: dict[str, object]
) -> ArtifactRefModel:
    """Persist one explicitly test-only scenario input and retain its selected view."""
    ref = store.put_json(
        payload,
        PutOptions(kind=kind, media_type="application/json"),
        return_selected_profile=True,
    )
    return ArtifactRefModel.from_selected_write(ref.model_dump(mode="json"))


def _read_scenario_artifact(store: FileSystemCAS, ref: ArtifactRefModel) -> dict[str, object]:
    core_ref = ArtifactRef.model_validate(ref.model_dump(mode="python"))
    value = json.loads(store.get_bytes(core_ref))
    assert isinstance(value, dict)
    return value


def _payoff_tables(incentive: float) -> dict[str, FiniteStrategicPayoffTable]:
    """Make one declared finite scenario with heterogeneous private thresholds."""
    scenario = {
        "scenario_kind": "hypothetical_candidate_participation",
        "offer_scope": _PARTICIPANTS,
        "incentive_units": incentive,
        "participation_thresholds": _THRESHOLDS,
        "external_consent_observation": "not_established",
        "publication_authority": False,
    }
    payoffs = {agent: {} for agent in _AGENTS}
    for actions in itertools.product(*(_ACTIONS[agent] for agent in _AGENTS)):
        profile = dict(zip(_AGENTS, actions, strict=True))
        key = encode_action_profile(profile, agent_order=_AGENTS)
        for participant in _PARTICIPANTS:
            if profile[participant] == "decline":
                payoffs[participant][key] = 0.0
            else:
                payoffs[participant][key] = incentive - _THRESHOLDS[participant]

    return {
        agent: FiniteStrategicPayoffTable(
            agent=agent,
            strategic_agents=_AGENTS,
            action_spaces=_ACTIONS,
            payoffs=payoffs[agent],
            metadata=scenario,
        )
        for agent in _AGENTS
    }


def _scenario_contract(
    incentive: float,
    payoff_refs: dict[str, StrategicPayoffTableRef],
    *,
    graph_ref: ArtifactRefModel,
    rule_ref: ArtifactRefModel,
) -> StrategicSCM:
    return StrategicSCM(
        base_graph_ref=graph_ref,
        strategic_agents=_AGENTS,
        utility_refs=payoff_refs,
        policy_rule_ref=rule_ref,
        equilibrium_concept=StrategicEquilibriumConcept.BEST_RESPONSE_FIXED_POINT,
        compute_budget=ComputeBudget(
            max_llm_calls=0.0,
            max_sim_runs=64.0,
            max_wall_time_s=30.0,
        ),
        metadata={
            "scenario_kind": "hypothetical_candidate_participation",
            "incentive_units": incentive,
            "participant_count": len(_PARTICIPANTS),
            "external_consent_observation": "not_established",
            "authority_purpose": "candidate_scenario_only",
            "publication_authority": False,
        },
    )


def _lineage_input(ref: ArtifactRefModel, role: str) -> InputRef:
    return InputRef(
        artifact_id=ref.artifact_id,
        role=role,
        manifest_profile_sha256=ref.manifest_profile_sha256,
    )


@pytest.mark.integration
def test_finite_candidate_participation_changes_with_incentive_and_survives_fresh_read(
    tmp_path: Path,
) -> None:
    """Persist a hypothetical 2/5 response and a changed-incentive counterfactual."""
    root = tmp_path / "candidate-participation"
    store = FileSystemCAS(root)
    ir_store = ensure_ir_artifact_store(store)
    graph_ref = _scenario_artifact(
        store,
        kind="test.hypothetical_participation_graph",
        payload={
            "scenario_kind": "hypothetical_candidate_participation",
            "nodes": ["offered_incentive", "participant_acceptance", "candidate_service_units"],
            "edges": [
                ["offered_incentive", "participant_acceptance"],
                ["participant_acceptance", "candidate_service_units"],
            ],
            "external_causal_validation": "not_established",
        },
    )

    outputs: dict[float, tuple[dict[str, str], float, float]] = {}
    rule_refs: dict[float, ArtifactRefModel] = {}
    for incentive, expected_acceptances in ((3.0, 2), (5.5, 4)):
        rule_ref = _scenario_artifact(
            store,
            kind="test.hypothetical_participation_rule",
            payload={
                "scenario_kind": "hypothetical_candidate_participation",
                "incentive_cents": round(incentive * 100),
                "offer_to": list(_PARTICIPANTS),
                "acceptance_thresholds_cents": {
                    agent: round(threshold * 100) for agent, threshold in _THRESHOLDS.items()
                },
                "decision_rule": "accept when incentive exceeds the declared threshold",
                "external_consent_observation": "not_established",
            },
        )
        rule_refs[incentive] = rule_ref
        tables = _payoff_tables(incentive)
        payoff_refs = {
            agent: persist_strategic_payoff_table(ir_store, table)
            for agent, table in tables.items()
        }
        contract = _scenario_contract(
            incentive, payoff_refs, graph_ref=graph_ref, rule_ref=rule_ref
        )
        contract_ref = persist_strategic_scm(
            ir_store,
            contract,
            inputs=[
                _lineage_input(graph_ref, "candidate_scenario_graph"),
                _lineage_input(rule_ref, "candidate_scenario_rule"),
                *[_lineage_input(ref, f"payoff:{agent}") for agent, ref in payoff_refs.items()],
            ],
        )

        # Resolve all typed inputs through a separately opened read-only owner
        # before executing the exact finite-game solver.
        reader = ensure_ir_artifact_store(FileSystemCAS.open_existing_read_only(root))
        selected_contract = load_strategic_scm(reader, contract_ref)
        fresh_core = FileSystemCAS.open_existing_read_only(root)
        assert _read_scenario_artifact(fresh_core, graph_ref)["external_causal_validation"] == (
            "not_established"
        )
        selected_rule = _read_scenario_artifact(fresh_core, rule_ref)
        assert selected_rule["incentive_cents"] == round(incentive * 100)
        assert selected_contract.policy_rule_ref == rule_ref
        assert selected_contract.base_graph_ref == graph_ref
        selected_tables = {
            agent: load_strategic_payoff_table(reader, ref) for agent, ref in payoff_refs.items()
        }
        result = solve_strategic_response(
            selected_contract,
            selected_tables,
            baseline_policy_value=0.0,
        )
        assert result.fallback_mode is StrategicFallbackMode.EXACT_EQUILIBRIUM
        assert result.selected_equilibrium is not None
        assert len(result.equilibrium_profiles) == 1
        selected = result.selected_equilibrium
        accepted = tuple(agent for agent in _PARTICIPANTS if selected[agent] == "accept")
        assert len(accepted) == expected_acceptances
        # Independent reference for an automatic program and a voluntary one.
        automatic = sum(incentive - t for t in _THRESHOLDS.values()) / len(_PARTICIPANTS)
        voluntary = sum(max(0.0, incentive - t) for t in _THRESHOLDS.values()) / len(_PARTICIPANTS)
        assert result.post_adaptation_policy_value == pytest.approx(voluntary)
        assert voluntary > automatic
        incomplete = dict(selected_tables)
        del incomplete["resident_3"]
        with pytest.raises(
            ValueError, match="Missing payoff table for strategic agent 'resident_3'"
        ):
            solve_strategic_response(selected_contract, incomplete, baseline_policy_value=0.0)
        assert len(accepted) / len(_PARTICIPANTS) == pytest.approx(
            expected_acceptances / len(_PARTICIPANTS)
        )

        audit = {
            "scenario_kind": "hypothetical_candidate_participation",
            "offered_incentive_units": incentive,
            "offered_to": list(_PARTICIPANTS),
            "modeled_acceptance_thresholds": _THRESHOLDS,
            "candidate_predicted_acceptance_count": len(accepted),
            "candidate_predicted_coverage_fraction": len(accepted) / len(_PARTICIPANTS),
            "candidate_downstream_service_units": len(accepted),
            "external_consent_observation": "not_established",
            "authority_purpose": "candidate_scenario_only",
            "publication_authority": False,
        }
        component_ref = _scenario_artifact(
            store,
            kind="test.hypothetical_participation_component",
            payload={
                "scenario_kind": "hypothetical_candidate_participation",
                "policy_rule_ref": rule_ref.model_dump(mode="json"),
                "candidate_predicted_service_units": len(accepted),
                "offered_population_count": len(_PARTICIPANTS),
                "external_effect_validation": "not_established",
            },
        )
        bundle, bundle_ref = persist_strategic_solve_artifacts(
            ir_store,
            causal_component_ref=component_ref,
            result=result,
            equilibrium_concept=selected_contract.equilibrium_concept,
            equilibrium_descriptor=selected_contract.equilibrium_descriptor,
            baseline_policy_value=0.0,
            inputs=[
                _lineage_input(contract_ref, "strategic_contract"),
                _lineage_input(graph_ref, "candidate_scenario_graph"),
                _lineage_input(rule_ref, "candidate_scenario_rule"),
                _lineage_input(component_ref, "candidate_scenario_component"),
                *[_lineage_input(ref, f"payoff:{agent}") for agent, ref in payoff_refs.items()],
            ],
            metadata=audit,
        )

        # Reopen the bundle and the deciding child records from the cold CAS.
        fresh_reader = ensure_ir_artifact_store(FileSystemCAS.open_existing_read_only(root))
        fresh_bundle = load_strategic_response_bundle(fresh_reader, bundle_ref)
        fresh_core = FileSystemCAS.open_existing_read_only(root)
        core_bundle_ref = ArtifactRef.model_validate(bundle_ref.model_dump(mode="python"))
        assert {item.role for item in fresh_core.get_manifest(core_bundle_ref).inputs} == {
            "strategic_contract",
            "candidate_scenario_graph",
            "candidate_scenario_rule",
            "candidate_scenario_component",
            *[f"payoff:{agent}" for agent in _PARTICIPANTS],
        }
        assert fresh_bundle.selected_equilibrium_ref is not None
        selected_summary = load_equilibrium_selection_summary(
            fresh_reader, fresh_bundle.selected_equilibrium_ref
        )
        closure = load_strategic_closure_summary(fresh_reader, fresh_bundle.strategic_closure_ref)
        value = load_post_adaptation_policy_value_summary(
            fresh_reader, fresh_bundle.post_adaptation_policy_value_ref
        )
        assert selected_summary.selected_equilibrium == selected
        assert closure.fallback_mode is StrategicFallbackMode.EXACT_EQUILIBRIUM
        assert {key: fresh_bundle.metadata[key] for key in audit} == audit
        assert value.point_value == pytest.approx(result.post_adaptation_policy_value)
        component = _read_scenario_artifact(
            FileSystemCAS.open_existing_read_only(root), component_ref
        )
        assert component["policy_rule_ref"] == rule_ref.model_dump(mode="json")
        assert component["candidate_predicted_service_units"] == len(accepted)
        outputs[incentive] = (
            selected_summary.selected_equilibrium,
            value.point_value,
            len(accepted),
        )

    low_profile, low_value, low_count = outputs[3.0]
    high_profile, high_value, high_count = outputs[5.5]
    assert low_count == 2 and high_count == 4
    assert low_profile != high_profile
    assert high_value > low_value
    assert rule_refs[3.0] != rule_refs[5.5]
    assert low_profile["resident_3"] == "decline"
    assert high_profile["resident_3"] == "accept"
    assert all(
        profile[agent] == ("accept" if agent in _PARTICIPANTS[:count] else "decline")
        for profile, count in ((low_profile, 2), (high_profile, 4))
        for agent in _PARTICIPANTS
    )
