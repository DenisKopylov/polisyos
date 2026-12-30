"""Exercise bounded candidate-sequence production on real selected inputs."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from itertools import product
from pathlib import Path

import pytest

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import CoreJsonReadLimits
from polisyos.ir.governance import ParameterSpec
from polisyos.runtime.quality import candidate_mechanism_growth as growth_owner
from polisyos.runtime.quality import candidate_mechanism_registry as registry_owner
from polisyos.runtime.quality.candidate_mechanism_growth import (
    CandidateMechanismExpansionProfile,
    CandidateMechanismExpansionRequest,
    candidate_mechanism_expansion_scope,
    execute_candidate_mechanism_expansion_page,
    read_candidate_mechanism_expansion_page,
    read_candidate_mechanism_expansion_registry,
    read_expanded_candidate_mechanism_registry_for_search,
)
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from tests._helpers.candidate_mechanism_registry import (
    build_candidate_mechanism_case,
    district_funding_action,
    district_funding_policy,
)

pytestmark = pytest.mark.integration


def _profile(**changes: int) -> CandidateMechanismExpansionProfile:
    values = {
        "profile_id": "test_owner",
        "version": "1",
        "max_grammar_refs": 120,
        "max_program_selection_refs": 0,
        "max_composition_depth": 4,
        "max_base_inputs": 120,
        "max_base_candidates": 120,
        "max_registry_candidates": 200,
        "max_registry_exclusions": 200,
        "max_parameter_combinations": 10,
        "max_grammar_bytes": 5_000_000,
        "max_grammar_depth": 100,
        "max_grammar_elements": 1_000_000,
        "max_grammar_manifest_bytes": 5_000_000,
        "max_page_sequences": 2,
        "max_replay_sequences": 20,
        "max_replay_pages": 10,
        "max_denominator_bits": 64,
        "max_page_bytes": 5_000_000,
    }
    return CandidateMechanismExpansionProfile.model_validate({**values, **changes})


_LIMITS = CoreJsonReadLimits(
    max_bytes=5_000_000, max_depth=100, max_elements=1_000_000, max_manifest_bytes=5_000_000
)


def test_expansion_replays_small_oracle_and_bounds_large_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = build_candidate_mechanism_case(tmp_path, operator_kinds=("income_tax",))
    refs = tuple(
        case.persist_grammar(
            district_funding_policy(
                f"policy_{index}",
                district_funding_action(f"action_{index}", operator="income_tax", rate=rate),
            )
        )
        for index, rate in enumerate((".10", ".20"))
    )
    request = CandidateMechanismExpansionRequest.model_validate(
        {**case.request.model_dump(mode="python"), "grammar_refs": refs, "composition_depth": 2}
    )
    profile = _profile()
    with pytest.raises(ValueError):
        execute_candidate_mechanism_expansion_page(
            case.store, request, trust=case.trust, profile=_profile(max_grammar_bytes=1)
        )
    first_ref = execute_candidate_mechanism_expansion_page(
        case.store, request, trust=case.trust, profile=profile
    )
    first = read_candidate_mechanism_expansion_page(
        case.store, first_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
    )
    assert first.coverage == "open_selected_sequence_space"
    assert (first.start_index, first.next_index, first.remaining_sequences) == (0, 2, 2)
    assert first.registry_bridge == "page_requires_complete_chain"
    with pytest.raises(ValueError, match="owner_scope_required"):
        read_expanded_candidate_mechanism_registry_for_search(
            case.store, first_ref, trust=case.trust
        )
    with candidate_mechanism_expansion_scope(profile, _LIMITS):
        with pytest.raises(ValueError, match="registry_incomplete"):
            read_expanded_candidate_mechanism_registry_for_search(
                case.store, first_ref, trust=case.trust
            )
        with (
            pytest.raises(ValueError, match="scope_cannot_expand_parent"),
            candidate_mechanism_expansion_scope(_profile(max_page_sequences=3), _LIMITS),
        ):
            pass

    async def check_expired_child_scope() -> None:
        ready = asyncio.Event()

        async def delayed_reader() -> None:
            await ready.wait()
            read_expanded_candidate_mechanism_registry_for_search(
                case.store, first_ref, trust=case.trust
            )

        with candidate_mechanism_expansion_scope(profile, _LIMITS):
            task = asyncio.create_task(delayed_reader())
        ready.set()
        with pytest.raises(ValueError, match="owner_scope_expired"):
            await task

    asyncio.run(check_expired_child_scope())
    with pytest.raises(ValueError, match="replay_page_size_budget_exceeded"):
        read_candidate_mechanism_expansion_page(
            case.store,
            first_ref,
            trust=case.trust,
            profile=_profile(max_page_sequences=1),
            read_limits=_LIMITS,
        )
    with pytest.raises(ValueError):
        read_candidate_mechanism_expansion_page(
            case.store,
            first_ref,
            trust=case.trust,
            profile=_profile(max_page_bytes=1),
            read_limits=_LIMITS,
        )
    second_ref = execute_candidate_mechanism_expansion_page(
        case.store,
        request,
        trust=case.trust,
        profile=profile,
        predecessor_ref=first_ref,
        read_limits=_LIMITS,
    )
    second = read_candidate_mechanism_expansion_page(
        case.store, second_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
    )
    assert second.coverage == "complete_selected_sequence_space"
    assert (second.start_index, second.next_index, second.remaining_sequences) == (2, None, 0)
    assert (second.verified_pages, second.verified_sequences) == (2, 4)
    atomic = tuple(
        candidate
        for candidate in first.base_candidates
        if len(candidate.policy.interventions) == 1 and candidate.policy.interventions[0].enabled
    )
    ordered = (*first.sequences, *second.sequences)
    assert tuple(row.index for row in ordered) == tuple(range(4))
    assert tuple(row.mechanism_keys for row in ordered) == tuple(
        tuple(row.mechanism_key for row in sequence) for sequence in product(atomic, repeat=2)
    )
    legacy_request = case.request.model_copy(update={"grammar_refs": refs, "composition_depth": 2})
    legacy_ref = asyncio.run(
        execute_candidate_mechanism_registry(case.store, legacy_request, trust=case.trust)
    )
    legacy = read_candidate_mechanism_registry(case.store, legacy_ref, trust=case.trust)
    combined = read_candidate_mechanism_expansion_registry(
        case.store, second_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
    )
    assert combined.candidates == legacy.candidates
    assert combined.excluded == legacy.excluded
    assert combined.candidate_set_digest == legacy.candidate_set_digest
    with pytest.raises(ValueError, match="registry_candidate_budget_exceeded"):
        read_candidate_mechanism_expansion_registry(
            case.store,
            second_ref,
            trust=case.trust,
            profile=_profile(max_registry_candidates=5),
            read_limits=_LIMITS,
        )
    candidates = [*first.base_candidates]
    candidates.extend(
        item.candidate for item in (*first.sequences, *second.sequences) if item.candidate
    )
    assert {item.mechanism_key: item for item in candidates} == {
        item.mechanism_key: item for item in legacy.candidates
    }
    for item in ordered:
        if item.exclusion is not None:
            assert item.exclusion in legacy.excluded
    assert all(item.status == "candidate_unverified" for item in candidates)

    # An authored two-action candidate can coincide with one generated sequence;
    # the complete reader must merge provenance and retain the duplicate exclusion.
    assert first.sequences[0].candidate is not None
    duplicate_ref = case.persist_grammar(first.sequences[0].candidate.policy)
    duplicate_request = request.model_copy(update={"grammar_refs": (*refs, duplicate_ref)})
    duplicate_first = execute_candidate_mechanism_expansion_page(
        case.store, duplicate_request, trust=case.trust, profile=profile
    )
    duplicate_final = execute_candidate_mechanism_expansion_page(
        case.store,
        duplicate_request,
        trust=case.trust,
        profile=profile,
        predecessor_ref=duplicate_first,
        read_limits=_LIMITS,
    )
    deduplicated = read_candidate_mechanism_expansion_registry(
        case.store, duplicate_final, trust=case.trust, profile=profile, read_limits=_LIMITS
    )
    legacy_duplicate_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            case.store,
            legacy_request.model_copy(update={"grammar_refs": (*refs, duplicate_ref)}),
            trust=case.trust,
        )
    )
    legacy_duplicate = read_candidate_mechanism_registry(
        case.store, legacy_duplicate_ref, trust=case.trust
    )
    assert deduplicated.candidates == legacy_duplicate.candidates
    assert deduplicated.excluded == legacy_duplicate.excluded
    assert any(row.reason_code == "candidate_same_mechanism" for row in deduplicated.excluded)
    assert any(len(row.source_refs) > 1 for row in deduplicated.candidates)

    # A syntactically valid, correctly lined up CAS page is still rederived.
    stored = artifacts.read_core_json_artifact_bounded(case.store, first_ref, limits=_LIMITS)
    sample = deepcopy(stored.value)
    empty = deepcopy(sample)
    empty["sequences"] = []
    empty["next_index"] = 0
    empty["remaining_sequences"] = 4
    empty_bytes = len(canon.to_canonical_bytes(empty, canon.CanonSpec(forbid_floats=False)))
    one_bytes = len(
        canon.to_canonical_bytes(sample["sequences"][0], canon.CanonSpec(forbid_floats=False))
    )
    bounded = _profile(max_page_bytes=empty_bytes + one_bytes + 128)
    with pytest.raises(ValueError, match="sequence_bytes_budget_exceeded"):
        execute_candidate_mechanism_expansion_page(
            case.store,
            request,
            trust=case.trust,
            profile=_profile(max_page_bytes=empty_bytes + 128),
        )
    bounded_ref = execute_candidate_mechanism_expansion_page(
        case.store, request, trust=case.trust, profile=bounded
    )
    bounded_page = read_candidate_mechanism_expansion_page(
        case.store, bounded_ref, trust=case.trust, profile=bounded, read_limits=_LIMITS
    )
    assert len(bounded_page.sequences) == 1
    assert bounded_page.remaining_sequences == 3

    forged = deepcopy(sample)
    forged["sequences"][0]["mechanism_keys"][0] = "sha256:" + "f" * 64
    forged_ref = case.store.put_json(
        forged,
        artifacts.PutOptions(
            kind=first_ref.kind,
            media_type="application/json",
            schema=stored.manifest.artifact_schema,
            producer=stored.manifest.producer,
            inputs=stored.manifest.inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="semantic_replay_mismatch"):
        read_candidate_mechanism_expansion_page(
            case.store, forged_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
        )

    oversized = deepcopy(sample)
    oversized["work_profile"]["max_page_sequences"] = 1_000_000
    oversized_ref = case.store.put_json(
        oversized,
        artifacts.PutOptions(
            kind=first_ref.kind,
            media_type="application/json",
            schema=stored.manifest.artifact_schema,
            producer=stored.manifest.producer,
            inputs=stored.manifest.inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    def forbidden_replay(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("untrusted profile caused sequence generation before admission")

    with monkeypatch.context() as patcher:
        patcher.setattr(growth_owner, "_sequence_result", forbidden_replay)
        with pytest.raises(ValueError, match="replay_page_size_budget_exceeded"):
            read_candidate_mechanism_expansion_page(
                case.store, oversized_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
            )

    many_refs = tuple(
        case.persist_grammar(
            district_funding_policy(
                f"large_{index}",
                district_funding_action(
                    f"large_action_{index}", operator="income_tax", rate=f"0.{index + 1:03d}"
                ),
            )
        )
        for index in range(101)
    )
    large = CandidateMechanismExpansionRequest.model_validate(
        {
            **case.request.model_dump(mode="python"),
            "grammar_refs": many_refs,
            "composition_depth": 4,
        }
    )
    with pytest.raises(ValueError, match="selected_profile_exceeded"):
        execute_candidate_mechanism_expansion_page(
            case.store, large, trust=case.trust, profile=_profile(max_grammar_refs=100)
        )
    calls: list[str] = []
    real_classify = registry_owner._classify

    def count_classifications(*args: object, **kwargs: object) -> object:
        calls.append("candidate")
        return real_classify(*args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(registry_owner, "_classify", count_classifications)
        with pytest.raises(ValueError, match="registry_exceeds_materialization_limit"):
            execute_candidate_mechanism_expansion_page(
                case.store, large, trust=case.trust, profile=_profile(max_base_candidates=2)
            )
    assert len(calls) == 3
    large_ref = execute_candidate_mechanism_expansion_page(
        case.store, large, trust=case.trust, profile=profile
    )
    page = read_candidate_mechanism_expansion_page(
        case.store, large_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
    )
    assert len(page.base_candidates) == 101
    assert page.total_sequences == 101**4
    assert len(page.sequences) == 2 and page.remaining_sequences == 101**4 - 2
    with pytest.raises(ValueError, match="replay_work_budget_exceeded"):
        execute_candidate_mechanism_expansion_page(
            case.store,
            large,
            trust=case.trust,
            profile=_profile(max_replay_sequences=2),
            predecessor_ref=large_ref,
            read_limits=_LIMITS,
        )


def test_full_registry_reads_verified_pages_once_per_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = build_candidate_mechanism_case(tmp_path, operator_kinds=("income_tax",))
    grammars = tuple(
        case.persist_grammar(
            district_funding_policy(
                f"policy_{index}",
                district_funding_action(f"action_{index}", operator="income_tax", rate=rate),
            )
        )
        for index, rate in enumerate((".10", ".20"))
    )
    request = CandidateMechanismExpansionRequest.model_validate(
        {**case.request.model_dump(mode="python"), "grammar_refs": grammars, "composition_depth": 2}
    )
    whole = _profile(max_page_sequences=4)
    whole_ref = execute_candidate_mechanism_expansion_page(
        case.store, request, trust=case.trust, profile=whole
    )
    split = _profile(max_page_sequences=2)
    first_ref = execute_candidate_mechanism_expansion_page(
        case.store, request, trust=case.trust, profile=split
    )
    last_ref = execute_candidate_mechanism_expansion_page(
        artifacts.FileSystemCAS(case.store.root),
        request,
        trust=case.trust,
        profile=split,
        predecessor_ref=first_ref,
        read_limits=_LIMITS,
    )

    reads: list[artifacts.ArtifactRef] = []
    classifications: list[int] = []
    load_page = growth_owner._load_page
    classify = growth_owner._sequence_result

    def count_reads(
        store: artifacts.FileSystemCAS, ref: artifacts.ArtifactRef, limits: CoreJsonReadLimits
    ) -> growth_owner._ExpansionPage:
        reads.append(ref)
        return load_page(store, ref, limits)

    def count_classifications(
        prepared: growth_owner._PreparedExpansion, index: int
    ) -> growth_owner.CandidateMechanismSequence:
        classifications.append(index)
        return classify(prepared, index)

    monkeypatch.setattr(growth_owner, "_load_page", count_reads)
    monkeypatch.setattr(growth_owner, "_sequence_result", count_classifications)

    def reopen(
        ref: artifacts.ArtifactRef, profile: CandidateMechanismExpansionProfile
    ) -> growth_owner.CandidateMechanismExpandedRegistryRead:
        return read_candidate_mechanism_expansion_registry(
            artifacts.FileSystemCAS(case.store.root),
            ref,
            trust=case.trust,
            profile=profile,
            read_limits=_LIMITS,
        )

    unpartitioned = reopen(whole_ref, whole)
    assert reads == [whole_ref]
    assert classifications == [0, 1, 2, 3]
    reads.clear()
    classifications.clear()
    partitioned = reopen(last_ref, split)
    assert reads == [last_ref, first_ref, last_ref]
    assert classifications == [0, 1, 2, 3]
    assert partitioned.model_dump(exclude={"registry_ref"}) == unpartitioned.model_dump(
        exclude={"registry_ref"}
    )

    member, _ = case.store._paths(first_ref.artifact_id)
    saved = member.read_bytes()
    parked = member.with_name(member.name + ".parked")
    # Keep the reference and manifest unchanged while changing the stored member.
    member.rename(parked)
    try:
        member.write_bytes(b"{" + b" " * (len(saved) - 1))
        with pytest.raises(ValueError):
            reopen(last_ref, split)
    finally:
        parked.replace(member)
    assert reopen(last_ref, split) == partitioned


def test_batched_expansion_matches_sequential_and_checks_each_written_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = build_candidate_mechanism_case(tmp_path, operator_kinds=("income_tax",))
    grammars = tuple(
        case.persist_grammar(
            district_funding_policy(
                f"batch_policy_{index}",
                district_funding_action(f"batch_action_{index}", operator="income_tax", rate=rate),
            )
        )
        for index, rate in enumerate((".10", ".20"))
    )
    request = CandidateMechanismExpansionRequest.model_validate(
        {**case.request.model_dump(mode="python"), "grammar_refs": grammars, "composition_depth": 2}
    )
    profile = _profile(max_page_sequences=1, max_replay_sequences=8)

    for invalid in (True, 0, -1, 1.0, profile.max_replay_pages + 1):
        with pytest.raises(ValueError):
            execute_candidate_mechanism_expansion_page(
                case.store,
                request,
                trust=case.trust,
                profile=profile,
                max_pages=invalid,  # type: ignore[arg-type]
                read_limits=_LIMITS,
            )
    with pytest.raises(ValueError, match="batch_read_limits_required"):
        execute_candidate_mechanism_expansion_page(
            case.store, request, trust=case.trust, profile=profile, max_pages=2
        )

    real_prepare = growth_owner._prepare
    real_sequence_result = growth_owner._sequence_result
    prepare_calls: list[str] = []
    sequence_calls: list[int] = []

    def count_prepare(*args: object, **kwargs: object) -> growth_owner._PreparedExpansion:
        prepare_calls.append("prepare")
        return real_prepare(*args, **kwargs)  # type: ignore[arg-type]

    def count_sequence(
        prepared: growth_owner._PreparedExpansion, index: int
    ) -> growth_owner.CandidateMechanismSequence:
        sequence_calls.append(index)
        return real_sequence_result(prepared, index)

    sequential_refs: list[artifacts.ArtifactRef] = []
    predecessor: artifacts.ArtifactRef | None = None
    with monkeypatch.context() as patcher:
        patcher.setattr(growth_owner, "_prepare", count_prepare)
        patcher.setattr(growth_owner, "_sequence_result", count_sequence)
        for _ in range(4):
            predecessor = execute_candidate_mechanism_expansion_page(
                case.store,
                request,
                trust=case.trust,
                profile=profile,
                predecessor_ref=predecessor,
                read_limits=_LIMITS if predecessor is not None else None,
            )
            sequential_refs.append(predecessor)
    assert predecessor is not None
    sequential_last = predecessor
    sequential_prepare_count = len(prepare_calls)
    sequential_sequence_count = len(sequence_calls)
    assert sequential_prepare_count == 4

    prepare_calls.clear()
    sequence_calls.clear()
    with monkeypatch.context() as patcher:
        patcher.setattr(growth_owner, "_prepare", count_prepare)
        patcher.setattr(growth_owner, "_sequence_result", count_sequence)
        batched_last = execute_candidate_mechanism_expansion_page(
            artifacts.FileSystemCAS(case.store.root),
            request,
            trust=case.trust,
            profile=profile,
            read_limits=_LIMITS,
            max_pages=4,
        )
    assert batched_last == sequential_last
    assert len(prepare_calls) == 2
    assert len(prepare_calls) < sequential_prepare_count
    assert len(sequence_calls) < sequential_sequence_count

    resumed = execute_candidate_mechanism_expansion_page(
        artifacts.FileSystemCAS(case.store.root),
        request,
        trust=case.trust,
        profile=profile,
        predecessor_ref=sequential_refs[0],
        read_limits=_LIMITS,
        max_pages=3,
    )
    assert resumed == sequential_last
    sequential_registry = read_candidate_mechanism_expansion_registry(
        artifacts.FileSystemCAS(case.store.root),
        sequential_last,
        trust=case.trust,
        profile=profile,
        read_limits=_LIMITS,
    )
    batched_registry = read_candidate_mechanism_expansion_registry(
        artifacts.FileSystemCAS(case.store.root),
        batched_last,
        trust=case.trust,
        profile=profile,
        read_limits=_LIMITS,
    )
    assert batched_registry.candidates == sequential_registry.candidates
    assert batched_registry.excluded == sequential_registry.excluded
    assert batched_registry.candidate_set_digest == sequential_registry.candidate_set_digest

    # A batch still honors the per-page byte cap when that is tighter than
    # the row-count cap. Derive a cap that admits exactly one initial row.
    wide_profile = _profile(max_page_sequences=4, max_replay_sequences=20, max_page_bytes=100_000)
    byte_store = artifacts.FileSystemCAS(case.store.root)
    prepared = growth_owner._prepare(byte_store, request, wide_profile, case.trust)
    wide_first = growth_owner._build_page(prepared, wide_profile, 0, None)
    assert len(wide_first.sequences) == 4

    def encoded_page_size(page: growth_owner._ExpansionPage) -> int:
        return len(
            canon.to_canonical_bytes(
                page.model_dump(mode="json"), canon.CanonSpec(forbid_floats=False)
            )
        )

    def with_prefix(page: growth_owner._ExpansionPage, count: int) -> growth_owner._ExpansionPage:
        stop = count
        return page.model_copy(
            update={
                "sequences": page.sequences[:count],
                "next_index": stop if stop < page.total_sequences else None,
                "remaining_sequences": page.total_sequences - stop,
                "coverage": (
                    "open_selected_sequence_space"
                    if stop < page.total_sequences
                    else "complete_selected_sequence_space"
                ),
            }
        )

    one_row_size = encoded_page_size(with_prefix(wide_first, 1))
    two_row_size = encoded_page_size(with_prefix(wide_first, 2))
    byte_profile = _profile(
        max_page_sequences=4,
        max_replay_sequences=20,
        max_page_bytes=one_row_size,
    )
    # The profile itself is persisted in each page. Recompute the exact cap
    # after substituting its byte limit, then ensure the second row cannot fit.
    byte_basis = wide_first.model_copy(update={"work_profile": byte_profile})
    one_row_size = encoded_page_size(with_prefix(byte_basis, 1))
    two_row_size = encoded_page_size(with_prefix(byte_basis, 2))
    if one_row_size != byte_profile.max_page_bytes:
        byte_profile = _profile(
            max_page_sequences=4,
            max_replay_sequences=20,
            max_page_bytes=one_row_size,
        )
        byte_basis = wide_first.model_copy(update={"work_profile": byte_profile})
        one_row_size = encoded_page_size(with_prefix(byte_basis, 1))
        two_row_size = encoded_page_size(with_prefix(byte_basis, 2))
    assert one_row_size == byte_profile.max_page_bytes
    assert two_row_size > one_row_size
    byte_last = execute_candidate_mechanism_expansion_page(
        byte_store,
        request,
        trust=case.trust,
        profile=byte_profile,
        read_limits=_LIMITS,
        max_pages=4,
    )
    byte_chain: list[growth_owner._ExpansionPage] = []
    byte_ref: artifacts.ArtifactRef | None = byte_last
    while byte_ref is not None:
        byte_page = growth_owner._load_page(byte_store, byte_ref, _LIMITS)
        assert encoded_page_size(byte_page) <= byte_profile.max_page_bytes
        byte_chain.append(byte_page)
        byte_ref = byte_page.predecessor_ref
    byte_chain.reverse()
    assert len(byte_chain) > 1
    assert len(byte_chain[0].sequences) == 1
    byte_registry = read_candidate_mechanism_expansion_registry(
        byte_store,
        byte_last,
        trust=case.trust,
        profile=byte_profile,
        read_limits=_LIMITS,
    )
    assert byte_registry.candidates == sequential_registry.candidates
    assert byte_registry.excluded == sequential_registry.excluded
    assert byte_registry.candidate_set_digest == sequential_registry.candidate_set_digest

    insufficient = _profile(max_page_sequences=1, max_replay_sequences=3, max_replay_pages=10)
    before_budget_failure: list[str] = []
    put_json = artifacts.FileSystemCAS.put_json

    def count_put(
        store: artifacts.FileSystemCAS, *args: object, **kwargs: object
    ) -> artifacts.ArtifactRef:
        before_budget_failure.append("put")
        return put_json(store, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patcher:
        patcher.setattr(artifacts.FileSystemCAS, "put_json", count_put)
        with pytest.raises(ValueError, match="replay_work_budget_exceeded"):
            execute_candidate_mechanism_expansion_page(
                artifacts.FileSystemCAS(case.store.root),
                request,
                trust=case.trust,
                profile=insufficient,
                read_limits=_LIMITS,
                max_pages=4,
            )
    assert before_budget_failure == []

    first_ref = sequential_refs[0]
    first_member, _ = case.store._paths(first_ref.artifact_id)
    first_bytes = first_member.read_bytes()
    parked = first_member.with_name(first_member.name + ".parked")
    first_member.rename(parked)
    try:
        first_member.write_bytes(b"{" + b" " * (len(first_bytes) - 1))
        with pytest.raises(ValueError):
            execute_candidate_mechanism_expansion_page(
                artifacts.FileSystemCAS(case.store.root),
                request,
                trust=case.trust,
                profile=profile,
                predecessor_ref=first_ref,
                read_limits=_LIMITS,
                max_pages=3,
            )
    finally:
        parked.replace(first_member)
    assert (
        read_candidate_mechanism_expansion_registry(
            artifacts.FileSystemCAS(case.store.root),
            sequential_last,
            trust=case.trust,
            profile=profile,
            read_limits=_LIMITS,
        )
        == sequential_registry
    )

    before_budget_failure.clear()
    first_member.rename(parked)
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(artifacts.FileSystemCAS, "put_json", count_put)
            with pytest.raises(ValueError):
                execute_candidate_mechanism_expansion_page(
                    artifacts.FileSystemCAS(case.store.root),
                    request,
                    trust=case.trust,
                    profile=profile,
                    predecessor_ref=first_ref,
                    read_limits=_LIMITS,
                    max_pages=3,
                )
    finally:
        parked.replace(first_member)
    assert before_budget_failure == []

    grammar_member, _ = case.store._paths(grammars[0].artifact_id)
    grammar_bytes = grammar_member.read_bytes()
    mutated = False
    changed_batch_page_refs: list[artifacts.ArtifactRef] = []

    def mutate_input_during_batch(
        prepared: growth_owner._PreparedExpansion, index: int
    ) -> growth_owner.CandidateMechanismSequence:
        nonlocal mutated
        result = real_sequence_result(prepared, index)
        if not mutated:
            mutated = True
            grammar_member.write_bytes(b"{" + b" " * (len(grammar_bytes) - 1))
        return result

    def record_changed_batch_page(
        store: artifacts.FileSystemCAS, *args: object, **kwargs: object
    ) -> artifacts.ArtifactRef:
        ref = put_json(store, *args, **kwargs)  # type: ignore[arg-type]
        changed_batch_page_refs.append(ref)
        return ref

    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(growth_owner, "_sequence_result", mutate_input_during_batch)
            patcher.setattr(artifacts.FileSystemCAS, "put_json", record_changed_batch_page)
            with pytest.raises(ValueError):
                execute_candidate_mechanism_expansion_page(
                    artifacts.FileSystemCAS(case.store.root),
                    request,
                    trust=case.trust,
                    profile=profile,
                    read_limits=_LIMITS,
                    max_pages=4,
                )
    finally:
        grammar_member.write_bytes(grammar_bytes)
    assert mutated
    assert len(changed_batch_page_refs) == 4
    assert all(
        ref.kind == growth_owner.CANDIDATE_MECHANISM_EXPANSION_KIND
        for ref in changed_batch_page_refs
    )


def test_completed_expansion_reaches_real_n6_and_incomplete_cannot(tmp_path: Path) -> None:
    from polisyos.runtime.quality.design_search_portfolio import (
        DesignSearchProgram,
        execute_design_search_portfolio,
        read_design_search_portfolio,
    )
    from polisyos.scientist.policy_design import FiniteProgramBudget
    from tests._helpers.design_search_portfolio import build_design_search_case

    case = build_design_search_case(tmp_path)
    legacy = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    chosen = tuple(
        candidate.source_ref
        for candidate in legacy.candidates
        if candidate.policy.policy_id in {"tax_only", "small_subsidy"}
    )
    assert len(chosen) == 2
    request = CandidateMechanismExpansionRequest.model_validate(
        {
            **legacy.request.model_dump(mode="python"),
            "grammar_refs": chosen,
            "composition_depth": 2,
        }
    )
    profile = _profile()
    first_ref = execute_candidate_mechanism_expansion_page(
        case.store, request, trust=case.trust, profile=profile
    )
    incomplete = case.request.model_copy(update={"registry_ref": first_ref})
    with pytest.raises(ValueError, match="owner_scope_required"):
        execute_design_search_portfolio(case.store, incomplete, trust=case.trust)
    with (
        candidate_mechanism_expansion_scope(profile, _LIMITS),
        pytest.raises(ValueError, match="registry_incomplete"),
    ):
        execute_design_search_portfolio(case.store, incomplete, trust=case.trust)
    final_ref = execute_candidate_mechanism_expansion_page(
        case.store,
        request,
        trust=case.trust,
        profile=profile,
        predecessor_ref=first_ref,
        read_limits=_LIMITS,
    )
    registry = read_candidate_mechanism_expansion_registry(
        case.store, final_ref, trust=case.trust, profile=profile, read_limits=_LIMITS
    )
    existing = {item.candidate_id: item for item in case.request.programs}
    programs = tuple(
        existing.get(candidate.candidate_id)
        or DesignSearchProgram(candidate_id=candidate.candidate_id, compile_reports={})
        for candidate in registry.candidates
    )
    selected = case.request.model_copy(
        update={
            "registry_ref": final_ref,
            "programs": programs,
            "budget": FiniteProgramBudget(joint_trials=1, work_units=1),
        }
    )
    with candidate_mechanism_expansion_scope(profile, _LIMITS):
        result_ref = execute_design_search_portfolio(case.store, selected, trust=case.trust)
        result = read_design_search_portfolio(case.store, result_ref, trust=case.trust)
    assert result.request.registry_ref == final_ref
    assert result.distinct_mechanisms_available > 0
    assert result.attempts == 1
    assert result.coverage == "open_selected_finite_space"
    with pytest.raises(ValueError, match="owner_scope_required"):
        read_design_search_portfolio(case.store, result_ref, trust=case.trust)


def test_parameter_budget_rejects_before_product(monkeypatch: pytest.MonkeyPatch) -> None:
    actions = tuple(
        district_funding_action(f"action_{index}", operator="income_tax", rate=".5")
        for index in range(3)
    )
    policy = district_funding_policy("bounded", *actions).model_copy(
        update={
            "parameters": [
                ParameterSpec(
                    param_id=f"rate_{index}",
                    intervention_id=action.intervention_id,
                    param_path="rate",
                    default_value=".5",
                    min_value=".1",
                    max_value=".9",
                )
                for index, action in enumerate(actions)
            ]
        }
    )

    def forbidden_product(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("parameter product started before budget admission")

    monkeypatch.setattr(registry_owner, "product", forbidden_product)
    with pytest.raises(ValueError, match="parameter_space_exceeds_materialization_limit"):
        registry_owner._grammar_parameter_variants(policy, combination_limit=5)
