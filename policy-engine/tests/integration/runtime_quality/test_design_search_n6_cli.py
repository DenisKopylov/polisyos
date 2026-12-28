"""Exercise operator-selected N6 capacity through the installed CLI path."""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits, ensure_ir_artifact_store
from polisyos.ir.governance import InterventionSpec, MechanismBinding, PolicySpec
from polisyos.ir.trinity import (
    TrinityBundle,
    load_trinity_bundle_artifact,
    persist_trinity_bundle_artifact,
)
from polisyos.runtime.quality.candidate_mechanism_growth import (
    CandidateMechanismExpansionProfile,
    CandidateMechanismExpansionRequest,
    execute_candidate_mechanism_expansion_page,
    read_candidate_mechanism_expansion_page,
    read_candidate_mechanism_expansion_registry,
)
from polisyos.runtime.quality.candidate_mechanism_registry import read_candidate_mechanism_registry
from polisyos.runtime.quality.design_search_portfolio import DesignSearchProgram, DesignSearchRead
from tests._helpers.design_search_portfolio import build_design_search_case

pytestmark = pytest.mark.integration


def _profile() -> CandidateMechanismExpansionProfile:
    return CandidateMechanismExpansionProfile(
        profile_id="d62_cli_local",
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
        max_grammar_bytes=20_000_000,
        max_grammar_depth=100,
        max_grammar_elements=1_000_000,
        max_grammar_manifest_bytes=20_000_000,
        max_page_sequences=256,
        max_replay_sequences=513,
        max_replay_pages=3,
        max_denominator_bits=32,
        max_page_bytes=20_000_000,
    )


def _limits() -> CoreJsonReadLimits:
    return CoreJsonReadLimits(
        max_bytes=25_000_000,
        max_depth=100,
        max_elements=1_000_000,
        max_manifest_bytes=25_000_000,
    )


