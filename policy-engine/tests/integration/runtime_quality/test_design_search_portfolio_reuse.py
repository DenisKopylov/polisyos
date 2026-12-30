"""Scoped currentness reuse for native design-search preparation."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import polisyos.runtime.quality.candidate_mechanism_registry as registry_owner
import polisyos.runtime.quality.design_search_portfolio as search_owner
from polisyos.core.artifacts import ArtifactRef
from polisyos.runtime.quality.problem_framing import ProblemFramingRepository
from tests._helpers.design_search_portfolio import build_design_search_case

pytestmark = pytest.mark.integration


def test_prepare_reuses_registry_verified_world_ref_and_keeps_other_rechecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use the registry's verified world ref while keeping independent scope replay."""
    case = build_design_search_case(tmp_path)
    owner_world_refs: list[ArtifactRef] = []
    real_registry_owner = registry_owner._read_candidate_mechanism_registry_owner

    def track_registry_owner(*args: Any, **kwargs: Any) -> tuple[Any, ArtifactRef]:
        result, world_ref = real_registry_owner(*args, **kwargs)
        owner_world_refs.append(world_ref)
        return result, world_ref

    monkeypatch.setattr(
        registry_owner, "_read_candidate_mechanism_registry_owner", track_registry_owner
    )
    plain_read = registry_owner.read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    assert isinstance(plain_read, registry_owner.CandidateMechanismRegistryRead)
    assert owner_world_refs == [case.request.world_ref]

    monkeypatch.setattr(
        search_owner, "_read_candidate_mechanism_registry_owner", track_registry_owner
    )
    counts: Counter[str] = Counter()
    registry_baseline_reader = registry_owner.read_temporal_policy_baseline
    search_baseline_reader = search_owner.read_temporal_policy_baseline
    registry_world_reader = registry_owner.load_world_model_record
    search_world_reader = search_owner.load_world_model_record
    selected_problem_reader = ProblemFramingRepository.read_selected_problem
    decision_reader = search_owner.read_measured_decision
    framing_verifier = search_owner.verify_measured_decision_framing
    registry_assemble = registry_owner._assemble
    registry_programs = registry_owner._selected_programs

    def count_registry_baseline(*args: Any, **kwargs: Any) -> Any:
        counts["registry_baseline"] += 1
        return registry_baseline_reader(*args, **kwargs)

    def count_search_baseline(*args: Any, **kwargs: Any) -> Any:
        counts["search_baseline"] += 1
        return search_baseline_reader(*args, **kwargs)

    def count_registry_world(*args: Any, **kwargs: Any) -> Any:
        counts["registry_world"] += 1
        return registry_world_reader(*args, **kwargs)

    def count_search_world(*args: Any, **kwargs: Any) -> Any:
        counts["search_world"] += 1
        return search_world_reader(*args, **kwargs)

    def count_selected_problem(self: ProblemFramingRepository, *args: Any, **kwargs: Any) -> Any:
        counts["selected_problem"] += 1
        return selected_problem_reader(self, *args, **kwargs)

    def count_decision_read(*args: Any, **kwargs: Any) -> Any:
        counts["decision_read"] += 1
        return decision_reader(*args, **kwargs)

    def count_framing_verification(*args: Any, **kwargs: Any) -> Any:
        counts["framing_verification"] += 1
        return framing_verifier(*args, **kwargs)

    def count_registry_assemble(*args: Any, **kwargs: Any) -> Any:
        counts["registry_assemble"] += 1
        return registry_assemble(*args, **kwargs)

    def count_registry_programs(*args: Any, **kwargs: Any) -> Any:
        counts["registry_programs"] += 1
        return registry_programs(*args, **kwargs)

    monkeypatch.setattr(registry_owner, "read_temporal_policy_baseline", count_registry_baseline)
    monkeypatch.setattr(search_owner, "read_temporal_policy_baseline", count_search_baseline)
    monkeypatch.setattr(registry_owner, "load_world_model_record", count_registry_world)
    monkeypatch.setattr(search_owner, "load_world_model_record", count_search_world)
    monkeypatch.setattr(ProblemFramingRepository, "read_selected_problem", count_selected_problem)
    monkeypatch.setattr(search_owner, "read_measured_decision", count_decision_read)
    monkeypatch.setattr(
        search_owner, "verify_measured_decision_framing", count_framing_verification
    )
    monkeypatch.setattr(registry_owner, "_assemble", count_registry_assemble)
    monkeypatch.setattr(registry_owner, "_selected_programs", count_registry_programs)

    prepared = search_owner._prepare(case.store, case.request, case.trust)

    assert owner_world_refs == [case.request.world_ref, case.request.world_ref]
    assert len(prepared.programs) == len(case.request.programs)
    assert set(prepared.worlds) == set(case.request.model_worlds)
    assert counts == Counter(
        {
            "registry_baseline": 1,
            "registry_world": 1,
            "search_world": 1,
            "selected_problem": 3,
            "decision_read": 1,
            "framing_verification": 1,
            "registry_assemble": 1,
            "registry_programs": 1,
        }
    )


def test_prepare_rejects_registry_world_and_profile_mismatch(tmp_path: Path) -> None:
    """Keep both artifact and selected-profile identity in the world comparison."""
    case = build_design_search_case(tmp_path, include_rival=True)
    selected_profile = case.request.world_ref.manifest_profile_sha256
    assert selected_profile is not None
    replacement_digit = "0" if selected_profile[-1] != "0" else "1"
    mismatched_profile = case.request.world_ref.model_copy(
        update={"manifest_profile_sha256": f"{selected_profile[:-1]}{replacement_digit}"}
    )
    mismatches = (
        case.request.model_worlds["rival"],
        mismatched_profile,
    )

    for world_ref in mismatches:
        request = case.request.model_copy(update={"world_ref": world_ref})
        with pytest.raises(ValueError, match="design_search_closed_predecessor_scope_mismatch"):
            search_owner._prepare(case.store, request, case.trust)


def test_prepare_reopens_removed_baseline_on_next_invocation(tmp_path: Path) -> None:
    """A prior prepared read cannot authorize a later invocation after source removal."""
    case = build_design_search_case(tmp_path)
    first = search_owner._prepare(case.store, case.request, case.trust)
    assert len(first.programs) == len(case.request.programs)

    registry = registry_owner.read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    baseline_ref = registry.request.baseline_ref
    baseline_path, _ = case.store._paths(baseline_ref.artifact_id)
    baseline_path.unlink()

    with pytest.raises((FileNotFoundError, ValueError)):
        search_owner._prepare(case.store, case.request, case.trust)


def test_prepare_rechecks_baseline_removed_by_decision_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopen the baseline after a real decision read can observe concurrent removal."""
    case = build_design_search_case(tmp_path)
    registry = registry_owner.read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    baseline_path, _ = case.store._paths(registry.request.baseline_ref.artifact_id)
    decision_reader = search_owner.read_measured_decision
    decision_reads = 0

    def remove_baseline_after_decision_read(*args: Any, **kwargs: Any) -> Any:
        nonlocal decision_reads
        decision = decision_reader(*args, **kwargs)
        decision_reads += 1
        baseline_path.unlink()
        return decision

    monkeypatch.setattr(search_owner, "read_measured_decision", remove_baseline_after_decision_read)

    with pytest.raises((FileNotFoundError, ValueError)):
        search_owner._prepare(case.store, case.request, case.trust)

    assert decision_reads == 1
