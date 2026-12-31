"""Trace omitted deviations with the finite verifier and strategic solver.

SCMs and payoff assumptions are synthetic inputs. The two component calls
recompute model consistency and strategic results in memory. The reference
values identify synthetic input bytes and carry no selected CAS profile.
Workflow persistence, governance, and publication are outside the probe.
"""

from __future__ import annotations

import hashlib
import json
from itertools import product

from polisyos.foundry.methods.catalog.causal.strategic import (
    StrategicSolveResult,
    solve_strategic_response,
)
from polisyos.ir.analytics.abstraction import (
    AbstractionPreservationType,
    FiniteStateAbstractionMap,
    VariableStateAbstraction,
    verify_finite_state_exact_abstraction,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.strategic import (
    FiniteStrategicPayoffTable,
    StrategicEquilibriumConcept,
    StrategicFallbackMode,
    StrategicSCM,
    encode_action_profile,
)
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    StructuralCausalModelSpec,
)
from polisyos.ir.artifacts import ArtifactID
from polisyos.ir.kernel.base import ComputeBudget
from polisyos.ir.registry.refs import (
    ArtifactRefModel,
    CausalGraphModelRef,
    FiniteStateAbstractionMapRef,
    StrategicPayoffTableRef,
)

AGENTS = ("site_a", "site_b")
ACTIONS = ("L", "H")


def _content_id(payload: object) -> ArtifactID:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return ArtifactID.from_sha256_hex(hashlib.sha256(data).hexdigest())


def _scm(suffix: str) -> StructuralCausalModelSpec:
    action = f"action{suffix}"
    outcome = f"outcome{suffix}"
    return StructuralCausalModelSpec(
        graph=CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=[action, outcome],
            edges=[CausalEdge(src=action, dst=outcome)],
        ),
        mechanisms=[
            NodeMechanism(
                variable=action,
                family=MechanismFamily.EMPIRICAL,
                source=MechanismSource.DEFAULT,
                family_params={"state_space": list(ACTIONS), "distribution": {"L": 0.5, "H": 0.5}},
            ),
            NodeMechanism(
                variable=outcome,
                parents=[action],
                family=MechanismFamily.EMPIRICAL,
                source=MechanismSource.DEFAULT,
                family_params={
                    "state_space": ["0", "1"],
                    "conditional_distribution": [
                        {"when": {action: "L"}, "distribution": {"0": 1.0, "1": 0.0}},
                        {"when": {action: "H"}, "distribution": {"0": 0.0, "1": 1.0}},
                    ],
                },
            ),
        ],
    )


def _payoff_tables(site_a_actions: tuple[str, ...]) -> dict[str, FiniteStrategicPayoffTable]:
    action_spaces = {"site_a": site_a_actions, "site_b": ACTIONS}
    profiles = [
        dict(zip(AGENTS, actions, strict=True)) for actions in product(site_a_actions, ACTIONS)
    ]
    return {
        agent: FiniteStrategicPayoffTable(
            agent=agent,
            strategic_agents=AGENTS,
            action_spaces=action_spaces,
            payoffs={
                encode_action_profile(profile, agent_order=AGENTS): float(profile[agent] == "H")
                for profile in profiles
            },
        )
        for agent in AGENTS
    }


def _deviation_gain(table: FiniteStrategicPayoffTable, profile: dict[str, str]) -> float:
    current_payoff = table.payoffs[encode_action_profile(profile, agent_order=AGENTS)]
    best_payoff = max(
        table.payoffs[encode_action_profile({**profile, table.agent: action}, agent_order=AGENTS)]
        for action in table.action_spaces[table.agent]
    )
    return best_payoff - current_payoff


def _observe(
    result: StrategicSolveResult, full_tables: dict[str, FiniteStrategicPayoffTable]
) -> dict[str, object]:
    profile = result.selected_equilibrium
    return {
        "mode": result.fallback_mode.value,
        "profile": profile,
        "blocked_reason": result.blocked_reason,
        "claimed_transfer_scope": result.closure_summary.get("abstraction_transfer_scope"),
        "mean_payoff": result.performative_shift,
        "warnings": result.warnings,
        "full_game_deviation_gain": (
            None
            if profile is None
            else {agent: _deviation_gain(full_tables[agent], profile) for agent in AGENTS}
        ),
    }