def _write_json(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _cli(case, root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    trust_path = root / "local-trust.json"
    trust_path.write_text(case.trust.model_dump_json(), encoding="utf-8")
    return subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "search-policy-designs",
            "--cas-root",
            str(case.store.root),
            "--trust",
            str(trust_path),
            *arguments,
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )


def _expand_registry(case, profile, limits):
    legacy = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    source = next(
        candidate for candidate in legacy.candidates if candidate.policy.policy_id == "tax_only"
    )
    ir_store = ensure_ir_artifact_store(case.store)
    source_bundle = load_trinity_bundle_artifact(ir_store, source.source_ref)
    source_policy = source_bundle.policy_spec
    source_action = source_policy.interventions[0]
    source_binding = source_policy.mechanism_bindings[0]
    extra_refs = []

    for index in range(512):
        action_id = f"d62_extra_action_{index:02d}"
        action_data = source_action.model_dump(mode="python")
        action_data["intervention_id"] = action_id
        action_data["params"] = {
            **source_action.params,
            "rate": Decimal("0.001") + Decimal(index + 1) / Decimal("100000"),
        }
        action = InterventionSpec.model_validate(action_data)
        policy_data = source_policy.model_dump(mode="python")
        policy_data["policy_id"] = f"d62_extra_policy_{index:02d}"
        policy_data["interventions"] = [action.model_dump(mode="python")]
        policy_data["mechanism_bindings"] = [
            MechanismBinding(
                binding_id=f"d62_extra_binding_{index:02d}",
                mechanism_id=source_binding.mechanism_id,
                intervention_ids=[action_id],
            ).model_dump(mode="python")
        ]
        policy = PolicySpec.model_validate(policy_data)
        bundle = TrinityBundle.model_validate(
            {**source_bundle.model_dump(mode="python"), "policy_spec": policy}
        )
        ref = persist_trinity_bundle_artifact(ir_store, bundle)
        extra_refs.append(ArtifactRef.model_validate(ref.model_dump()))

    request = CandidateMechanismExpansionRequest.model_validate(
        {
            **legacy.request.model_dump(mode="python"),
            "grammar_refs": (source.source_ref, *extra_refs),
            "composition_depth": 1,
        }
    )
    predecessor = None
    while True:
        predecessor = execute_candidate_mechanism_expansion_page(
            case.store,
            request,
            trust=case.trust,
            profile=profile,
            predecessor_ref=predecessor,
            read_limits=limits,
        )
        page = read_candidate_mechanism_expansion_page(
            case.store,
            predecessor,
            trust=case.trust,
            profile=profile,
            read_limits=limits,
        )
        if page.next_index is None:
            break
    registry = read_candidate_mechanism_expansion_registry(
        case.store, predecessor, trust=case.trust, profile=profile, read_limits=limits
    )
    assert registry.candidate_count > 512
    return registry


def _expanded_request(case, registry):
    existing = {program.candidate_id: program for program in case.request.programs}
    programs = tuple(
        existing.get(candidate.candidate_id)
        or DesignSearchProgram(candidate_id=candidate.candidate_id, compile_reports={})
        for candidate in registry.candidates
    )
    assert len(programs) > 512
    assert len({program.candidate_id for program in programs}) == len(programs)
    payload = case.request.model_dump(mode="json")
    payload.update(
        {
            "registry_ref": registry.registry_ref.model_dump(mode="json"),
            "programs": [program.model_dump(mode="json") for program in programs],
            "budget": {"joint_trials": 1, "work_units": 1},
            "strategy": "approximation_first",
        }
    )
    return payload


def _parse_readback(payload: str, profile, limits) -> DesignSearchRead:
    from polisyos.runtime.quality.candidate_mechanism_growth import (
        candidate_mechanism_expansion_scope,
    )

    with candidate_mechanism_expansion_scope(profile, limits):
        return DesignSearchRead.model_validate_json(payload)


def test_n6_cli_scopes_expanded_execute_and_read_with_operator_profile(tmp_path: Path) -> None:
    case = build_design_search_case(tmp_path / "case")
    legacy_request_path = _write_json(
        tmp_path / "legacy-request.json", case.request.model_dump(mode="json")
    )
    legacy = _cli(case, tmp_path, "--request", str(legacy_request_path))
    assert legacy.returncode == 0, legacy.stdout + legacy.stderr
    legacy_result = DesignSearchRead.model_validate_json(legacy.stdout)
    assert legacy_result.rule_version == "policyos.runtime.design_search_portfolio.v2"
    assert len(legacy_result.request.programs) <= 512
    assert legacy_result.work_profile is None

    profile = _profile()
    limits = _limits()
    expanded_registry = _expand_registry(case, profile, limits)
    request_path = _write_json(
        tmp_path / "expanded-request.json", _expanded_request(case, expanded_registry)
    )
    profile_path = tmp_path / "operator-profile.json"
    profile_path.write_text(profile.model_dump_json(indent=2) + "\n", encoding="utf-8")
    limits_path = _write_json(
        tmp_path / "operator-read-limits.json",
        {
            "max_bytes": limits.max_bytes,
            "max_depth": limits.max_depth,
            "max_elements": limits.max_elements,
            "max_manifest_bytes": limits.max_manifest_bytes,
        },
    )
    profile_args = (
        "--candidate-expansion-profile",
        str(profile_path),
        "--candidate-expansion-read-limits",
        str(limits_path),
    )
    produced = _cli(case, tmp_path, "--request", str(request_path), *profile_args)
    assert produced.returncode == 0, produced.stdout + produced.stderr
    result = _parse_readback(produced.stdout, profile, limits)
    assert result.rule_version == "policyos.runtime.design_search_portfolio.v3"
    assert result.work_profile == profile
    assert len(result.request.programs) == expanded_registry.candidate_count > 512
    assert result.coverage == "open_selected_finite_space"

    ref_path = _write_json(
        tmp_path / "selected-search-ref.json", result.search_ref.model_dump(mode="json")
    )
    reopened = _cli(case, tmp_path, "--read", str(ref_path), *profile_args)
    assert reopened.returncode == 0, reopened.stdout + reopened.stderr
    assert _parse_readback(reopened.stdout, profile, limits) == result

    without_profile = _cli(case, tmp_path, "--read", str(ref_path))
    assert without_profile.returncode != 0
    assert "candidate_expansion_owner_scope_required" in without_profile.stderr

    substituted_profile = profile.model_copy(update={"version": "substituted"})
    substituted_path = tmp_path / "substituted-profile.json"
    substituted_path.write_text(
        substituted_profile.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    substituted = _cli(
        case,
        tmp_path,
        "--read",
        str(ref_path),
        "--candidate-expansion-profile",
        str(substituted_path),
        "--candidate-expansion-read-limits",
        str(limits_path),
    )
    assert substituted.returncode != 0
    assert "design_search_expanded_profile_mismatch" in substituted.stderr

    narrow_profile = profile.model_copy(update={"max_n6_programs": 512})
    narrow_path = tmp_path / "narrow-profile.json"
    narrow_path.write_text(narrow_profile.model_dump_json(indent=2) + "\n", encoding="utf-8")
    narrow = _cli(
        case,
        tmp_path,
        "--request",
        str(request_path),
        "--candidate-expansion-profile",
        str(narrow_path),
        "--candidate-expansion-read-limits",
        str(limits_path),
    )
    assert narrow.returncode != 0
    assert "design_search_selected_program_capacity_exceeded" in narrow.stderr
