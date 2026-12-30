"""Action diversity must survive replay without counting renamed copies."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.common.serialization import extract_llm_json_object
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality import design_generation as dg
from tests._helpers.controlled_candidate_profile import _replace_controlled_formalizer_payload
from tests.unit.runtime.quality import test_design_generation as examples
from tools.quality.validation import check_layer3_gy_design_generation_contract as contract


def _proposal_copies(indices: tuple[int, int, int]) -> dict[str, Any]:
    """Use the same action bytes at every stage except for per-occurrence labels."""
    parent = examples._recordings()[0]
    recording = examples._scenario_input(parent)
    for row in recording["responses"]:
        if row["role"] not in {"draft", "drafter_consolidation", "formalizer"}:
            continue
        payload = extract_llm_json_object(row["raw_response"])
        program = payload.get("policy_spec", payload)
        original = program["interventions"]
        actions = []
        for index, source in enumerate(indices):
            action = copy.deepcopy(original[source])
            action["intervention_id"] = f"option_{index}"
            if "id" in action:
                action["id"] = action["intervention_id"]
            actions.append(action)
        program["interventions"] = actions
        if "policy_spec" in payload:
            program["parameters"] = []
        _replace_controlled_formalizer_payload(row, payload)
    recording["response"] = copy.deepcopy(recording["responses"][0])
    recording["derived_from_recording_id"] = parent["recording_id"]
    recording["derived_from_content_hash"] = parent["recording_content_hash"]
    recording["recording_id"] = recording["fixture_id"] = (
        "copies_" + gy_content_hash(recording["responses"])[7:27]
    )
    recording["recording_content_hash"] = gy_content_hash(
        {k: v for k, v in recording.items() if k != "recording_content_hash"}
    )
    contract._validate_recording_fixture(recording)
    return recording


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    indices: tuple[int, int, int],
    floor: int,
) -> dg.DesignGenerationOrganRun:
    from polisyos.runtime.quality.credal_reference import replace_reference_edge

    def source(root: Path, *, world_model_record: object | None = None) -> dg.CredalReference:
        # Issue a canonical epoch for this unit graph before generating any
        # dispositions. An ad hoc test hash cannot survive custody readback.
        reference = examples._unit_credal_reference_for_candidate_generation(
            root, world_model_record=world_model_record
        )
        return replace_reference_edge(reference, next(iter(reference.essential_edges.values())))

    monkeypatch.setattr(dg, "build_credal_reference", source)
    recording = _proposal_copies(indices)
    return await dg.generate_design_candidate_bundle_under_a(
        contract._design_problem(recording),
        model_id=recording["model_id"],
        llm_client=examples._scenario_replay_client(recording),
        repo_root=examples.REPO_ROOT,
        world_model_record_ref=examples._WORLD_MODEL_RECORD_REF,
        min_diverse_candidates=floor,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("indices", "distinct"), [((0, 0, 0), 1), ((0, 0, 1), 2), ((0, 1, 2), 3)])
async def test_measure_actual_actions_before_claiming_a_diverse_generation(
    monkeypatch: pytest.MonkeyPatch, indices: tuple[int, int, int], distinct: int
) -> None:
    run = await _run(monkeypatch, indices, 3)
    assert run.trinity_bundle is not None
    actions = run.trinity_bundle.policy_spec.interventions
    assert len({row.intervention_id for row in actions}) == 3
    assert len({row.kind for row in actions}) == distinct
    result = run.result
    assert result.diversity_report.candidate_count == 3
    assert result.diversity_report.unique_diversity_key_count == distinct
    assert result.diversity_report.diverse_enough is (distinct == 3)
    assert result.candidates == ()
    measured = contract._candidate_set(result)
    if distinct < 3:
        # A refused generation retains counts but no admitted source rows.
        assert measured == [] and result.grounding_dispositions == ()
    else:
        assert len(measured) == distinct
        assert {entry["operator"] for entry in measured} == {action.kind for action in actions}
    reversed_rows = result.model_copy(
        update={"grounding_dispositions": tuple(reversed(result.grounding_dispositions))}
    )
    assert contract._candidate_set(reversed_rows) == measured
    if distinct < 3:
        assert result.status == "generation_unavailable"
        assert result.degraded_artifacts[0].organ == "diversity"
    else:
        assert result.status == "generated"
        assert len(result.grounding_dispositions) == 3


@pytest.mark.asyncio
async def test_live_coverage_rechecks_the_bound_actions_and_refuses_a_missing_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run(monkeypatch, (0, 0, 0), 1)
    assert run.result.status == "generated"
    payload = run.result.model_dump(mode="json")
    restored = dg.GenerationUnderAResult.model_validate_json(run.result.model_dump_json())
    assert contract._recording_set_coverage([restored])["unique_diversity_key_count"] == 1
    assert restored.candidates == ()
    assert len(contract._candidate_set(restored)) == 1
    payload["diversity_report"]["unique_diversity_key_count"] = 3
    with pytest.raises(ValidationError, match="diversity"):
        dg.GenerationUnderAResult.model_validate(payload)
    assert (
        contract._recording_set_coverage_from_payloads([payload])["unique_diversity_key_count"] == 1
    )

    payload = run.result.model_dump(mode="json")
    for mutation in ("remove", "alter"):
        damaged = copy.deepcopy(payload)
        first = damaged["grounding_dispositions"][0]
        if mutation == "remove":
            del first["source_intervention"]
        else:
            first["source_intervention"]["kind"] = "unrelated_action"
        with pytest.raises(ValidationError, match=r"diversity|source_intervention"):
            dg.GenerationUnderAResult.model_validate(damaged)
        measured = contract._recording_set_coverage_from_payloads([damaged])
        assert measured["coverage_status"] != "covered"
        assert measured["unique_diversity_key_count"] == 0


@pytest.mark.asyncio
async def test_persist_unbound_sources_and_reject_reordered_bundle_before_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository

    indices = (0, 0, 1)
    run = await _run(monkeypatch, indices, 1)
    problem = contract._design_problem(_proposal_copies(indices))
    assert run.trinity_bundle is not None and not run.result.candidates
    store = GenerationSourceRepository(FileSystemCAS(tmp_path / "cas"))
    run_id = "generation_cycle_" + run.result.design_problem_ref[7:23]
    ref = store.persist(
        run_id=run_id, cycle_index=0, problem=problem, organ=run, execution_scope="contract_testing"
    )
    retained = store.load(ref, run_id=run_id)
    assert retained.generation_result.diversity_report.unique_diversity_key_count == 2
    assert (
        contract._recording_set_coverage([retained.generation_result])["unique_diversity_key_count"]
        == 2
    )
    assert retained.generation_result.candidates == ()
    damaged = run.trinity_bundle.model_copy(deep=True)
    damaged.policy_spec.interventions.reverse()
    with pytest.raises(ValueError, match="generation_source_diversity_action_mismatch"):
        store.persist(
            run_id=run_id,
            cycle_index=1,
            problem=problem,
            organ=replace(run, trinity_bundle=damaged),
            execution_scope="contract_testing",
        )
    assert store.load(ref, run_id=run_id).generation_result == retained.generation_result


def test_intervention_comparison_separates_intervals_targets_and_terms() -> None:
    from decimal import Decimal

    from polisyos.ir.governance import ScheduleSpec

    original = examples._intervention("a")
    renamed = original.model_copy(
        update={
            "intervention_id": "b",
            "notes": ["different label"],
            "schedule": ScheduleSpec(start_step=0, end_step=0),
        }
    )
    assert dg._action_diversity_key(original) == dg._action_diversity_key(renamed)
    changed = [
        original.model_copy(update={"params": {"rate": Decimal("0.09")}}),
        original.model_copy(update={"schedule": ScheduleSpec(start_step=1, end_step=1)}),
        original.model_copy(update={"target_region_ids": ["north"]}),
        original.model_copy(update={"target": original.target.model_copy(update={"value": 7})}),
    ]
    assert len({dg._action_diversity_key(item) for item in [original, *changed]}) == 5


def test_required_action_changes_identity_but_renaming_the_chain_does_not() -> None:
    def chained(source: str, dependent: str) -> list[examples.InterventionSpec]:
        return [
            examples._intervention(source),
            examples._intervention(dependent).model_copy(
                update={"execution_prerequisites": [source]}
            ),
        ]

    pair = chained("a", "b")
    keys = dg._source_action_keys(pair)
    assert len(keys) == 2
    assert dg._source_action_keys(list(reversed(chained("x", "y")))) == keys
    disabled = examples._intervention("other").model_copy(update={"enabled": False})
    assert dg._source_action_keys([*pair, disabled]) == keys
    with pytest.raises(ValueError, match="prerequisite_missing"):
        dg._source_action_keys(pair[1:])
    with pytest.raises(ValueError, match="identity_ambiguous"):
        dg._source_action_keys([*pair, pair[0]])


def test_frozen_count_is_only_reproducible_as_history() -> None:
    frozen = json.loads((examples.REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    assert contract._historical_diversity_receipt(frozen)
    validation = contract.validate_payload(frozen)
    assert validation["problem_variation_basis"] == "historical_bound_candidates_only"
    assert validation["current_problem_variation"] == "not_established"
    archived = contract._recomputed_frozen_coverage(frozen)
    assert archived == frozen["recording_set_coverage"]
    current = contract._recording_set_coverage_from_payloads(frozen["generation_results"])
    assert current["candidate_count"] == archived["candidate_count"]
    assert current["unique_diversity_key_count"] == 0
    assert current["coverage_status"] == "missing_class"
    assert current["unresolved_by_construction"]
    changed = copy.deepcopy(frozen)
    changed["generation_results"][0]["grounding_dispositions"].pop()
    assert not contract._historical_diversity_receipt(changed)
    assert contract._recomputed_frozen_coverage(changed)["coverage_status"] == "missing_class"


def test_variation_reconciles_the_actual_recording_order_and_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recordings = examples._recordings()
    archived = json.loads((examples.REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))

    def unavailable(root: Path) -> dict[str, str]:
        raise RuntimeError("unit_test_no_owner")

    monkeypatch.setattr(contract, "_resolve_current_wmr_owner_projection", unavailable)

    def check(results: list[dict[str, Any]]) -> set[str]:
        payload = {**archived, "generation_results": results}
        payload.pop("frozen_payoff_receipt")
        return {
            item["code"]
            for item in contract._recording_fixture_artifact_issues(
                payload, recordings, examples.REPO_ROOT
            )
        }

    rows = [
        {
            "design_problem_ref": gy_content_hash(
                contract._design_problem(row).model_dump(mode="json")
            )
        }
        for row in recordings
    ]
    assert check(rows) == {"current_wmr_reissue_owner_resolution_failed"}
    assert "generation_recording_denominator_mismatch" in check(rows[:1])
    assert "generation_recording_problem_mismatch" in check(list(reversed(rows)))
    assert "generation_recording_problem_mismatch" in check([rows[0], rows[0]])
