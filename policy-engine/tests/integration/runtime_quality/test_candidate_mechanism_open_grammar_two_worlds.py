"""Prove an indexed mechanism can enter open grammar search on distinct worlds."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from tests._helpers.candidate_mechanism_registry import (
    build_candidate_mechanism_case,
    district_funding_action,
    district_funding_policy,
)


@pytest.mark.integration
def test_new_indexed_mechanism_compiles_and_reads_back_on_two_worlds(
    tmp_path: Path,
) -> None:
    """A new indexed lever remains grounded, and removal/incompatibility are visible."""
    execution_keys: set[str] = set()
    for index, income in enumerate((2.0, 4.0)):
        case_root = tmp_path / f"world-{index}"
        case = build_candidate_mechanism_case(
            case_root,
            incomes=(income,),
            operator_kinds=("tax_subsidy", "income_tax", "labor_market"),
        )
        new_action = district_funding_action(
            "indexed_employment_pathway",
            operator="labor_market",
        ).model_copy(
            update={
                "params": {
                    "employment_threshold": "0.4",
                    "target_world_slot": "agents.income",
                }
            }
        )
        new_grammar = case.persist_grammar(
            district_funding_policy("indexed_employment_pathway", new_action)
        )
        request = case.request.model_copy(
            update={"grammar_refs": (*case.request.grammar_refs, new_grammar)}
        )
        registry_ref = asyncio.run(
            execute_candidate_mechanism_registry(case.store, request, trust=case.trust)
        )
        readback = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
        employment = next(
            row
            for row in readback.candidates
            if row.policy.policy_id == "indexed_employment_pathway"
        )
        assert employment.actions[0].operator == "labor_market"
        assert employment.actions[0].target_slot == "agents.income"
        assert "agents.is_employed" in employment.actions[0].writes_slots
        assert new_grammar in employment.source_refs
        assert readback.candidate_set_digest.startswith("sha256:")
        execution_keys.add(readback.execution_key)

        removed = asyncio.run(
            execute_candidate_mechanism_registry(case.store, case.request, trust=case.trust)
        )
        removed_readback = read_candidate_mechanism_registry(case.store, removed, trust=case.trust)
        assert not any(
            action.operator == "labor_market"
            for candidate in removed_readback.candidates
            for action in candidate.actions
        )

        incompatible = new_action.model_copy(
            update={"params": {**new_action.params, "target_world_slot": "agents.not_indexed"}}
        )
        incompatible_ref = case.persist_grammar(
            district_funding_policy("incompatible_employment_pathway", incompatible)
        )
        incompatible_result = asyncio.run(
            execute_candidate_mechanism_registry(
                case.store,
                case.request.model_copy(update={"grammar_refs": (incompatible_ref,)}),
                trust=case.trust,
            )
        )
        incompatible_readback = read_candidate_mechanism_registry(
            case.store, incompatible_result, trust=case.trust
        )
        assert not any(
            candidate.policy.policy_id == "incompatible_employment_pathway"
            for candidate in incompatible_readback.candidates
        )
        assert any(
            row.policy_id == "incompatible_employment_pathway"
            and row.reason_code == "candidate_operator_or_world_slot_unresolved"
            for row in incompatible_readback.excluded
        )

    assert len(execution_keys) == 2
