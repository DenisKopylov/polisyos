"""Verify a selected 513-program N6 denominator without 513 native trials."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import CoreJsonReadLimits
from polisyos.ir.trinity import load_trinity_bundle_artifact, persist_trinity_bundle_artifact
from polisyos.runtime.quality import design_search_portfolio as search_owner
from polisyos.runtime.quality.candidate_mechanism_growth import (
    CandidateMechanismExpansionProfile,
    CandidateMechanismExpansionRequest,
    candidate_mechanism_expansion_scope,
    execute_candidate_mechanism_expansion_page,
    read_candidate_mechanism_expansion_registry,
)
from polisyos.runtime.quality.candidate_mechanism_registry import read_candidate_mechanism_registry
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchProgram,
    DesignSearchRequest,
    ExpandedDesignSearchRequest,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.scientist.policy_design import FiniteProgramBudget
from tests._helpers.design_search_portfolio import build_design_search_case

pytestmark = pytest.mark.integration


def test_n6_expanded_513_admission_remaining_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = build_design_search_case(tmp_path)
    legacy = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    chosen = next(row for row in legacy.candidates if row.policy.policy_id == "tax_only")
    bundle = load_trinity_bundle_artifact(
        artifacts.ensure_ir_artifact_store(case.store), chosen.source_ref
    )
    assert len(bundle.policy_spec.interventions) == 1
    source_action = bundle.policy_spec.interventions[0]
    generated_refs = []
    for index in range(512):
        params = dict(source_action.params)
        params["rate"] = Decimal(f"0.{1000 + index:04d}")
        action_id = f"scale_{index}"
        action = source_action.model_copy(update={"intervention_id": action_id, "params": params})
        policy = bundle.policy_spec.model_copy(
            update={
                "policy_id": f"scale_policy_{index}",
                "interventions": [action],
                "mechanism_bindings": [
                    binding.model_copy(update={"intervention_ids": [action_id]})
                    for binding in bundle.policy_spec.mechanism_bindings
                ],
            }
        )
        selected = persist_trinity_bundle_artifact(
            artifacts.ensure_ir_artifact_store(case.store),
            bundle.model_copy(update={"policy_spec": policy}),
        )
        generated_refs.append(artifacts.ArtifactRef.model_validate(selected.model_dump()))
    refs = (chosen.source_ref, *generated_refs)
    request = CandidateMechanismExpansionRequest.model_validate(
        {**legacy.request.model_dump(mode="python"), "grammar_refs": refs, "composition_depth": 1}
    )
    profile = CandidateMechanismExpansionProfile(
        profile_id="n6_513_owner",
        version="1",
        max_grammar_refs=513,
        max_program_selection_refs=0,
        max_composition_depth=1,
        max_base_inputs=513,
        max_base_candidates=513,
        max_registry_candidates=513,
        max_registry_exclusions=513,
        max_n6_programs=513,
        max_parameter_combinations=1,
        max_grammar_bytes=5_000_000,
        max_grammar_depth=100,
        max_grammar_elements=1_000_000,
        max_grammar_manifest_bytes=5_000_000,
        max_page_sequences=1,
        max_replay_sequences=1,
        max_replay_pages=1,
        max_denominator_bits=64,
        max_page_bytes=20_000_000,
    )
    limits = CoreJsonReadLimits(
        max_bytes=20_000_000,
        max_depth=100,
        max_elements=3_000_000,
        max_manifest_bytes=20_000_000,
    )
    registry_ref = execute_candidate_mechanism_expansion_page(
        case.store, request, trust=case.trust, profile=profile
    )
    registry = read_candidate_mechanism_expansion_registry(
        case.store, registry_ref, trust=case.trust, profile=profile, read_limits=limits
    )
    assert registry.candidate_count == 513
    existing = {item.candidate_id: item for item in case.request.programs}
    programs = tuple(
        existing.get(candidate.candidate_id)
        or DesignSearchProgram(candidate_id=candidate.candidate_id, compile_reports={})
        for candidate in registry.candidates
    )
    payload = {
        **case.request.model_dump(mode="python"),
        "registry_ref": registry_ref,
        "programs": programs,
        "budget": FiniteProgramBudget(joint_trials=1, work_units=1),
        "strategy": "approximation_first",
    }
    with pytest.raises(ValueError):
        DesignSearchRequest.model_validate(payload)
    with pytest.raises(ValueError, match="owner_scope_required"):
        ExpandedDesignSearchRequest.model_validate(payload)
    with (
        candidate_mechanism_expansion_scope(
            profile.model_copy(update={"max_n6_programs": 512}), limits
        ),
        pytest.raises(ValueError, match="selected_program_capacity_exceeded"),
    ):
        ExpandedDesignSearchRequest.model_validate(payload)
    with candidate_mechanism_expansion_scope(profile, limits):
        selected = ExpandedDesignSearchRequest.model_validate(payload)
        duplicate = {**payload, "programs": (*programs[:-1], programs[0])}
        with pytest.raises(ValueError, match="program_repeated"):
            ExpandedDesignSearchRequest.model_validate(duplicate)
        too_wide = CoreJsonReadLimits(
            max_bytes=limits.max_bytes + 1,
            max_depth=limits.max_depth,
            max_elements=limits.max_elements,
            max_manifest_bytes=limits.max_manifest_bytes,
        )
        with pytest.raises(ValueError, match="direct_read_limits_exceed_owner"):
            execute_design_search_portfolio(
                case.store, selected, trust=case.trust, direct_read_limits=too_wide
            )
        observed: list[CoreJsonReadLimits | None] = []
        real_execute = search_owner.execute_composed_program
        real_read = search_owner.read_executed_composition
        real_trial = search_owner._load_joint_trial

        def check_execute(*args: object, **kwargs: object) -> object:
            observed.append(kwargs.get("direct_read_limits"))
            return real_execute(*args, **kwargs)

        def check_read(*args: object, **kwargs: object) -> object:
            observed.append(kwargs.get("direct_read_limits"))
            return real_read(*args, **kwargs)

        def check_trial(*args: object, **kwargs: object) -> object:
            observed.append(kwargs.get("limits"))
            return real_trial(*args, **kwargs)

        with monkeypatch.context() as patcher:
            patcher.setattr(search_owner, "execute_composed_program", check_execute)
            patcher.setattr(search_owner, "read_executed_composition", check_read)
            patcher.setattr(search_owner, "_load_joint_trial", check_trial)
            search_ref = execute_design_search_portfolio(case.store, selected, trust=case.trust)
            result = read_design_search_portfolio(case.store, search_ref, trust=case.trust)
        assert observed and all(value == limits for value in observed)
        assert result.rule_version == "policyos.runtime.design_search_portfolio.v3"
        assert result.work_profile == profile
        assert len(result.trials) == 513 and result.attempts == 1
        assert result.completed_model_trials == 1
        assert sum(row.status == "open" for row in result.trials) == 512
        assert len(result.unassessed_candidate_ids) >= 512
        assert result.coverage == "open_selected_finite_space"

        # The receipt itself must honor the selected bounded reader, not merely
        # pass limits to the downstream composition reader.
        attempted = next(row for row in result.trials if row.joint_result_ref is not None)
        tight_limits = CoreJsonReadLimits(
            max_bytes=1,
            max_depth=limits.max_depth,
            max_elements=limits.max_elements,
            max_manifest_bytes=limits.max_manifest_bytes,
        )
        with pytest.raises(artifacts.CoreJsonReadBoundsRefusalError):
            search_owner._load_joint_trial(
                case.store, attempted.joint_result_ref, limits=tight_limits
            )

        loaded = artifacts.read_core_json_artifact_bounded(case.store, search_ref, limits=limits)
        changed = loaded.value
        trials = changed["run"]["trials"]
        attempted_index = next(
            index for index, row in enumerate(trials) if row["joint_result_ref"] is not None
        )
        open_index = next(index for index, row in enumerate(trials) if row["status"] == "open")
        assert open_index < attempted_index
        changed["run"]["trials"] = trials[:open_index] + trials[open_index + 1 :]
        forged_ref = case.store.put_json(
            changed,
            artifacts.PutOptions(
                kind=search_ref.kind,
                media_type="application/json",
                schema=loaded.manifest.artifact_schema,
                producer=loaded.manifest.producer,
                inputs=loaded.manifest.inputs,
            ),
            canon_spec=canon.CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        # Removing an earlier trial shifts the role assigned to a later trial
        # output, so the lineage fence must reject before semantic replay.
        with pytest.raises(ValueError, match="design_search_selected_producer_or_lineage_mismatch"):
            read_design_search_portfolio(case.store, forged_ref, trust=case.trust)

        # Removing a later open row preserves all input roles. Reopening must
        # then detect the changed candidate denominator during semantic replay.
        changed_after = artifacts.read_core_json_artifact_bounded(
            case.store, search_ref, limits=limits
        ).value
        trials_after = changed_after["run"]["trials"]
        open_after = next(
            index
            for index, row in enumerate(trials_after)
            if row["status"] == "open" and index > attempted_index
        )
        changed_after["run"]["trials"] = trials_after[:open_after] + trials_after[open_after + 1 :]
        forged_after_ref = case.store.put_json(
            changed_after,
            artifacts.PutOptions(
                kind=search_ref.kind,
                media_type="application/json",
                schema=loaded.manifest.artifact_schema,
                producer=loaded.manifest.producer,
                inputs=loaded.manifest.inputs,
            ),
            canon_spec=canon.CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        with pytest.raises(ValueError, match="candidate_denominator_mismatch"):
            read_design_search_portfolio(case.store, forged_after_ref, trust=case.trust)
    with pytest.raises(ValueError, match="owner_scope_required"):
        read_design_search_portfolio(case.store, search_ref, trust=case.trust)
    other_profile = profile.model_copy(update={"version": "2"})
    with (
        candidate_mechanism_expansion_scope(other_profile, limits),
        pytest.raises(ValueError, match="expanded_profile_mismatch"),
    ):
        read_design_search_portfolio(case.store, search_ref, trust=case.trust)