def main() -> None:
    """Report the solver result and independently enumerate its full-game deviations."""
    micro_scm = _scm("_micro")
    macro_scm = _scm("_macro")
    variable_map = FiniteStateAbstractionMap(
        variable_maps=(
            VariableStateAbstraction(
                micro_variable="action_micro",
                macro_variable="action_macro",
                state_map={"L": "L", "H": "H"},
            ),
            VariableStateAbstraction(
                micro_variable="outcome_micro",
                macro_variable="outcome_macro",
                state_map={"0": "0", "1": "1"},
            ),
        )
    )
    micro_ref = CausalGraphModelRef(
        artifact_id=_content_id(micro_scm.graph.model_dump(mode="json"))
    )
    certificate = verify_finite_state_exact_abstraction(
        micro_scm,
        macro_scm,
        variable_map,
        micro_graph_ref=micro_ref,
        macro_graph_ref=CausalGraphModelRef(
            artifact_id=_content_id(macro_scm.graph.model_dump(mode="json"))
        ),
        abstraction_map_ref=FiniteStateAbstractionMapRef(
            artifact_id=_content_id(variable_map.model_dump(mode="json"))
        ),
    )

    full_tables = _payoff_tables(ACTIONS)
    limited = StrategicSCM(
        base_graph_ref=micro_ref,
        strategic_agents=AGENTS,
        utility_refs={
            agent: StrategicPayoffTableRef(
                artifact_id=_content_id(table.model_dump(mode="json"))
            )
            for agent, table in full_tables.items()
        },
        policy_rule_ref=ArtifactRefModel(
            artifact_id=_content_id({"scope": "synthetic_two_site_action_choice"}),
            kind="probe.synthetic_policy_rule",
            media_type="application/json",
        ),
        equilibrium_concept=StrategicEquilibriumConcept.BEST_RESPONSE_FIXED_POINT,
        compute_budget=ComputeBudget(max_llm_calls=0, max_sim_runs=2),
    )
    full_budget = limited.model_copy(
        update={"compute_budget": ComputeBudget(max_llm_calls=0, max_sim_runs=4)}
    )
    full = solve_strategic_response(full_budget, full_tables)
    adverse_tables = _payoff_tables(("L",))
    missing_certificate = solve_strategic_response(
        limited, full_tables, macro_payoff_tables=adverse_tables
    )
    adverse = solve_strategic_response(
        limited, full_tables, abstraction_certificate=certificate, macro_payoff_tables=adverse_tables
    )
    harmless = solve_strategic_response(
        limited,
        full_tables,
        abstraction_certificate=certificate,
        macro_payoff_tables=_payoff_tables(("H",)),
    )

    full_observation = _observe(full, full_tables)
    adverse_observation = _observe(adverse, full_tables)
    harmless_observation = _observe(harmless, full_tables)
    controls_match = (
        certificate.preservation_type is AbstractionPreservationType.EXACT
        and full.fallback_mode is StrategicFallbackMode.EXACT_EQUILIBRIUM
        and full.selected_equilibrium == {"site_a": "H", "site_b": "H"}
        and missing_certificate.fallback_mode is StrategicFallbackMode.BLOCKED
        and missing_certificate.blocked_reason == "macro_abstracted_requires_exact_abstraction_certificate"
        and harmless.fallback_mode is StrategicFallbackMode.MACRO_ABSTRACTED
        and harmless.selected_equilibrium == full.selected_equilibrium
        and harmless_observation["full_game_deviation_gain"] == {"site_a": 0.0, "site_b": 0.0}
    )
    witness = (
        controls_match
        and adverse.fallback_mode is StrategicFallbackMode.MACRO_ABSTRACTED
        and adverse_observation["claimed_transfer_scope"] == "equilibrium"
        and adverse_observation["full_game_deviation_gain"] == {"site_a": 1.0, "site_b": 0.0}
    )
    print(
        json.dumps(
            {
                "scope": "in-process finite certificate and strategic solver on a synthetic fixture",
                "evidence_basis": {
                    "mechanisms_and_payoff_tables": "synthetic supplied inputs",
                    "certificate_and_solver_results": "recomputed for this fixture",
                    "full_game_deviation_gain": "recomputed from the supplied full payoff tables",
                    "workflow_and_publication_effect": "not_established",
                },
                "certificate": certificate.model_dump(mode="json"),
                "full_budget_reference": full_observation,
                "missing_certificate_control": _observe(missing_certificate, full_tables),
                "omitted_profitable_action": adverse_observation,
                "omitted_dominated_action_control": harmless_observation,
                "controls_match": controls_match,
                "omitted_deviation_witness": witness,
            },
            indent=2,
        )
    )
    if not controls_match:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
