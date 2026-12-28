"""Prove an indexed mechanism can enter open grammar search on distinct worlds."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from polisyos.runtime.quality import candidate_mechanism_registry as candidate_registry
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_problem import CandidateLever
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
                    "candidate_lever_id": "labor_market_0",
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
        assert employment.actions[0].direct_change["selected_instrument"] == "labor market"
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

        problem, world, context, selections = candidate_registry._open_basis(
            case.store, request, case.trust
        )
        assert selections == {}
        ambiguous_problem = problem.model_copy(
            update={
                "candidate_lever_space": problem.candidate_lever_space.model_copy(
                    update={
                        "candidate_levers": [
                            *problem.candidate_lever_space.candidate_levers,
                            CandidateLever(
                                lever_id="labor_market_income_alt",
                                operator_kind="labor_market",
                                instrument="distinct employment instrument",
                                target_slot="agents.income",
                            ),
                        ]
                    }
                )
            }
        )
        mechanism_registry = candidate_registry.load_registry_bundle_content(
            case.store,
            candidate_registry.world_model_artifact_views(world).registry_bundle_ref,
        ).mechanism_registry
        with pytest.raises(ValueError, match="candidate_operator_or_world_slot_unresolved"):
            candidate_registry._classify(
                district_funding_policy(
                    "ambiguous_employment_pathway",
                    new_action.model_copy(
                        update={
                            "params": {
                                key: value
                                for key, value in new_action.params.items()
                                if key != "candidate_lever_id"
                            }
                        }
                    ),
                ),
                ambiguous_problem,
                world,
                mechanism_registry,
                "grammar",
                "authored",
                new_grammar,
            )
        original_instrument_action = new_action.model_copy(
            update={"params": {**new_action.params, "candidate_lever_id": "labor_market_0"}}
        )
        original_instrument = candidate_registry._classify(
            district_funding_policy("selected_employment_pathway", original_instrument_action),
            ambiguous_problem,
            world,
            mechanism_registry,
            "grammar",
            "authored",
            new_grammar,
        )
        selected_action = new_action.model_copy(
            update={
                "params": {**new_action.params, "candidate_lever_id": "labor_market_income_alt"}
            }
        )
        selected = candidate_registry._classify(
            district_funding_policy("selected_employment_pathway", selected_action),
            ambiguous_problem,
            world,
            mechanism_registry,
            "grammar",
            "authored",
            new_grammar,
        )
        assert selected.actions[0].target_slot == "agents.income"
        assert original_instrument.actions[0].direct_change["selected_instrument"] == "labor market"
        assert (
            selected.actions[0].direct_change["selected_instrument"]
            == "distinct employment instrument"
        )
        assert original_instrument.mechanism_key != selected.mechanism_key
        assert original_instrument.candidate_id != selected.candidate_id
        assert original_instrument.policy == selected.policy
        selected_params = selected.policy.interventions[0].params
        assert "candidate_lever_id" not in selected_params
        assert "target_world_slot" not in selected_params

        renamed_problem = ambiguous_problem.model_copy(
            update={
                "candidate_lever_space": ambiguous_problem.candidate_lever_space.model_copy(
                    update={
                        "candidate_levers": [
                            lever.model_copy(update={"lever_id": "renamed_labor_market_income_alt"})
                            if lever.lever_id == "labor_market_income_alt"
                            else lever
                            for lever in ambiguous_problem.candidate_lever_space.candidate_levers
                        ]
                    }
                )
            }
        )
        renamed_action = new_action.model_copy(
            update={
                "params": {
                    **new_action.params,
                    "candidate_lever_id": "renamed_labor_market_income_alt",
                }
            }
        )
        renamed = candidate_registry._classify(
            district_funding_policy("selected_employment_pathway", renamed_action),
            renamed_problem,
            world,
            mechanism_registry,
            "grammar",
            "authored",
            new_grammar,
        )
        assert renamed.mechanism_key == selected.mechanism_key
        assert renamed.candidate_id == selected.candidate_id
        assert renamed.policy == selected.policy

        if index == 0:
            legacy_receipt, projection = candidate_registry._assemble(
                case.store,
                request,
                problem,
                world,
                context,
                None,
                selections,
                rule_version=candidate_registry._LEGACY_RULE,
            )
            assert projection is None
            legacy_ref = case.store.put_json(
                legacy_receipt.model_dump(mode="json"),
                candidate_registry.artifacts.PutOptions(
                    kind=legacy_receipt.ARTIFACT_KIND,
                    media_type=legacy_receipt.ARTIFACT_MEDIA_TYPE,
                    schema=candidate_registry.artifacts.SchemaInfo(
                        name=legacy_receipt.ARTIFACT_SCHEMA_NAME,
                        version="1.1",
                    ),
                    producer=candidate_registry.artifacts.ProducerInfo(
                        component=candidate_registry.__name__,
                        version=candidate_registry._LEGACY_RULE,
                    ),
                    inputs=candidate_registry._input_refs(
                        request, legacy_receipt.provider.source_ref
                    ),
                ),
                canon_spec=candidate_registry.canon.CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            legacy_readback = read_candidate_mechanism_registry(
                case.store, legacy_ref, trust=case.trust
            )
            assert legacy_readback.rule_version == candidate_registry._LEGACY_RULE
            assert case.store.get_manifest(legacy_ref).artifact_schema.version == "1.1"
            legacy_employment = next(
                row
                for row in legacy_readback.candidates
                if row.policy.policy_id == "indexed_employment_pathway"
            )
            assert "selected_instrument" not in legacy_employment.actions[0].direct_change

    assert len(execution_keys) == 2

    from polisyos.runtime.quality.temporal_policy_baseline import (
        execute_temporal_policy_baseline,
        read_temporal_policy_baseline,
    )
    from polisyos.runtime.quality.world_model_record import (
        load_world_model_record,
        persist_world_model_record,
        world_model_record_content_hash_from_fields,
    )

    # Keep the selected frame, authored grammar, operator and lever fixed. The
    # third world removes only the owner-issued binding for that lever's slot.
    baseline = read_temporal_policy_baseline(
        case.store, case.request.baseline_ref, trust=case.trust
    )
    world = load_world_model_record(case.store, baseline.request.world_ref)
    assert world.slot_binding("agents.income") is not None
    world_payload = world.model_dump(mode="json")
    world_payload["policy_slot_map"] = [
        binding
        for binding in world_payload["policy_slot_map"]
        if binding["slot_id"] != "agents.income"
    ]
    assert world_payload["policy_slot_map"]
    missing_slot_hash = world_model_record_content_hash_from_fields(world_payload)
    world_payload["content_hash"] = missing_slot_hash
    world_payload["world_model_record_id"] = (
        "world_model_record_" + missing_slot_hash.removeprefix("sha256:")[:16]
    )
    missing_slot_world = type(world).model_validate(world_payload)
    assert missing_slot_world.slot_binding("agents.income") is None
    assert missing_slot_world.content_hash != world.content_hash
    missing_slot_world_ref = persist_world_model_record(
        case.store, missing_slot_world, return_selected_profile=True
    )
    # The baseline itself requires compatible funding and income units.
    # It must refuse this world before any downstream simulation or model call.
    with pytest.raises(ValueError, match="temporal_policy_funding_slot_unit_unestablished"):
        execute_temporal_policy_baseline(
            case.store,
            baseline.request.model_copy(update={"world_ref": missing_slot_world_ref}),
            trust=case.trust,
        )

    # Check the registry's own discriminator independently, using precisely
    # the same authored action and the third world's reopened bytes.
    with pytest.raises(ValueError, match="candidate_operator_or_world_slot_unresolved"):
        candidate_registry._classify(
            district_funding_policy("indexed_employment_pathway", new_action),
            problem,
            load_world_model_record(case.store, missing_slot_world_ref),
            mechanism_registry,
            "grammar",
            "authored",
            new_grammar,
        )

    recovered_ref = asyncio.run(
        execute_candidate_mechanism_registry(case.store, request, trust=case.trust)
    )
    recovered = read_candidate_mechanism_registry(case.store, recovered_ref, trust=case.trust)
    assert recovered.candidate_set_digest == readback.candidate_set_digest
    assert recovered.execution_key == readback.execution_key
    [recovered_candidate] = [
        row for row in recovered.candidates if row.policy.policy_id == "indexed_employment_pathway"
    ]
    assert recovered_candidate.actions[0].operator == "labor_market"
    assert recovered_candidate.actions[0].target_slot == "agents.income"
