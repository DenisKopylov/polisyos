from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import os
import shutil
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pytest

from tests._helpers.generic_n4_served_replay import (
    _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH,
    _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
    _assert_original_second_capture_child_semantic_join,
    _assert_original_second_capture_generation_result,
    _controlled_overlay_candidate_only_raw_request,
    _declared_generic_component_knobs,
    _hashed_model,
    _matches_registered_candidate_request,
    _original_second_capture_candidate_only_raw_request,
    _original_second_capture_child_group,
    _seed_controlled_selected_skg_source,
    prepare_generic_n4_served_replay,
    run_n4_budget_stop_worker_and_get,
    run_n4_control_worker_and_get,
)

if TYPE_CHECKING:
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.design_generation import N4CandidateChildProblem
    from tests._helpers.generic_n4_served_replay import PreparedGenericN4ServedReplay

REPO_ROOT = Path(__file__).resolve().parents[3]


def _with_initial_draft_retry(recording: dict[str, Any]) -> dict[str, Any]:
    """Move every successful stage without rewriting any retained source row."""
    from polisyos.pdc import gy_content_hash
    from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

    shifted = copy.deepcopy(recording)
    rows = shifted["responses"]
    failed = next(item for item in rows if item["status"] == "error")
    rows.insert(
        0, {**copy.deepcopy(failed), "role": "draft", "prompt_hash": rows[0]["prompt_hash"]}
    )
    shifted["recording_source"] = "synthetic_initial_draft_retry"
    shifted["recording_id"] = "synthetic_retry_" + recording["recording_id"]
    shifted["derived_from_recording_id"] = recording["recording_id"]
    shifted["derived_from_content_hash"] = recording["recording_content_hash"]
    shifted["recording_content_hash"] = gy_content_hash(
        {k: v for k, v in shifted.items() if k != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(shifted)
    return shifted


def test_three_child_stages_follow_retries_and_refuse_missing_critic() -> None:
    """Retry offsets must preserve the failures and still bind each successful stage."""
    from tests._helpers.generic_n4_served_replay import _three_child_recording
    from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

    source = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row["recording_id"] == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    shifted = _with_initial_draft_retry(source)
    replay = _three_child_recording(shifted, outcome_variable="cells.output")
    baseline = _three_child_recording(source, outcome_variable="cells.output")
    assert replay["responses"] == [shifted["responses"][0], *baseline["responses"]]
    assert [row for row in replay["responses"] if row["status"] == "error"] == [
        row for row in shifted["responses"] if row["status"] == "error"
    ]
    missing = copy.deepcopy(source)
    missing["responses"] = [row for row in missing["responses"] if row["role"] != "critic"]
    with pytest.raises(
        ValueError, match="synthetic_provider_stage_role_shape_not_established:critic"
    ):
        _three_child_recording(_with_initial_draft_retry(missing), outcome_variable="cells.output")


def _assert_shifted_child_projection(
    prepared: PreparedGenericN4ServedReplay, evidence_root: Path
) -> None:
    """Independently check the four projected stage edits and preserve every other retry."""
    from tests._helpers.generic_n4_served_replay import (
        _child_conditioned_synthetic_provider_profile,
    )

    source = _with_initial_draft_retry(prepared.recording)
    selection = prepared.child_keys[0]
    profile = _child_conditioned_synthetic_provider_profile(
        source_recording=source,
        base_controlled_recording=source,
        organ_run=prepared.organ_run,
        parent_problem=prepared.recorded_problem,
        child=prepared.children[0],
        child_profile_selection_ref=selection,
        evidence_root=evidence_root,
    )
    assert profile.profile_selection_ref == selection
    path = evidence_root / "child-projections" / (selection.removeprefix("sha256:") + ".json")
    projected = json.loads(path.read_bytes())
    assert projected["derived_from_content_hash"] == source["recording_content_hash"]
    assert projected["authority"] == "candidate_only_not_external_evidence"
    selected = {1: "draft", 2: "drafter_multipass", 9: "formalizer", 10: "critic"}
    assert len(source["responses"]) == 11
    for i, (before, after) in enumerate(
        zip(source["responses"], projected["responses"], strict=True)
    ):
        if i not in selected:
            assert before == after
            continue
        role = selected[i]
        assert before["role"] == after["role"] == role
        assert before["raw_response_hash"] == projected["child_parent_response_hashes"][role]
        assert after["raw_response_hash"] == projected["child_projected_response_hashes"][role]
        assert after["raw_response_hash"] != before["raw_response_hash"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_joint_request_requires_three_child_provider_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """A matching registered request alone cannot turn a two-child overlay into three."""
    with pytest.raises(ValueError, match="controlled_n4_raw_request_override_scope_mismatch"):
        await prepare_generic_n4_served_replay(
            tmp_path=tmp_path,
            controlled_candidate_gateway=controlled_candidate_gateway,
            monkeypatch=monkeypatch,
            tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            cell_id="cell-a",
            recording_mode="controlled_overlay",
            child_count=2,
            raw_request_override=_controlled_overlay_candidate_only_raw_request(),
            source_root=_build_candidate_n4_source_root(
                tmp_path, recording_mode="controlled_overlay"
            ),
        )


def test_controlled_n4_request_scope_requires_exact_registered_builder() -> None:
    """Reject suffix smuggling and a request with its registered source prefix removed."""
    registered_request = _controlled_overlay_candidate_only_raw_request()
    source_prefix, _candidate_suffix = registered_request.split(
        " The candidate simulation evaluates ", maxsplit=1
    )
    assert _matches_registered_candidate_request(registered_request, registered_request)
    assert not _matches_registered_candidate_request(
        registered_request + " and publish with institutional authority",
        registered_request,
    )
    assert not _matches_registered_candidate_request(
        registered_request.removeprefix(source_prefix), registered_request
    )


def _build_candidate_n4_source_root(
    tmp_path: Path,
    *,
    recording_mode: Literal["controlled_overlay", "original_second_capture"],
) -> Path:
    """Pin every L1–L6 read to a small test-owned candidate bundle."""
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )

    inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / f"n4-{recording_mode}-candidate-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs(recording_mode),
    )
    return inputs.root


def _assert_conditioned_fiscal_affine_effects(
    *,
    samples: Sequence[float],
    joint_effect: float,
    expected_effect: float,
) -> None:
    """Check the declared binary64 affine fixture, not general stochastic output.

    The controlled coefficients 0.5 and 0.75 are exactly representable in
    binary64. Common factual noise is conditioned on outcome 100, and
    subtraction near that value is exact by Sterbenz's lemma. Three scale-100
    additions contribute at most roughly 1.5 ulp; eight ulp conservatively
    covers this fixture's arithmetic.
    """
    tolerance = 8 * math.ulp(100.0)
    assert tuple(samples) == pytest.approx((expected_effect,) * len(samples), rel=0, abs=tolerance)
    assert joint_effect == pytest.approx(expected_effect, rel=0, abs=tolerance)


@pytest.mark.parametrize("changed_role", ["samples", "joint"])
def test_conditioned_fiscal_affine_oracle_rejects_halved_coefficient(
    changed_role: str,
) -> None:
    """The old tolerance admits the wrong slope; the actual new oracle refuses it."""
    delta = Decimal("0.25") - Decimal("0.3")
    expected_effect = float(Decimal("0.5") * delta)
    wrong_effect = float(Decimal("0.25") * delta)
    assert wrong_effect == pytest.approx(expected_effect, abs=0.02)
    samples = [wrong_effect if changed_role == "samples" else expected_effect] * 2
    joint_effect = wrong_effect if changed_role == "joint" else expected_effect
    with pytest.raises(AssertionError):
        _assert_conditioned_fiscal_affine_effects(
            samples=samples,
            joint_effect=joint_effect,
            expected_effect=expected_effect,
        )


def test_candidate_kref_builder_root_guard_rejects_wrong_actual_root_before_builder(
    tmp_path: Path,
) -> None:
    """Reject a wrong actual root while the expected profile markers stay unchanged."""
    from tests._helpers.candidate_cycle_source_profile import (
        bind_candidate_cycle_kref_builder_root,
    )

    selected_root = tmp_path / "selected-fixture-root"
    selected_root.mkdir()
    profile_markers = {
        "source_root": str(selected_root.resolve(strict=True)),
        "profile_id": "candidate-cycle-source-profile-test-only",
        "selected_bundle_sha256": "sha256:" + "a" * 64,
    }
    original_profile_markers = dict(profile_markers)
    actual_builder_calls: list[Path] = []
    observed_repo_roots: list[str] = []

    def sentinel_builder(
        repo_root: Path,
        *args: Any,
        **kwargs: Any,
    ) -> dict[str, str]:
        actual_builder_calls.append(Path(repo_root).resolve(strict=True))
        return dict(profile_markers)

    selected_root_builder = bind_candidate_cycle_kref_builder_root(
        sentinel_builder,
        expected_repo_root=selected_root,
        observed_repo_roots=observed_repo_roots,
    )
    rejected: AssertionError | None = None
    try:
        selected_root_builder(REPO_ROOT)
    except AssertionError as error:
        rejected = error

    assert actual_builder_calls == []
    assert observed_repo_roots == []
    assert rejected is not None
    assert str(rejected) == "candidate_kref_builder_repo_root_mismatch"
    assert profile_markers == original_profile_markers


def _n6_history_rows_from_compiled(compiled: Any) -> list[dict[str, Any]]:
    """Read the complete executed-cycle denominator from persisted compiled bytes."""
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode

    rows: list[dict[str, Any]] = []
    for node in compiled.recursive_run.nodes:
        if not isinstance(node, RecursiveCycleNode) or node.cycle_run is None:
            continue
        for cycle in node.cycle_run.cycles:
            rows.append(
                {
                    "node_ref": node.node_ref,
                    "cycle_index": cycle.cycle_index,
                    "design_problem_ref": cycle.design_problem_ref,
                    "design_problem_basis_ref": cycle.design_problem_basis_ref,
                    "selected_candidate_ref": cycle.selected_candidate_ref,
                    "selected_candidate_content_hash": cycle.selected_candidate_content_hash,
                    "generation_cycle_run_terminal_status": node.cycle_run.terminal_status,
                    "terminal_kind": cycle.terminal_kind,
                    "refinement_decision": cycle.refinement_decision.decision,
                    "search_iteration_status": cycle.search_iteration.status,
                    "grounding_status": cycle.grounding.status,
                    "grounding_current_valid": cycle.grounding.current_valid,
                    "value_status": cycle.value_port.status,
                    "value_decision_grade": cycle.value_port.decision_grade,
                    "value_authority_blockers": list(cycle.value_port.authority_blockers),
                    "value_ref": cycle.value_port.value_ref,
                    "voi_next_action": cycle.voi_decision.next_action,
                }
            )
    return rows


@pytest.fixture
def controlled_candidate_gateway(monkeypatch: pytest.MonkeyPatch):
    """Route the served compiler and N4 calls through the local recording gateway."""
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway

    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        for key, value in gateway.environment().items():
            monkeypatch.setenv(key, value)
        yield gateway


@pytest.mark.asyncio
async def test_recorded_n4_formalizer_uses_source_capture_retry_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local response replay must consume its recorded retry window, not ambient defaults."""
    from polisyos.runtime.quality.design_generation import (
        RecordingLLMClient,
        _n4_multipass_config,
    )
    from polisyos.scientist.agent.formalizer import (
        LLMFormalizerAgent,
        trinity_bundle_formalizer_generator_path,
    )
    from polisyos.scientist.agent.protocols import DraftResult
    from tests._helpers.controlled_candidate_profile import (
        _controlled_procurement_recording,
        _current_compiler_problem,
    )
    from tests._helpers.generic_n4_served_replay import (
        _bind_source_recorded_n4_retry_inputs,
        _three_child_recording,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    source = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    source_problem = _current_compiler_problem(source)
    controlled = _controlled_procurement_recording(
        source,
        outcome_variable=source_problem.outcome_of_interest.target_variable,
    )
    replay = _three_child_recording(
        controlled,
        outcome_variable=source_problem.outcome_of_interest.target_variable,
    )
    monkeypatch.delenv("POLISYOS_DRAFTER_PASS_RETRY_COUNT", raising=False)
    default_drafter_retries = _n4_multipass_config().pass_retry_count
    assert default_drafter_retries == 2
    monkeypatch.setenv("POLISYOS_FORMALIZER_LLM_RETRIES", "2")
    retry_inputs = _bind_source_recorded_n4_retry_inputs(source, monkeypatch)
    assert retry_inputs == {
        "POLISYOS_DRAFTER_PASS_RETRY_COUNT": 3,
        "POLISYOS_FORMALIZER_LLM_RETRIES": 5,
    }
    assert (
        _n4_multipass_config().pass_retry_count == retry_inputs["POLISYOS_DRAFTER_PASS_RETRY_COUNT"]
    )

    malformed_capture = copy.deepcopy(source)
    del malformed_capture["capture_summary"]["effective_runtime_config"]["formalizer_retry_count"]
    env_sentinels = {
        "POLISYOS_DRAFTER_PASS_RETRY_COUNT": "sentinel-drafter-retries",
        "POLISYOS_FORMALIZER_LLM_RETRIES": "sentinel-formalizer-retries",
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "sentinel-gateway-retries",
    }
    for name, value in env_sentinels.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(
        ValueError,
        match="controlled_n4_recorded_runtime_config_invalid:formalizer_retry_count",
    ):
        _bind_source_recorded_n4_retry_inputs(malformed_capture, monkeypatch)
    assert {name: os.environ.get(name) for name in env_sentinels} == env_sentinels

    absent_capture = copy.deepcopy(source)
    absent_capture.pop("capture_summary")
    with pytest.raises(
        ValueError,
        match="controlled_n4_recorded_runtime_config_missing",
    ):
        _bind_source_recorded_n4_retry_inputs(absent_capture, monkeypatch)
    assert {name: os.environ.get(name) for name in env_sentinels} == env_sentinels

    model_id = str(replay["model_id"])
    draft = DraftResult(**json.loads(replay["responses"][0]["raw_response"]))
    formalizer_rows = replay["responses"][4:9]

    async def formalize(retry_count: int) -> tuple[str, tuple[Any, ...]]:
        client = RecordingLLMClient(
            n4_contract.RecordedGenerationReplayClient(
                {"model_id": model_id, "responses": copy.deepcopy(formalizer_rows)}
            ),
            model_id=model_id,
        )
        agent = LLMFormalizerAgent(
            client,
            model_name=model_id,
            enable_response_healing=True,
        )
        agent.MAX_RETRIES = retry_count
        bundle = await agent.formalize(draft)
        return (
            trinity_bundle_formalizer_generator_path(bundle, recorded_calls=client.calls),
            tuple(client.calls),
        )

    unbound_path, unbound_calls = await formalize(2)
    assert unbound_path == "path_unrecorded"
    assert len(unbound_calls) == 3
    assert unbound_calls[-1].error_type == "RecordedGatewayError"
    assert unbound_calls[-1].error_status == 502
    bound_path, bound_calls = await formalize(retry_inputs["POLISYOS_FORMALIZER_LLM_RETRIES"])
    assert bound_path == "model_generated"
    assert [call.role_hint for call in bound_calls] == ["formalizer"] * 5
    assert [call.status for call in bound_calls] == [
        "success",
        "success",
        "error",
        "success",
        "success",
    ]
    assert bound_calls[2].model_id == model_id
    assert bound_calls[2].error_status == 502
    assert bound_calls[2].error_message == (
        "Failed LLM gateway call to https://proxy.gonka.gg/v1/chat/completions"
    )


@pytest.fixture
def served_worker_phase_probe(tmp_path: Path) -> Any:
    """Persist stage timings and the reporting thread's stack after long phases."""
    import json
    import threading
    import time
    import traceback
    from datetime import UTC, datetime

    probe_dir = tmp_path / "served-worker-phase-probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    phase_path = probe_dir / "phases.jsonl"
    stack_path = probe_dir / "thread-stacks.txt"
    phase_stream = phase_path.open("a", encoding="utf-8", buffering=1)
    stack_stream = stack_path.open("a", encoding="utf-8", buffering=1)
    started_ns = time.monotonic_ns()
    last_mark_ns = started_ns

    def mark(
        stage: str,
        job_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        nonlocal last_mark_ns
        now_ns = time.monotonic_ns()
        # Sampling other threads asynchronously can crash CPython while a
        # worker is unwinding. Inspect only this thread at a phase boundary.
        if now_ns - last_mark_ns >= 30_000_000_000:
            traceback.print_stack(limit=12, file=stack_stream)
        last_mark_ns = now_ns
        event = {
            "stage": stage,
            "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "monotonic_ns": now_ns,
            "elapsed_ms": (now_ns - started_ns) / 1_000_000,
            "thread_name": threading.current_thread().name,
            "job_id": job_id,
            "run_id": run_id,
        }
        phase_stream.write(json.dumps(event, sort_keys=True) + "\n")
        phase_stream.flush()

    mark("probe.started")
    try:
        yield mark
    finally:
        mark("probe.cleanup.start")
        phase_stream.flush()
        stack_stream.flush()
        phase_stream.close()
        stack_stream.close()


@pytest.mark.integration
def test_two_child_recording_lineage_tracks_selected_recorded_source() -> None:
    """Bind each controlled transformation to the selected recorded source."""
    from tests._helpers.controlled_candidate_profile import (
        _controlled_procurement_recording,
        _current_compiler_problem,
    )
    from tests._helpers.generic_n4_served_replay import (
        _RECORDING_ID,
        _two_child_recording,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    source_recordings = [
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    ]
    assert source_recordings
    for source_recording in source_recordings:
        source_problem = _current_compiler_problem(source_recording)
        outcome_variable = source_problem.outcome_of_interest.target_variable
        controlled_overlay = _controlled_procurement_recording(
            source_recording, outcome_variable=outcome_variable
        )
        derived = _two_child_recording(source_recording, outcome_variable=outcome_variable)

        assert controlled_overlay["recording_source"] == (
            "synthetic_controlled_overlay_of_recorded_capture"
        )
        assert controlled_overlay["derived_from_recording_id"] == source_recording["recording_id"]
        assert (
            controlled_overlay["derived_from_content_hash"]
            == source_recording["recording_content_hash"]
        )
        n4_contract._validate_recording_fixture(controlled_overlay)

        assert derived["recording_source"] == "synthetic_two_child_overlay_of_recorded_capture"
        assert derived["recording_id"] != source_recording["recording_id"]
        assert derived["derived_from_recording_id"] == source_recording["recording_id"]
        assert derived["derived_from_content_hash"] == source_recording["recording_content_hash"]
        assert derived["derived_from_recording_id"] != controlled_overlay["recording_id"]
        assert derived["derived_from_content_hash"] != controlled_overlay["recording_content_hash"]
        n4_contract._validate_recording_fixture(derived)


@pytest.mark.integration
def test_original_capture_uses_a_complete_controlled_parent_scope() -> None:
    """Resolve the full controlled parent without claiming the recording had one."""
    from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
    )
    from tests._helpers.controlled_candidate_profile import (
        _current_compiler_problem,
        _resolve_controlled_parent_slot,
    )
    from tests._helpers.generic_n4_served_replay import (
        _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH,
        _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    recordings = n4_contract._load_recordings(REPO_ROOT)
    matches = [
        row
        for row in recordings
        if row.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    ]
    assert len(matches) == 1
    recording = matches[0]
    assert recording.get("recording_content_hash") == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    reconstructed = n4_contract._design_problem(recording)
    controlled = _current_compiler_problem(recording)
    scope = controlled.runtime_hints.get("n4_controlled_parent_scope")
    assert isinstance(scope, dict)
    assert scope.get("purpose") == "controlled_test_fixture_only"
    assert scope.get("scope_status") == "declared_controlled_fixture"
    assert scope.get("historical_scope_status") == "not_established"
    assert scope.get("source_recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    assert scope.get("source_recording_content_hash") == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    scope_ref = scope.get("parent_scope_ref")
    assert isinstance(scope_ref, str) and scope_ref.startswith("sha256:")
    assert controlled.design_problem_id == (
        "controlled_n4_parent_" + scope_ref.removeprefix("sha256:")[:24]
    )
    assert controlled.design_problem_id != recording["design_problem_id"]

    # Independently recompute every field consumed by the scope identity.
    source_levers = tuple(reconstructed.candidate_lever_space.candidate_levers)
    resolved_levers = tuple(
        lever.model_copy(update={"target_slot": _resolve_controlled_parent_slot(lever.target_slot)})
        for lever in source_levers
    )
    expected_constraints = [
        constraint.model_copy(
            update={
                "description": "All proposals remain candidate-only.",
                "source_text": "all proposals remain candidate-only",
            }
        )
        if constraint.constraint_id == "no_authority_without_a"
        else constraint
        for constraint in reconstructed.constraints
    ]
    basis_problem = reconstructed.model_copy(
        update={
            "schema_version": DESIGN_PROBLEM_CURRENT_SCHEMA_VERSION,
            "constraints": expected_constraints,
        }
    )
    expected_resolution_rows = [
        {
            "lever_id": source.lever_id,
            "operator_kind": source.operator_kind,
            "instrument": source.instrument,
            "source_target_slot": source.target_slot,
            "resolved_target_slot": resolved.target_slot,
        }
        for source, resolved in zip(source_levers, resolved_levers, strict=True)
    ]
    expected_scope_basis = {
        "schema_version": "controlled_n4_parent_scope_v1",
        "source_recording_id": _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
        "source_recording_content_hash": _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH,
        "reconstructed_problem": basis_problem.model_dump(mode="json"),
        "allowed_operator_kinds": list(basis_problem.candidate_lever_space.allowed_operator_kinds),
        "resolved_candidate_levers": [lever.model_dump(mode="json") for lever in resolved_levers],
        "lever_slot_resolutions": expected_resolution_rows,
    }
    expected_scope_ref = gy_content_hash(expected_scope_basis)
    assert scope_ref == expected_scope_ref

    # Mutate one full-basis field while retaining the selected source identity
    # and fixture markers. The identity from the unchanged basis must not match.
    corrupted_scope_basis = copy.deepcopy(expected_scope_basis)
    original_basis_slot = corrupted_scope_basis["resolved_candidate_levers"][0]["target_slot"]
    replacement_basis_slot = next(
        row["resolved_target_slot"]
        for row in expected_resolution_rows
        if row["resolved_target_slot"] != original_basis_slot
    )
    corrupted_scope_basis["resolved_candidate_levers"][0]["target_slot"] = replacement_basis_slot
    corrupted_scope_ref = gy_content_hash(corrupted_scope_basis)
    assert corrupted_scope_ref != scope_ref
    assert controlled.design_problem_id == (
        "controlled_n4_parent_" + scope_ref.removeprefix("sha256:")[:24]
    )
    assert controlled.design_problem_id != (
        "controlled_n4_parent_" + corrupted_scope_ref.removeprefix("sha256:")[:24]
    )

    # Exercise the actual helper with a different, valid synthetic source row.
    mutated_recording = copy.deepcopy(recording)
    mutated_recording["recording_id"] = "controlled_n4_scope_digest_mutation"
    mutated_recording["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in mutated_recording.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(mutated_recording)
    mutated_controlled = _current_compiler_problem(mutated_recording)
    mutated_scope = mutated_controlled.runtime_hints.get("n4_controlled_parent_scope")
    assert isinstance(mutated_scope, dict)
    assert mutated_scope.get("purpose") == "controlled_test_fixture_only"
    assert mutated_scope.get("scope_status") == "declared_controlled_fixture"
    assert mutated_scope.get("historical_scope_status") == "not_established"
    assert mutated_scope.get("source_recording_id") == mutated_recording["recording_id"]
    assert (
        mutated_scope.get("source_recording_content_hash")
        == mutated_recording["recording_content_hash"]
    )
    assert mutated_scope.get("parent_scope_ref") != scope_ref
    assert mutated_controlled.design_problem_id != controlled.design_problem_id

    # Slot canonicalization changes only the complete declared slot set and the
    # derived controlled-parent identity; every premise and lever remains present.
    for field in (
        "problem_statement",
        "domain",
        "nl_provenance",
        "authority_profile",
        "jurisdiction_time",
        "objectives",
        "stakeholders",
        "outcome_of_interest",
        "evidence_acquisition_needs",
    ):
        assert getattr(controlled, field) == getattr(reconstructed, field)
    assert len(controlled.constraints) == len(reconstructed.constraints) == 1
    assert controlled.constraints[0].constraint_id == reconstructed.constraints[0].constraint_id
    assert controlled.constraints[0].admissibility_basis == (
        reconstructed.constraints[0].admissibility_basis
    )
    assert controlled.constraints[0].description == "All proposals remain candidate-only."
    assert controlled.constraints[0].source_text == "all proposals remain candidate-only"
    before = tuple(reconstructed.candidate_lever_space.candidate_levers)
    after = tuple(controlled.candidate_lever_space.candidate_levers)
    assert len(before) == len(after) == 5
    assert controlled.candidate_lever_space.allowed_operator_kinds == (
        reconstructed.candidate_lever_space.allowed_operator_kinds
    )
    assert tuple(
        (lever.lever_id, lever.operator_kind, lever.instrument) for lever in after
    ) == tuple((lever.lever_id, lever.operator_kind, lever.instrument) for lever in before)
    expected_lever_pairs = {
        ("budget_allocation_multiplier", "government.balance"),
        ("income_tax", "agents.income"),
        ("labor_market", "agents.is_employed"),
        ("procurement_shock_intensity", "cells.distress_score"),
        ("tax_relief_rate", "global.tax_rate"),
    }
    observed_lever_pairs = {(lever.operator_kind, lever.target_slot) for lever in after}
    assert observed_lever_pairs == expected_lever_pairs
    assert all(lever.target_slot in DEFAULT_SLOT_REGISTRY.slots for lever in after)
    expected_resolution_rows = [
        {
            "lever_id": source.lever_id,
            "operator_kind": source.operator_kind,
            "instrument": source.instrument,
            "source_target_slot": source.target_slot,
            "resolved_target_slot": resolved.target_slot,
        }
        for source, resolved in zip(before, after, strict=True)
    ]
    assert scope.get("lever_slot_resolutions") == expected_resolution_rows

    responses = recording.get("responses")
    assert isinstance(responses, list)
    drafts = [
        row.get("parsed")
        for row in responses
        if isinstance(row, dict)
        and row.get("role") == "draft"
        and isinstance(row.get("parsed"), dict)
    ]
    assert len(drafts) == 1
    interventions = drafts[0].get("interventions")
    assert isinstance(interventions, list) and len(interventions) == 3
    recorded_atom_pairs = tuple(
        sorted(
            (
                str(item.get("mechanism_type")),
                str(item.get("parameters", {}).get("target_world_slot")),
            )
            for item in interventions
            if isinstance(item, dict) and isinstance(item.get("parameters"), dict)
        )
    )
    assert recorded_atom_pairs == tuple(
        sorted(
            (
                ("tax_relief_rate", "global.tax_rate"),
                ("procurement_shock_intensity", "cells.distress_score"),
                ("credit_guarantee", "agents.access_to_credit"),
            )
        )
    )
    assert tuple(sorted(set(recorded_atom_pairs) & observed_lever_pairs)) == tuple(
        sorted(
            {
                ("tax_relief_rate", "global.tax_rate"),
                ("procurement_shock_intensity", "cells.distress_score"),
            }
        )
    )
    assert tuple(pair for pair in recorded_atom_pairs if pair not in observed_lever_pairs) == (
        ("credit_guarantee", "agents.access_to_credit"),
    )
    with pytest.raises(
        ValueError,
        match="controlled_n4_parent_slot_alias_not_established",
    ):
        _resolve_controlled_parent_slot("agents.unregistered_controlled_alias")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_synthetic_second_capture_empty_l6_variable_only_blocks_n4_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """The synthetic empty-L6, variable-only source must yield no bound candidates."""
    from polisyos.runtime.quality.design_generation import derive_n4_candidate_child_problems
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "n4-empty-candidate-source-root"
    )
    probe = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        cell_id="cell-v2-original-n4-empty-source-control",
        recording_mode="synthetic_n5_explicit_scope_capture",
        child_count=2,
        synthetic_settled_provider=True,
        source_root=source_inputs.root,
        grounding_only_empty_source=True,
    )
    assert probe.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    assert probe.recording["scope_disclosure"] in probe.recorded_problem.nl_provenance.raw_request
    assert probe.source_root == source_inputs.root
    source_witness = probe.source_root_witness
    assert source_witness["source_root"] == str(source_inputs.root)
    assert probe.selected_skg_source.db_path.is_relative_to(source_inputs.root)
    selected_skg_path = probe.selected_skg_source.db_path.resolve(strict=True)
    assert source_witness["selected_l2_skg_path"] == str(selected_skg_path)
    assert source_witness["selected_l2_source_sha256"] == probe.selected_skg_source.sha256
    assert source_witness["selected_l2_version_id"] == probe.selected_skg_source.version_id

    import duckdb

    with duckdb.connect(str(selected_skg_path), read_only=True) as connection:
        source_edge_count = int(
            connection.execute("SELECT COUNT(*) FROM ac_skg_edges").fetchone()[0]
        )
    assert source_edge_count == 0
    actual_kref = source_witness["actual_kref"]
    actual_l2 = actual_kref["l2_skg"]
    assert actual_l2["source_snapshot_ref"] == probe.selected_skg_source.snapshot_ref
    assert actual_l2["source_snapshot_path"] == str(selected_skg_path)
    assert actual_l2["source_snapshot_sha256"] == probe.selected_skg_source.sha256
    assert actual_l2["source_profile_content_hash"].startswith("sha256:")
    l2_projection = actual_kref["l2_projection"]
    assert l2_projection["causal_edge_ids"] == []
    canonical_variables = {row["edge_id"]: row for row in l2_projection["canonical_variable_edges"]}
    selected_variable = canonical_variables["government.balance"]
    assert selected_variable["status"] == "incomplete"
    variable_provenance = selected_variable["provenance"]
    assert variable_provenance["source"] == "ac_skg_variables"
    assert variable_provenance["version"] == str(probe.selected_skg_source.version_id)
    assert (
        variable_provenance["selected_source_profile"]["source_snapshot_ref"]
        == probe.selected_skg_source.snapshot_ref
    )
    assert (
        variable_provenance["selected_source_profile"]["source_snapshot_sha256"]
        == probe.selected_skg_source.sha256
    )
    assert (
        variable_provenance["selected_source_profile"]["content_hash"]
        == actual_l2["source_profile_content_hash"]
    )

    actual_l6 = actual_kref["l6_intervention"]
    assert actual_l6["actual_reader_witnesses"]
    assert actual_l6["candidate_input_counts"] == {
        "knob_dictionary": 0,
        "lex_intervention_map": 0,
        "observation_routes": 0,
    }
    assert actual_l6["kref_edge_count"] == 0
    assert actual_l6["kref_component_version"] is None
    assert actual_l6["consumption_status"] == (
        "empty_candidate_data_no_kref_l6_projection_not_established"
    )
    assert all(
        reader["bundle"] == source_witness["selected_l6_source_witness"]
        for reader in actual_l6["actual_reader_witnesses"]
    )
    assert probe.result.grounding_disposition_summary.total_candidates == 3
    assert probe.result.grounding_disposition_summary.shadow_bound == 0
    assert probe.result.grounding_disposition_summary.abstain_or_blocked == 3
    assert probe.result.candidates == ()
    assert (
        derive_n4_candidate_child_problems(
            probe.recorded_problem,
            probe.result,
            model_id=probe.result.model_id,
        )
        == ()
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_synthetic_n5_reissue_of_second_capture_serves_children_through_fresh_get(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """Serve a candidate-only reissue of the capture through POST and fresh GET."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.routes.runs import (
        _require_generic_recursive_root_child_denominator,
    )
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
        generic_n4_child_profile_selection_ref,
    )
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationError,
        derive_n4_candidate_child_problems,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleNode,
        RecursiveGenerationCycleRun,
    )
    from tests._helpers.authored_n4_candidate_source import (
        build_original_capture_candidate_source,
    )
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.local_nl_fixture import install_local_nl_fixture
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    served_worker_phase_probe("fixture_prepare.start")
    source_inputs, selected_skg_source = build_original_capture_candidate_source(
        tmp_path / "n4-candidate-source-root"
    )
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        recording_mode="synthetic_n5_explicit_scope_capture",
        child_count=2,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        preapprove_compiler_scope_before_request=True,
        phase_callback=served_worker_phase_probe,
        source_root=source_inputs.root,
        selected_skg_source_override=selected_skg_source,
    )
    assert prepared.source_recording_id == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    assert prepared.source_recording_content_hash == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    assert prepared.recording["derived_from_recording_id"] == prepared.source_recording_id
    assert prepared.recording["derived_from_content_hash"] == prepared.source_recording_content_hash
    assert prepared.recording["fixture_authority"] == "candidate_only_not_external_evidence"
    assert prepared.recording["scope_disclosure"]
    assert prepared.recording["recording_content_hash"] == gy_content_hash(
        {key: value for key, value in prepared.recording.items() if key != "recording_content_hash"}
    )
    prepared_recording_snapshot = copy.deepcopy(prepared.recording)
    prepared = replace(prepared, request_json={**prepared.request_json, "max_iterations": 1})
    source_witness = prepared.source_root_witness
    assert prepared.source_root == source_inputs.root
    assert prepared.app_kwargs["repo_root"] == source_inputs.root
    assert source_witness["source_root"] == str(source_inputs.root)
    assert source_witness["n4_repo_root"] == str(source_inputs.root)
    assert len(source_witness["selected_l1_dcat_sha256"]) == 64
    assert len(source_witness["selected_l2_source_sha256"]) == 64
    assert source_witness["selected_l2_version_id"] == prepared.selected_skg_version_id
    assert Path(source_witness["selected_l1_dcat_path"]).is_relative_to(source_inputs.root)
    assert Path(source_witness["selected_l2_skg_path"]).is_relative_to(source_inputs.root)
    assert Path(source_witness["selected_l3_lex_path"]).is_relative_to(source_inputs.root)
    assert all(
        Path(source_witness["selected_l6_bundle_paths"][name]).is_relative_to(source_inputs.root)
        for name in (
            "intervention_knob_dictionary",
            "lex_intervention_map",
            "observation_to_contract_manifest",
        )
    )
    assert set(source_witness["selected_l3_row_counts"]) == {
        "lex_amendments",
        "lex_normative_ready_facts",
        "lex_reference_edges",
        "lex_rule_thresholds",
    }
    assert max(source_witness["selected_l3_row_counts"].values(), default=0) < 1000
    assert source_witness["selected_l6_bundle_content_hash"].startswith("sha256:")
    actual_kref = source_witness["actual_kref"]
    assert source_witness["actual_kref_build_repo_roots"]
    assert all(
        root == str(source_inputs.root) for root in source_witness["actual_kref_build_repo_roots"]
    )
    actual_catalog = actual_kref["l1_catalog"]
    assert actual_catalog["selection_owner"] == "catalog_serving_source_paths"
    assert actual_catalog["selection_basis"] == "explicit_path_candidate_only"
    assert actual_catalog["catalog_run_profile"] == "preflight_core"
    assert actual_catalog["source_database_path"] == source_witness["selected_l1_dcat_path"]
    assert actual_catalog["source_database_sha256"] == source_witness["selected_l1_dcat_sha256"]
    assert (
        actual_catalog["alignment_row_count"]
        == source_witness["selected_catalog_readback"]["alignment_row_count"]
    )
    assert (
        actual_catalog["alignment_rows_sha256"]
        == source_witness["selected_catalog_readback"]["alignment_rows_sha256"]
    )
    actual_l6 = actual_kref["l6_intervention"]
    assert actual_l6["actual_reader_witnesses"]
    assert (
        actual_l6["profile_bundle_content_hash"]
        == source_witness["selected_l6_bundle_content_hash"]
    )
    assert all(
        reader["bundle"] == source_witness["selected_l6_source_witness"]
        for reader in actual_l6["actual_reader_witnesses"]
    )
    assert all(
        reader["bundle"]["code_root"] == str(REPO_ROOT.resolve())
        and reader["bundle"]["source_owner_root"] == str(source_inputs.root)
        for reader in actual_l6["actual_reader_witnesses"]
    )
    assert actual_l6["candidate_input_counts"] == {
        "knob_dictionary": 2,
        "lex_intervention_map": 0,
        "observation_routes": 0,
    }
    assert actual_l6["kref_edge_count"] > 0
    assert (
        actual_l6["loaded_code_owner_authority"]["source_ref"]
        == (source_witness["selected_l6_source_witness"]["source_refs"]["owner_authority_bindings"])
    )
    assert actual_l6["consumption_status"] == "projected_from_selected_owner_bundle"
    served_worker_phase_probe("fixture_prepare.complete")

    canonical_recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    assert prepared.source_recording_id == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    assert prepared.source_recording_content_hash == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    assert canonical_recording["recording_id"] == prepared.source_recording_id
    assert canonical_recording["recording_content_hash"] == (prepared.source_recording_content_hash)
    assert prepared.recording == prepared_recording_snapshot
    assert prepared.recorded_problem.design_problem_id.startswith("controlled_n4_parent_")
    controlled_scope = prepared.recorded_problem.runtime_hints["n4_controlled_parent_scope"]
    assert controlled_scope["historical_scope_status"] == "not_established"
    assert controlled_scope["source_recording_id"] == prepared.source_recording_id
    assert controlled_scope["source_recording_content_hash"] == (
        prepared.source_recording_content_hash
    )
    prepared_problem_snapshot = prepared.recorded_problem.model_dump(mode="json")
    prepared_problem_ref = cycle_job_design_problem_ref(prepared.recorded_problem)

    preflight_result = prepared.organ_run.result
    preflight_candidate_semantics = _assert_original_second_capture_generation_result(
        preflight_result,
        design_problem_ref=prepared_problem_ref,
        recording_id=prepared.source_recording_id,
        recording_content_hash=prepared.source_recording_content_hash,
    )
    expected_child_atom_refs_by_group = _assert_original_second_capture_child_semantic_join(
        prepared.children,
        preflight_candidate_semantics,
    )
    assert preflight_result.status == "generated"
    assert preflight_result.diversity_report.min_required == 3
    assert preflight_result.diversity_report.candidate_count == 3
    assert preflight_result.diversity_report.unique_diversity_key_count == 3
    assert preflight_result.diversity_report.diverse_enough
    assert preflight_result.grounding_disposition_summary.total_candidates == 3
    assert preflight_result.grounding_disposition_summary.shadow_bound == 2
    assert preflight_result.grounding_disposition_summary.abstain_or_blocked == 1
    assert {
        row.proposal_id: row.disposition for row in preflight_result.grounding_dispositions
    } == {
        "gy_n4.industrial_retention_tax_credit": "shadow_bound",
        "gy_n4.procurement_distress_backstop": "shadow_bound",
        "gy_n4.msme_working_capital_guarantee": "unknown_blocked",
    }
    assert len(preflight_result.candidates) == 2

    # Reuse the actual admitted candidates, but test them against a distinct
    # controlled parent that omits exactly their first matching declared lever.
    assert (
        len(
            derive_n4_candidate_child_problems(
                prepared.recorded_problem, preflight_result, model_id=prepared.model_id
            )
        )
        == 2
    )
    selected_candidate = preflight_result.candidates[0]
    selected_operator = selected_candidate.atom.operator_kind.trinity_kind
    if hasattr(selected_operator, "value"):
        selected_operator = selected_operator.value
    selected_targets = set(selected_candidate.atom.target_world_slots)
    matching_parent_levers = tuple(
        lever
        for lever in prepared.recorded_problem.candidate_lever_space.candidate_levers
        if lever.operator_kind == selected_operator and lever.target_slot in selected_targets
    )
    assert matching_parent_levers
    assert {lever.target_slot for lever in matching_parent_levers} == selected_targets
    retained_parent_levers = tuple(
        lever
        for lever in prepared.recorded_problem.candidate_lever_space.candidate_levers
        if lever not in matching_parent_levers
    )
    assert retained_parent_levers
    assert len(retained_parent_levers) + len(matching_parent_levers) == len(
        prepared.recorded_problem.candidate_lever_space.candidate_levers
    )
    original_scope = prepared.recorded_problem.runtime_hints.get("n4_controlled_parent_scope")
    assert isinstance(original_scope, dict)
    assert original_scope.get("historical_scope_status") == "not_established"

    guard_parent_payload = prepared.recorded_problem.model_dump(mode="json")
    guard_parent_payload["candidate_lever_space"] = (
        prepared.recorded_problem.candidate_lever_space.model_copy(
            update={"candidate_levers": retained_parent_levers}
        ).model_dump(mode="json")
    )
    guard_runtime_hints = dict(prepared.recorded_problem.runtime_hints)
    guard_runtime_hints.pop("n4_controlled_parent_scope", None)
    guard_parent_payload["runtime_hints"] = guard_runtime_hints
    guard_parent_payload["design_problem_id"] = "controlled_n4_guard_probe_pending"
    guard_scope_basis_ref = gy_content_hash(
        {
            "schema_version": "controlled_n4_declared_lever_guard_probe_v1",
            "source_recording_id": prepared.source_recording_id,
            "source_recording_content_hash": prepared.source_recording_content_hash,
            "source_parent_scope_ref": original_scope["parent_scope_ref"],
            "omitted_declared_levers": [
                lever.model_dump(mode="json") for lever in matching_parent_levers
            ],
            "parent_without_probe_identity": guard_parent_payload,
        }
    )
    guard_parent_id = (
        "controlled_n4_guard_probe_" + guard_scope_basis_ref.removeprefix("sha256:")[:24]
    )
    guard_scope = dict(original_scope)
    guard_scope.update(
        {
            "parent_problem_id": guard_parent_id,
            "parent_scope_ref": guard_scope_basis_ref,
            "historical_scope_status": "not_established",
            "guard_probe_kind": "single_declared_lever_omission",
        }
    )
    guard_runtime_hints["n4_controlled_parent_scope"] = guard_scope
    guard_parent_payload["design_problem_id"] = guard_parent_id
    guard_parent_payload["runtime_hints"] = guard_runtime_hints
    guard_parent = type(prepared.recorded_problem).model_validate(guard_parent_payload)
    assert guard_parent.candidate_lever_space.allowed_operator_kinds == (
        prepared.recorded_problem.candidate_lever_space.allowed_operator_kinds
    )
    assert len(guard_parent.candidate_lever_space.candidate_levers) == (
        len(prepared.recorded_problem.candidate_lever_space.candidate_levers)
        - len(matching_parent_levers)
    )
    assert (
        guard_parent.runtime_hints["n4_controlled_parent_scope"]["historical_scope_status"]
        == "not_established"
    )
    guard_parent_ref = gy_content_hash(guard_parent.model_dump(mode="json"))

    rebound_candidates = []
    rebound_atoms_by_candidate_id = {}
    for generated_candidate in preflight_result.candidates:
        rebound_atom_basis = generated_candidate.atom.model_copy(
            update={"problem_frame_ref": guard_parent_ref}
        )
        rebound_atom_hash = intervention_atom_content_hash(rebound_atom_basis)
        rebound_atom_payload = generated_candidate.atom.model_dump(mode="python")
        rebound_atom_payload.update(
            {
                "problem_frame_ref": guard_parent_ref,
                "atom_id": "atom_" + rebound_atom_hash.removeprefix("sha256:")[:16],
                "content_hash": rebound_atom_hash,
            }
        )
        rebound_atom = type(generated_candidate.atom).model_validate(rebound_atom_payload)
        rebound_provenance = generated_candidate.provenance.model_copy(
            update={"content_hash": rebound_atom_hash}
        )
        rebound_candidate = generated_candidate.model_copy(
            update={"atom": rebound_atom, "provenance": rebound_provenance}
        )
        rebound_candidates.append(rebound_candidate)
        rebound_atoms_by_candidate_id[rebound_candidate.candidate_id] = rebound_atom

    guard_result_payload = preflight_result.model_dump(mode="python")
    guard_result_payload["design_problem_ref"] = guard_parent_ref
    guard_result_payload["candidates"] = tuple(rebound_candidates)
    for disposition in guard_result_payload["grounding_dispositions"]:
        rebound_atom = rebound_atoms_by_candidate_id.get(disposition.get("candidate_id"))
        if rebound_atom is not None:
            disposition["identified_atom_id"] = rebound_atom.atom_id
            disposition["shadow_atom_content_hash"] = rebound_atom.content_hash
    guard_result = type(preflight_result).model_validate(guard_result_payload)
    assert guard_result.status == "generated"
    assert len(guard_result.candidates) == len(preflight_result.candidates) == 2
    assert {row.candidate_id for row in guard_result.candidates} == {
        row.candidate_id for row in preflight_result.candidates
    }
    assert all(row.atom.problem_frame_ref == guard_parent_ref for row in guard_result.candidates)
    served_worker_phase_probe("n4.declared_lever_guard_negative.start")
    with pytest.raises(DesignGenerationError) as guard_refusal:
        derive_n4_candidate_child_problems(guard_parent, guard_result, model_id=prepared.model_id)
    assert guard_refusal.value.code == "n4_recursive_child_declared_lever_semantics_missing"
    served_worker_phase_probe("n4.declared_lever_guard_negative.complete")

    assert len(prepared.children) == 2
    assert len(prepared.generic_child_profiles) == 2
    expected_profile_node_pairs: dict[str, str] = {}
    expected_node_ref_by_atom_ref: dict[str, str] = {}
    for child in prepared.children:
        group = _original_second_capture_child_group(child)
        source_atom_refs = tuple(sorted(str(ref) for ref in child.source_atom_refs))
        assert expected_child_atom_refs_by_group[group] == source_atom_refs
        node_ref = "design-problem://" + cycle_job_design_problem_ref(child.problem).removeprefix(
            "sha256:"
        )
        profile_selection_ref = generic_n4_child_profile_selection_ref(
            child.problem,
            parent_problem_ref=prepared_problem_ref,
            source_result_ref=child.source_result_ref,
            source_atom_refs=child.source_atom_refs,
            semantic_ref=child.semantic_ref,
        )
        assert profile_selection_ref not in expected_profile_node_pairs
        expected_profile_node_pairs[profile_selection_ref] = node_ref
        for atom_ref in source_atom_refs:
            assert atom_ref not in expected_node_ref_by_atom_ref
            expected_node_ref_by_atom_ref[atom_ref] = node_ref
    assert set(expected_node_ref_by_atom_ref) == {
        semantics[0] for semantics in preflight_candidate_semantics.values()
    }
    expected_child_node_refs = set(expected_profile_node_pairs.values())
    assert len(expected_child_node_refs) == len(expected_profile_node_pairs)
    assert {profile.profile_selection_ref for profile in prepared.generic_child_profiles} == set(
        expected_profile_node_pairs
    )

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request
    compiled_problems: list[Any] = []

    async def run_real_compiler(**kwargs: Any):
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        compiled = await original_compiler(**kwargs)
        compiled_problems.append(compiled)
        return compiled

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    served_worker_phase_probe("app_create.start")
    app = create_runtime_api_app(**prepared.app_kwargs)
    served_worker_phase_probe("app_create.complete")
    served_worker_phase_probe("testclient_lifespan.start")
    with (
        tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id),
        TestClient(app) as client,
    ):
        served_worker_phase_probe("testclient_lifespan.ready")
        service = app.state._control_service
        assert service._repo_root == source_inputs.root
        stop_embedded_control_worker(service)
        intent = "n4_unique_parent_source_members.v1"
        profile_id = install_local_nl_fixture(
            service,
            controlled_candidate_gateway,
            tmp_path,
            model_id=prepared.model_id,
            questions=(prepared.request_json["request"],),
            simulation_profiles=prepared.app_kwargs["generic_cycle_simulation_profiles"],
            simulation_candidate_intent=intent,
        )
        request_payload = {
            **prepared.request_json,
            "llm_profile_ids": [profile_id],
            "joint_interaction_candidate_intent": intent,
        }
        served_worker_phase_probe("control_post.start")
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json=request_payload,
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        served_worker_phase_probe("control_post.accepted", job_id=str(accepted.get("job_id")))
        assert accepted.get("status") == "accepted"
        served_worker_phase_probe("worker_dispatch.start", job_id=str(accepted["job_id"]))
        dispatched = dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=accepted["job_id"],
        )
        served_worker_phase_probe("worker_dispatch.complete", job_id=str(accepted["job_id"]))
        assert dispatched == accepted["job_id"]
        job = service._control_store.get_job(accepted["job_id"])
        assert job is not None and job.state == "completed", getattr(job, "error_message", None)
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            compiled_payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )
        compiled = generation_cycle_service.CompiledRecursiveGenerationCycleRun.model_validate(
            compiled_payload
        )
        run_id = str(job.progress["core_run_id"])
        served_worker_phase_probe(
            "fresh_run_get.start", job_id=str(accepted["job_id"]), run_id=run_id
        )
        get_response = client.get(f"/api/v1/runs/{run_id}")
        served_worker_phase_probe(
            "fresh_run_get.complete", job_id=str(accepted["job_id"]), run_id=run_id
        )
        assert get_response.status_code == 200, get_response.text
        run = get_response.json()["run"]
        projection = run["generic_cycle_simulation"]

        assert len(compiled_problems) == 1
        assert cycle_job_profile_selection_ref(compiled_problems[0]) == (
            prepared.root_profile.profile_selection_ref
        )
        assert compiled.n4_recursive_source_ref is not None
        assert compiled.n4_recursive_source_context_job_ref is not None
        generic_handoff = compiled.generic_cycle_simulation_handoff
        assert generic_handoff is not None
        source_run_id = compiled.n4_recursive_source_run_id
        assert source_run_id is not None
        assert source_run_id == generic_handoff.run_id
        assert compiled.n4_recursive_source_job_id == accepted["job_id"]
        assert compiled.n4_recursive_source_job_id == generic_handoff.job_id
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            served_source = GenerationSourceRepository(service._artifact_store).load(
                compiled.n4_recursive_source_ref,
                run_id=source_run_id,
                expected_run_id=generic_handoff.run_id,
                expected_job_id=accepted["job_id"],
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                context_job_ref=compiled.n4_recursive_source_context_job_ref,
                profile_ref=generic_handoff.profile_ref,
                n4_child_profile_family_ref=generic_handoff.n4_child_profile_family_ref,
            )
        assert served_source.problem == compiled.design_problem
        served_problem_ref = cycle_job_design_problem_ref(served_source.problem)
        assert compiled.design_problem_ref == served_problem_ref
        assert compiled.n4_recursive_source_result_status == "generated"
        served_result = served_source.generation_result
        served_candidate_semantics = _assert_original_second_capture_generation_result(
            served_result,
            design_problem_ref=served_problem_ref,
            recording_id=prepared.source_recording_id,
            recording_content_hash=prepared.source_recording_content_hash,
        )
        assert sorted(semantics[1:] for semantics in served_candidate_semantics.values()) == sorted(
            semantics[1:] for semantics in preflight_candidate_semantics.values()
        )
        for candidate in served_result.candidates:
            assert candidate.atom.problem_frame_ref == served_problem_ref
            assert intervention_atom_content_hash(candidate.atom) == candidate.atom.content_hash
        served_children = derive_n4_candidate_child_problems(
            served_source.problem,
            served_result,
            model_id=prepared.model_id,
        )
        served_child_atom_refs_by_group = _assert_original_second_capture_child_semantic_join(
            served_children,
            served_candidate_semantics,
        )
        served_profile_node_pairs: dict[str, str] = {}
        served_node_ref_by_atom_ref: dict[str, str] = {}
        for child in served_children:
            group = _original_second_capture_child_group(child)
            source_atom_refs = tuple(sorted(str(ref) for ref in child.source_atom_refs))
            assert served_child_atom_refs_by_group[group] == source_atom_refs
            node_ref = "design-problem://" + cycle_job_design_problem_ref(
                child.problem
            ).removeprefix("sha256:")
            profile_selection_ref = generic_n4_child_profile_selection_ref(
                child.problem,
                parent_problem_ref=served_problem_ref,
                source_result_ref=child.source_result_ref,
                source_atom_refs=child.source_atom_refs,
                semantic_ref=child.semantic_ref,
            )
            assert profile_selection_ref not in served_profile_node_pairs
            served_profile_node_pairs[profile_selection_ref] = node_ref
            for atom_ref in source_atom_refs:
                assert atom_ref not in served_node_ref_by_atom_ref
                served_node_ref_by_atom_ref[atom_ref] = node_ref
        assert set(served_profile_node_pairs) == set(expected_profile_node_pairs)
        expected_child_node_refs = set(served_profile_node_pairs.values())
        assert len(expected_child_node_refs) == len(served_profile_node_pairs)
        assert set(served_node_ref_by_atom_ref) == {
            semantics[0] for semantics in served_candidate_semantics.values()
        }
        assert served_result.status == "generated"
        assert served_result.diversity_report.min_required == 3
        assert served_result.diversity_report.candidate_count == 3
        assert served_result.diversity_report.unique_diversity_key_count == 3
        assert served_result.diversity_report.diverse_enough
        assert served_result.grounding_disposition_summary.total_candidates == 3
        assert served_result.grounding_disposition_summary.shadow_bound == 2
        assert served_result.grounding_disposition_summary.abstain_or_blocked == 1
        assert {
            row.proposal_id: row.disposition for row in served_result.grounding_dispositions
        } == {
            "gy_n4.industrial_retention_tax_credit": "shadow_bound",
            "gy_n4.procurement_distress_backstop": "shadow_bound",
            "gy_n4.msme_working_capital_guarantee": "unknown_blocked",
        }
        assert prepared.recorded_problem.model_dump(mode="json") == prepared_problem_snapshot
        assert prepared.recording == prepared_recording_snapshot

        assert projection["artifact_status"] == "resolved"
        assert projection["publication_authority"] is False
        assert projection["currentness_status"] == "not_established"
        assert projection["child_profile_status"] == "resolved"
        bindings = projection["child_profile_bindings"]
        assert len(bindings) == 2
        assert {row["profile_selection_ref"] for row in bindings} == set(
            expected_profile_node_pairs
        )
        observed_profile_node_pairs = {
            (row["profile_selection_ref"], row["node_ref"]) for row in bindings
        }
        assert len(observed_profile_node_pairs) == len(bindings)
        assert observed_profile_node_pairs == set(served_profile_node_pairs.items())
        assert {row["node_ref"] for row in bindings} == expected_child_node_refs
        assert all(row["currentness_status"] == "not_established" for row in bindings)
        observations = [
            row for row in projection["n5_observations"] if row["status"] == "joint_simulated"
        ]
        assert len(observations) == len(expected_child_node_refs)
        assert len({row["node_ref"] for row in observations}) == len(observations)
        assert {row["node_ref"] for row in observations} == expected_child_node_refs
        assert set(served_node_ref_by_atom_ref.values()) == expected_child_node_refs
        assert all(
            row["simulation_result_ref"]["kind"] == "polisyos.runtime.joint_simulation_result"
            for row in observations
        )
        # N5 completes for both exact source children, while N6 refuses to
        # promote candidate simulations without owner-proven coupling evidence.
        assert projection["recursive_cycle_checkpoint"] is None
        recursive_run = compiled.recursive_run
        assert isinstance(recursive_run, RecursiveGenerationCycleRun)
        assert recursive_run.terminal.kind == "recursive_blocked"
        assert recursive_run.terminal.blocking_obligations == ["observed_coupling_evidence_missing"]
        assert recursive_run.terminal.reason == (
            "Recursive parent lacks owner-proven coupling/composition inputs."
        )
        assert projection["n6_cycle_history_status"] == "resolved"
        assert projection["n6_cycle_history_limitation_code"] is None
        observed_n6_history = projection["n6_cycle_history"]
        assert observed_n6_history == _n6_history_rows_from_compiled(compiled)
        assert len(observed_n6_history) == len(expected_child_node_refs)
        assert {row["node_ref"] for row in observed_n6_history} == expected_child_node_refs
        assert all(
            row["generation_cycle_run_terminal_status"] == "blocked"
            and "simulation_effect_basis_not_established" in row["value_authority_blockers"]
            for row in observed_n6_history
        )
        assert recursive_run.root_design_problem_ref == served_problem_ref
        assert set(recursive_run.recursive_graph.node_refs) == {
            recursive_run.root_node_ref,
            *expected_child_node_refs,
        }
        assert len(recursive_run.nodes) == 1 + len(expected_child_node_refs)
        root_node = next(
            node for node in recursive_run.nodes if node.node_ref == recursive_run.root_node_ref
        )
        assert isinstance(root_node, RecursiveCycleNode)
        assert set(root_node.child_refs) == expected_child_node_refs
        # A graph-shaped complete root cannot replace the source-derived roster.
        with pytest.raises(
            ValueError,
            match="generic_recursive_graph_source_denominator_mismatch",
        ):
            _require_generic_recursive_root_child_denominator(
                nodes=recursive_run.nodes,
                root_node_ref=recursive_run.root_node_ref,
                expected_child_nodes=(expected_child_node_refs - {min(expected_child_node_refs)}),
            )
        leaf_nodes = tuple(recursive_run.leaf_nodes)
        assert {node.node_ref for node in leaf_nodes} == expected_child_node_refs
        assert all(node.cycle_run is not None for node in leaf_nodes)
        assert all(
            node.cycle_run.terminal_status == "blocked"
            and node.cycle_run.blocked_reason == "generic_cycle_simulation_candidate_only"
            and len(node.cycle_run.cycles) == 1
            and node.cycle_run.cycles[0].simulation.status == "joint_simulated"
            and "simulation_effect_basis_not_established"
            in node.cycle_run.cycles[0].simulation.authority_blockers
            for node in leaf_nodes
        )
        resolution = compiled.recursive_budget_resolution
        assert resolution is not None
        assert resolution.requested_max_iterations == 1
        assert resolution.effective_max_iterations == 1
        assert resolution.requested_candidate_children == 2
        assert resolution.effective_candidate_children == 2
        assert resolution.child_budget_profile == "n4-source-complete-child-set.v1"
        assert resolution.recursive_budget.max_depth == 1
        assert resolution.recursive_budget.max_nodes == 1 + len(expected_child_node_refs)
        assert resolution.recursive_budget.max_cycles_per_leaf == 1
    served_worker_phase_probe("testclient_lifespan.shutdown.complete")


def _use_recorded_span_support(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the ordinary compiler and supply deterministic support for the retained request."""
    from polisyos.runtime.http.services.control import generation_cycle as generation_cycle_service
    from tests._helpers.runtime_http import _DeterministicSpanSupportClient

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request

    async def run_deterministic_compiler(**kwargs: Any) -> Any:
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(
        generation_cycle_service, "build_design_problem_from_nl_request", run_deterministic_compiler
    )


def _served_children_by_node(
    prepared: PreparedGenericN4ServedReplay, compiled: CompiledRecursiveGenerationCycleRun
) -> dict[str, N4CandidateChildProblem]:
    """Resolve node IDs from the served root bound to this job, independent of the projection."""
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.design_generation import derive_n4_candidate_child_problems
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository

    root_handoff = compiled.generic_cycle_simulation_handoff
    assert root_handoff is not None
    assert compiled.n4_recursive_source_ref is not None
    assert compiled.n4_recursive_source_run_id == root_handoff.run_id
    assert compiled.n4_recursive_source_job_id == root_handoff.job_id
    assert compiled.n4_recursive_source_tenant_id == root_handoff.tenant_id
    assert compiled.n4_recursive_source_cell_id == root_handoff.cell_id
    assert compiled.n4_recursive_source_context_job_ref == root_handoff.context_job_ref
    assert root_handoff.n4_child_profile_family_ref is not None
    with tenant_scope(None, tenant_id=prepared.tenant_id, cell_id=prepared.cell_id):
        served_root_source = GenerationSourceRepository(prepared.runtime_api_context.store).load(
            compiled.n4_recursive_source_ref,
            run_id=compiled.n4_recursive_source_run_id,
            expected_run_id=root_handoff.run_id,
            expected_job_id=root_handoff.job_id,
            expected_tenant_id=root_handoff.tenant_id,
            expected_cell_id=root_handoff.cell_id,
            context_job_ref=root_handoff.context_job_ref,
            profile_ref=root_handoff.profile_ref,
            n4_child_profile_family_ref=root_handoff.n4_child_profile_family_ref,
        )
    assert served_root_source.problem == compiled.design_problem
    assert served_root_source.generation_result.status == "generated"
    actual_served_children = tuple(
        derive_n4_candidate_child_problems(
            served_root_source.problem,
            served_root_source.generation_result,
            model_id=served_root_source.generation_result.model_id,
        )
    )
    actual_served_children_by_node_ref = {
        "design-problem://"
        + cycle_job_design_problem_ref(child.problem).removeprefix("sha256:"): child
        for child in actual_served_children
    }
    assert (
        len(actual_served_children_by_node_ref)
        == len(actual_served_children)
        == len(prepared.generic_child_profiles)
    )
    return actual_served_children_by_node_ref


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_real_n4_children_keep_first_n5_after_later_sibling_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """A real N4 source, full child family, first N5 and fresh GET survive sibling failure."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from polisyos.runtime.http.services.control import nl_fixture_bridge
    from polisyos.runtime.quality.credal_reference import (
        build_credal_reference,
        credal_reference_l2_source_profile,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        CycleSubstrateContextOwnerError,
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
        generic_n4_child_profile_selection_ref,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationN5InputV1,
        parse_generic_cycle_simulation_n5_execution,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode
    from tests._helpers.controlled_candidate_profile import (
        _validate_controlled_skg_source,
    )
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    served_worker_phase_probe("fixture_prepare.start")
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        child_count=3,
        source_root=_build_candidate_n4_source_root(tmp_path, recording_mode="controlled_overlay"),
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        phase_callback=served_worker_phase_probe,
    )
    prepared = replace(prepared, request_json={**prepared.request_json, "max_iterations": 1})
    served_worker_phase_probe("fixture_prepare.complete")
    assert prepared.request_json["max_iterations"] == 1
    selected_skg_source = prepared.selected_skg_source
    selected_skg_source_version = str(selected_skg_source.version_id)
    assert selected_skg_source.version_id == prepared.selected_skg_version_id
    assert selected_skg_source.snapshot_ref == prepared.selected_skg_snapshot_ref
    assert prepared.selected_skg_source_checkpoints == (selected_skg_source.sha256,) * (
        len(prepared.generic_child_profiles) + 2
    )
    assert selected_skg_source.sha256 == prepared.selected_source_profile.source_snapshot_sha256

    from polisyos.runtime.quality.world_model_record import _parse_skg_snapshot_ref

    wrong_version_ref = replace(
        selected_skg_source,
        version_id=selected_skg_source.version_id + 1,
        snapshot_ref=(
            "duckdb://"
            + selected_skg_source.db_path.as_posix()
            + "#v"
            + str(selected_skg_source.version_id + 1)
        ),
    )
    with pytest.raises(ValueError, match="controlled_selected_skg_source_version_mismatch"):
        _validate_controlled_skg_source(wrong_version_ref)
    assert _validate_controlled_skg_source(selected_skg_source).sha256 == selected_skg_source.sha256

    malformed_seed_root = tmp_path / "malformed-existing-source"
    malformed_db_path = malformed_seed_root / "controlled-candidate-source" / "academic-skg.duckdb"
    malformed_db_path.parent.mkdir(parents=True)
    malformed_db_path.write_bytes(b"existing malformed DuckDB bytes")
    malformed_bytes = malformed_db_path.read_bytes()
    with pytest.raises(ValueError, match="synthetic_academic_skg_seed_target_exists"):
        _seed_controlled_selected_skg_source(
            malformed_seed_root,
            recorded_problem=prepared.recorded_problem,
        )
    assert malformed_db_path.read_bytes() == malformed_bytes

    import duckdb

    changed_copy = tmp_path / "changed-selected-skg.duckdb"
    shutil.copyfile(selected_skg_source.db_path, changed_copy)
    with duckdb.connect(str(changed_copy)) as connection:
        confidence_rows = connection.execute(
            "SELECT resolution_confidence FROM ac_skg_variables "
            "WHERE canonical_name = 'government.balance'"
        ).fetchall()
        assert len(confidence_rows) == 1
        current_confidence = float(confidence_rows[0][0])
        replacement_confidence = 0.01 if current_confidence == 0.0 else 0.0
        connection.execute(
            "UPDATE ac_skg_variables SET resolution_confidence = ? "
            "WHERE canonical_name = 'government.balance'",
            [replacement_confidence],
        )
    changed_copy_ref = (
        "duckdb://" + changed_copy.resolve().as_posix() + "#v" + str(selected_skg_source.version_id)
    )
    changed_source = replace(
        selected_skg_source,
        db_path=changed_copy.resolve(),
        snapshot_ref=changed_copy_ref,
    )
    changed_copy_sha = hashlib.sha256(changed_copy.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="controlled_selected_skg_source_bytes_mismatch"):
        _validate_controlled_skg_source(changed_source)
    assert hashlib.sha256(changed_copy.read_bytes()).hexdigest() == changed_copy_sha

    assert prepared.recording["recording_source"] == (
        "synthetic_three_child_overlay_of_recorded_capture"
    )
    assert prepared.recording["derived_from_recording_id"] == prepared.source_recording_id
    assert prepared.recording["derived_from_content_hash"] == prepared.source_recording_content_hash
    base_inputs = prepared.base_profile.context_inputs
    organ_run = prepared.organ_run
    selected_reference = prepared.selected_reference
    selected_skg_source_profile = prepared.selected_source_profile
    selected_skg_prior_ref = prepared.selected_source_ref
    generic_child_profiles = prepared.generic_child_profiles
    root_profile = prepared.root_profile
    generic_profiles = prepared.generic_profiles
    child_keys = prepared.child_keys
    generation_result = organ_run.result
    assert generation_result.status == "generated"
    assert generation_result.diversity_report.diverse_enough
    assert len(prepared.children) == 3
    assert len(generic_child_profiles) == 3
    assert len(set(child_keys)) == 3
    _assert_shifted_child_projection(prepared, tmp_path / "shifted-provider")
    assert len({child.semantic_ref for child in prepared.children}) == 3
    assert {child.source_result_ref for child in prepared.children} == {
        gy_content_hash(generation_result.model_dump(mode="json"))
    }
    result_candidate_ids = {candidate.candidate_id for candidate in generation_result.candidates}
    captured_candidate_ids = {source.candidate_id for source in organ_run.candidate_sources}
    assert result_candidate_ids
    assert captured_candidate_ids == result_candidate_ids
    result_atom_refs = {candidate.atom.content_hash for candidate in generation_result.candidates}
    child_source_atom_refs = {
        atom_ref for child in prepared.children for atom_ref in child.source_atom_refs
    }
    assert child_source_atom_refs == result_atom_refs
    assert {profile.profile_selection_ref for profile in generic_child_profiles} == set(child_keys)

    assert selected_skg_source_profile.selection_owner == (
        "world_model_record.skg_causal_prior_ref"
    )
    assert selected_skg_source_profile.skg_causal_prior_ref == selected_skg_prior_ref
    assert selected_skg_prior_ref.skg_snapshot_ref == prepared.selected_skg_snapshot_ref
    assert selected_skg_prior_ref.skg_snapshot_ref == selected_skg_source.snapshot_ref
    assert selected_skg_prior_ref.skg_version_id == str(prepared.selected_skg_version_id)
    assert selected_skg_prior_ref.skg_version_id == selected_skg_source_version
    assert selected_skg_source_profile.source_snapshot_ref == prepared.selected_skg_snapshot_ref
    assert selected_skg_source_profile.source_snapshot_ref == selected_skg_source.snapshot_ref
    assert selected_skg_source_profile.world_model_record_content_hash == (
        base_inputs.world_model_record.content_hash
    )
    assert selected_skg_source_profile.authority_band == "candidate"
    assert selected_skg_source_profile.source_snapshot_authenticity == "not_established"
    assert selected_skg_source_profile.currentness_status == "not_established"
    assert selected_skg_source_profile.source_read_prepared_at_utc.endswith("Z")
    source_path = _parse_skg_snapshot_ref(selected_skg_source_profile.source_snapshot_ref).db_path
    assert source_path.resolve() == prepared.selected_skg_db_path.resolve()
    assert hashlib.sha256(source_path.read_bytes()).hexdigest() == (
        selected_skg_source_profile.source_snapshot_sha256
    )
    from polisyos.pdc._impl.world_model_record import world_model_record_content_hash

    invalid_prior_refs = (
        (
            selected_skg_prior_ref.model_copy(
                update={"skg_version_id": str(int(selected_skg_prior_ref.skg_version_id) + 1)}
            ),
            "credal_reference_skg_wmr_version_mismatch",
        ),
        (
            selected_skg_prior_ref.model_copy(
                update={"skg_snapshot_ref": "lane0://invalid-supplied-source"}
            ),
            "skg_prior_ref_unresolved",
        ),
    )
    from polisyos.runtime.quality.substrate_registry import (
        catalog_serving_source_scope,
        resolve_catalog_serving_source,
    )

    assert prepared.source_root is not None
    selected_catalog = resolve_catalog_serving_source(
        prepared.source_root,
        selection=prepared.app_kwargs["catalog_source_selection"],
        requested_profile=prepared.app_kwargs["catalog_run_profile"],
    )
    assert selected_catalog.database_path.resolve() == Path(
        prepared.source_root_witness["selected_l1_dcat_path"]
    )
    for invalid_prior_ref, refusal_code in invalid_prior_refs:
        invalid_world = base_inputs.world_model_record.model_copy(
            update={
                "skg_causal_prior_ref": invalid_prior_ref,
                "content_hash": "sha256:" + "0" * 64,
            }
        )
        invalid_world_hash = world_model_record_content_hash(invalid_world)
        invalid_world = invalid_world.model_copy(
            update={
                "content_hash": invalid_world_hash,
                "world_model_record_id": (
                    "world_model_record_" + invalid_world_hash.removeprefix("sha256:")[:16]
                ),
            }
        )
        with (
            catalog_serving_source_scope(selected_catalog),
            pytest.raises(ValueError, match=refusal_code),
        ):
            build_credal_reference(prepared.source_root, world_model_record=invalid_world)

    with duckdb.connect(str(source_path), read_only=True) as connection:
        source_edge_count = int(
            connection.execute("SELECT COUNT(*) FROM ac_skg_edges").fetchone()[0]
        )
        source_variable_names = tuple(
            row[0]
            for row in connection.execute(
                "SELECT canonical_name FROM ac_skg_variables ORDER BY canonical_name"
            ).fetchall()
        )
    assert source_edge_count == 0
    assert source_variable_names
    assert not any(
        edge.provenance.get("source") == "ac_skg_edges"
        for edge in selected_reference.essential_edges.values()
    )
    selected_variable = selected_reference.essential_edges[
        ("L2_CANONICAL_VARIABLE", "government.balance")
    ]
    assert selected_variable.status == "incomplete"
    assert selected_variable.provenance["source"] == "ac_skg_variables"
    assert selected_variable.provenance["version"] == selected_skg_source_version
    assert (
        selected_variable.provenance["selected_source_profile"]["content_hash"]
        == selected_skg_source_profile.content_hash
    )
    assert {
        source.grounding_decision_certificate.reference_hash
        for source in organ_run.candidate_sources
    } == {selected_reference.reference_hash}

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request
    compiled_problems: list[Any] = []

    async def run_real_compiler(**kwargs: Any):
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        compiled = await original_compiler(**kwargs)
        compiled_problems.append(compiled)
        return compiled

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    gateway_factory = nl_fixture_bridge.create_traced_gateway_client
    gateway_clients: list[Any] = []

    def observe_gateway(**kwargs: Any):
        client = gateway_factory(**kwargs)
        gateway_clients.append(client)
        return client

    monkeypatch.setattr(nl_fixture_bridge, "create_traced_gateway_client", observe_gateway)
    failure_code = "v6_controlled_second_n4_child_failure"
    profile_handoff_receipts: list[tuple[str, ArtifactRef, ArtifactRef]] = []
    original_persist_handoff = GenericCycleSimulationAdmissionOwner.persist_handoff

    def persist_handoff_and_replay_profile_ref(owner: Any, **kwargs: Any) -> Any:
        offer = kwargs["offer"]
        assert type(offer.profile_ref) is ArtifactRef
        assert (
            owner.resolve_profile(
                offer.profile_ref,
                expected_profile=offer.profile,
                job_id=kwargs["job_id"],
                run_id=kwargs["run_id"],
                tenant_id=kwargs["tenant_id"],
                cell_id=kwargs["cell_id"],
            )
            == offer.profile
        )
        if offer.profile.profile_selection_kind == "n4_candidate_child":
            assert (
                offer.profile.context_inputs.world_model_record.skg_causal_prior_ref
                == selected_skg_prior_ref
            )
        handoff = original_persist_handoff(owner, **kwargs)
        fresh_reader = GenericCycleSimulationAdmissionOwner(
            profiles=generic_profiles,
            store=owner.store,
        )
        assert fresh_reader is not owner
        assert type(handoff.profile_ref) is ArtifactRef
        assert handoff.profile_ref is offer.profile_ref
        assert (
            fresh_reader.resolve_profile(
                handoff.profile_ref,
                expected_profile=handoff.profile,
                job_id=handoff.job_id,
                run_id=handoff.run_id,
                tenant_id=handoff.tenant_id,
                cell_id=handoff.cell_id,
            )
            == offer.profile
        )
        profile_handoff_receipts.append(
            (offer.profile.profile_id, offer.profile_ref, handoff.profile_ref)
        )
        if offer.profile.profile_selection_kind == "problem":
            wrong_profile = generic_child_profiles[0]
            with pytest.raises(CycleSubstrateContextOwnerError) as refusal:
                fresh_reader.resolve_profile(
                    handoff.profile_ref,
                    expected_profile=wrong_profile,
                    job_id=handoff.job_id,
                    run_id=handoff.run_id,
                    tenant_id=handoff.tenant_id,
                    cell_id=handoff.cell_id,
                )
            assert refusal.value.code in {
                "generic_cycle_simulation_profile_manifest_binding_mismatch",
                "generic_cycle_simulation_profile_content_binding_mismatch",
            }
            family_ref = handoff.n4_child_profile_family_ref
            assert family_ref is not None
            family = fresh_reader.resolve_child_profile_family(
                family_ref,
                parent_handoff=handoff,
                parent_problem=kwargs["problem"],
                verified_nl_job_scope=kwargs["verified_nl_job_scope"],
                context_owner=kwargs["context_owner"],
            )
            assert {member.profile_id for member in family.children} == {
                profile.profile_id for profile in generic_child_profiles
            }
            assert all(
                profile.context_inputs.world_model_record.skg_causal_prior_ref
                == selected_skg_prior_ref
                for profile in generic_child_profiles
            )
        return handoff

    monkeypatch.setattr(
        GenericCycleSimulationAdmissionOwner,
        "persist_handoff",
        persist_handoff_and_replay_profile_ref,
    )
    original_persist_source_ref = GenerationSourceRepository.persist_ref
    served_source_profiles: list[tuple[ArtifactRef, ArtifactRef | None, Any, str]] = []

    def persist_source_and_replay_selected_profile(repository: Any, **kwargs: Any):
        source_ref = original_persist_source_ref(repository, **kwargs)
        handoff = repository.load(
            source_ref,
            run_id=kwargs["run_id"],
            expected_run_id=kwargs.get("expected_run_id"),
            expected_job_id=kwargs.get("job_id"),
            expected_tenant_id=kwargs.get("tenant_id"),
            expected_cell_id=kwargs.get("cell_id"),
            context_job_ref=kwargs.get("context_job_ref"),
            profile_ref=kwargs.get("profile_ref"),
            n4_child_profile_family_ref=kwargs.get("n4_child_profile_family_ref"),
        )
        reference = handoff.reference()
        if reference is None:
            generation_result = handoff.generation_result
            raise AssertionError(
                "n4_selected_source_reference_missing:"
                f"status={getattr(generation_result, 'status', None)!r}; "
                f"reason={getattr(generation_result, 'reason', None)!r}"
            )
        source_profile = credal_reference_l2_source_profile(reference)
        assert source_profile is not None
        profile_ref = kwargs.get("profile_ref")
        assert profile_ref is None or type(profile_ref) is ArtifactRef
        served_source_profiles.append((source_ref, profile_ref, source_profile, handoff.run_id))
        return source_ref

    monkeypatch.setattr(
        GenerationSourceRepository,
        "persist_ref",
        persist_source_and_replay_selected_profile,
    )
    served_worker_phase_probe("app_create.start")
    app = create_runtime_api_app(**prepared.app_kwargs)
    served_worker_phase_probe("app_create.complete")
    served_worker_phase_probe("testclient_lifespan.start")
    with TestClient(app) as client:
        served_worker_phase_probe("testclient_lifespan.ready")
        receipt = await run_n4_control_worker_and_get(
            client=client,
            app=app,
            prepared=prepared,
            monkeypatch=monkeypatch,
            expected_failure_code=failure_code,
            exercise_projection_controls=True,
            phase_callback=served_worker_phase_probe,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
        accepted = receipt.accepted_payload
        assert accepted["status"] == "accepted"
        assert receipt.job_state == "completed"
        service = app.state._control_service
        job = service._control_store.get_job(receipt.job_id)
        assert job is not None
        assert job.run_id == receipt.control_run_id
        assert job.progress["core_run_id"] == receipt.run_id
        assert receipt.control_run_id != receipt.run_id
        observed_core_run = prepared.runtime_api_context.run_index.get_run(receipt.run_id)
        assert observed_core_run.run_id == receipt.run_id
        assert observed_core_run.details.run_id == receipt.run_id
        assert observed_core_run.details.control_job_id == job.job_id
        assert receipt.get_payload["run_id"] == receipt.run_id
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            compiled_payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )
        compiled = generation_cycle_service.CompiledRecursiveGenerationCycleRun.model_validate(
            compiled_payload
        )
        actual_served_children_by_node_ref = _served_children_by_node(prepared, compiled)
        actual_child_selection_refs_by_node_ref = {
            node_ref: generic_n4_child_profile_selection_ref(
                child.problem,
                parent_problem_ref=cycle_job_design_problem_ref(compiled.design_problem),
                source_result_ref=child.source_result_ref,
                source_atom_refs=child.source_atom_refs,
                semantic_ref=child.semantic_ref,
            )
            for node_ref, child in actual_served_children_by_node_ref.items()
        }
        assert set(actual_child_selection_refs_by_node_ref.values()) == set(child_keys)
        profile_id_by_selection_ref = {
            profile.profile_selection_ref: profile.profile_id for profile in generic_child_profiles
        }
        assert tuple(
            profile_id_by_selection_ref[actual_child_selection_refs_by_node_ref[node_ref]]
            for node_ref in actual_served_children_by_node_ref
        ) == tuple(profile.profile_id for profile in generic_child_profiles)
        from polisyos.scientist.orchestration.engine.budget_ledger import (
            BudgetLedgerProducerRunBinding,
        )

        served_owner = BudgetLedgerProducerRunBinding(
            run_id=receipt.control_run_id,
            tenant_id=prepared.tenant_id,
            cell_id=prepared.cell_id,
            profile_id=job.effective_execution_profile,
            control_job_id=job.job_id,
        )
        settlement_store = service.llm_producer_settlement_store
        assert settlement_store is not None
        served_events = settlement_store.list_producer_events_for_run_safe(served_owner)
        assert served_events
        assert len({event.event_id for event in served_events}) == len(served_events)
        assert all(event.run_binding == served_owner for event in served_events)
        assert all(
            event.status == "committed"
            and event.amount is not None
            and event.amount >= 0
            and event.cost_origin in {"reported", "estimated", "reuse"}
            for event in served_events
        )
        assert {profile_id for profile_id, _, _ in profile_handoff_receipts} == {
            profile.profile_id for profile in generic_profiles
        }
        assert all(
            offer_ref is handoff_ref for _, offer_ref, handoff_ref in profile_handoff_receipts
        )
        assert len(profile_handoff_receipts) == len(generic_profiles)
        assert len(compiled_problems) == 1
        assert cycle_job_profile_selection_ref(compiled_problems[0]) == (
            root_profile.profile_selection_ref
        )
        expected_child_profile_ids = tuple(profile.profile_id for profile in generic_child_profiles)
        expected_child_profile_id_set = set(expected_child_profile_ids)
        offered_child_profile_ids = tuple(
            profile_id
            for profile_id, _, _ in profile_handoff_receipts
            if profile_id in expected_child_profile_id_set
        )
        assert len(offered_child_profile_ids) == len(expected_child_profile_ids)
        assert set(offered_child_profile_ids) == expected_child_profile_id_set
        assert receipt.child_attempt_profile_ids == expected_child_profile_ids[:2]
        assert receipt.completed_child_profile_ids == expected_child_profile_ids[:1]
        assert receipt.failed_child_profile_ids == expected_child_profile_ids[1:2]
        pending_child_profile_ids = tuple(
            profile_id
            for profile_id in expected_child_profile_ids
            if profile_id not in set(receipt.child_attempt_profile_ids)
        )
        assert pending_child_profile_ids == expected_child_profile_ids[2:]
        attempted_child_profile_ids = set(receipt.child_attempt_profile_ids)
        completed_child_profile_ids = set(receipt.completed_child_profile_ids)
        failed_child_profile_ids = set(receipt.failed_child_profile_ids)
        pending_child_profile_id_set = set(pending_child_profile_ids)
        assert completed_child_profile_ids.isdisjoint(failed_child_profile_ids)
        assert completed_child_profile_ids.isdisjoint(pending_child_profile_id_set)
        assert failed_child_profile_ids.isdisjoint(pending_child_profile_id_set)
        assert (
            completed_child_profile_ids | failed_child_profile_ids | pending_child_profile_id_set
            == (expected_child_profile_id_set)
        )
        assert attempted_child_profile_ids == completed_child_profile_ids | failed_child_profile_ids
        assert len(receipt.successful_child_runs) == len(completed_child_profile_ids)
        assert gateway_clients
        assert served_source_profiles
        expected_profiles_by_ref = {
            str(handoff_ref.artifact_id): next(
                profile for profile in generic_profiles if profile.profile_id == profile_id
            )
            for profile_id, _, handoff_ref in profile_handoff_receipts
        }
        assert len(served_source_profiles) == 2
        source_record_refs = tuple(source_ref for source_ref, _, _, _ in served_source_profiles)
        assert all(
            type(source_ref) is ArtifactRef
            and source_ref.kind == "runtime.generation_source_handoff"
            for source_ref in source_record_refs
        )
        assert len({str(source_ref.artifact_id) for source_ref in source_record_refs}) == 2
        source_profile_refs = tuple(profile_ref for _, profile_ref, _, _ in served_source_profiles)
        assert all(type(profile_ref) is ArtifactRef for profile_ref in source_profile_refs)
        observed_profile_refs = {
            str(profile_ref.artifact_id) for profile_ref in source_profile_refs
        }
        source_run_id_by_profile_ref = {
            str(profile_ref.artifact_id): source_run_id
            for _, profile_ref, _, source_run_id in served_source_profiles
        }
        successful_profile_ref = ArtifactRef.model_validate(
            receipt.successful_observation["profile_ref"]
        )
        successful_profile_ref_id = str(successful_profile_ref.artifact_id)
        profile_ref_by_id = {
            profile_id: str(handoff_ref.artifact_id)
            for profile_id, _, handoff_ref in profile_handoff_receipts
        }
        root_profile_ref_id = profile_ref_by_id[root_profile.profile_id]
        assert receipt.completed_child_profile_ids == (generic_child_profiles[0].profile_id,)
        completed_profile_ref_id = profile_ref_by_id[receipt.completed_child_profile_ids[0]]
        failed_profile_ref_ids = {
            profile_ref_by_id[profile_id] for profile_id in receipt.failed_child_profile_ids
        }
        pending_profile_ref_ids = {
            profile_ref_by_id[profile_id] for profile_id in pending_child_profile_ids
        }
        expected_persisted_profile_refs = {root_profile_ref_id, completed_profile_ref_id}
        assert successful_profile_ref_id == completed_profile_ref_id
        assert observed_profile_refs == expected_persisted_profile_refs
        assert failed_profile_ref_ids.isdisjoint(observed_profile_refs)
        assert pending_profile_ref_ids.isdisjoint(observed_profile_refs)
        assert source_run_id_by_profile_ref[root_profile_ref_id] == receipt.control_run_id
        assert source_run_id_by_profile_ref[completed_profile_ref_id] != receipt.control_run_id
        root_source_ref = next(
            source_ref
            for source_ref, profile_ref, _, _ in served_source_profiles
            if str(profile_ref.artifact_id) == root_profile_ref_id
        )
        assert compiled.n4_recursive_source_ref == root_source_ref
        for _, profile_ref, source_profile, _ in served_source_profiles:
            expected_profile = expected_profiles_by_ref[str(profile_ref.artifact_id)]
            expected_world = expected_profile.context_inputs.world_model_record
            assert source_profile.world_model_record_content_hash == expected_world.content_hash
            assert source_profile.skg_causal_prior_ref == expected_world.skg_causal_prior_ref
            assert source_profile.skg_causal_prior_ref == selected_skg_prior_ref
            assert source_profile.source_snapshot_ref == selected_skg_source.snapshot_ref
            assert source_profile.source_snapshot_sha256 == selected_skg_source.sha256
            assert source_profile.authority_band == "candidate"
            assert source_profile.source_snapshot_authenticity == "not_established"
        assert _validate_controlled_skg_source(selected_skg_source).sha256 == (
            selected_skg_source_profile.source_snapshot_sha256
        )

        details = receipt.get_payload
        projection = receipt.projection
        assert projection["artifact_status"] == "resolved"
        assert projection["authority_purpose"] == "cycle_input_candidate_only"
        assert projection["publication_authority"] is False
        assert projection["currentness_status"] == "not_established"
        assert projection["child_profile_status"] == "resolved"
        assert projection["child_profile_limitation_code"] is None
        assert len(projection["child_profile_bindings"]) == 3
        assert {
            row["profile_selection_ref"] for row in projection["child_profile_bindings"]
        } == set(child_keys)
        child_profile_rows = {
            row["profile_id"]: row for row in projection["child_profile_bindings"]
        }
        assert set(child_profile_rows) == {profile.profile_id for profile in generic_child_profiles}
        expected_child_node_refs = set(actual_served_children_by_node_ref)
        assert {row["node_ref"] for row in child_profile_rows.values()} == (
            expected_child_node_refs
        )
        assert all(
            row["currentness_status"] == "not_established"
            for row in projection["child_profile_bindings"]
        )
        successful_observations = [
            row for row in projection["n5_observations"] if row["status"] == "joint_simulated"
        ]
        assert len(successful_observations) == 1
        successful = successful_observations[0]
        # A fresh GET must bind the observed N5 to the actual per-cycle source
        # and owner context. Cycle-zero's selected child handoff is only the
        # initial basis; later cycles may legitimately have a reissued context.
        selected_input_ref = ArtifactRef.model_validate(successful["n5_input_ref"])
        selected_execution_ref = ArtifactRef.model_validate(successful["n5_execution_ref"])
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            selected_input = GenericCycleSimulationN5InputV1.model_validate(
                load_core_json_artifact(prepared.runtime_api_context.store, selected_input_ref)
            )
            selected_execution = parse_generic_cycle_simulation_n5_execution(
                load_core_json_artifact(
                    prepared.runtime_api_context.store,
                    selected_execution_ref,
                )
            )
            selected_source = GenerationSourceRepository(prepared.runtime_api_context.store).load(
                selected_input.n4_source_ref,
                run_id=selected_input.source_run_id,
                expected_run_id=selected_input.run_id,
                expected_job_id=selected_input.job_id,
                expected_tenant_id=selected_input.tenant_id,
                expected_cell_id=selected_input.cell_id,
                context_job_ref=selected_input.context_job_ref,
                profile_ref=selected_input.profile_ref,
                n4_child_profile_family_ref=selected_input.n4_child_profile_family_ref,
            )
            selected_context = CycleSubstrateContextArtifactOwner(
                store=prepared.runtime_api_context.store
            ).resolve_historical_job_artifact(
                selected_input.context_job_ref,
                problem=selected_source.problem,
                expected_job_id=selected_input.job_id,
                expected_run_id=selected_input.run_id,
                expected_tenant_id=selected_input.tenant_id,
                expected_cell_id=selected_input.cell_id,
            )
        matching_cycles = tuple(
            (node, cycle)
            for node in compiled.recursive_run.nodes
            if isinstance(node, RecursiveCycleNode) and node.cycle_run is not None
            for cycle in node.cycle_run.cycles
            if cycle.simulation.generic_n5_input_ref == selected_input_ref
        )
        assert len(matching_cycles) == 1
        selected_node, selected_cycle = matching_cycles[0]
        assert selected_cycle.cycle_index == 0
        assert selected_cycle.design_problem_basis_ref == selected_input.design_problem_ref
        selected_initial_child = tuple(
            row
            for row in projection["child_profile_bindings"]
            if row["node_ref"] == selected_node.node_ref
        )
        assert len(selected_initial_child) == 1
        assert selected_input.context_job_ref == ArtifactRef.model_validate(
            selected_initial_child[0]["context_job_ref"]
        )
        initial_problem = actual_served_children_by_node_ref[selected_node.node_ref].problem
        assert selected_node.cycle_run is not None
        expected_cycle_problem = (
            initial_problem
            if selected_cycle.cycle_index == 0
            else selected_node.cycle_run.cycles[
                selected_cycle.cycle_index - 1
            ].revision_request.revised_problem
        )
        assert selected_source.problem == expected_cycle_problem
        assert selected_source.cycle_index == selected_input.cycle_index
        assert selected_source.cycle_substrate_context is not None
        assert selected_source.cycle_substrate_context.content_hash == (
            selected_context.context.content_hash
        )
        assert selected_context.problem == selected_source.problem
        assert selected_cycle.simulation.cycle_substrate_context_job_ref == (
            selected_input.context_job_ref
        )
        assert selected_cycle.simulation.generic_context_job_ref == selected_input.context_job_ref
        assert selected_execution.context_job_ref == selected_input.context_job_ref
        assert selected_execution.n4_source_ref == selected_input.n4_source_ref
        assert selected_execution.profile_ref == selected_input.profile_ref
        assert selected_execution.input_ref == selected_input_ref
        assert selected_cycle.simulation.generic_n4_source_ref == selected_input.n4_source_ref
        assert selected_cycle.simulation.generic_n5_execution_ref == selected_execution_ref
        assert successful["simulation_result_ref"]["kind"] == (
            "polisyos.runtime.joint_simulation_result"
        )
        result_body = successful["simulation_result_body"]
        assert successful["simulation_result_body_status"] == "resolved"
        assert successful["simulation_result_body_limitation_code"] is None
        assert result_body["artifact_ref"] == successful["simulation_result_ref"]
        assert result_body["artifact_schema_name"] == (
            "policyos.runtime.n5.joint_simulation_result"
        )
        assert result_body["artifact_schema_version"] == "5.0.0"
        assert (
            result_body["selected_manifest_profile_sha256"]
            == (successful["simulation_result_ref"]["manifest_profile_sha256"])
        )
        assert result_body["result_schema_version"] == (
            "policyos.runtime.joint_simulation_horizon.v5"
        )
        assert result_body["atom_ids"] == successful["atom_ids"]
        assert result_body["selected_outcomes"] == successful["selected_outcomes"]
        assert (
            result_body["world_model_record_content_hash"]
            == (successful["world_model_record_content_hash"])
        )
        assert result_body["trajectories"]
        assert all(
            set(result_body["selected_outcomes"]).issubset(point["outcomes"])
            and set(result_body["selected_outcomes"]).issubset(point["effects"])
            for trajectory in result_body["trajectories"]
            for point in trajectory["points"]
        )
        assert result_body["authority_purpose"] == "cycle_input_candidate_only"
        assert result_body["candidate_status"] == "candidate_unverified"
        assert result_body["publication_authority"] is False
        assert result_body["currentness_status"] == "not_established"
        from pydantic import ValidationError

        from polisyos.core.contracts.runtime import (
            RunGenericCycleSimulationN5Observation,
            RunGenericCycleSimulationN5ResultBody,
        )

        negative_controls = (
            ("artifact_ref", "kind", "runtime.other_result"),
            ("artifact_ref", "media_type", "text/plain"),
            ("artifact_ref", "manifest_profile_sha256", "sha256:" + "8" * 64),
            ("artifact_schema_name", None, "policyos.runtime.other_result"),
            ("artifact_schema_version", None, "3.0.0"),
        )
        for field, nested_field, wrong_value in negative_controls:
            corrupted_body = copy.deepcopy(result_body)
            if nested_field is None:
                corrupted_body[field] = wrong_value
            else:
                corrupted_body[field][nested_field] = wrong_value
            with pytest.raises(ValidationError):
                RunGenericCycleSimulationN5ResultBody.model_validate(corrupted_body)
        unavailable = copy.deepcopy(successful)
        unavailable["simulation_result_body"] = None
        unavailable["simulation_result_body_status"] = "not_established"
        unavailable["simulation_result_body_limitation_code"] = (
            "generic_n5_result_body_content_refused"
        )
        RunGenericCycleSimulationN5Observation.model_validate(unavailable)

        invalid_observations = []
        missing_body_outcome = copy.deepcopy(successful)
        missing_body_outcome["simulation_result_body"] = None
        missing_body_outcome["simulation_result_body_status"] = None
        missing_body_outcome["simulation_result_body_limitation_code"] = None
        invalid_observations.append(missing_body_outcome)
        unrelated_limitation = copy.deepcopy(missing_body_outcome)
        unrelated_limitation["n8_lineage_status"] = "not_established"
        unrelated_limitation["n8_value_ref"] = None
        unrelated_limitation["n8_limitation_code"] = "law_status_unknown"
        invalid_observations.append(unrelated_limitation)
        wrong_result_digest = copy.deepcopy(successful)
        wrong_result_digest["simulation_result_body"]["artifact_ref"]["artifact_id"] = (
            "sha256:" + "f" * 64
        )
        invalid_observations.append(wrong_result_digest)
        body_on_blocked_row = copy.deepcopy(successful)
        body_on_blocked_row["status"] = "simulation_blocked"
        invalid_observations.append(body_on_blocked_row)
        for invalid_observation in invalid_observations:
            with pytest.raises(ValidationError):
                RunGenericCycleSimulationN5Observation.model_validate(invalid_observation)
        assert successful["n5_request_binding_status"] == "resolved"
        assert successful["n5_request_content_hash"].startswith("sha256:")
        assert successful["n8_status"] == "value_conditional"
        assert successful["n8_lineage_status"] == "resolved"
        assert successful["n8_value_ref"] == successful["simulation_result_ref"]["artifact_id"]
        assert successful["child_profile_set_ref"] == projection["child_profile_set_ref"]
        checkpoint = projection["recursive_cycle_checkpoint"]
        assert checkpoint["status"] == "partial"
        assert checkpoint["publication_authority"] is False
        assert checkpoint["budget_stop_node_ref"] is None
        assert checkpoint["failed_branches"]
        assert checkpoint["failed_branches"][0]["error_code"] == failure_code
        assert checkpoint["failed_branches"][0]["stage"] == "leaf_generation"
        # The physical run persisted a partial checkpoint. The failed leaf
        # blocks publication without turning that completed write into a failure.
        assert details["status"] == "ok"
        assert details["finished_at"] is not None
        assert successful["node_ref"] in checkpoint["completed_design_refs"]
        completed_child_refs = set(checkpoint["completed_design_refs"]) & expected_child_node_refs
        failed_child_refs = {
            row["failed_branch_ref"] for row in checkpoint["failed_branches"]
        } & expected_child_node_refs
        pending_child_refs = set(checkpoint["pending_frontier"]) & expected_child_node_refs
        assert len(completed_child_refs) == 1
        assert len(failed_child_refs) == 1
        assert len(pending_child_refs) == 1
        assert completed_child_refs | failed_child_refs | pending_child_refs == (
            expected_child_node_refs
        )
        assert not (completed_child_refs & failed_child_refs)
        assert not (completed_child_refs & pending_child_refs)
        assert not (failed_child_refs & pending_child_refs)
        profile_id_by_child_ref = {
            row["node_ref"]: profile_id for profile_id, row in child_profile_rows.items()
        }
        attempted_child_refs = {
            child_profile_rows[profile_id]["node_ref"]
            for profile_id in receipt.child_attempt_profile_ids
        }
        assert attempted_child_refs == completed_child_refs | failed_child_refs
        assert (
            profile_id_by_child_ref[next(iter(failed_child_refs))]
            == (receipt.child_attempt_profile_ids[-1])
        )
        third_profile_id = generic_child_profiles[2].profile_id
        third_child_ref = child_profile_rows[third_profile_id]["node_ref"]
        assert third_child_ref in pending_child_refs
        assert third_profile_id not in receipt.child_attempt_profile_ids

        assert receipt.n5_result_ref.model_dump(mode="json") == successful["simulation_result_ref"]
        assert receipt.failure_code == failure_code
        assert receipt.failure_message == checkpoint["failed_branches"][0]["error_message"]
        assert receipt.missing_result_ref_error_code == "joint_simulation_result_unavailable"
        assert receipt.corrupt_projection is not None
        assert receipt.incomplete_profile_projection is not None
        assert receipt.corrupt_projection["n5_limitation_code"] == (
            "n5_execution_request_provenance_conflict"
        )
        unresolved_child_refs = set(checkpoint["pending_frontier"]) | {
            row["failed_branch_ref"] for row in checkpoint["failed_branches"]
        }
        assert unresolved_child_refs
        assert all(
            row["node_ref"] not in unresolved_child_refs
            for row in receipt.corrupt_projection["n5_observations"]
        )
        assert receipt.corrupt_projection["recursive_cycle_checkpoint"] == checkpoint
        assert receipt.corrupt_projection["publication_authority"] is False
        corrupt_observations = receipt.corrupt_projection["n5_observations"]
        assert len(corrupt_observations) == 1
        corrupt_observation = corrupt_observations[0]
        assert corrupt_observation["status"] == "simulation_blocked"
        assert corrupt_observation["simulation_result_ref"] == successful["simulation_result_ref"]
        assert corrupt_observation["simulation_result_body"] is None
        assert corrupt_observation["simulation_result_body_status"] == "not_established"
        assert corrupt_observation["simulation_result_body_limitation_code"] == (
            "generic_n5_result_body_request_binding_not_established"
        )
        assert corrupt_observation["n5_owner_join_status"] == "invalid"
        assert corrupt_observation["n5_owner_join_limitation_code"] == (
            "joint_simulation_result_integrity_invalid"
        )
        assert corrupt_observation["n8_status"] == "value_blocked"
        assert corrupt_observation["n8_lineage_status"] == "not_established"
        assert corrupt_observation["n8_value_ref"] is None
        assert (
            "n5_execution_request_provenance_conflict"
            in (corrupt_observation["authority_blockers"])
        )
        assert receipt.incomplete_profile_projection["child_profile_status"] == ("not_established")
        assert receipt.incomplete_profile_projection["child_profile_limitation_code"] == (
            "generic_n4_child_profile_set_reference_not_established"
        )
        assert receipt.incomplete_profile_projection["n5_observations"] == []
        assert receipt.incomplete_profile_projection["recursive_cycle_checkpoint"] == checkpoint

        budget_receipt = await run_n4_budget_stop_worker_and_get(
            client=client,
            app=app,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
            phase_callback=served_worker_phase_probe,
        )
        assert budget_receipt.accepted_payload["status"] == "accepted"
        assert budget_receipt.job_state == "completed"
        job_status = budget_receipt.job_status_payload
        assert job_status["job_id"] == budget_receipt.job_id
        assert job_status["state"] == "completed"
        job_progress = job_status["progress"]
        assert job_progress["recursive_budget_resolution"] == {
            "requested_max_iterations": 1,
            "effective_max_iterations": 1,
            "recursive_budget": {
                "max_depth": 1,
                "max_nodes": 4,
                "min_cycles_per_leaf": 1,
                "max_cycles_per_leaf": 1,
            },
            "clamp_reason": "none",
            "requested_candidate_children": 3,
            "effective_candidate_children": 3,
            "child_budget_profile": "n4-source-complete-child-set.v1",
        }
        assert budget_receipt.projection["child_profile_status"] == "resolved"
        assert budget_receipt.projection["publication_authority"] is False
        assert budget_receipt.projection["currentness_status"] == "not_established"
        assert len(budget_receipt.child_node_refs) == 3
        budget_checkpoint = budget_receipt.checkpoint
        budget_stop_ref = budget_checkpoint["budget_stop_node_ref"]
        assert budget_checkpoint["schema_version"] == (
            "policyos.runtime.recursive_cycle_checkpoint.v1"
        )
        assert budget_checkpoint["status"] == "partial"
        assert budget_checkpoint["publication_authority"] is False
        assert budget_checkpoint["root_n9_status"] == "not_run"
        assert budget_checkpoint["failed_branches"] == []
        assert budget_stop_ref in budget_receipt.child_node_refs
        pending_frontier = set(budget_checkpoint["pending_frontier"])
        assert pending_frontier == set(budget_receipt.child_node_refs) - {budget_stop_ref}
        assert budget_stop_ref in budget_checkpoint["completed_design_refs"]
        assert budget_checkpoint["leaf_terminal_kinds"][budget_stop_ref] == "budget_exhausted"
        served_worker_phase_probe("testclient_lifespan.shutdown.start")
    served_worker_phase_probe("testclient_lifespan.shutdown.complete")

    reopened_context = build_runtime_api_context(
        cas_root=prepared.cas_root,
        core_runs_root=prepared.runtime_api_context.core_runs_root,
    )
    reopened_kwargs = dict(prepared.app_kwargs)
    reopened_kwargs["container_overrides"] = RuntimeContainerOverrides(
        runtime_api_context=reopened_context
    )
    reopened_app = create_runtime_api_app(**reopened_kwargs)
    with TestClient(reopened_app) as reopened_client:
        reopened_response = reopened_client.get(f"/api/v1/runs/{receipt.run_id}")
        assert reopened_response.status_code == 200, reopened_response.text
        reopened_run = reopened_response.json()["run"]
        assert reopened_run["status"] == details["status"]
        assert reopened_run["finished_at"] is not None
        reopened_projection = reopened_run["generic_cycle_simulation"]
        reopened_observation = next(
            row
            for row in reopened_projection["n5_observations"]
            if row["status"] == "joint_simulated"
        )
        assert (
            reopened_observation["simulation_result_body"] == (successful["simulation_result_body"])
        )
        assert reopened_projection["recursive_cycle_checkpoint"]["status"] == "partial"
        assert (
            reopened_projection["recursive_cycle_checkpoint"]["failed_branches"][0]["error_code"]
            == failure_code
        )
        assert (
            reopened_projection["recursive_cycle_checkpoint"]["failed_branches"][0]["stage"]
            == "leaf_generation"
        )
        summary_response = reopened_client.get("/api/v1/runs", params={"q": receipt.run_id})
        assert summary_response.status_code == 200, summary_response.text
        matching_summaries = [
            row for row in summary_response.json()["runs"] if row["run_id"] == receipt.run_id
        ]
        assert len(matching_summaries) == 1
        assert matching_summaries[0]["status"] == details["status"]
        assert matching_summaries[0]["run_terminality"] == "terminal"

    # Exercise the single-terminal consumer on a synthetic copy of the retained
    # leaf. Only the deployment observation is controlled, outside both clients.
    from unittest.mock import patch

    from polisyos.runtime.quality import generation_cycle as cycle_owner
    from tools.quality.validation import check_layer3_gy_second_domain_pack as pack

    leaf = selected_node.cycle_run
    assert leaf.synthetic is True and len(leaf.cycles) == 1
    assert leaf.source_preservation_receipt is not None
    assert leaf.source_preservation_receipt.status == "strangled"
    identity = "policy-engine-deployment:sha256:" + "a" * 64
    control_leaf = cycle_owner.GenerationCycleRun.model_validate(
        {
            **leaf.model_dump(mode="json"),
            "deployment_identity_status": "established",
            "deployment_identity": identity,
            "deployment_identity_reason": None,
        }
    )
    plan = pack.build_gy_comparison_projection_plan(
        control_leaf.model_dump(mode="json"), admissions=()
    )
    matching = cycle_owner.N6DeploymentCurrentnessObservation(
        status="current",
        census_verdict="PASS",
        recorded_identity_status="established",
        recorded_deployment_identity=identity,
        loaded_identity_status="established",
        loaded_deployment_identity=identity,
        reason_code="n6_currentness_established",
        unresolved_by_construction=(),
    )
    with patch.object(
        cycle_owner, "observe_n6_deployment_currentness", return_value=matching
    ) as read:
        closure = pack._n6_single_terminal_gap_closure(control_leaf, comparison_plan=plan)
        read.assert_called_once_with(
            recorded_identity_status="established", recorded_deployment_identity=identity
        )
    assert closure["closed"] is True
    assert closure["validation_issues"] == []
    assert closure["receipt_ref"].startswith("sha256:")
    assert checkpoint["publication_authority"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_n6_voi_reconciles_real_gateway_settlements_and_refuses_unknown_costs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """Bind N6 spend to real gateway settlements and keep unknown outcomes distinct."""
    from decimal import Decimal

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.run_lifecycle import (
        _build_control_nl_producer_budget_reconciler,
    )
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        GenerationCycleError,
    )
    from polisyos.scientist.methods.search.voi_scheduler import SimpleVOIScheduler
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerProducerRunBinding,
        FileBudgetLedger,
    )
    from polisyos.scientist.orchestration.engine.budget_middleware import (
        BudgetMiddleware,
    )
    from polisyos.scientist.orchestration.llm.factory import (
        create_traced_gateway_client,
    )
    from tests._helpers.controlled_candidate_profile import (
        _controlled_procurement_recording,
        _current_compiler_problem,
        synthetic_controlled_candidate_provider_profile,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    recordings_path = REPO_ROOT / (
        "architecture/policy_design_case/layer3_gy_design_generation_replay_recordings.json"
    )
    assert hashlib.sha256(recordings_path.read_bytes()).hexdigest() == (
        "db5f892c19412e74ff78683901dd81e49ebb446f75eb394d254cc75d7c74ae71"
    )
    recordings = n4_contract._load_recordings(REPO_ROOT)
    source_recording_id = "gy_n4_replay_20260704_095710_425807_7bf5552df372"
    source_rows = [row for row in recordings if row.get("recording_id") == source_recording_id]
    assert len(source_rows) == 1
    source_recording = source_rows[0]
    assert source_recording["recording_content_hash"] == (
        "sha256:107f896fb1fd1c37170b74c88726c07169277d05d3ec5459ceb360919e692cb1"
    )
    source_responses = source_recording.get("responses")
    assert isinstance(source_responses, list) and len(source_responses) == 10
    assert [
        index for index, row in enumerate(source_responses) if row.get("status") == "error"
    ] == [
        2,
        6,
    ]
    problem = _current_compiler_problem(source_recording)
    controlled_recording = _controlled_procurement_recording(
        source_recording, outcome_variable="cells.output"
    )
    provider_profile = synthetic_controlled_candidate_provider_profile(
        source_recording,
        controlled_recording,
        problem=problem,
        evidence_root=tmp_path / "synthetic-provider-exchanges",
    )
    assert provider_profile.usage_basis == (
        "explicit_new_synthetic_values_from_source_counters_not_measured_usage"
    )
    subject_ref = gy_content_hash(problem.model_dump(mode="json"))
    system = "Return one short candidate diagnostic; do not claim authority."
    user = "Reconcile this explicitly synthetic provider usage fixture."
    distinct_user = "A distinct sibling run consumes its own synthetic provider response."
    request_metadata = {"fixture_subject_ref": subject_ref, "fixture_stage": "draft"}
    direct_profile = replace(provider_profile)

    def complete_exact_direct_fixture(
        request: dict[str, Any], *, raw_request: bytes, compiled_problem_ref: str | None
    ) -> dict[str, Any]:
        if compiled_problem_ref != subject_ref:
            raise ValueError("synthetic_direct_provider_subject_not_admitted")
        if request.get("model") != provider_profile.model_id:
            raise ValueError("synthetic_direct_provider_model_mismatch")
        messages = request.get("messages")
        allowed_messages = (
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            [
                {"role": "system", "content": system},
                {"role": "user", "content": distinct_user},
            ],
        )
        if messages not in allowed_messages:
            raise ValueError("synthetic_direct_provider_request_not_admitted")
        metadata = request.get("metadata")
        if (
            not isinstance(metadata, dict)
            or metadata.get("fixture_subject_ref") != subject_ref
            or metadata.get("fixture_stage") != "draft"
            or "polisyos_producer_request" in metadata
        ):
            raise ValueError("synthetic_direct_provider_fixture_identity_mismatch")
        row = json.loads(dict(provider_profile.response_rows)["draft"])
        completion = {
            "id": "synthetic-direct-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "model": provider_profile.model_id,
            "provider": "controlled_synthetic_stage_provider",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": row["raw_response"]},
                    "finish_reason": "stop",
                }
            ],
            "usage": dict(row["usage"]),
        }
        response_bytes = json.dumps(completion, sort_keys=True).encode()
        exchange = provider_profile.evidence_root / uuid.uuid4().hex
        exchange.mkdir(parents=True, exist_ok=False)
        (exchange / "request.json").write_bytes(raw_request)
        (exchange / "response.json").write_bytes(response_bytes)
        receipt_payload = {
            "profile": provider_profile.descriptor(),
            "source_response": {
                "parent_role": row["parent_role"],
                "parent_response_hash": row["parent_response_hash"],
                "controlled_response_hash": row["raw_response_hash"],
                "source_model_id": row["source_model_id"],
            },
            "fixture_subject_ref": subject_ref,
            "request_bytes_sha256": hashlib.sha256(raw_request).hexdigest(),
            "serialized_response_bytes_sha256": hashlib.sha256(response_bytes).hexdigest(),
            "delivery": "explicit synthetic fixture; cache reuse is independently settled",
        }
        (exchange / "receipt.json").write_text(
            json.dumps(receipt_payload, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        return completion

    object.__setattr__(direct_profile, "completion", complete_exact_direct_fixture)
    controlled_candidate_gateway.set_fixture(
        source_recording,
        problem=problem,
        provider_profile=direct_profile,
    )
    controlled_candidate_gateway.admit_compiled_problem(problem)
    wrong_subject_ref = (
        "sha256:" + "0" * 64 if subject_ref != "sha256:" + "0" * 64 else "sha256:" + "1" * 64
    )
    with pytest.raises(
        ValueError,
        match="synthetic_direct_provider_subject_not_admitted",
    ):
        controlled_candidate_gateway.admit_direct_fixture_subject(wrong_subject_ref)
    controlled_candidate_gateway.admit_direct_fixture_subject(subject_ref)
    from polisyos.core.observability.pricing import estimate_llm_cost_usd

    draft_usage = json.loads(dict(provider_profile.response_rows)["draft"])["usage"]
    expected_amount = Decimal(
        str(
            estimate_llm_cost_usd(
                model=provider_profile.model_id,
                prompt_tokens=draft_usage["prompt_tokens"],
                completion_tokens=draft_usage["completion_tokens"],
            )
        )
    )
    assert expected_amount.is_finite() and expected_amount > Decimal(0)
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "60")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "16")

    ledger = FileBudgetLedger(tmp_path / "actual-gateway-ledger.json")
    store = BudgetMiddleware(BudgetState(), ledger=ledger)
    owner = BudgetLedgerProducerRunBinding(
        run_id="n6-real-gateway-owner",
        tenant_id="tenant-candidate",
        cell_id="cell-candidate",
        profile_id="research",
        control_job_id="job-owner",
    )
    sibling = owner.model_copy(
        update={"run_id": "n6-real-gateway-sibling", "control_job_id": "job-sibling"}
    )

    def client_for(binding: BudgetLedgerProducerRunBinding) -> Any:
        client = create_traced_gateway_client(
            model_name=str(source_recording["model_id"]),
            run_id=binding.run_id,
            producer_settlement_store=store,
            producer_budget_key=f"nl-run:{binding.run_id}",
        )
        if client is None:
            raise AssertionError("controlled_gateway_traced_client_unavailable")
        return client

    owner_client = client_for(owner)
    sibling_client = client_for(sibling)
    clients = (owner_client, sibling_client)
    try:
        with store.producer_run_binding_scope(owner):
            first = await owner_client.generate(
                system=system, user=user, temperature=0.0, metadata=request_metadata
            )
            reused = await owner_client.generate(
                system=system, user=user, temperature=0.0, metadata=request_metadata
            )
        with store.producer_run_binding_scope(sibling):
            foreign = await sibling_client.generate(
                system=system, user=distinct_user, temperature=0.0, metadata=request_metadata
            )

        owner_records = store.list_producer_events_for_run_safe(owner)
        sibling_records = store.list_producer_events_for_run_safe(sibling)
        assert len(owner_records) == 2
        assert len(sibling_records) == 1
        owner_by_id = {record.event_id: record for record in owner_records}
        assert len(owner_by_id) == len(owner_records)
        first_event = first.settlement.event
        reuse_event = reused.settlement.event
        sibling_event = foreign.settlement.event
        provider_record = owner_by_id[first_event.event_id]
        reuse_record = owner_by_id[reuse_event.event_id]
        assert provider_record.status == "committed"
        assert provider_record.cost_origin == "estimated"
        assert provider_record.amount is not None and provider_record.amount > Decimal(0)
        assert provider_record.payload_digest == first_event.payload_digest
        assert provider_record.run_binding == owner
        assert reuse_record.status == "committed"
        assert reuse_record.cost_origin == "reuse"
        assert reuse_record.amount == Decimal(0)
        assert reuse_record.origin_event_id == provider_record.event_id
        assert reuse_record.payload_digest == reuse_event.payload_digest
        assert reuse_record.run_binding == owner
        assert sibling_records[0].event_id == sibling_event.event_id
        sibling_record = sibling_records[0]
        assert sibling_record.run_binding == sibling
        assert sibling_record.status == "committed"
        assert sibling_record.cost_origin == "estimated"
        assert type(sibling_record.amount) is Decimal
        assert sibling_record.amount == expected_amount

        assert provider_record.amount == expected_amount
        assert provider_record.amount > Decimal(0)
        assert sibling_record.request_digest != provider_record.request_digest
        assert first.content == reused.content
        positive_receipts = tuple(
            sorted((tmp_path / "synthetic-provider-exchanges").glob("*/receipt.json"))
        )
        assert len(positive_receipts) == 2
        assert all(
            json.loads(path.read_text())["fixture_subject_ref"] == subject_ref
            for path in positive_receipts
        )

        def budget_state() -> BudgetState:
            return BudgetState(
                limits={
                    "run": BudgetLimit(
                        key="run",
                        max_usd=provider_record.amount * Decimal("1.5"),
                    )
                }
            )

        def controller(
            current: BudgetState,
            *,
            reconciler: bool,
        ) -> GenerationCycleController:
            callback = (
                _build_control_nl_producer_budget_reconciler(
                    settlement_store=store,
                    producer_run_binding=owner,
                    budget_state=current,
                )
                if reconciler
                else None
            )
            return GenerationCycleController(
                model_id="n6-real-gateway-controller",
                authority_scope="contract_testing",
                voi_scheduler=SimpleVOIScheduler(
                    stage_costs={3: provider_record.amount},
                    min_roi_threshold=0.0,
                ),
                _producer_budget_reconciler=callback,
            )

        reconciled_state = budget_state()
        reconciled = controller(reconciled_state, reconciler=True)
        decision = reconciled._schedule_candidate_for_execution(
            candidate_id="candidate-real-source",
            proxy_score=1.0,
            voi_estimate=1.0,
            budget_state=reconciled_state,
        )
        assert reconciled_state.spent["run"] == provider_record.amount
        assert decision.reason == "budget_exhausted_for_next_level"
        assert decision.recommended_action == "defer"

        # Removing only the reconciler keeps the persisted gateway rows and owner
        # markers but reopens the N6 decision, proving the settlement is consumed.
        unbound_state = budget_state()
        unbound = controller(unbound_state, reconciler=False)
        unbound_decision = unbound._schedule_candidate_for_execution(
            candidate_id="candidate-real-source",
            proxy_score=1.0,
            voi_estimate=1.0,
            budget_state=unbound_state,
        )
        assert unbound_state.spent == {}
        assert unbound_decision.recommended_action == "advance"
        assert unbound_decision.reason != "budget_exhausted_for_next_level"

        original_id = "gy_n4_replay_20260704_095710_425807_7bf5552df372"
        original = [row for row in recordings if row.get("recording_id") == original_id]
        assert len(original) == 1
        original_recording = original[0]
        assert original_recording["recording_content_hash"] == (
            "sha256:107f896fb1fd1c37170b74c88726c07169277d05d3ec5459ceb360919e692cb1"
        )
        original_responses = original_recording.get("responses")
        assert isinstance(original_responses, list) and len(original_responses) == 10
        assert [
            index for index, row in enumerate(original_responses) if row.get("status") == "error"
        ] == [
            2,
            6,
        ]
        controlled_candidate_gateway.set_fixture(
            original_recording,
            problem=_current_compiler_problem(original_recording),
        )
        unknown_outcomes: list[tuple[int, str | None, Decimal | None]] = []
        with store.producer_run_binding_scope(owner):
            for index, row in enumerate(original_responses):
                before = {
                    record.event_id for record in store.list_producer_events_for_run_safe(owner)
                }
                try:
                    response = await owner_client.generate(
                        system=system,
                        user=f"Original selected capture request {index}, fixture-only.",
                    )
                except RuntimeError:
                    if row.get("status") != "error":
                        raise
                else:
                    if row.get("status") != "success":
                        raise AssertionError("original_capture_error_response_was_not_raised")
                    if response.settlement.event.event_id in before:
                        raise AssertionError("original_capture_event_identity_reused")
                after = tuple(store.list_producer_events_for_run_safe(owner))
                added = [record for record in after if record.event_id not in before]
                assert len(added) == 1
                record = added[0]
                if row.get("status") == "error":
                    assert record.status == "unknown"
                else:
                    assert record.status == "unknown"
                # Historical counters are deliberately not promoted to measured
                # usage. Successful response delivery does not settle its cost.
                assert record.cost_origin == "unknown"
                assert record.amount is None
                unknown_outcomes.append((index, record.event_id, record.amount))
        assert [index for index, _, _ in unknown_outcomes] == list(range(10))
        assert all(event_id and amount is None for _, event_id, amount in unknown_outcomes)

        unknown_state = budget_state()
        unknown_controller = controller(unknown_state, reconciler=True)
        with pytest.raises(
            GenerationCycleError,
            match="control_nl_budget_producer_event_not_settled",
        ):
            unknown_controller._schedule_candidate_for_execution(
                candidate_id="candidate-original-capture",
                proxy_score=1.0,
                voi_estimate=1.0,
                budget_state=unknown_state,
            )
        assert unknown_state.spent == {}
    finally:
        for client in clients:
            close = getattr(client.unwrap(), "aclose", None)
            if callable(close):
                await close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_actual_n5_writer_removal_keeps_refs_and_fresh_get_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """Delete N5 bytes at its writer boundary while retaining the persisted run refs."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from tests._helpers.generic_n4_served_replay import (
        prepare_generic_n4_served_replay,
        run_n4_control_worker_and_get,
    )
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    served_worker_phase_probe("fixture_prepare.start")
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="cell-a",
        recording_mode="synthetic_n5_explicit_scope_capture",
        child_count=2,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        preapprove_compiler_scope_before_request=True,
        raw_request_override=_original_second_capture_candidate_only_raw_request(),
        source_root=_build_candidate_n4_source_root(
            tmp_path, recording_mode="original_second_capture"
        ),
        phase_callback=served_worker_phase_probe,
    )
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    prepared = replace(prepared, request_json={**prepared.request_json, "max_iterations": 1})
    served_worker_phase_probe("fixture_prepare.complete")
    original_compiler = generation_cycle_service.build_design_problem_from_nl_request

    async def run_real_compiler(**kwargs: Any):
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    served_worker_phase_probe("app_create.start")
    app = create_runtime_api_app(**prepared.app_kwargs)
    served_worker_phase_probe("app_create.complete")
    served_worker_phase_probe("testclient_lifespan.start")
    with TestClient(app) as client:
        served_worker_phase_probe("testclient_lifespan.ready")
        receipt = await run_n4_control_worker_and_get(
            client=client,
            app=app,
            prepared=prepared,
            monkeypatch=monkeypatch,
            expected_failure_code="v6_controlled_second_n4_child_failure",
            exercise_projection_controls=False,
            remove_n5_writer=True,
            phase_callback=served_worker_phase_probe,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
    served_worker_phase_probe("testclient_lifespan.shutdown.complete")

    assert receipt.accepted_payload["status"] == "accepted"
    assert receipt.job_state == "completed"
    assert receipt.successful_observation == {}
    assert receipt.n5_result_ref is not None
    assert receipt.missing_result_ref_error_code == "joint_simulation_result_unavailable"
    assert receipt.projection["child_profile_status"] == "resolved"
    assert receipt.projection["n5_observations"] == []
    assert receipt.projection["n5_limitation_code"] == (
        "generic_n5_persisted_lineage_not_established"
    )
    assert receipt.checkpoint["status"] == "partial"
    assert receipt.actual_sibling_failure["error_code"] == ("v6_controlled_second_n4_child_failure")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_n6_uses_later_real_n4_spend_and_keeps_first_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    await _run_served_n6_uses_later_real_n4_spend_and_keeps_first_n5(
        tmp_path,
        monkeypatch,
        controlled_candidate_gateway,
        served_worker_phase_probe,
        source_root=None,
    )


async def _run_served_n6_uses_later_real_n4_spend_and_keeps_first_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
    source_root: Path | None = None,
) -> None:
    """Reconcile real N4 settlements before a budget terminal and fresh GET."""
    pytest.importorskip("fastapi.testclient")
    from collections import Counter
    from decimal import Decimal

    from fastapi.testclient import TestClient

    from polisyos.core.artifacts.canonical_profile import read_core_json_artifact
    from polisyos.core.artifacts.ids import ArtifactID
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.observability.pricing import estimate_llm_cost_usd
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleController
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCyclePendingNode,
    )
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerProducerRunBinding,
    )
    from tests._helpers.controlled_candidate_profile import (
        synthetic_controlled_candidate_provider_profile,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    recordings_path = REPO_ROOT / (
        "architecture/policy_design_case/layer3_gy_design_generation_replay_recordings.json"
    )
    assert hashlib.sha256(recordings_path.read_bytes()).hexdigest() == (
        "db5f892c19412e74ff78683901dd81e49ebb446f75eb394d254cc75d7c74ae71"
    )
    recordings = n4_contract._load_recordings(REPO_ROOT)
    source_recording_id = "gy_n4_replay_20260704_095710_425807_7bf5552df372"
    source_rows = [row for row in recordings if row.get("recording_id") == source_recording_id]
    assert len(source_rows) == 1
    source = source_rows[0]
    problem_id = "gy_n4_cgf_decisive_capture_1_20260704_092222_049411"
    assert source.get("design_problem_id") == problem_id
    assert source.get("recording_content_hash") == (
        "sha256:107f896fb1fd1c37170b74c88726c07169277d05d3ec5459ceb360919e692cb1"
    )
    responses = source.get("responses")
    assert isinstance(responses, list) and len(responses) == 10
    assert [index for index, row in enumerate(responses) if row.get("status") == "error"] == [
        2,
        6,
    ]
    model = str(source["model_id"])
    successful_stage_rows = tuple(row for row in responses if row.get("status") == "success")
    assert all(
        isinstance(row.get("usage"), dict)
        and type(row["usage"].get("prompt_tokens")) is int
        and type(row["usage"].get("completion_tokens")) is int
        and row["usage"]["prompt_tokens"] > 0
        and row["usage"]["completion_tokens"] > 0
        for row in successful_stage_rows
    )

    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    served_worker_phase_probe("fixture_prepare.start")
    selected_source_root = source_root or _build_candidate_n4_source_root(
        tmp_path, recording_mode="controlled_overlay"
    )
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        recording_id=problem_id,
        recording_mode="controlled_overlay",
        child_count=3,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        raw_request_override=_controlled_overlay_candidate_only_raw_request(problem_id),
        source_root=selected_source_root,
        phase_callback=served_worker_phase_probe,
    )
    prepared = replace(prepared, request_json={**prepared.request_json, "max_iterations": 1})
    served_worker_phase_probe("fixture_prepare.complete")
    assert prepared.source_recording_id == source_recording_id
    assert prepared.source_recording_content_hash == source["recording_content_hash"]
    assert prepared.recording["recording_source"] == (
        "synthetic_three_child_overlay_of_recorded_capture"
    )
    assert prepared.recording["derived_from_recording_id"] == source_recording_id
    assert prepared.recording["derived_from_content_hash"] == source["recording_content_hash"]
    assert [row["usage"] for row in prepared.recording["responses"]] == [
        row["usage"] for row in responses
    ]
    assert prepared.model_id == model and prepared.request_json["llm_model"] == model
    provider_profile = synthetic_controlled_candidate_provider_profile(
        source,
        prepared.recording,
        problem=prepared.recorded_problem,
        evidence_root=tmp_path / "synthetic-stage-exchanges",
    )
    assert provider_profile.usage_basis == (
        "explicit_new_synthetic_values_from_source_counters_not_measured_usage"
    )
    assert provider_profile.source_recording_id == source_recording_id
    assert provider_profile.source_recording_content_hash == source["recording_content_hash"]
    stage_order = (
        "draft",
        "drafter_multipass",
        "drafter_consolidation",
        "formalizer",
        "critic",
    )
    response_rows = dict(provider_profile.response_rows)
    assert tuple(stage for stage, _encoded in provider_profile.response_rows) == stage_order
    # These two clean review passes do not request consolidation. The
    # prerequisite N4 materialization has its own exchanges outside this job.
    new_receipts = prepared.track_provider_receipts()
    invocations = (
        ("draft", "draft_policy"),
        ("drafter_multipass", "side_effects_check"),
        ("drafter_multipass", "constraint_verify"),
        ("formalizer", "formalize"),
        ("critic", "critique"),
    )
    n4_call_count = len(invocations)
    n4_call_amounts = tuple(
        Decimal(
            str(
                estimate_llm_cost_usd(
                    model=model,
                    prompt_tokens=json.loads(response_rows[stage])["usage"]["prompt_tokens"],
                    completion_tokens=json.loads(response_rows[stage])["usage"][
                        "completion_tokens"
                    ],
                )
            )
        )
        for stage, _instance in invocations
    )
    assert all(amount.is_finite() and amount > Decimal(0) for amount in n4_call_amounts)
    one_n4_cost = sum(n4_call_amounts, Decimal(0))
    preflight_cost = Decimal(
        str(
            estimate_llm_cost_usd(
                model=prepared.request_json["llm_model"],
                prompt_tokens=1,
                completion_tokens=1,
            )
        )
    )
    scheduler = GenerationCycleController(
        model_id=prepared.model_id,
        authority_scope="contract_testing",
    )._voi_scheduler
    stage_three_cost = scheduler._estimated_cost_decimal(3)
    assert preflight_cost.is_finite() and preflight_cost >= Decimal(0)
    assert stage_three_cost.is_finite() and stage_three_cost > Decimal(0)
    # The root and the first child each generate before the first N5.
    # The second child's generation must leave too little for another N5.
    first_spend = preflight_cost + 2 * one_n4_cost
    second_spend = first_spend + one_n4_cost
    selected_budget = first_spend + stage_three_cost + min(n4_call_amounts) / Decimal(4)
    run_budget_usd = float(selected_budget)
    budget_limit = Decimal(str(run_budget_usd))
    assert first_spend + stage_three_cost < budget_limit < second_spend

    _use_recorded_span_support(monkeypatch)
    app = create_runtime_api_app(**prepared.app_kwargs)
    with TestClient(app) as client:
        receipt = await run_n4_budget_stop_worker_and_get(
            client=client,
            app=app,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
            run_budget_usd=run_budget_usd,
            phase_callback=served_worker_phase_probe,
        )
        provider_receipts = new_receipts()
        expected_profiles = {
            provider_profile.profile_selection_ref: source,
            **dict.fromkeys(prepared.child_keys[:2], prepared.recording),
        }
        assert len(expected_profiles) == 3
        expected_calls = len(expected_profiles) * n4_call_count
        assert len(provider_receipts) == expected_calls, (
            len(provider_receipts),
            Counter(
                json.loads(path.read_text())["producer_context"]["stage"]
                for path in provider_receipts
            ),
        )
        actual_calls: Counter[tuple[str, str, str]] = Counter()
        for receipt_path in provider_receipts:
            receipt_payload = json.loads(receipt_path.read_text())
            profile = receipt_payload["profile"]
            assert profile["usage_basis"] == (
                "explicit_new_synthetic_values_from_source_counters_not_measured_usage"
            )
            selection = profile["profile_selection_ref"]
            parent = expected_profiles[selection]
            assert profile["source_recording_id"] == parent["recording_id"]
            assert profile["source_recording_content_hash"] == parent["recording_content_hash"]
            producer = receipt_payload["producer_context"]
            assert producer["producer_id"] == "scientist.n4"
            actual_calls[selection, producer["stage"], producer["instance"]] += 1
            assert profile["cost_scope"] == (
                "current_configured_model_estimate_not_historical_billing"
            )
        assert actual_calls == Counter(
            (selection, stage, instance)
            for selection in expected_profiles
            for stage, instance in invocations
        )
        assert receipt.accepted_payload["status"] == "accepted"
        assert receipt.job_state == "completed"
        assert receipt.run_id == receipt.get_payload["run"]["run_id"]
        assert receipt.projection["child_profile_status"] == "resolved"
        assert receipt.projection["publication_authority"] is False
        assert receipt.projection["currentness_status"] == "not_established"
        assert len(receipt.child_node_refs) == 3
        checkpoint = receipt.checkpoint
        assert checkpoint["status"] == "partial"
        assert checkpoint["publication_authority"] is False
        assert checkpoint["root_n9_status"] == "not_run"
        assert checkpoint["failed_branches"] == []
        child_refs = set(receipt.child_node_refs)
        stop_ref = checkpoint["budget_stop_node_ref"]
        assert stop_ref in child_refs
        assert checkpoint["leaf_terminal_kinds"][stop_ref] == "budget_exhausted"
        successful_n5 = [
            row
            for row in receipt.projection["n5_observations"]
            if row["status"] == "joint_simulated"
        ]
        assert len(successful_n5) == 1
        assert successful_n5[0]["simulation_result_body_status"] == "resolved"
        assert (
            successful_n5[0]["simulation_result_body"]["artifact_ref"]
            == (successful_n5[0]["simulation_result_ref"])
        )
        assert successful_n5[0]["simulation_result_body"]["publication_authority"] is False
        first_n5_ref = successful_n5[0]["node_ref"]
        assert first_n5_ref in child_refs and first_n5_ref != stop_ref
        completed_children = set(checkpoint["completed_design_refs"]) & child_refs
        pending_children = set(checkpoint["pending_frontier"]) & child_refs
        assert completed_children == {first_n5_ref, stop_ref}
        assert pending_children == child_refs - completed_children
        assert len(pending_children) == 1

        service = app.state._control_service
        job = service._control_store.get_job(receipt.job_id)
        assert job is not None and job.state == "completed" and job.payload_ref is not None
        assert job.run_id == receipt.control_run_id
        assert job.progress["core_run_id"] == receipt.run_id
        assert receipt.control_run_id != receipt.run_id
        observed_core_run = prepared.runtime_api_context.run_index.get_run(receipt.run_id)
        assert observed_core_run.run_id == receipt.run_id
        assert observed_core_run.details.run_id == receipt.run_id
        assert observed_core_run.details.control_job_id == job.job_id
        assert receipt.get_payload["run"]["run_id"] == receipt.run_id
        with tenant_scope(None, tenant_id=prepared.tenant_id, cell_id=prepared.cell_id):
            job_payload = service._load_payload_ref(
                job.payload_ref, kind=f"runtime.control_job_payload.{job.kind}"
            )
            assert job_payload["run_budget_usd"] == run_budget_usd
            assert job_payload["max_iterations"] == 1
            compiled_payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(compiled_payload)
        root_node = next(
            node
            for node in compiled.recursive_run.nodes
            if node.node_ref == compiled.recursive_run.root_node_ref
        )
        assert isinstance(root_node, RecursiveCyclePendingNode)
        assert set(root_node.child_refs) == child_refs
        assert len(compiled.nl_preflight_cost_events) == 1
        preflight_event = compiled.nl_preflight_cost_events[0]
        assert preflight_event.model == prepared.request_json["llm_model"]
        assert preflight_event.amount == preflight_cost
        assert preflight_event.cost_origin == "estimated"
        assert preflight_event.settlement_status == "committed"
        assert preflight_event.durability == "ledger"
        n4_events = tuple(compiled.n4_generation_cost_events)
        assert len(n4_events) == expected_calls
        n4_amounts = tuple(sorted(event.amount for event in n4_events if event.amount is not None))
        assert len(n4_amounts) == len(n4_events)
        assert n4_amounts == tuple(sorted(n4_call_amounts * len(expected_profiles)))
        assert all(
            event.cost_origin == "estimated"
            and event.settlement_status == "committed"
            and event.durability == "ledger"
            for event in n4_events
        )
        owner = BudgetLedgerProducerRunBinding(
            run_id=receipt.control_run_id,
            tenant_id=prepared.tenant_id,
            cell_id=prepared.cell_id,
            profile_id=job.effective_execution_profile,
            control_job_id=job.job_id,
        )
        records = service.llm_producer_settlement_store.list_producer_events_for_run_safe(owner)
        compiled_events = (preflight_event, *n4_events)
        compiled_ids = [event.event_id for event in compiled_events]
        records_by_id = {record.event_id: record for record in records}
        assert len(compiled_ids) == len(set(compiled_ids))
        assert len(records_by_id) == len(records)
        assert set(compiled_ids) == set(records_by_id)
        assert len(records) == 1 + expected_calls
        for event in compiled_events:
            record = records_by_id[event.event_id]
            assert record.run_binding == owner
            assert record.status == "committed"
            assert record.cost_origin == event.cost_origin
            assert record.amount == event.amount
        assert all(record.amount is not None for record in records)
        actual_spend = sum(
            (record.amount for record in records if record.amount is not None),
            Decimal(0),
        )
        assert actual_spend == second_spend
        assert actual_spend > budget_limit
        resolution = receipt.job_status_payload["progress"]["recursive_budget_resolution"]
        assert resolution["requested_max_iterations"] == 1
        assert resolution["effective_max_iterations"] == 1
        assert resolution["requested_candidate_children"] == 3
        assert resolution["effective_candidate_children"] == 3
        assert resolution["recursive_budget"]["max_nodes"] == 4
        original_run = receipt.get_payload["run"]
        original_projection = receipt.projection
        selected_result_ref = ArtifactRef.model_validate(successful_n5[0]["simulation_result_ref"])
    served_worker_phase_probe("testclient_lifespan.shutdown.complete")

    # Reopen a distinct API context over the actual saved run and selected CAS,
    # then compare it to the typed persisted source rather than a supplied graph.
    assert prepared.cas_root.resolve(strict=True).is_relative_to(tmp_path.resolve(strict=True))
    reopened_context = build_runtime_api_context(
        cas_root=prepared.cas_root,
        core_runs_root=prepared.runtime_api_context.core_runs_root,
    )
    assert reopened_context is not prepared.runtime_api_context
    indexed = reopened_context.run_index.get_run(receipt.run_id)
    assert indexed is not None
    compiled_refs = tuple(
        ref
        for ref in indexed.details.root_artifacts
        if ref.kind == "runtime.compiled_recursive_generation_cycle"
    )
    assert len(compiled_refs) == 1
    assert (
        str(compiled_refs[0].artifact_id) == job.progress["compiled_recursive_generation_cycle_ref"]
    )
    # Bind the full selected view published by the actual job, not only its bytes.
    assert compiled_refs[0] == ArtifactRef.model_validate(
        job.progress["compiled_recursive_generation_cycle_artifact_ref"]
    )
    assert compiled_refs[0].manifest_profile_sha256 is not None
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        assert reopened_context.store.verify(compiled_refs[0]).ok
        reopened_payload = read_core_json_artifact(reopened_context.store, compiled_refs[0]).value
        assert reopened_context.store.verify(selected_result_ref).ok
        result_path, _manifest_path = reopened_context.store._paths(
            ArtifactID.model_validate(selected_result_ref.artifact_id)
        )
    reopened_compiled = CompiledRecursiveGenerationCycleRun.model_validate(reopened_payload)
    assert reopened_compiled.model_dump(mode="json") == compiled.model_dump(mode="json")
    expected_history = _n6_history_rows_from_compiled(reopened_compiled)
    assert {first_n5_ref, stop_ref} <= {row["node_ref"] for row in expected_history}
    assert pending_children.isdisjoint({row["node_ref"] for row in expected_history})
    assert not result_path.is_symlink()
    assert result_path.resolve(strict=True).is_relative_to(prepared.cas_root.resolve(strict=True))
    original_result_bytes = result_path.read_bytes()
    assert "sha256:" + hashlib.sha256(original_result_bytes).hexdigest() == str(
        selected_result_ref.artifact_id
    )

    reopened_kwargs = dict(prepared.app_kwargs)
    reopened_kwargs["container_overrides"] = RuntimeContainerOverrides(
        runtime_api_context=reopened_context
    )
    reopened_app = create_runtime_api_app(**reopened_kwargs)
    served_worker_phase_probe("budget.reopened_client.start", run_id=receipt.run_id)
    with TestClient(reopened_app) as reopened_client:

        def get_projection() -> tuple[dict[str, Any], dict[str, Any]]:
            response = reopened_client.get(f"/api/v1/runs/{receipt.run_id}")
            assert response.status_code == 200, response.text
            reopened_run = response.json()["run"]
            return reopened_run, reopened_run["generic_cycle_simulation"]

        reopened_run, reopened_projection = get_projection()
        assert reopened_run["status"] == original_run["status"]
        assert reopened_run["finished_at"] == original_run["finished_at"]
        assert (
            reopened_projection["child_profile_bindings"]
            == (original_projection["child_profile_bindings"])
        )
        assert reopened_projection["recursive_cycle_checkpoint"] == checkpoint
        assert reopened_projection["n5_observations"] == original_projection["n5_observations"]
        assert reopened_projection["n6_cycle_history_status"] == "resolved"
        assert reopened_projection["n6_cycle_history"] == expected_history
        assert reopened_projection["publication_authority"] is False
        assert reopened_projection["currentness_status"] == "not_established"

        # Keep the already-persisted checkpoint/reference markers in place.
        # Both corrupt and missing N5 bytes must suppress that result; restoring
        # the exact bytes must recover the same selected observation each time.
        for removal_kind in ("corrupt", "missing"):
            try:
                if removal_kind == "corrupt":
                    result_path.write_bytes(b"controlled-corrupt-budget-result")
                else:
                    result_path.unlink()
                _, limited_projection = get_projection()
                assert limited_projection["recursive_cycle_checkpoint"] == checkpoint
                assert limited_projection["child_profile_status"] == "resolved"
                assert limited_projection["publication_authority"] is False
                affected = [
                    row
                    for row in limited_projection["n5_observations"]
                    if row["node_ref"] == first_n5_ref
                ]
                if removal_kind == "corrupt":
                    # A visible, conflicting reference remains diagnostic only.
                    assert limited_projection["n5_limitation_code"] == (
                        "n5_execution_request_provenance_conflict"
                    )
                    assert len(affected) == 1
                    invalid = affected[0]
                    assert (
                        invalid["simulation_result_ref"]
                        == successful_n5[0]["simulation_result_ref"]
                    )
                    assert invalid["status"] == "simulation_blocked"
                    assert invalid["simulation_result_body"] is None
                    assert invalid["simulation_result_body_status"] == "not_established"
                    assert invalid["n5_owner_join_status"] == "invalid"
                    assert invalid["n5_owner_join_limitation_code"] == (
                        "joint_simulation_result_integrity_invalid"
                    )
                    assert invalid["n8_status"] == "value_blocked"
                    assert invalid["n8_value_ref"] is None
                    assert invalid["n8_lineage_status"] == "not_established"
                else:
                    assert limited_projection["n5_limitation_code"] == (
                        "generic_n5_persisted_lineage_not_established"
                    )
                    assert affected == []
                    assert all(
                        row["simulation_result_ref"] != successful_n5[0]["simulation_result_ref"]
                        for row in limited_projection["n5_observations"]
                    )
                assert all(
                    row["status"] != "joint_simulated"
                    for row in limited_projection["n5_observations"]
                )
            finally:
                result_path.write_bytes(original_result_bytes)
            assert result_path.read_bytes() == original_result_bytes
            _, restored_projection = get_projection()
            assert restored_projection["recursive_cycle_checkpoint"] == checkpoint
            assert restored_projection["n5_observations"] == original_projection["n5_observations"]
            assert restored_projection["n6_cycle_history"] == expected_history
    served_worker_phase_probe("budget.reopened_client.shutdown.complete", run_id=receipt.run_id)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_portable_n4_budget_stop_reopens_prior_selected_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """Run the existing later-spend path against an owner-built portable source profile."""
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "portable-n4-budget-source-root",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("controlled_overlay"),
    )
    original_prepare = prepare_generic_n4_served_replay

    async def prepare_portable(**kwargs: Any) -> Any:
        assert kwargs.get("source_root") == source_inputs.root
        prepared = await original_prepare(**kwargs)
        assert prepared.source_root == source_inputs.root
        assert prepared.app_kwargs["repo_root"] == source_inputs.root
        witness = prepared.source_root_witness
        assert witness["source_root"] == str(source_inputs.root)
        assert witness["n4_repo_root"] == str(source_inputs.root)
        assert all(
            Path(witness[name]).is_relative_to(source_inputs.root)
            for name in ("selected_l1_dcat_path", "selected_l2_skg_path", "selected_l3_lex_path")
        )
        return prepared

    # Select input only; keep the exact existing producer, checks and consumer.
    with monkeypatch.context() as selected_source:
        selected_source.setitem(globals(), "prepare_generic_n4_served_replay", prepare_portable)
        await _run_served_n6_uses_later_real_n4_spend_and_keeps_first_n5(
            tmp_path,
            monkeypatch,
            controlled_candidate_gateway,
            served_worker_phase_probe,
            source_root=source_inputs.root,
        )


@pytest.mark.integration
def test_controlled_candidate_snapshot_requires_selected_profile_and_input_lineage(
    tmp_path: Path,
) -> None:
    """Read back the exact fixture view and reject marker-preserving removals."""
    from polisyos.common.canonical_profile import CanonicalProfileRefusalError
    from polisyos.core.artifacts import (
        CanonInfo,
        FileSystemCAS,
        PutOptions,
        SchemaInfo,
    )
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts import DataSnapshot
    from tests._helpers.controlled_candidate_profile import (
        _persist_controlled_data_snapshot,
        _read_controlled_data_snapshot_source,
    )

    store = FileSystemCAS(tmp_path / "controlled-candidate-cas")
    canon_spec = CanonSpec(forbid_floats=False)
    payload_ref = store.put_json(
        {"cells": {"distress_score": [0.0]}},
        PutOptions(kind="fabric.world_payload", media_type="application/json"),
        canon_spec=canon_spec,
        return_selected_profile=True,
    )
    snapshot_ref = _persist_controlled_data_snapshot(
        artifact_store=store,
        payload_ref=payload_ref,
        snapshot_id="controlled-profile-admission",
    )
    snapshot = _read_controlled_data_snapshot_source(
        artifact_store=store,
        snapshot_ref=snapshot_ref,
        payload_ref=payload_ref,
    )
    manifest = store.get_manifest(snapshot_ref)
    expected_schema = SchemaInfo(
        name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
        version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
    )
    expected_canon = CanonInfo.from_spec(canon_spec)

    assert isinstance(snapshot, DataSnapshot)
    assert snapshot.data_ref == payload_ref
    assert snapshot_ref.manifest_profile_sha256 is not None
    assert manifest.artifact_schema == expected_schema
    assert manifest.canon == expected_canon
    assert len(manifest.inputs) == 1
    assert manifest.inputs[0].role == "data_ref"
    assert manifest.inputs[0].artifact_id == payload_ref.artifact_id
    assert manifest.inputs[0].manifest_profile_sha256 == payload_ref.manifest_profile_sha256

    profileless_ref = snapshot_ref.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(ValueError, match="controlled_data_snapshot_selected_profile_missing"):
        _read_controlled_data_snapshot_source(
            artifact_store=store,
            snapshot_ref=profileless_ref,
            payload_ref=payload_ref,
        )

    snapshot_bytes = store.get_bytes(snapshot_ref)
    missing_canon_ref = store.put_bytes(
        snapshot_bytes,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(CanonicalProfileRefusalError, match="canon_profile_absent"):
        _read_controlled_data_snapshot_source(
            artifact_store=store,
            snapshot_ref=missing_canon_ref,
            payload_ref=payload_ref,
        )

    missing_input_ref = store.put_bytes(
        snapshot_bytes,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            canon=manifest.canon,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="controlled_data_snapshot_input_binding_mismatch"):
        _read_controlled_data_snapshot_source(
            artifact_store=store,
            snapshot_ref=missing_input_ref,
            payload_ref=payload_ref,
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_selected_ncm_refusal_preserves_successful_n4_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """A selected NCM overflow stays visible beside persisted finite siblings."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.artifacts.ir_adapter import ensure_ir_artifact_store
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import load_ncm_spec_default_view
    from polisyos.ir.registry.refs import NCMSpecRef
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleError,
        _load_candidate_interrupted_joint_simulation_result,
        _verify_failed_ncm_work,
        load_joint_simulation_result,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5InputV1,
        parse_generic_cycle_simulation_n5_execution,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveGenerationCycleRun
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests._helpers.generic_n4_served_replay import (
        _selected_generic_n4_request_json,
        prepare_generic_n4_served_replay,
    )

    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    # The selected intensity is exactly one. A finite slope alone cannot
    # overflow there. Moving from -0.5 to 1 makes the outcome exceed binary64.
    selected_overflow_model = {
        "target_baseline": -0.5,
        "outcome_baseline": 0.0,
        "outcome_per_target_unit": 1.7e308,
        "outcome_noise_stddev": 0.0,
    }
    served_worker_phase_probe("fixture_prepare.start")
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        child_count=3,
        candidate_scm_overrides_by_child_index={1: selected_overflow_model},
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        raw_request_override=_controlled_overlay_candidate_only_raw_request(),
        source_root=_build_candidate_n4_source_root(tmp_path, recording_mode="controlled_overlay"),
        phase_callback=served_worker_phase_probe,
    )
    prepared = replace(prepared, request_json={**prepared.request_json, "max_iterations": 1})
    served_worker_phase_probe("fixture_prepare.complete")

    assert prepared.recording["recording_source"] == (
        "synthetic_three_child_overlay_of_recorded_capture"
    )
    assert prepared.source_recording_content_hash == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    assert len(prepared.children) == len(prepared.generic_child_profiles) == 3
    assert tuple(profile.profile_selection_ref for profile in prepared.generic_child_profiles) == (
        *prepared.child_keys,
    )
    overflow_profile = prepared.generic_child_profiles[1]
    assert overflow_profile.profile_id == "v6-n4-child-1"
    assert overflow_profile.profile_selection_ref == prepared.child_keys[1]
    assert overflow_profile.context_inputs.world_model_record.skg_causal_prior_ref == (
        prepared.selected_source_ref
    )
    assert overflow_profile.limitations == (
        "controlled_inputs_only",
        "currentness_not_established",
        "n5_simulation_not_world_evidence",
        "n9_not_admitted",
        "s8_blocked",
        "source_truth_not_established",
    )

    _use_recorded_span_support(monkeypatch)
    served_worker_phase_probe("app_create.start")
    app = create_runtime_api_app(**prepared.app_kwargs)
    served_worker_phase_probe("app_create.complete")

    with TestClient(app) as client:
        service = app.state._control_service
        request_json = _selected_generic_n4_request_json(
            service=service,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json=request_json,
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted.get("status") == "accepted"
        dispatched = dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=accepted["job_id"],
        )
        assert dispatched == accepted["job_id"]
        job = service._control_store.get_job(accepted["job_id"])
        assert job is not None, "n4_control_job_missing_after_dispatch"
        assert job.state == "completed", (
            f"n4_control_job_state={job.state!r}; error={job.error_message!r}; "
            f"progress={job.progress!r}"
        )
        run_id = str(job.progress["core_run_id"])

        # This is a separate HTTP consumer read after the worker persisted the run.
        get_response = client.get(f"/api/v1/runs/{run_id}")
        assert get_response.status_code == 200, get_response.text
        run_payload = get_response.json()["run"]
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(payload)
        # A refused simulation is a recorded outcome for one leaf. The
        # traversal itself must still cover every offered child.
        assert isinstance(compiled.recursive_run, RecursiveGenerationCycleRun)
        served_children = _served_children_by_node(prepared, compiled)
        assert {node.node_ref for node in compiled.recursive_run.leaf_nodes} == set(served_children)
        assert run_payload["control_job_id"] == job.job_id

        projection = run_payload["generic_cycle_simulation"]
        assert projection["artifact_status"] == "resolved"
        assert projection["child_profile_status"] == "resolved"
        assert projection["publication_authority"] is False
        assert projection["currentness_status"] == "not_established"
        bindings_by_selection = {
            row["profile_selection_ref"]: row for row in projection["child_profile_bindings"]
        }
        assert set(bindings_by_selection) == set(prepared.child_keys)
        assert all(
            row["historical_binding_status"] == "resolved" for row in bindings_by_selection.values()
        )

        observations_by_selection = {
            row["profile_selection_ref"]: row for row in projection["n5_observations"]
        }
        assert set(observations_by_selection) == set(prepared.child_keys)
        assert len(projection["n5_observations"]) == len(served_children)
        assert {row["node_ref"] for row in projection["n5_observations"]} == set(served_children)
        blocked = observations_by_selection[overflow_profile.profile_selection_ref]
        assert blocked["status"] == "simulation_blocked"
        assert blocked["simulation_result_ref"] is not None
        assert blocked["n5_request_binding_status"] == "resolved"
        assert blocked["simulation_result_body"] is None
        assert blocked["simulation_result_body_status"] == "not_established"
        assert blocked["simulation_result_body_limitation_code"] == (
            "generic_n5_result_body_execution_not_successful"
        )
        assert "n5_physical_work_failed" in blocked["authority_blockers"]
        assert not blocked["executed_steps"]
        assert not blocked["replication_seeds"]
        assert blocked["n5_interaction_evidence"] is None
        assert blocked["n5_execution_ref"] is not None
        assert blocked["n8_status"] == "value_blocked"
        assert "ncm_outcome_non_finite" in blocked["authority_blockers"]
        assert "ncm_outcome_non_finite" in blocked["n8_authority_blockers"]

        peers = [
            row
            for key, row in observations_by_selection.items()
            if key != overflow_profile.profile_selection_ref
        ]
        assert len(peers) == 2
        assert all(row["status"] == "joint_simulated" for row in peers)
        assert all(row["executed_steps"] and row["replication_seeds"] for row in peers)
        assert all(row["simulation_result_ref"] is not None for row in peers)
        assert all(row["simulation_result_body_status"] == "resolved" for row in peers)
        assert all(
            row["simulation_result_body"]["artifact_ref"] == row["simulation_result_ref"]
            and row["simulation_result_body"]["world_model_record_content_hash"]
            == row["world_model_record_content_hash"]
            and row["simulation_result_body"]["atom_ids"] == row["atom_ids"]
            and row["simulation_result_body"]["selected_outcomes"] == row["selected_outcomes"]
            and row["simulation_result_body"]["trajectories"]
            for row in peers
        )

        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            blocked_input = GenericCycleSimulationN5InputV1.model_validate(
                load_core_json_artifact(
                    prepared.runtime_api_context.store,
                    ArtifactRef.model_validate(blocked["n5_input_ref"]),
                )
            )
            blocked_execution = parse_generic_cycle_simulation_n5_execution(
                load_core_json_artifact(
                    prepared.runtime_api_context.store,
                    ArtifactRef.model_validate(blocked["n5_execution_ref"]),
                )
            )
            failure_ref = ArtifactRef.model_validate(blocked["simulation_result_ref"])
            store = prepared.runtime_api_context.store
            assert blocked_execution.result_ref == failure_ref
            assert blocked_execution.request_binding is not None
            failed_request = blocked_execution.request_binding.request
            failure_payload = load_core_json_artifact(store, failure_ref)
            receipt_hash = failure_payload["receipt"]["payload_hash"]
            failure = _load_candidate_interrupted_joint_simulation_result(
                failure_ref,
                store=store,
                expected_request=failed_request,
                expected_receipt_payload_hash=receipt_hash,
                interruption="n5_physical_work_failed",
            )
            assert failure.receipt.calibration_status == "no_run"
            assert failure.receipt.trajectory_count == 0
            assert not failure.trajectories and not failure.receipt.authoritative_for
            (work,) = failure.physical_work_observations
            assert work.status == "failed"
            assert work.error_code == "ncm_outcome_non_finite"
            assert work.error_context == {"outcome": blocked_input.outcome_variable}
            with pytest.raises(GenerationCycleError, match="trajectory_missing"):
                load_joint_simulation_result(failure_ref, store=store)
            with pytest.raises(GenerationCycleError, match="receipt_payload_hash_binding_mismatch"):
                _load_candidate_interrupted_joint_simulation_result(
                    failure_ref,
                    store=store,
                    expected_request=failed_request,
                    expected_receipt_payload_hash="",
                    interruption="n5_physical_work_failed",
                )
            with pytest.raises(
                GenerationCycleError, match="candidate_physical_failure_binding_invalid"
            ):
                _load_candidate_interrupted_joint_simulation_result(
                    failure_ref,
                    store=store,
                    expected_request=failed_request.model_copy(
                        update={
                            "baseline_state": {
                                **failed_request.baseline_state,
                                blocked_input.outcome_variable: 1.0,
                            }
                        }
                    ),
                    expected_receipt_payload_hash=receipt_hash,
                    interruption="n5_physical_work_failed",
                )
            for changes in (
                {"error_context": {"outcome": "different_outcome"}},
                {"physical_spec_ref": "0" * 64},
            ):
                tampered = failure.model_copy(deep=True)
                tampered.diagnostics["physical_work_observations"][0].update(changes)
                with pytest.raises(
                    GenerationCycleError, match="candidate_physical_failure_binding_invalid"
                ):
                    _verify_failed_ncm_work(tampered, failed_request)
            peer_inputs = tuple(
                GenericCycleSimulationN5InputV1.model_validate(
                    load_core_json_artifact(
                        prepared.runtime_api_context.store,
                        ArtifactRef.model_validate(row["n5_input_ref"]),
                    )
                )
                for row in peers
            )
            selected_ncm_ref = blocked_input.profile.selected_ncm_ref
            assert selected_ncm_ref is not None
            selected_ncm = load_ncm_spec_default_view(
                ensure_ir_artifact_store(prepared.runtime_api_context.store),
                NCMSpecRef.model_validate(selected_ncm_ref.model_dump(mode="python")),
            )
    root_handoff = compiled.generic_cycle_simulation_handoff
    assert root_handoff is not None
    assert compiled.n4_recursive_source_ref is not None
    blocked_child = served_children[blocked["node_ref"]]
    assert blocked_input.profile == overflow_profile
    assert blocked_input.child_selection is not None
    blocked_selection = blocked_input.child_selection
    assert blocked_selection.profile_selection_ref == prepared.child_keys[1]
    assert blocked_selection.problem == blocked_child.problem
    assert blocked_selection.parent_problem == compiled.design_problem
    assert blocked_selection.parent_problem_ref == cycle_job_design_problem_ref(
        compiled.design_problem
    )
    assert blocked_selection.n4_source_ref == compiled.n4_recursive_source_ref
    assert blocked_selection.n4_child_profile_family_ref == root_handoff.n4_child_profile_family_ref
    assert blocked_selection.source_result_ref == blocked_child.source_result_ref
    assert blocked_selection.source_atom_refs == blocked_child.source_atom_refs
    assert blocked_selection.semantic_ref == blocked_child.semantic_ref
    assert blocked_execution.status == "simulation_blocked"
    assert blocked_execution.limitation_code == "ncm_outcome_non_finite"
    assert blocked_execution.result_ref == failure_ref
    component_rules = blocked_input.profile.n5.component_rules
    assert len(component_rules) == 1
    component_rule = component_rules[0]
    materializations = tuple(
        row
        for row in blocked_input.component_materializations
        if row.parameter_id == component_rule.parameter_id
        and row.target_world_slot == component_rule.target_world_slot
    )
    assert len(materializations) == 1
    materialization = materializations[0]
    assert materialization.value != Decimal("0")
    assert blocked_execution.request_binding is not None
    blocked_request = blocked_execution.request_binding.request
    executed_atoms = tuple(
        atom
        for atom in blocked_request.intervention_atoms
        if atom.content_hash == materialization.derived_n5_atom.content_hash
    )
    assert len(executed_atoms) == 1
    target_assignments = tuple(
        assignment
        for assignment in executed_atoms[0].causal_do_expr.assignments
        if assignment.variable == component_rule.target_world_slot
    )
    assert len(target_assignments) == 1
    assert Decimal(str(target_assignments[0].value)) == materialization.value
    outcome_equations = tuple(
        equation
        for equation in selected_ncm.structural_equations
        if equation.variable == blocked_input.outcome_variable
    )
    assert len(outcome_equations) == 1
    outcome_equation = outcome_equations[0]
    assert outcome_equation.equation_type == "linear"
    assert component_rule.target_world_slot in outcome_equation.parents
    assert (
        outcome_equation.equation_params["coefficients"][component_rule.target_world_slot]
        == selected_overflow_model["outcome_per_target_unit"]
    )
    intercept = outcome_equation.equation_params["intercept"]
    slope = outcome_equation.equation_params["coefficients"][component_rule.target_world_slot]
    assert intercept == (
        selected_overflow_model["outcome_baseline"]
        - slope * selected_overflow_model["target_baseline"]
    )
    assert math.isfinite(intercept) and math.isfinite(slope)
    assert math.isinf(intercept + slope * float(materialization.value))
    selected_ncm_plans = tuple(
        plan for plan in blocked_request.engine_plan if plan.ncm_spec is not None
    )
    assert len(selected_ncm_plans) == 1
    assert selected_ncm_plans[0].ncm_spec == selected_ncm
    peer_inputs_by_selection = {item.profile.profile_selection_ref: item for item in peer_inputs}
    assert set(peer_inputs_by_selection) == {
        prepared.child_keys[0],
        prepared.child_keys[2],
    }
    assert all(
        peer_inputs_by_selection[prepared.child_keys[index]].profile
        == prepared.generic_child_profiles[index]
        for index in (0, 2)
    )

    assert projection["recursive_cycle_checkpoint"] is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_generic_cycle_reissues_owner_context_for_second_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """A controlled N6 advance must persist and freshly read its reissued N5 context."""
    await _exercise_served_child_revision(
        tmp_path,
        monkeypatch,
        controlled_candidate_gateway,
        served_worker_phase_probe,
        remove_owner=False,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_generic_revision_requires_context_owner_before_second_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> None:
    """A missing reissuer keeps the first result and refuses another dispatch."""
    await _exercise_served_child_revision(
        tmp_path,
        monkeypatch,
        controlled_candidate_gateway,
        served_worker_phase_probe,
        remove_owner=True,
    )


async def _exercise_served_child_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
    *,
    remove_owner: bool,
) -> None:
    pytest.importorskip("fastapi.testclient")
    from decimal import Decimal

    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        cycle_job_design_problem_ref,
    )
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        SimpleVOIScheduler,
        eligible_n9_source_for_run,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5InputV1,
        parse_generic_cycle_simulation_n5_execution,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )
    from tests._helpers.generic_n4_served_replay import _declared_generic_component_knobs

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "two-cycle-source-root",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("controlled_overlay"),
    )
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        child_count=3,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        raw_request_override=_controlled_overlay_candidate_only_raw_request(),
        phase_callback=served_worker_phase_probe,
        source_root=source_inputs.root,
    )
    assert prepared.source_root == source_inputs.root
    _use_recorded_span_support(monkeypatch)
    prepared = replace(
        prepared,
        request_json={
            **prepared.request_json,
            "max_iterations": 2,
            "run_budget_usd": 10.0,
        },
    )

    # This test drives the already-existing N6 advance branch to exercise the
    # context rebind. N4, N5, persistence, and the fresh GET remain the real path.
    original_controller_init = GenerationCycleController.__init__

    def controller_init_with_advancing_voi(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["voi_scheduler"] = SimpleVOIScheduler(
            stage_costs={3: Decimal("0.000001"), 4: Decimal("0.000001")},
            min_roi_threshold=0.0,
            reserved_calibration_budget_fraction=0.0,
        )
        original_controller_init(self, *args, **kwargs)

    monkeypatch.setattr(
        GenerationCycleController,
        "__init__",
        controller_init_with_advancing_voi,
    )
    dispatched: list[tuple[int, str]] = []
    run_cycle = GenerationCycleController._run_cycle

    async def observe_dispatch(self: Any, problem: Any, **kwargs: Any) -> Any:
        dispatched.append((kwargs["cycle_index"], cycle_job_design_problem_ref(problem)))
        return await run_cycle(self, problem, **kwargs)

    monkeypatch.setattr(GenerationCycleController, "_run_cycle", observe_dispatch)
    if remove_owner:
        rebind = GenerationCycleController._rebind_cycle_substrate_context_for_revision

        def rebind_without_owner(self: Any, previous: Any, revised: Any) -> None:
            with monkeypatch.context() as removal:
                removal.setattr(self, "_candidate_cycle_context_artifact_owner", None)
                rebind(self, previous, revised)

        monkeypatch.setattr(
            GenerationCycleController,
            "_rebind_cycle_substrate_context_for_revision",
            rebind_without_owner,
        )
    app = create_runtime_api_app(**prepared.app_kwargs)
    with TestClient(app) as client:
        receipt = await run_n4_control_worker_and_get(
            expect_first_child_revision=not remove_owner,
            client=client,
            app=app,
            prepared=prepared,
            monkeypatch=monkeypatch,
            expected_failure_code="v6_controlled_second_n4_child_failure",
            exercise_projection_controls=False,
            phase_callback=served_worker_phase_probe,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
        assert receipt.job_state == "completed"
        projection = receipt.projection
        assert projection["authority_purpose"] == "cycle_input_candidate_only"
        assert projection["publication_authority"] is False
        assert projection["currentness_status"] == "not_established"
        assert projection["child_profile_status"] == "resolved"

        joint_rows = tuple(
            row for row in projection["n5_observations"] if row["status"] == "joint_simulated"
        )
        assert len(joint_rows) == (1 if remove_owner else 2), (
            projection["n5_observations"],
            projection.get("n5_limitation_code"),
            projection.get("child_profile_status"),
            projection.get("terminal_reason"),
        )
        service = app.state._control_service
        job = service._control_store.get_job(receipt.job_id)
        assert job is not None
        assert job.run_id == receipt.control_run_id
        assert job.progress["core_run_id"] == receipt.run_id
        assert receipt.control_run_id != receipt.run_id
        observed_core_run = prepared.runtime_api_context.run_index.get_run(receipt.run_id)
        assert observed_core_run.run_id == receipt.run_id
        assert observed_core_run.details.run_id == receipt.run_id
        assert observed_core_run.details.control_job_id == job.job_id
        assert receipt.get_payload["run_id"] == receipt.run_id
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            compiled_payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )
        compiled = generation_cycle_service.CompiledRecursiveGenerationCycleRun.model_validate(
            compiled_payload
        )
        node = next(
            row for row in compiled.recursive_run.nodes if row.node_ref == joint_rows[0]["node_ref"]
        )
        assert node.cycle_run is not None
        cycles = {row.cycle_index: row for row in node.cycle_run.cycles}
        assert node.cycle_run.terminal_status == "blocked"
        assert node.cycle_run.promotion_port.status == "not_promoted"
        assert eligible_n9_source_for_run(node.cycle_run) is None
        assert cycles[0].voi_decision.scheduler_action == "advance"
        assert dispatched.count((0, cycles[0].design_problem_basis_ref)) == 1
        revised_basis = cycle_job_design_problem_ref(cycles[0].revision_request.revised_problem)
        revisions = [attempt for attempt in dispatched if attempt[0] > 0]
        assert revisions == ([] if remove_owner else [(1, revised_basis)])
        if remove_owner:
            assert set(cycles) == {0}
            assert node.cycle_run.blocked_reason == "generation_cycle_context_rebind_owner_missing"
            assert cycles[0].voi_decision.next_action == "blocked"
            assert cycles[0].voi_decision.reason == node.cycle_run.blocked_reason
            assert joint_rows[0]["n5_owner_join_status"] == "resolved"
            assert joint_rows[0]["cycle_index"] == 0
            return
        assert set(cycles) == {0, 1}
        assert cycles[0].voi_decision.next_action == "advance"
        assert cycles[1].voi_decision.scheduler_action == "advance"
        assert cycles[1].voi_decision.next_action == "blocked"
        assert cycles[1].voi_decision.reason == "generic_cycle_simulation_candidate_only"
        assert (
            cycles[0].selected_candidate_content_hash != cycles[1].selected_candidate_content_hash
        )
        assert cycles[0].design_problem_basis_ref != cycles[1].design_problem_basis_ref
        by_node: dict[str, list[dict[str, Any]]] = {}
        for row in joint_rows:
            by_node.setdefault(row["node_ref"], []).append(row)
        matching = tuple(
            sorted(rows, key=lambda row: row["cycle_index"])
            for rows in by_node.values()
            if {row["cycle_index"] for row in rows} == {0, 1}
        )
        assert len(matching) == 1
        first, second = matching[0]
        assert first["n5_owner_join_status"] == "resolved"
        assert second["n5_owner_join_status"] == "resolved"
        assert first["context_job_ref"] != second["context_job_ref"]
        assert first["n4_source_ref"] != second["n4_source_ref"]
        assert first["profile_ref"] == second["profile_ref"]
        assert first["world_model_record_content_hash"] == second["world_model_record_content_hash"]
        initial_binding = tuple(
            row
            for row in projection["child_profile_bindings"]
            if row["node_ref"] == first["node_ref"]
        )
        assert len(initial_binding) == 1
        assert first["context_job_ref"] == initial_binding[0]["context_job_ref"]

        repository = GenerationSourceRepository(prepared.runtime_api_context.store)
        context_owner = CycleSubstrateContextArtifactOwner(store=prepared.runtime_api_context.store)
        children_by_node = _served_children_by_node(prepared, compiled)
        initial_child = children_by_node[first["node_ref"]]
        root_handoff = compiled.generic_cycle_simulation_handoff
        assert root_handoff is not None
        assert compiled.n4_recursive_source_ref is not None
        selected_parameter_values: dict[int, Decimal] = {}
        for observation in (first, second):
            input_ref = ArtifactRef.model_validate(observation["n5_input_ref"])
            execution_ref = ArtifactRef.model_validate(observation["n5_execution_ref"])
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                input_record = GenericCycleSimulationN5InputV1.model_validate(
                    load_core_json_artifact(prepared.runtime_api_context.store, input_ref)
                )
                execution = parse_generic_cycle_simulation_n5_execution(
                    load_core_json_artifact(prepared.runtime_api_context.store, execution_ref)
                )
                source = repository.load(
                    input_record.n4_source_ref,
                    run_id=input_record.source_run_id,
                    expected_run_id=input_record.run_id,
                    expected_job_id=input_record.job_id,
                    expected_tenant_id=input_record.tenant_id,
                    expected_cell_id=input_record.cell_id,
                    context_job_ref=input_record.context_job_ref,
                    profile_ref=input_record.profile_ref,
                    n4_child_profile_family_ref=input_record.n4_child_profile_family_ref,
                )
                context_job = context_owner.resolve_historical_job_artifact(
                    input_record.context_job_ref,
                    problem=source.problem,
                    expected_job_id=input_record.job_id,
                    expected_run_id=input_record.run_id,
                    expected_tenant_id=input_record.tenant_id,
                    expected_cell_id=input_record.cell_id,
                )
            cycle = cycles[observation["cycle_index"]]
            assert input_record.cycle_index == cycle.cycle_index
            assert input_record.child_selection is not None
            selection = input_record.child_selection
            assert selection.problem == source.problem
            assert selection.parent_problem == compiled.design_problem
            assert selection.parent_problem_ref == cycle_job_design_problem_ref(
                compiled.design_problem
            )
            assert selection.parent_handoff == root_handoff
            assert selection.n4_source_ref == compiled.n4_recursive_source_ref
            assert selection.n4_child_profile_family_ref == (
                root_handoff.n4_child_profile_family_ref
            )
            assert selection.source_result_ref == initial_child.source_result_ref
            assert selection.source_atom_refs == initial_child.source_atom_refs
            assert selection.semantic_ref == initial_child.semantic_ref
            assert selection.full_child_problem_ref == cycle_job_design_problem_ref(source.problem)
            assert input_record.design_problem_ref == cycle.design_problem_basis_ref
            assert input_record.context_job_ref == ArtifactRef.model_validate(
                observation["context_job_ref"]
            )
            assert execution.input_ref == input_ref
            assert execution.context_job_ref == input_record.context_job_ref
            assert execution.n4_source_ref == input_record.n4_source_ref
            assert execution.profile_ref == input_record.profile_ref
            assert execution.status == "joint_simulated"
            assert source.problem == (
                initial_child.problem
                if cycle.cycle_index == 0
                else cycles[0].revision_request.revised_problem
            )
            assert source.cycle_index == cycle.cycle_index
            assert source.cycle_substrate_context == context_job.context
            assert context_job.context.design_problem_ref == cycle.design_problem_basis_ref
            assert source.trinity_bundle is not None
            component_rules = input_record.profile.n5.component_rules
            assert len(component_rules) == 1
            component_rule = component_rules[0]
            selected_candidates = tuple(
                candidate
                for candidate in source.generation_result.candidates
                if candidate.atom.content_hash == cycle.selected_candidate_content_hash
            )
            assert len(selected_candidates) == 1
            selected_candidate = selected_candidates[0]
            parameter_specs = tuple(
                parameter
                for parameter in source.trinity_bundle.policy_spec.parameters
                if parameter.param_path.removeprefix("params.") == component_rule.parameter_id
                and parameter.intervention_id == selected_candidate.atom.intervention_id
            )
            assert len(parameter_specs) == 1
            parameter_spec = parameter_specs[0]
            selected_interventions = tuple(
                intervention
                for intervention in source.trinity_bundle.policy_spec.interventions
                if intervention.intervention_id == selected_candidate.atom.intervention_id
            )
            assert len(selected_interventions) == 1
            selected_intervention = selected_interventions[0]
            assert (
                selected_intervention.params == selected_candidate.atom.direct_effect_bundle.params
            )
            parameter_value: Any = selected_intervention.params
            for path_part in parameter_spec.param_path.removeprefix("params.").split("."):
                assert isinstance(parameter_value, dict)
                assert path_part in parameter_value
                parameter_value = parameter_value[path_part]
            assert parameter_value == parameter_spec.default_value
            selected_parameter_values[cycle.cycle_index] = Decimal(str(parameter_value))

            (applied,) = input_record.component_materializations
            assert applied.parameter_id == component_rule.parameter_id
            assert applied.value == selected_parameter_values[cycle.cycle_index]

        assert selected_parameter_values == {0: Decimal("0.25"), 1: Decimal("0.20")}
        assert cycles[0].design_problem_basis_ref == cycle_job_design_problem_ref(
            initial_child.problem
        )
        assert cycles[1].design_problem_basis_ref == cycle_job_design_problem_ref(
            cycles[0].revision_request.revised_problem
        )
        assert cycles[0].simulation.cycle_substrate_context_job_ref == ArtifactRef.model_validate(
            first["context_job_ref"]
        )
        assert cycles[1].simulation.cycle_substrate_context_job_ref == ArtifactRef.model_validate(
            second["context_job_ref"]
        )


@contextmanager
def _serve_runtime_api_over_tcp(app: Any, *, port: int) -> Iterator[Any]:
    """Serve one prepared runtime app on loopback and fully join its Uvicorn thread."""
    import threading
    import time

    import httpx
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            access_log=False,
            lifespan="on",
            log_level="warning",
        )
    )
    server_thread = threading.Thread(
        target=server.run,
        name=f"runtime-api-uvicorn-{port}",
        daemon=True,
    )
    server_thread.start()
    try:
        startup_deadline = time.monotonic() + 30.0
        while (
            server_thread.is_alive() and not server.started and time.monotonic() < startup_deadline
        ):
            time.sleep(0.01)
        if not server.started:
            raise RuntimeError("runtime_api_uvicorn_start_failed")

        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            timeout=httpx.Timeout(120.0, connect=10.0),
        ) as client:
            yield client
    finally:
        server.should_exit = True
        server_thread.join(timeout=10.0)
        if server_thread.is_alive():
            server.force_exit = True
            server_thread.join(timeout=10.0)
        if server_thread.is_alive():
            raise AssertionError("runtime_api_uvicorn_thread_did_not_stop")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_original_second_capture_refuses_duration_conflict_before_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """The original recording fails closed before producing an N5 execution."""
    from polisyos.runtime.quality.generation_cycle import JointSimulationPort
    from polisyos.scientist.agent import formalizer as formalizer_owner
    from polisyos.scientist.agent.formalizer import FormalizerSchemaValidationError
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    fixture_path = REPO_ROOT / n4_contract.RECORDING_FIXTURE_PATH
    original_fixture_bytes = fixture_path.read_bytes()
    source_recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    source_recording_snapshot = copy.deepcopy(source_recording)
    assert source_recording["recording_content_hash"] == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH

    observed_formalizer_failures: list[FormalizerSchemaValidationError] = []
    original_check_draft_interventions = formalizer_owner._check_draft_interventions

    def observe_real_draft_interventions(draft: Any, bundle: Any) -> None:
        try:
            original_check_draft_interventions(draft, bundle)
        except FormalizerSchemaValidationError as exc:
            observed_formalizer_failures.append(exc)
            raise

    monkeypatch.setattr(
        formalizer_owner, "_check_draft_interventions", observe_real_draft_interventions
    )
    n5_attempts = 0
    original_n5_call = JointSimulationPort.__call__

    def observe_n5_call(*args: Any, **kwargs: Any) -> Any:
        nonlocal n5_attempts
        n5_attempts += 1
        return original_n5_call(*args, **kwargs)

    monkeypatch.setattr(JointSimulationPort, "__call__", observe_n5_call)
    with pytest.raises(AssertionError) as refusal:
        await prepare_generic_n4_served_replay(
            tmp_path=tmp_path,
            controlled_candidate_gateway=controlled_candidate_gateway,
            monkeypatch=monkeypatch,
            tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            cell_id="cell-a",
            recording_mode="original_second_capture",
            child_count=2,
            materialize_source_parameters=True,
            synthetic_settled_provider=True,
            condition_synthetic_provider_on_child_sources=True,
            raw_request_override=_original_second_capture_candidate_only_raw_request(),
        )

    assert "FormalizerSchemaValidationError" in str(refusal.value)
    assert observed_formalizer_failures
    assert all(
        failure.failure["phase"] == "draft_interventions"
        and failure.field_errors
        == [
            {
                "path": "policy_spec.interventions[0].params.duration_months",
                "error": "draft_conflict",
            }
        ]
        for failure in observed_formalizer_failures
    )
    assert n5_attempts == 0
    assert fixture_path.read_bytes() == original_fixture_bytes
    assert (
        next(
            item
            for item in n4_contract._load_recordings(REPO_ROOT)
            if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
        )
        == source_recording_snapshot
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_synthetic_second_capture_tcp_reopens_partial_n5_after_sibling_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    unused_tcp_port: int,
) -> None:
    """A controlled N4 sibling failure retains typed N5 through a fresh TCP reader."""
    pytest.importorskip("httpx")
    pytest.importorskip("uvicorn")

    from polisyos.core.artifacts.canonical_profile import read_core_json_artifact
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.routes import runs as run_routes
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )
    from tests._helpers.generic_n4_served_replay import (
        _declared_generic_component_knobs,
        prepare_generic_n4_served_replay,
        run_n4_control_worker_and_get,
    )

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "n4-tcp-candidate-source-root",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("original_second_capture"),
    )
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="cell-a",
        recording_mode="synthetic_n5_explicit_scope_capture",
        child_count=2,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=True,
        preapprove_compiler_scope_before_request=True,
        raw_request_override=_original_second_capture_candidate_only_raw_request(),
        source_root=source_inputs.root,
    )
    prepared = replace(prepared, request_json={**prepared.request_json, "max_iterations": 1})
    source_witness = prepared.source_root_witness
    assert prepared.source_root == source_inputs.root
    assert prepared.app_kwargs["repo_root"] == source_inputs.root
    assert source_witness["source_root"] == str(source_inputs.root)
    assert source_witness["n4_repo_root"] == str(source_inputs.root)
    assert len(source_witness["selected_l1_dcat_sha256"]) == 64
    assert len(source_witness["selected_l2_source_sha256"]) == 64
    assert source_witness["selected_l2_version_id"] == prepared.selected_skg_version_id
    assert Path(source_witness["selected_l1_dcat_path"]).is_relative_to(source_inputs.root)
    assert Path(source_witness["selected_l2_skg_path"]).is_relative_to(source_inputs.root)
    assert Path(source_witness["selected_l3_lex_path"]).is_relative_to(source_inputs.root)
    assert all(
        Path(source_witness["selected_l6_bundle_paths"][name]).is_relative_to(source_inputs.root)
        for name in (
            "intervention_knob_dictionary",
            "lex_intervention_map",
            "observation_to_contract_manifest",
        )
    )
    assert max(source_witness["selected_l3_row_counts"].values(), default=0) < 1000
    assert source_witness["selected_l6_bundle_content_hash"].startswith("sha256:")

    def persisted_n6_rows(run_id: str) -> list[dict[str, Any]]:
        indexed = prepared.runtime_api_context.run_index.get_run(run_id)
        assert indexed is not None
        refs = tuple(
            ref
            for ref in indexed.details.root_artifacts
            if ref.kind == "runtime.compiled_recursive_generation_cycle"
        )
        assert len(refs) == 1
        store = prepared.runtime_api_context.store
        with tenant_scope(None, tenant_id=prepared.tenant_id, cell_id=prepared.cell_id):
            assert store.verify(refs[0]).ok
            payload = read_core_json_artifact(store, refs[0]).value
        compiled = generation_cycle_service.CompiledRecursiveGenerationCycleRun.model_validate(
            payload
        )
        return _n6_history_rows_from_compiled(compiled)

    assert prepared.source_recording_id == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    assert prepared.source_recording_content_hash == _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    assert (
        prepared.recording["scope_disclosure"]
        in prepared.recorded_problem.nl_provenance.raw_request
    )
    assert len(prepared.children) == 2
    assert len(prepared.generic_child_profiles) == 2
    selected_profile_ids = {profile.profile_id for profile in prepared.generic_profiles}
    assert prepared.app_kwargs["generic_cycle_simulation_profiles"] == prepared.generic_profiles
    assert prepared.app_kwargs["generic_cycle_simulation_root_profile_id"] == (
        prepared.root_profile.profile_id
    )
    assert {profile.profile_id for profile in prepared.generic_child_profiles} <= (
        selected_profile_ids
    )

    _use_recorded_span_support(monkeypatch)
    failure_code = "v6_controlled_second_n4_child_failure"
    app = create_runtime_api_app(**prepared.app_kwargs)
    with _serve_runtime_api_over_tcp(app, port=unused_tcp_port) as client:
        assert app.state._control_service._repo_root == source_inputs.root
        receipt = await run_n4_control_worker_and_get(
            client=client,
            app=app,
            prepared=prepared,
            monkeypatch=monkeypatch,
            expected_failure_code=failure_code,
            exercise_projection_controls=True,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
        service = app.state._control_service
        job = service._control_store.get_job(receipt.job_id)
        assert job is not None
        assert job.run_id == receipt.control_run_id
        assert job.progress["core_run_id"] == receipt.run_id
        with tenant_scope(None, tenant_id=prepared.tenant_id, cell_id=prepared.cell_id):
            compiled_payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )
        compiled = generation_cycle_service.CompiledRecursiveGenerationCycleRun.model_validate(
            compiled_payload
        )
        expected_child_refs = set(_served_children_by_node(prepared, compiled))
        assert receipt.corrupt_projection is not None
        assert receipt.corrupt_projection["n5_limitation_code"] == (
            "n5_execution_request_provenance_conflict"
        )
        corrupt_checkpoint = receipt.corrupt_projection["recursive_cycle_checkpoint"]
        unresolved_child_refs = set(corrupt_checkpoint["pending_frontier"]) | {
            row["failed_branch_ref"] for row in corrupt_checkpoint["failed_branches"]
        }
        assert unresolved_child_refs
        assert all(
            row["node_ref"] not in unresolved_child_refs
            for row in receipt.corrupt_projection["n5_observations"]
        )
        assert receipt.corrupt_projection["publication_authority"] is False
        assert len(receipt.corrupt_projection["n5_observations"]) == 1
        corrupt_observation = receipt.corrupt_projection["n5_observations"][0]
        assert corrupt_observation["status"] == "simulation_blocked"
        assert corrupt_observation["simulation_result_body"] is None
        assert corrupt_observation["n5_owner_join_status"] == "invalid"
        assert corrupt_observation["n5_owner_join_limitation_code"] == (
            "joint_simulation_result_integrity_invalid"
        )
        assert corrupt_observation["n8_status"] == "value_blocked"
        assert corrupt_observation["n8_lineage_status"] == "not_established"
        assert corrupt_observation["n8_value_ref"] is None
        assert receipt.incomplete_profile_projection is not None
        assert receipt.incomplete_profile_projection["child_profile_status"] == "not_established"
        budget_receipt = await run_n4_budget_stop_worker_and_get(
            client=client,
            app=app,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
        # Read the original indexed roots while their owning store is open.
        first_source_n6_rows = persisted_n6_rows(receipt.run_id)
        budget_source_n6_rows = persisted_n6_rows(budget_receipt.run_id)

    first_run = receipt.get_payload
    first_projection = receipt.projection
    assert first_projection["n6_cycle_history_status"] == "resolved"
    assert first_projection["n6_cycle_history_limitation_code"] is None
    assert first_projection["n6_cycle_history"] == first_source_n6_rows
    assert receipt.accepted_payload["status"] == "accepted"
    assert receipt.job_state == "completed"
    assert first_run["status"] == "ok"
    assert first_run["finished_at"] is not None
    assert first_projection["artifact_status"] == "resolved"
    assert first_projection["authority_purpose"] == "cycle_input_candidate_only"
    assert first_projection["publication_authority"] is False
    assert first_projection["currentness_status"] == "not_established"
    assert first_projection["child_profile_status"] == "resolved"

    child_bindings = first_projection["child_profile_bindings"]
    child_rows_by_profile = {row["profile_id"]: row for row in child_bindings}
    assert len(child_bindings) == 2
    assert set(child_rows_by_profile) == {
        profile.profile_id for profile in prepared.generic_child_profiles
    }
    assert {row["profile_selection_ref"] for row in child_bindings} == set(prepared.child_keys)
    assert {row["node_ref"] for row in child_bindings} == expected_child_refs
    assert all(row["currentness_status"] == "not_established" for row in child_bindings)

    successful_rows = [
        row for row in first_projection["n5_observations"] if row["status"] == "joint_simulated"
    ]
    assert len(successful_rows) == 1
    successful = successful_rows[0]
    assert successful["simulation_result_body_status"] == "resolved"
    assert (
        successful["simulation_result_ref"] == successful["simulation_result_body"]["artifact_ref"]
    )
    assert successful["simulation_result_body"]["authority_purpose"] == "cycle_input_candidate_only"
    assert successful["simulation_result_body"]["candidate_status"] == "candidate_unverified"
    assert successful["simulation_result_body"]["publication_authority"] is False
    assert successful["simulation_result_body"]["currentness_status"] == "not_established"
    assert receipt.n5_result_ref.model_dump(mode="json") == successful["simulation_result_ref"]
    assert receipt.missing_result_ref_error_code == "joint_simulation_result_unavailable"

    checkpoint = first_projection["recursive_cycle_checkpoint"]
    assert checkpoint["status"] == "partial"
    assert checkpoint["publication_authority"] is False
    assert checkpoint["budget_stop_node_ref"] is None
    assert len(checkpoint["failed_branches"]) == 1
    failed_branch = checkpoint["failed_branches"][0]
    assert failed_branch["error_code"] == failure_code
    assert failed_branch["stage"] == "leaf_generation"
    completed_children = set(checkpoint["completed_design_refs"]) & expected_child_refs
    failed_children = {failed_branch["failed_branch_ref"]} & expected_child_refs
    pending_children = set(checkpoint["pending_frontier"]) & expected_child_refs
    assert len(completed_children) == 1
    assert len(failed_children) == 1
    assert not pending_children
    assert completed_children | failed_children == expected_child_refs
    assert not (completed_children & failed_children)
    attempted_children = {
        child_rows_by_profile[profile_id]["node_ref"]
        for profile_id in receipt.child_attempt_profile_ids
    }
    assert attempted_children == completed_children | failed_children
    assert child_rows_by_profile[receipt.child_attempt_profile_ids[-1]]["node_ref"] == (
        next(iter(failed_children))
    )

    budget_first_run = budget_receipt.get_payload["run"]
    budget_projection = budget_receipt.projection
    assert budget_projection["n6_cycle_history_status"] == "resolved"
    assert budget_projection["n6_cycle_history_limitation_code"] is None
    assert budget_projection["n6_cycle_history"] == budget_source_n6_rows
    assert budget_receipt.accepted_payload["status"] == "accepted"
    assert budget_receipt.job_state == "completed"
    assert budget_first_run["finished_at"] is not None
    assert budget_projection["child_profile_status"] == "resolved"
    assert budget_projection["publication_authority"] is False
    assert budget_projection["currentness_status"] == "not_established"
    assert len(budget_receipt.child_node_refs) == 2
    budget_resolution = budget_receipt.job_status_payload["progress"]["recursive_budget_resolution"]
    assert budget_resolution == {
        "requested_max_iterations": 1,
        "effective_max_iterations": 1,
        "recursive_budget": {
            "max_depth": 1,
            "max_nodes": 3,
            "min_cycles_per_leaf": 1,
            "max_cycles_per_leaf": 1,
        },
        "clamp_reason": "none",
        "requested_candidate_children": 2,
        "effective_candidate_children": 2,
        "child_budget_profile": "n4-source-complete-child-set.v1",
    }
    budget_checkpoint = budget_receipt.checkpoint
    budget_stop_ref = budget_checkpoint["budget_stop_node_ref"]
    assert budget_checkpoint["status"] == "partial"
    assert budget_checkpoint["publication_authority"] is False
    assert budget_checkpoint["root_n9_status"] == "not_run"
    assert budget_checkpoint["failed_branches"] == []
    assert budget_stop_ref in budget_receipt.child_node_refs
    budget_child_refs = set(budget_receipt.child_node_refs)
    completed_budget_child_refs = (
        set(budget_checkpoint["completed_design_refs"]) & budget_child_refs
    )
    pending_budget_child_refs = set(budget_checkpoint["pending_frontier"]) & budget_child_refs
    assert completed_budget_child_refs == {budget_stop_ref}
    assert completed_budget_child_refs.isdisjoint(pending_budget_child_refs)
    assert set(budget_checkpoint["pending_frontier"]) == (budget_child_refs - {budget_stop_ref})
    assert budget_checkpoint["leaf_terminal_kinds"][budget_stop_ref] == "budget_exhausted"
    budget_history_node_refs = {row["node_ref"] for row in budget_projection["n6_cycle_history"]}
    assert budget_stop_ref in budget_history_node_refs
    assert pending_budget_child_refs.isdisjoint(budget_history_node_refs)

    reopened_context = build_runtime_api_context(
        cas_root=prepared.cas_root,
        core_runs_root=prepared.runtime_api_context.core_runs_root,
    )
    reopened_kwargs = dict(prepared.app_kwargs)
    reopened_kwargs["container_overrides"] = RuntimeContainerOverrides(
        runtime_api_context=reopened_context
    )
    reopened_app = create_runtime_api_app(**reopened_kwargs)
    with _serve_runtime_api_over_tcp(reopened_app, port=unused_tcp_port) as reopened_client:
        reopened_response = reopened_client.get(f"/api/v1/runs/{receipt.run_id}")
        assert reopened_response.status_code == 200, reopened_response.text
        reopened_run = reopened_response.json()["run"]
        reopened_budget_response = reopened_client.get(f"/api/v1/runs/{budget_receipt.run_id}")
        assert reopened_budget_response.status_code == 200, reopened_budget_response.text
        reopened_budget_run = reopened_budget_response.json()["run"]
        summary_response = reopened_client.get(
            "/api/v1/runs",
            params={"q": receipt.run_id},
        )
        assert summary_response.status_code == 200, summary_response.text
        matching_summaries = [
            row for row in summary_response.json()["runs"] if row["run_id"] == receipt.run_id
        ]
        budget_summary_response = reopened_client.get(
            "/api/v1/runs",
            params={"q": budget_receipt.run_id},
        )
        assert budget_summary_response.status_code == 200, budget_summary_response.text
        matching_budget_summaries = [
            row
            for row in budget_summary_response.json()["runs"]
            if row["run_id"] == budget_receipt.run_id
        ]
        with monkeypatch.context() as removal:
            removal.setattr(
                run_routes,
                "_generic_n6_cycle_history_fields",
                lambda _recursive_run: {
                    "n6_cycle_history_status": "resolved",
                    "n6_cycle_history_limitation_code": None,
                    "n6_cycle_history": (),
                },
            )
            removed_history_response = reopened_client.get(f"/api/v1/runs/{receipt.run_id}")
            assert removed_history_response.status_code >= 400
        restored_history_response = reopened_client.get(f"/api/v1/runs/{receipt.run_id}")
        assert restored_history_response.status_code == 200, restored_history_response.text
        restored_history = restored_history_response.json()["run"]["generic_cycle_simulation"]
        assert restored_history["n6_cycle_history_status"] == "resolved"
        assert restored_history["n6_cycle_history"] == first_source_n6_rows

    assert reopened_run["status"] == first_run["status"]
    assert reopened_run["finished_at"] == first_run["finished_at"]
    reopened_projection = reopened_run["generic_cycle_simulation"]
    assert reopened_projection["child_profile_bindings"] == child_bindings
    assert reopened_projection["n5_observations"] == first_projection["n5_observations"]
    assert reopened_projection["recursive_cycle_checkpoint"] == checkpoint
    assert reopened_projection["n6_cycle_history_status"] == "resolved"
    assert reopened_projection["n6_cycle_history"] == first_source_n6_rows
    assert len(matching_summaries) == 1
    assert matching_summaries[0]["status"] == first_run["status"]
    assert matching_summaries[0]["run_terminality"] == "terminal"
    assert reopened_budget_run["status"] == budget_first_run["status"]
    assert reopened_budget_run["finished_at"] == budget_first_run["finished_at"]
    reopened_budget_projection = reopened_budget_run["generic_cycle_simulation"]
    assert (
        reopened_budget_projection["child_profile_bindings"]
        == budget_projection["child_profile_bindings"]
    )
    assert reopened_budget_projection["recursive_cycle_checkpoint"] == budget_checkpoint
    assert reopened_budget_projection["n6_cycle_history_status"] == "resolved"
    assert reopened_budget_projection["n6_cycle_history"] == budget_source_n6_rows
    assert len(matching_budget_summaries) == 1
    assert matching_budget_summaries[0]["status"] == budget_first_run["status"]
    assert matching_budget_summaries[0]["run_terminality"] == "terminal"


async def _prepare_res03_bounded_generic_replay(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
) -> tuple[Any, list[dict[str, Any]]]:
    """Prepare real source owners and a disclosed synthetic three-proposal candidate."""
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import generation_cycle as generation_cycle_service
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    claims = build_fixture_identity_claims()
    assert claims.cell_id is not None
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )

    # Use the existing source owners over a declared finite fixture, rather
    # than loading production-sized reference graphs for a retention property.
    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "res03-bounded-source-root",
        include_owner_slot_manifest=True,
        # These are deterministic candidate inputs over the tracked owner
        # mechanisms and parameter domains, without a law/permission mapping.
        owner_knob_dictionary={
            "tax_relief_rate": {
                "default": 0.1,
                "type": "float",
                "min": 0.0,
                "max": 0.5,
                "mechanism_id": "tax_relief_rate",
                "param_path": "params.rate",
            },
            "procurement_shock_intensity": {
                "default": 0.1,
                "type": "float",
                "min": -1.0,
                "max": 1.0,
                "mechanism_id": "procurement_shock_intensity",
                "param_path": "params.intensity",
            },
        },
    )
    # Keep all three source-derived proposals for the unchanged min-three
    # diversity gate, with the synthetic population scope explicitly disclosed.
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=claims.tenant_id,
        cell_id=claims.cell_id,
        recording_mode="synthetic_n5_explicit_scope_capture",
        child_count=2,
        synthetic_settled_provider=True,
        preapprove_compiler_scope_before_request=True,
        phase_callback=served_worker_phase_probe,
        source_root=source_inputs.root,
    )
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    lever_slice = prepared.organ_run.result.lever_space_prompt_slice
    assert lever_slice.status == "derived"
    assert {entry.operator_kind for entry in lever_slice.entries} == {
        "tax_relief_rate",
        "procurement_shock_intensity",
    }
    assert all(entry.binding_status == "world_bound" for entry in lever_slice.entries)
    assert prepared.source_root == source_inputs.root
    assert prepared.app_kwargs["repo_root"] == source_inputs.root
    source_witness = prepared.source_root_witness
    assert source_witness["actual_kref_build_repo_roots"]
    assert set(source_witness["actual_kref_build_repo_roots"]) == {str(source_inputs.root)}
    assert max(source_witness["selected_l3_row_counts"].values(), default=0) < 1000
    original_compiler = generation_cycle_service.build_design_problem_from_nl_request

    async def run_real_compiler(**kwargs: Any) -> Any:
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(
        generation_cycle_service, "build_design_problem_from_nl_request", run_real_compiler
    )
    provider_observations: list[dict[str, Any]] = []
    return prepared, provider_observations


@pytest.mark.integration
@pytest.mark.asyncio
async def test_native_n4_child_profile_set_canonical_roundtrip_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
    record_property: Any,
) -> None:
    """The real set writer/readback keeps its exact codec and refuses substitutions."""
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import ArtifactID, CanonInfo
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.quality import generation_source, recursive_generation_cycle
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveGenerationCycleError,
        RecursiveLeafContextOwner,
    )
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.local_nl_fixture import install_local_nl_fixture

    prepared, _provider_observations = await _prepare_res03_bounded_generic_replay(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        controlled_candidate_gateway=controlled_candidate_gateway,
        served_worker_phase_probe=served_worker_phase_probe,
    )
    load = RecursiveLeafContextOwner.load_n4_child_profile_set
    options_for = RecursiveLeafContextOwner._n4_child_profile_set_write_options
    observed: dict[str, Any] = {}

    class _SetControlsCompleteError(RuntimeError):
        """Stop before N5 after the actual producer/readback property is checked."""

    def check_actual_set(self: Any, ref: Any, **kwargs: Any) -> Any:
        family = load(self, ref, **kwargs)
        original_wire = self._store.get_bytes(ref)
        options = options_for(family)
        assert options.canon is not None
        manifest = self._store.get_manifest(ref)
        assert manifest.canon == options.canon
        assert generation_source._has_owner_profile(manifest, options)

        # A real second CAS profile of the same bytes has a valid codec, but
        # not this owner's exact codec. The full ref must not downgrade to A.
        wrong_canon = replace(recursive_generation_cycle._N4_CHILD_PROFILE_SET_CANON, max_depth=129)
        sibling_ref = self._store.put_json(
            family.model_dump(mode="json"),
            replace(options, canon=CanonInfo.from_spec(wrong_canon)),
            canon_spec=wrong_canon,
            return_selected_profile=True,
        )
        assert sibling_ref.artifact_id == ref.artifact_id
        assert sibling_ref.manifest_profile_sha256 is not None
        assert self._store.get_bytes(sibling_ref) == original_wire

        def sibling_is_refused() -> bool:
            try:
                load(self, sibling_ref, **kwargs)
            except RecursiveGenerationCycleError as exc:
                if exc.code != "recursive_n4_child_profile_set_manifest_mismatch":
                    raise
                return True
            return False

        assert sibling_is_refused()
        with monkeypatch.context() as removed:
            removed.setattr(generation_source, "_has_owner_profile", lambda *_args: True)
            assert not sibling_is_refused(), (
                "removing the actual profile gate must defeat the oracle"
            )
        assert sibling_is_refused()

        # Actual missing/corrupt bytes must fail at the real reader, while
        # restoring this exact temporary fixture blob restores the same family.
        blob_path, _manifest_path = self._store._paths(ArtifactID.model_validate(ref.artifact_id))
        assert blob_path.resolve(strict=True).is_relative_to(tmp_path.resolve(strict=True))
        try:
            for control in ("corrupt", "missing"):
                if control == "corrupt":
                    blob_path.write_bytes(b"res03-corrupt-child-profile-set")
                else:
                    blob_path.unlink()
                with pytest.raises(RecursiveGenerationCycleError):
                    load(self, ref, **kwargs)
                blob_path.write_bytes(original_wire)
                assert load(self, ref, **kwargs) == family
        finally:
            blob_path.write_bytes(original_wire)
        assert self._store.get_bytes(ref) == original_wire
        observed.update(
            set_ref=ref.model_dump(mode="json"),
            same_payload_wrong_codec_ref=sibling_ref.model_dump(mode="json"),
            payload_sha256=hashlib.sha256(original_wire).hexdigest(),
            payload_bytes=len(original_wire),
            child_count=len(family.children),
            controls=("wrong_codec", "profile_gate_removal", "corrupt", "missing", "restored"),
        )
        raise _SetControlsCompleteError(
            "res03_actual_child_profile_set_controls_complete_before_n5"
        )

    monkeypatch.setattr(RecursiveLeafContextOwner, "load_n4_child_profile_set", check_actual_set)
    with TestClient(create_runtime_api_app(**prepared.app_kwargs)) as client:
        service = client.app.state._control_service
        stop_embedded_control_worker(service)
        candidate_intent = "n4_unique_parent_source_members.v1"
        profile_id = install_local_nl_fixture(
            service,
            controlled_candidate_gateway,
            tmp_path,
            model_id=prepared.model_id,
            questions=(prepared.request_json["request"],),
            simulation_profiles=prepared.generic_profiles,
            simulation_candidate_intent=candidate_intent,
        )
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json={
                **prepared.request_json,
                "max_iterations": 1,
                "llm_profile_ids": [profile_id],
                "joint_interaction_candidate_intent": candidate_intent,
            },
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted["status"] == "accepted"
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=accepted["job_id"],
            )
            == accepted["job_id"]
        )
        job = service._control_store.get_job(accepted["job_id"])
        assert job is not None
        assert observed, job.error_message
        assert "res03_actual_child_profile_set_controls_complete_before_n5" in str(
            job.error_message
        )
    record_property("res03_child_profile_set_owner_controls", json.dumps(observed, sort_keys=True))


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recording_mode", "child_count"),
    [("synthetic_n5_explicit_scope_capture", 2), ("served_tax_global_scalar", 1)],
    ids=["employment-two-targets-synthetic", "fiscal-one-target"],
)
async def test_generic_v3_preparation_binds_actual_source_domains_and_joint_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
    recording_mode: str,
    child_count: int,
) -> None:
    """Prepare real N4/CAS inputs before paying for a full served numerical run."""
    from decimal import Decimal

    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import NCMSpecRef, load_ncm_spec_default_view
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleN5RequestProfileV3,
    )

    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="generic-v3-preparation",
        recording_mode=recording_mode,
        child_count=child_count,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        phase_callback=served_worker_phase_probe,
    )
    if recording_mode == "synthetic_n5_explicit_scope_capture":
        assert (
            prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
        )
    assert prepared.source_root is not None
    assert prepared.source_root.is_relative_to(tmp_path)
    assert prepared.app_kwargs["repo_root"] == prepared.source_root
    assert len(prepared.children) == len(prepared.generic_child_profiles) == child_count
    controlled_candidate_gateway.admit_compiled_problem(prepared.recorded_problem)
    controlled_candidate_gateway.admit_actual_child_family(
        parent_problem=prepared.recorded_problem,
        root_result=prepared.organ_run.result,
        children=prepared.children,
    )
    with pytest.raises(ValueError, match="synthetic_provider_child_derivation_mismatch"):
        controlled_candidate_gateway.admit_actual_child_family(
            parent_problem=prepared.recorded_problem,
            root_result=prepared.organ_run.result,
            children=prepared.children[:-1],
        )
    controlled_candidate_gateway.configure_child_profile_selections(("sha256:" + "f" * 64,))
    with pytest.raises(ValueError, match="synthetic_provider_child_profile_family_mismatch"):
        controlled_candidate_gateway.admit_actual_child_family(
            parent_problem=prepared.recorded_problem,
            root_result=prepared.organ_run.result,
            children=prepared.children,
        )
    controlled_candidate_gateway.configure_child_profile_selections(prepared.child_keys)
    assert isinstance(prepared.root_profile.n5, GenericCycleN5RequestProfileV3)
    bundle = prepared.organ_run.trinity_bundle
    assert bundle is not None
    rules = tuple(
        rule for profile in prepared.generic_child_profiles for rule in profile.n5.component_rules
    )
    assert prepared.root_profile.n5.component_rules == rules
    assert len({rule.target_world_slot for rule in rules}) == child_count
    for child, profile in zip(prepared.children, prepared.generic_child_profiles, strict=True):
        assert isinstance(profile.n5, GenericCycleN5RequestProfileV3)
        (rule,) = profile.n5.component_rules
        candidates = [
            row
            for row in prepared.organ_run.result.candidates
            if row.atom.content_hash in child.source_atom_refs
        ]
        assert len(candidates) == 1
        intervention_id = candidates[0].atom.intervention_id
        (parameter,) = [
            row for row in bundle.policy_spec.parameters if row.intervention_id == intervention_id
        ]
        (intervention,) = [
            row
            for row in bundle.policy_spec.interventions
            if row.intervention_id == intervention_id
        ]
        assert rule.parameter_id == parameter.param_path.removeprefix("params.")
        assert rule.minimum == Decimal(str(parameter.min_value))
        assert rule.maximum == Decimal(str(parameter.max_value))
        if recording_mode == "served_tax_global_scalar":
            assert Decimal("0") <= rule.minimum <= rule.maximum <= Decimal("0.5")
            assert rule.target_world_slot == "global.tax_rate" and rule.unit_id == "ratio"
        assert rule.parameter_context == {
            key: value for key, value in intervention.params.items() if key != rule.parameter_id
        }
        assert (
            rule.target_world_slot
            == child.problem.candidate_lever_space.candidate_levers[0].target_slot
        )
        assert profile.selected_ncm_ref.manifest_profile_sha256 is not None
    with tenant_scope(None, tenant_id=prepared.tenant_id, cell_id=prepared.cell_id):
        root_ncm = load_ncm_spec_default_view(
            ensure_ir_artifact_store(prepared.runtime_api_context.store),
            NCMSpecRef.model_validate(
                prepared.root_profile.selected_ncm_ref.model_dump(mode="python")
            ),
        )
    targets = {rule.target_world_slot for rule in rules}
    assert targets < set(root_ncm.endogenous_vars)
    outcome_equations = [
        row for row in root_ncm.structural_equations if set(row.parents) == targets
    ]
    assert len(outcome_equations) == 1
    assert outcome_equations[0].equation_params["coefficients"] == dict.fromkeys(targets, 0.5)
    if child_count > 1:
        assert root_ncm.fit_method == "declared_additive_joint_candidate_fixture_not_empirical"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_actual_child_provider_refuses_stale_subject_after_same_root_readmission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """Use the actual handler and stock client to distinguish stale child admission."""
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.design_generation import RecordingLLMClient
    from polisyos.scientist.orchestration.llm import factory
    from polisyos.scientist.orchestration.llm._n4_request import _request_args

    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="generic-child-source-reentry",
        recording_mode="served_tax_global_scalar",
        child_count=1,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
    )
    gateway = controlled_candidate_gateway
    gateway.admit_compiled_problem(prepared.recorded_problem)

    def bind_family() -> bool:
        return gateway.admit_actual_child_family(
            parent_problem=prepared.recorded_problem,
            root_result=prepared.organ_run.result,
            children=prepared.children,
        )

    assert bind_family() is True
    assert bind_family() is False
    child_ref = gy_content_hash(prepared.children[0].problem.model_dump(mode="json"))
    client = factory.create_traced_gateway_client(
        model_name=prepared.model_id,
        config=factory.GatewayLLMConfig(
            base_url=gateway.base_url,
            api_key="local-synthetic-provider-key",
            timeout_s=5,
            max_retries=0,
        ),
    )
    assert client is not None
    recorder = RecordingLLMClient(
        client, model_id=prepared.model_id, producer_problem_ref=child_ref
    )

    async def actual_child_call() -> Any:
        # A fresh real source-issued occurrence is essential: replaying a used
        # request could fail earlier and mask the stale-family predicate.
        request = _request_args(
            recorder, stage="draft", user="Candidate source-child admission control."
        )
        return await recorder.generate(**request)

    try:
        assert (await actual_child_call()).content
        gateway.admit_compiled_problem(prepared.recorded_problem)
        with pytest.raises(RuntimeError) as refused:
            await actual_child_call()
        chain = []
        exception: BaseException | None = refused.value
        while exception is not None:
            chain.append(str(exception) + str(getattr(exception, "error_body", "")))
            exception = exception.__cause__ or exception.__context__
        assert "synthetic_provider_compiled_problem_not_bound" in " ".join(chain)
        assert recorder.calls[-1].status == "error"
        assert recorder.calls[-1].error_status == 409
        assert bind_family() is True
        assert (await actual_child_call()).content
        assert [row.status for row in recorder.calls] == ["success", "error", "success"]
    finally:
        await client.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "recording_mode",
        "child_count",
        "ordered_alternatives",
        "supported_model_order",
        "candidate_sidecar_failure",
    ),
    [
        ("synthetic_n5_explicit_scope_capture", 2, False, None, "none"),
        ("served_tax_global_scalar", 1, False, None, "none"),
        ("served_tax_global_scalar", 1, True, None, "none"),
        ("served_tax_global_scalar", 1, False, "declared_first", "none"),
        ("served_tax_global_scalar", 1, False, "alternative_first", "none"),
        ("served_tax_global_scalar", 1, False, None, "ownership_refused"),
        ("served_tax_global_scalar", 1, False, None, "owner_publication_indeterminate"),
    ],
    ids=[
        "employment-singleton-synthetic-scope",
        "fiscal-singleton",
        "fiscal-cyclic-fallback",
        "fiscal-supported-models-declared-first",
        "fiscal-supported-models-alternative-first",
        "fiscal-singleton-candidate-sidecar-write-failure",
        "fiscal-singleton-owner-publication-indeterminate",
    ],
)
async def test_ordinary_generic_questions_preserve_numerics_and_all_model_choices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    served_worker_phase_probe: Any,
    record_property: Any,
    recording_mode: str,
    child_count: int,
    ordered_alternatives: bool,
    supported_model_order: Literal["declared_first", "alternative_first"] | None,
    candidate_sidecar_failure: Literal[
        "none", "ownership_refused", "owner_publication_indeterminate"
    ],
) -> None:
    """The ordinary owner serves declared candidate models from ordered CAS input.

    User input supplies the question and explicit simulate-only intent. The
    server-selected profile supplies NCM refs, single-point horizon, empty
    comparator set, budget ref, synthetic model/units, seed and replications.
    The two supported models share a target, outcome, units and intervention
    basis; reversing their declared order changes the selected numeric result.
    These controlled inputs establish neither empirical grounding nor currentness.
    """
    from fastapi.testclient import TestClient

    from polisyos.core import canon
    from polisyos.core.artifacts import (
        ArtifactID,
        ArtifactRef,
        ArtifactTenantContextInfo,
        input_ref_from_artifact_ref,
        read_core_json_artifact,
    )
    from polisyos.core.security import AccessScope
    from polisyos.core.security.tenant_context import (
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import (
        generation_cycle as service_owner,
    )
    from polisyos.runtime.http.services.control import (
        run_lifecycle,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        generic_n4_child_profile_selection_ref,
    )
    from polisyos.runtime.quality.design_generation import derive_n4_candidate_child_problems
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleError,
        load_joint_simulation_result,
        resolve_generic_n5_historical_cycle_join,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleN5RequestProfileV2,
        GenericCycleN5RequestProfileV3,
        GenericCycleSimulationN5InputV1,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationHorizonController,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode
    from polisyos.scientist.orchestration.engine.budget import BudgetExhaustedError
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetInvocationQuotaPolicy,
    )
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests._helpers.generic_n4_served_replay import _selected_generic_n4_request_json
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    claims = build_fixture_identity_claims()
    assert claims.cell_id is not None
    tenant_id, cell_id = claims.tenant_id, claims.cell_id
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        recording_mode=recording_mode,
        child_count=child_count,
        phase_callback=served_worker_phase_probe,
        preapprove_compiler_scope_before_request=recording_mode
        == "synthetic_n5_explicit_scope_capture",
        include_cyclic_ncm_alternative=ordered_alternatives,
        supported_ncm_alternative_order=supported_model_order,
        materialize_source_parameters=True,
        synthetic_settled_provider=True,
        condition_synthetic_provider_on_child_sources=(
            recording_mode in {"original_second_capture", "synthetic_n5_explicit_scope_capture"}
        ),
    )
    quota_policy: BudgetInvocationQuotaPolicy | None = None
    expected_standard_units = 0
    expected_protected_units = 0
    configured_profiles: tuple[Any, ...] | None = None
    if recording_mode == "synthetic_n5_explicit_scope_capture":
        assert child_count == 2 and not ordered_alternatives
        assert all(
            type(profile.n5) is GenericCycleN5RequestProfileV3
            for profile in prepared.generic_profiles
        )
        child_replications = tuple(
            profile.n5.replications for profile in prepared.generic_child_profiles
        )
        assert child_replications == (2, 2)
        assert all(child.source_atom_refs for child in prepared.children)
        assert len({child.semantic_ref for child in prepared.children}) == 2
        expected_standard_units = sum(child_replications)
        # Reserve one physical-call unit for protected work; this fixture runs
        # standard child calls only, so the reserve must remain unused.
        expected_protected_units = 1
        quota_policy = BudgetInvocationQuotaPolicy(
            allocation_id=f"cyc05-complete-two-child-{uuid.uuid4().hex}",
            total_units=expected_standard_units + expected_protected_units,
            protected_units=expected_protected_units,
        )
        assert quota_policy.work_unit == "n5_physical_invocation"
        assert quota_policy.price_origin == "unknown"
        selected_profiles: list[Any] = []
        for profile in prepared.generic_profiles:
            n5_fields = profile.n5.model_dump(mode="python")
            n5_fields.update(
                invocation_quota_policy=quota_policy,
                invocation_purpose="standard",
            )
            selected_n5 = GenericCycleN5RequestProfileV3.model_validate(n5_fields)
            profile_fields = profile.model_dump(mode="python", exclude={"content_hash"})
            profile_fields["n5"] = selected_n5
            selected_profiles.append(
                _hashed_model(type(profile), profile_fields, hash_fn=gy_content_hash)
            )
        configured_profiles = tuple(selected_profiles)
        assert all(
            configured.content_hash != source.content_hash
            for configured, source in zip(
                configured_profiles,
                prepared.generic_profiles,
                strict=True,
            )
        )
        assert tuple(profile.profile_selection_ref for profile in configured_profiles) == tuple(
            profile.profile_selection_ref for profile in prepared.generic_profiles
        )
        assert all(
            profile.n5.invocation_quota_policy == quota_policy
            and profile.n5.invocation_purpose == "standard"
            for profile in configured_profiles
        )
        assert (
            sum(
                profile.n5.replications
                for profile in configured_profiles
                if profile.profile_selection_kind == "n4_candidate_child"
            )
            == expected_standard_units
        )
        prepared = replace(
            prepared,
            app_kwargs={
                **prepared.app_kwargs,
                "generic_cycle_simulation_profiles": configured_profiles,
            },
            generic_profiles=configured_profiles,
            root_profile=configured_profiles[0],
            generic_child_profiles=configured_profiles[1:],
        )
    original_compiler = service_owner.build_design_problem_from_nl_request

    async def run_real_compiler(**kwargs: Any) -> Any:
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        return await original_compiler(**kwargs)

    monkeypatch.setattr(service_owner, "build_design_problem_from_nl_request", run_real_compiler)
    actual_requests: list[Any] = []
    original_run = JointSimulationHorizonController.run

    def observe_actual_run(controller: Any, request: Any) -> Any:
        actual_requests.append(request)
        return original_run(controller, request)

    monkeypatch.setattr(JointSimulationHorizonController, "run", observe_actual_run)
    observed_budget_owners: list[Any] = []
    if quota_policy is not None:
        original_budget_owner_builder = run_lifecycle._build_control_nl_producer_budget_reconciler

        def capture_budget_owner(**kwargs: Any) -> Any:
            observer = original_budget_owner_builder(**kwargs)
            observed_budget_owners.append(observer)
            return observer

        monkeypatch.setattr(
            run_lifecycle,
            "_build_control_nl_producer_budget_reconciler",
            capture_budget_owner,
        )
    app = create_runtime_api_app(**prepared.app_kwargs)
    with TestClient(app) as client:
        service = app.state._control_service
        request_json = _selected_generic_n4_request_json(
            service=service,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
        )
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "ordinary-question-native"},
            json={**request_json, "max_iterations": 1},
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        candidate_sidecar_put_calls = 0
        if candidate_sidecar_failure != "none":
            from polisyos.core.artifacts import (
                ArtifactOwnershipError,
                OwnershipIndexPublicationIndeterminateError,
            )

            original_put_json_artifact_ref = service._put_json_artifact_ref

            def refuse_candidate_sidecar_put(payload: object, *, kind: str, **kwargs: Any) -> Any:
                nonlocal candidate_sidecar_put_calls
                if kind == "runtime.candidate_normative_applicability_projection":
                    candidate_sidecar_put_calls += 1
                    if candidate_sidecar_failure == "owner_publication_indeterminate":
                        raise OwnershipIndexPublicationIndeterminateError("a" * 64, None)
                    raise ArtifactOwnershipError("controlled_optional_sidecar_write_refusal")
                return original_put_json_artifact_ref(payload, kind=kind, **kwargs)

            monkeypatch.setattr(service, "_put_json_artifact_ref", refuse_candidate_sidecar_put)
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=accepted["job_id"],
            )
            == accepted["job_id"]
        )
        job = service._control_store.get_job(accepted["job_id"])
        assert job is not None
        assert job.state == "completed", {"state": job.state, "error": job.error_message}
        assert job.progress["execution_intent_band"] == "simulate_only_attempt"
        assert candidate_sidecar_put_calls == int(candidate_sidecar_failure != "none")
        stored_candidate_publication = job.progress.get(
            "candidate_normative_applicability_publication"
        )
        assert isinstance(stored_candidate_publication, dict)
        assert "candidate_normative_applicability_projection" not in job.progress
        if candidate_sidecar_failure != "none":
            expected_reason = (
                "candidate_artifact_owner_publication_indeterminate"
                if candidate_sidecar_failure == "owner_publication_indeterminate"
                else "candidate_artifact_owner_write_refused"
            )
            assert stored_candidate_publication == {
                "schema_version": "policyos.runtime.candidate_normative_publication.v1",
                "status": "unavailable",
                "projection_ref": None,
                "reason_code": expected_reason,
            }
        else:
            assert stored_candidate_publication["status"] == "published"
            assert stored_candidate_publication["projection_ref"]
        run_id = job.progress["core_run_id"]
    # Recreate the actual reader/store/index, not only the app around the
    # producing in-memory API context. This remains a same-process witness.
    reader_context = build_runtime_api_context(
        cas_root=prepared.cas_root,
        core_runs_root=prepared.runtime_api_context.core_runs_root,
    )
    assert reader_context is not prepared.runtime_api_context
    assert reader_context.store is not prepared.runtime_api_context.store
    assert reader_context.run_index is not prepared.runtime_api_context.run_index
    reader_kwargs = {
        **prepared.app_kwargs,
        "container_overrides": RuntimeContainerOverrides(runtime_api_context=reader_context),
        # Historical replay must use the persisted selected profile, not the
        # producer's configured Python profile objects or a current selection.
        "generic_cycle_simulation_profiles": (),
        "generic_cycle_simulation_root_profile_id": None,
    }
    with TestClient(create_runtime_api_app(**reader_kwargs)) as reader:
        response = reader.get(f"/api/v1/runs/{run_id}")
        assert response.status_code == 200, response.text
        projection = response.json()["run"]["generic_cycle_simulation"]
        assert projection["artifact_status"] == "resolved"
        assert projection["publication_authority"] is False
        assert projection["currentness_status"] == "not_established"
        assert {
            row["profile_selection_ref"] for row in projection["child_profile_bindings"]
        } == set(prepared.child_keys)
        observations = [
            row for row in projection["n5_observations"] if row["status"] == "joint_simulated"
        ]
        assert len(observations) == child_count
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            compiled = service_owner.CompiledRecursiveGenerationCycleRun.model_validate(
                read_core_json_artifact(
                    reader_context.store, ArtifactRef.model_validate(projection["source_ref"])
                ).value
            )
        assert compiled.generic_cycle_simulation_handoff is not None
        assert compiled.n4_child_profile_set_ref is not None
        assert compiled.n4_recursive_source_ref is not None
        parent_handoff = compiled.generic_cycle_simulation_handoff
        served_source_run_id = compiled.n4_recursive_source_run_id
        assert served_source_run_id is not None
        assert served_source_run_id == parent_handoff.run_id
        assert compiled.n4_recursive_source_job_id == accepted["job_id"]
        assert compiled.n4_recursive_source_tenant_id == tenant_id
        assert compiled.n4_recursive_source_cell_id == cell_id
        assert compiled.n4_recursive_source_context_job_ref == parent_handoff.context_job_ref
        assert parent_handoff.n4_child_profile_family_ref is not None
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            served_n4_source = GenerationSourceRepository(reader_context.store).load(
                compiled.n4_recursive_source_ref,
                run_id=served_source_run_id,
                expected_run_id=parent_handoff.run_id,
                expected_job_id=accepted["job_id"],
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                context_job_ref=compiled.n4_recursive_source_context_job_ref,
                profile_ref=parent_handoff.profile_ref,
                n4_child_profile_family_ref=parent_handoff.n4_child_profile_family_ref,
            )
        assert served_n4_source.run_id == served_source_run_id
        assert served_n4_source.problem == compiled.design_problem
        assert served_n4_source.generation_result.status == "generated"
        assert served_n4_source.trinity_bundle is not None

        fresh_job_response = reader.get(f"/api/v1/control/jobs/{accepted['job_id']}")
        assert fresh_job_response.status_code == 200, fresh_job_response.text
        fresh_job_payload = fresh_job_response.json()
        candidate_progress = fresh_job_payload["progress"]
        fresh_service = reader.app.state._control_service
        fresh_job = fresh_service._control_store.get_job(accepted["job_id"])
        assert fresh_job is not None and fresh_job.state == "completed"
        assert fresh_job.progress["normative_disposition_status"] == "not_run"
        assert "normative_disposition" not in fresh_job.progress
        assert "candidate_normative_applicability_publication" in fresh_job.progress
        assert not any(
            key.startswith("candidate_normative_applicability_projection")
            for key in fresh_job.progress
        )

        outbox_response = reader.get("/api/v1/control/outbox?limit=500")
        assert outbox_response.status_code in {200, 403}, outbox_response.text
        assert "candidate_normative_applicability_" not in outbox_response.text
        serialized_outbox = fresh_service.list_control_outbox(state=None, limit=500).model_dump(
            mode="json"
        )
        assert "candidate_normative_applicability_" not in json.dumps(serialized_outbox)

        authorized_scope = AccessScope.from_user_claims(claims)
        malformed_pointer_job = replace(
            fresh_job,
            progress={
                **fresh_job.progress,
                "candidate_normative_applicability_publication": {
                    "status": "published",
                    "projection_ref": {"artifact_id": "malformed"},
                },
            },
        )
        mismatched_pointer_job = replace(
            fresh_job,
            progress={
                **fresh_job.progress,
                "candidate_normative_applicability_publication": {
                    "schema_version": "policyos.runtime.candidate_normative_publication.v1",
                    "status": "unavailable",
                    "projection_ref": None,
                    "reason_code": "controlled_later_pointer_change",
                },
            },
        )
        for restricted_scope in (
            replace(authorized_scope, tenant_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
            replace(authorized_scope, cell_id="different-cell"),
            replace(authorized_scope, roles=frozenset()),
        ):
            token = set_current_access_scope(restricted_scope)
            try:
                restricted_record = (
                    fresh_service._current_candidate_normative_applicability_job_record(
                        malformed_pointer_job
                    )
                )
            finally:
                reset_current_access_scope(token)
            assert not any(
                key.startswith("candidate_normative_applicability_")
                for key in restricted_record.progress
            )

        token = set_current_access_scope(authorized_scope)
        try:
            malformed_pointer_record = (
                fresh_service._current_candidate_normative_applicability_job_record(
                    malformed_pointer_job
                )
            )
            mismatched_pointer_record = (
                fresh_service._current_candidate_normative_applicability_job_record(
                    mismatched_pointer_job
                )
            )
            later_note_record = fresh_service._current_candidate_normative_applicability_job_record(
                replace(
                    fresh_job,
                    progress={**fresh_job.progress, "later_review_note": "retained"},
                )
            )
        finally:
            reset_current_access_scope(token)
        malformed_publication = malformed_pointer_record.progress[
            "candidate_normative_applicability_publication"
        ]
        assert malformed_publication["status"] == "unavailable"
        assert malformed_publication["reason_code"] == (
            "candidate_projection_publication_pointer_invalid"
        )
        assert "candidate_normative_applicability_projection" not in (
            malformed_pointer_record.progress
        )
        assert "candidate_normative_applicability_projection_artifact_ref" not in (
            malformed_pointer_record.progress
        )
        assert mismatched_pointer_record.progress[
            "candidate_normative_applicability_publication"
        ] == {
            "schema_version": "policyos.runtime.candidate_normative_publication.v1",
            "status": "unavailable",
            "projection_ref": None,
            "reason_code": "completion_outbox_binding_not_established",
        }
        assert "candidate_normative_applicability_projection" not in (
            mismatched_pointer_record.progress
        )
        assert later_note_record.progress["later_review_note"] == "retained"
        assert (
            later_note_record.progress["candidate_normative_applicability_publication"]
            == (candidate_progress["candidate_normative_applicability_publication"])
        )
        if candidate_sidecar_failure == "none":
            assert "candidate_normative_applicability_projection" in later_note_record.progress

        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
        )

        def malformed_historical_owner(*, job_id: str, expected_run_id: str) -> Any:
            del job_id, expected_run_id
            raise ControlJobExecutionAdmissionError("control_job_execution_scope_not_established")

        with monkeypatch.context() as owner_patch:
            owner_patch.setattr(
                fresh_service._control_store,
                "historical_completed_job_execution_scope",
                malformed_historical_owner,
            )
            token = set_current_access_scope(authorized_scope)
            try:
                ownerless_record = (
                    fresh_service._current_candidate_normative_applicability_job_record(
                        malformed_pointer_job
                    )
                )
            finally:
                reset_current_access_scope(token)
        assert not any(
            key.startswith("candidate_normative_applicability_")
            for key in ownerless_record.progress
        )

        if candidate_sidecar_failure != "none":
            assert candidate_progress["candidate_normative_applicability_publication"][
                "status"
            ] == ("unavailable")
            assert candidate_progress["candidate_normative_applicability_publication"][
                "reason_code"
            ] == (
                "candidate_artifact_owner_publication_indeterminate"
                if candidate_sidecar_failure == "owner_publication_indeterminate"
                else "candidate_artifact_owner_write_refused"
            )
            assert "candidate_normative_applicability_projection" not in candidate_progress
            assert (
                "candidate_normative_applicability_projection_artifact_ref"
                not in candidate_progress
            )
            assert candidate_progress["normative_disposition"]["authorization_status"] == "blocked"
            assert candidate_progress["normative_disposition"]["ranked_recommendations"] == []
        else:
            candidate_projection = candidate_progress[
                "candidate_normative_applicability_projection"
            ]
            assert candidate_projection["schema_version"] == (
                "policyos.runtime.candidate_normative_applicability.v1"
            )
            assert candidate_projection["authority_purpose"] == "candidate_only"
            assert candidate_projection["status"] == "not_established"
            assert candidate_projection["legal_applicability_status"] == "not_established"
            assert candidate_projection["currentness_status"] == "not_established"
            assert candidate_projection["source_binding_status"] == "recomputed"
            assert candidate_projection["selected_n4_source_ref"] == (
                compiled.n4_recursive_source_ref.model_dump(mode="json")
            )
            candidate_report = candidate_projection["report"]
            assert candidate_report["schema_version"] == (
                "policyos.lex.normative_applicability_report.v1"
            )
            assert candidate_report["retrieval_status"] == "missing_store"
            assert candidate_report["status"] == "fail"
            assert candidate_report["selected_norms"] == []
            assert candidate_report["applied_norms"] == []
            assert "normative_applicability_report_ref" not in candidate_progress
            assert "normative_evidence" not in candidate_projection
            assert candidate_projection["source_refusal_code"] is None
            assert candidate_progress["normative_disposition_status"] == "not_run"
            # The ordinary fresh job reader independently recomputes the P20
            # projection. The candidate report must leave that separate gate
            # blocked rather than supplying an authorized recommendation.
            normative_disposition = candidate_progress["normative_disposition"]
            assert normative_disposition["authorization_status"] == "blocked"
            assert normative_disposition["ranked_recommendations"] == []

            candidate_projection_ref = ArtifactRef.model_validate(
                candidate_progress["candidate_normative_applicability_projection_artifact_ref"]
            )
            assert candidate_projection_ref.kind == (
                "runtime.candidate_normative_applicability_projection"
            )
            assert candidate_projection_ref.manifest_profile_sha256 is not None
            candidate_content_response = reader.get(
                f"/api/v1/artifacts/{candidate_projection_ref.artifact_id}/content",
                params={
                    "manifest_profile_sha256": candidate_projection_ref.manifest_profile_sha256
                },
            )
            # The composed authority gate precedes raw delivery. A verified
            # candidate artifact cannot be read as runtime closeout authority.
            assert candidate_content_response.status_code == 409, candidate_content_response.text
            denial = candidate_content_response.json()
            assert denial["code"] == "authority_surface_admission_blocked"
            decision = denial["extensions"]["authority_surface_decision"]
            assert decision["surface"] == "artifact"
            assert decision["purpose"] == "runtime_closeout_authority"
            assert decision["reason"] == "authority_surface_signal_missing"
            assert decision["status"] == "blocked" and decision["blocking"] is True
            assert decision["integrity_status"] == "verified"
            assert "candidate_firewall" in decision["composed_gate_inputs"]
            assert "content" not in denial

            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                served_candidate_content = read_core_json_artifact(
                    fresh_service._artifact_store,
                    candidate_projection_ref,
                ).value
            assert served_candidate_content == candidate_projection
            compiled_ref = ArtifactRef.model_validate(projection["source_ref"])
            recomputed_candidate_projection, candidate_input_refs = (
                fresh_service._build_candidate_normative_applicability_projection(
                    job=fresh_job,
                    compiled=compiled,
                    compiled_ref=compiled_ref,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
            )
            assert recomputed_candidate_projection.model_dump(mode="json") == candidate_projection
            assert candidate_input_refs == (compiled_ref, compiled.n4_recursive_source_ref)

            # The fresh selected-source reader refuses removal and an unbound
            # same-tenant manifest profile instead of producing a legal result.
            selected_n4_ref = compiled.n4_recursive_source_ref
            assert selected_n4_ref is not None
            source_blob, _source_manifest = fresh_service._artifact_store._paths(
                selected_n4_ref.artifact_id
            )
            held_source_blob = source_blob.with_name(source_blob.name + ".held-for-fg03")
            source_blob.rename(held_source_blob)
            try:
                removed_projection, _removed_inputs = (
                    fresh_service._build_candidate_normative_applicability_projection(
                        job=fresh_job,
                        compiled=compiled,
                        compiled_ref=compiled_ref,
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    )
                )
                removed_source_response = reader.get(f"/api/v1/control/jobs/{accepted['job_id']}")
            finally:
                held_source_blob.rename(source_blob)
            assert removed_projection.source_binding_status == "not_established"
            assert removed_projection.selected_n4_source_ref is None
            assert removed_projection.report is None
            assert removed_projection.source_refusal_code == "n4_source_integrity_not_established"
            assert removed_source_response.status_code == 200, removed_source_response.text
            removed_source_progress = removed_source_response.json()["progress"]
            assert (
                removed_source_progress["candidate_normative_applicability_publication"]["status"]
                == "unavailable"
            )
            assert "candidate_normative_applicability_projection" not in removed_source_progress
            assert (
                "candidate_normative_applicability_projection_artifact_ref"
                not in removed_source_progress
            )
            assert removed_source_progress["normative_disposition"]["authorization_status"] == (
                "blocked"
            )

            substituted_ref = fresh_service._put_json_artifact_ref(
                served_n4_source.model_dump(mode="json"),
                kind=selected_n4_ref.kind,
                schema_name=served_n4_source.schema_version,
                tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
            )
            assert substituted_ref.manifest_profile_sha256 is not None
            assert (
                substituted_ref.manifest_profile_sha256 != selected_n4_ref.manifest_profile_sha256
            )
            substituted_compiled = compiled.model_copy(
                update={"n4_recursive_source_ref": substituted_ref}
            )
            substituted_projection, substituted_inputs = (
                fresh_service._build_candidate_normative_applicability_projection(
                    job=fresh_job,
                    compiled=substituted_compiled,
                    compiled_ref=compiled_ref,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
            )
            assert substituted_projection.source_binding_status == "not_established"
            assert substituted_projection.selected_n4_source_ref is None
            assert substituted_projection.report is None
            assert (
                substituted_projection.source_refusal_code == "n4_source_selected_binding_refused"
            )
            assert substituted_inputs == (compiled_ref,)

        served_children = derive_n4_candidate_child_problems(
            served_n4_source.problem,
            served_n4_source.generation_result,
            model_id=served_n4_source.generation_result.model_id,
        )
        assert len(served_children) == child_count
        served_parent_problem_ref = cycle_job_design_problem_ref(served_n4_source.problem)
        served_source_result_ref = gy_content_hash(
            served_n4_source.generation_result.model_dump(mode="json")
        )
        served_children_by_selection_ref: dict[str, Any] = {}
        served_source_atom_refs = {
            str(candidate.atom.content_hash)
            for candidate in served_n4_source.generation_result.candidates
        }
        for child in served_children:
            child_atom_refs = tuple(sorted(str(ref) for ref in child.source_atom_refs))
            assert child.source_result_ref == served_source_result_ref
            assert set(child_atom_refs) <= served_source_atom_refs
            assert len(child_atom_refs) == 1
            selection_ref = generic_n4_child_profile_selection_ref(
                child.problem,
                parent_problem_ref=served_parent_problem_ref,
                source_result_ref=child.source_result_ref,
                source_atom_refs=child_atom_refs,
                semantic_ref=child.semantic_ref,
            )
            assert selection_ref not in served_children_by_selection_ref
            served_children_by_selection_ref[selection_ref] = child
        assert {
            str(ref) for child in served_children for ref in child.source_atom_refs
        } == served_source_atom_refs
        assert len(served_source_atom_refs) == child_count
        assert len({child.semantic_ref for child in served_children}) == child_count
        assert set(served_children_by_selection_ref) == {
            profile.profile_selection_ref
            for profile in (
                configured_profiles
                if configured_profiles is not None
                else prepared.generic_child_profiles
            )
            if profile.profile_selection_kind == "n4_candidate_child"
        }
        assert {_original_second_capture_child_group(child) for child in served_children} == {
            _original_second_capture_child_group(child) for child in prepared.children
        }
        if configured_profiles is not None:
            assert compiled.generic_cycle_simulation_handoff.profile == configured_profiles[0]
            selected_child_profiles = tuple(
                profile
                for profile in configured_profiles
                if profile.profile_selection_kind == "n4_candidate_child"
            )
        else:
            assert compiled.generic_cycle_simulation_handoff.profile == prepared.root_profile
            selected_child_profiles = prepared.generic_child_profiles
        profiles_by_id = {profile.profile_id: profile for profile in selected_child_profiles}
        profiles_by_selection_ref = {
            profile.profile_selection_ref: profile for profile in selected_child_profiles
        }
        assert len(profiles_by_id) == child_count
        assert len(profiles_by_selection_ref) == child_count
        assert set(profiles_by_selection_ref) == set(served_children_by_selection_ref)
        observed_profiles: set[str] = set()
        observed_source_atom_refs: set[str] = set()
        observed_child_semantics: set[str] = set()
        observed_quota_operation_ids: set[str] = set()
        numerical_witnesses: list[dict[str, Any]] = []
        for observation in observations:
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                input_record = GenericCycleSimulationN5InputV1.model_validate(
                    canon.from_canonical_bytes(
                        reader_context.store.get_bytes(
                            ArtifactRef.model_validate(observation["n5_input_ref"])
                        )
                    )
                )
                result = load_joint_simulation_result(
                    ArtifactRef.model_validate(observation["simulation_result_ref"]),
                    store=reader_context.store,
                )
                nodes = tuple(
                    node
                    for node in compiled.recursive_run.nodes
                    if isinstance(node, RecursiveCycleNode)
                    and node.cycle_run is not None
                    and any(
                        row.cycle_index == input_record.cycle_index
                        and row.simulation.generic_n5_input_ref
                        == ArtifactRef.model_validate(observation["n5_input_ref"])
                        for row in node.cycle_run.cycles
                    )
                )
                assert len(nodes) == 1
                (selected_node,) = nodes
                assert selected_node.leaf_context_ref is not None
                join_arguments = {
                    "artifact_store": reader_context.store,
                    "cycle_run": selected_node.cycle_run,
                    "cycle_index": input_record.cycle_index,
                    "node_ref": selected_node.node_ref,
                    "leaf_context_ref": selected_node.leaf_context_ref,
                    "child_profile_set_ref": compiled.n4_child_profile_set_ref,
                    "expected_parent_handoff": compiled.generic_cycle_simulation_handoff,
                    "expected_parent_problem": compiled.design_problem,
                    "expected_parent_n4_source_ref": compiled.n4_recursive_source_ref,
                    "expected_job_id": input_record.job_id,
                    "expected_run_id": input_record.run_id,
                    "expected_tenant_id": tenant_id,
                    "expected_cell_id": cell_id,
                }

                replay_historical_join = functools.partial(
                    resolve_generic_n5_historical_cycle_join, **join_arguments
                )

                joined = replay_historical_join()
                assert joined.status == "resolved"
                assert joined.authority_purpose == "cycle_input_candidate_only"
                assert joined.input_record == input_record
                assert joined.execution is not None
                assert joined.execution.input_ref == ArtifactRef.model_validate(
                    observation["n5_input_ref"]
                )
                assert joined.execution.result_ref == ArtifactRef.model_validate(
                    observation["simulation_result_ref"]
                )
                assert joined.input_record.profile == input_record.profile
                assert (
                    joined.input_record.profile.n5.invocation_quota_policy
                    == input_record.n5.invocation_quota_policy
                )
                parent_handoff = compiled.generic_cycle_simulation_handoff
                for source_ref, context_ref, profile_ref, family_ref in (
                    (
                        compiled.n4_recursive_source_ref,
                        parent_handoff.context_job_ref,
                        parent_handoff.profile_ref,
                        parent_handoff.n4_child_profile_family_ref,
                    ),
                    (
                        input_record.n4_source_ref,
                        input_record.context_job_ref,
                        input_record.profile_ref,
                        input_record.n4_child_profile_family_ref,
                    ),
                ):
                    assert family_ref is not None
                    assert family_ref.manifest_profile_sha256 is not None
                    source_manifest = reader_context.store.get_manifest(source_ref)
                    assert tuple(source_manifest.inputs) == (
                        input_ref_from_artifact_ref(
                            context_ref, role="cycle_substrate_context_job"
                        ),
                        input_ref_from_artifact_ref(
                            profile_ref, role="generic_cycle_simulation_profile"
                        ),
                        input_ref_from_artifact_ref(family_ref, role="n4_child_profile_family"),
                    )
                # A legacy profileless reference must remain unavailable even
                # when its identical blob and current default manifest exist.
                profileless_capsule = selected_node.leaf_context_ref.model_copy(
                    update={"manifest_profile_sha256": None}
                )
                with pytest.raises(
                    GenerationCycleError,
                    match="generic_n5_historical_selected_view_not_established",
                ):
                    replay_historical_join(leaf_context_ref=profileless_capsule)
                for field in ("expected_job_id", "expected_cell_id"):
                    with pytest.raises(ValueError, match=r"scope|binding|job"):
                        replay_historical_join(**{field: join_arguments[field] + "-foreign"})
                foreign_capsule = selected_node.leaf_context_ref.model_copy(
                    update={"manifest_profile_sha256": "sha256:" + "f" * 64}
                )
                with pytest.raises((OSError, ValueError), match=r"capsule|profile|manifest"):
                    replay_historical_join(leaf_context_ref=foreign_capsule)
                capsule_manifest = reader_context.store._manifest_path_for_ref(
                    ArtifactID.model_validate(selected_node.leaf_context_ref.artifact_id),
                    selected_node.leaf_context_ref.manifest_profile_sha256,
                )
                assert not capsule_manifest.is_symlink()
                assert capsule_manifest.resolve(strict=True).is_relative_to(
                    prepared.cas_root.resolve(strict=True)
                )
                original_manifest = capsule_manifest.read_bytes()
                held_manifest = capsule_manifest.with_name(capsule_manifest.name + ".held")
                assert not held_manifest.exists()
                capsule_manifest.rename(held_manifest)
                try:
                    with pytest.raises((OSError, ValueError), match=r"capsule|profile|manifest"):
                        replay_historical_join()
                finally:
                    held_manifest.rename(capsule_manifest)
                assert capsule_manifest.read_bytes() == original_manifest
                assert replay_historical_join().status == "resolved"
            profile = profiles_by_id[input_record.profile.profile_id]
            assert profile == input_record.profile
            child_selection = input_record.child_selection
            assert child_selection is not None
            assert child_selection.node_ref == selected_node.node_ref
            assert child_selection.profile_selection_ref == profile.profile_selection_ref
            assert child_selection.n4_source_ref == compiled.n4_recursive_source_ref
            assert child_selection.parent_problem_ref == served_parent_problem_ref
            expected_child = served_children_by_selection_ref[child_selection.profile_selection_ref]
            assert child_selection.problem == expected_child.problem
            assert child_selection.full_child_problem_ref == cycle_job_design_problem_ref(
                expected_child.problem
            )
            assert child_selection.source_result_ref == expected_child.source_result_ref
            assert child_selection.source_result_ref == served_source_result_ref
            assert child_selection.semantic_ref == expected_child.semantic_ref
            child_atom_refs = tuple(sorted(str(ref) for ref in expected_child.source_atom_refs))
            assert child_selection.source_atom_refs == child_atom_refs
            assert not (observed_source_atom_refs & set(child_atom_refs))
            observed_source_atom_refs.update(child_atom_refs)
            observed_child_semantics.add(child_selection.semantic_ref)
            observed_profiles.add(profile.profile_id)
            requests = tuple(
                request
                for request in actual_requests
                if request.world_model_record.content_hash
                == profile.context_inputs.world_model_record.content_hash
                and request.selected_outcomes == (input_record.outcome_variable,)
                and tuple(atom.content_hash for atom in request.intervention_atoms)
                == tuple(
                    row.derived_n5_atom.content_hash
                    for row in input_record.component_materializations
                )
            )
            assert len(requests) == 1
            (request,) = requests
            assert request.horizon == profile.n5.horizon
            assert request.horizon.start == request.horizon.end == 0
            assert request.horizon.step == 1
            assert request.comparator_refs == profile.n5.comparator_refs == ()
            assert request.budget_ref == profile.n5.budget_ref
            assert request.baseline_state == profile.n5.baseline_state
            assert request.seed == profile.n5.seed == 11
            assert request.replications == profile.n5.replications == 2
            units = {
                slot.slot_id: slot.unit
                for slot in profile.context_inputs.world_model_record.policy_slot_map
            }
            outcome = input_record.outcome_variable
            assert units[outcome]
            assignments = tuple(
                assignment
                for atom in request.intervention_atoms
                for assignment in atom.causal_do_expr.assignments
            )
            assert len(assignments) == 1
            assignment = assignments[0]
            assert assignment.value_expr is None
            assert units[assignment.variable]
            intervention_delta = (
                float(assignment.value) - profile.n5.baseline_state[assignment.variable]
            )
            if supported_model_order is not None:
                assert intervention_delta != 0.0
            expected_coefficient = 0.75 if supported_model_order == "alternative_first" else 0.5
            expected_effect = expected_coefficient * intervention_delta
            # Individual/joint scopes are not independent replications. Read the
            # actual per-seed samples from the selected joint trajectory instead.
            joint_trajectories = [
                trajectory for trajectory in result.trajectories if trajectory.run_level == "joint"
            ]
            assert len(joint_trajectories) == 1
            (joint_point,) = joint_trajectories[0].points
            sampling = joint_point.replication_sampling
            assert sampling is not None
            expected_seeds = tuple(
                range(profile.n5.seed, profile.n5.seed + profile.n5.replications)
            )
            assert sampling.replicate_count == profile.n5.replications
            assert sampling.seeds == expected_seeds
            assert tuple(sample.seed for sample in sampling.samples) == expected_seeds
            if quota_policy is not None:
                physical_work = tuple(result.physical_work_observations)
                assert len(physical_work) == profile.n5.replications
                assert tuple(item.effective_seed for item in physical_work) == expected_seeds
                assert all(
                    item.status == "completed"
                    and item.invocation_quota_status == "completed"
                    and item.invocation_quota_purpose == "standard"
                    and item.invocation_quota_profile_digest is not None
                    and item.invocation_quota_operation_id is not None
                    and item.invocation_quota_request_digest is not None
                    for item in physical_work
                )
                operation_ids = {item.invocation_quota_operation_id for item in physical_work}
                assert len(operation_ids) == profile.n5.replications
                assert not (observed_quota_operation_ids & operation_ids)
                observed_quota_operation_ids.update(operation_ids)
            effects = [sample.effects[outcome] for sample in sampling.samples]
            assert len(effects) == profile.n5.replications
            if recording_mode == "served_tax_global_scalar":
                assert profile.n5.baseline_state[outcome] == 100.0
                _assert_conditioned_fiscal_affine_effects(
                    samples=effects,
                    joint_effect=joint_point.effect[outcome],
                    expected_effect=expected_effect,
                )
            else:
                assert effects == pytest.approx(
                    [expected_effect] * profile.n5.replications, abs=0.02
                )
                assert joint_point.effect[outcome] == pytest.approx(expected_effect, abs=0.02)
            assert result.uncertainty_kind == "K_sim"
            assert result.world_credal_state_before == result.world_credal_state_after
            if ordered_alternatives:
                assert isinstance(profile.n5, GenericCycleN5RequestProfileV2)
                assert len(request.engine_plan) == len(profile.n5.ncm_plan_refs) == 2
                assert request.engine_plan[0].ncm_spec.is_acyclic is False
                assert request.engine_plan[1].ncm_spec.is_acyclic is True
                assert result.engine_decisions[0].decision == "unsupported"
                assert "cyclic_ncm_rejected" in result.engine_decisions[0].blockers
                assert result.engine_decisions[1].decision == "selected"
            elif supported_model_order is not None:
                from polisyos.core.artifacts import ensure_ir_artifact_store
                from polisyos.ir.analytics.ncm import load_ncm_spec_default_view
                from polisyos.ir.registry.refs import NCMSpecRef

                assert isinstance(profile.n5, GenericCycleN5RequestProfileV2)
                assert len(request.engine_plan) == len(profile.n5.ncm_plan_refs) == 2
                assert all(
                    plan.ncm_spec is not None and plan.ncm_spec.is_acyclic
                    for plan in request.engine_plan
                )
                assert all(
                    plan.engine_kind == request.engine_plan[0].engine_kind
                    and plan.objective_ref == request.engine_plan[0].objective_ref
                    and plan.variable_map == request.engine_plan[0].variable_map
                    for plan in request.engine_plan
                )
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    persisted_models = tuple(
                        load_ncm_spec_default_view(
                            ensure_ir_artifact_store(reader_context.store),
                            NCMSpecRef.model_validate(ref.model_dump(mode="python")),
                        )
                        for ref in profile.n5.ncm_plan_refs
                    )
                assert tuple(plan.ncm_spec for plan in request.engine_plan) == persisted_models
                target_coefficients_list: list[float] = []
                for model in persisted_models:
                    equations = tuple(
                        equation
                        for equation in model.structural_equations
                        if equation.variable == outcome
                    )
                    assert len(equations) == 1
                    target_coefficients_list.append(
                        equations[0].equation_params["coefficients"][assignment.variable]
                    )
                target_coefficients = tuple(target_coefficients_list)
                expected_coefficients = (
                    (0.5, 0.75) if supported_model_order == "declared_first" else (0.75, 0.5)
                )
                assert target_coefficients == expected_coefficients
                assert all(
                    {assignment.variable, outcome} <= set(model.endogenous_vars)
                    for model in persisted_models
                )
                assert profile.selected_ncm_ref == profile.n5.ncm_plan_refs[0]
                assert len(result.engine_decisions) == 1
                assert result.engine_decisions[0].decision == "selected"
                assert expected_effect != target_coefficients[1] * intervention_delta
            else:
                assert len(request.engine_plan) == 1
                assert result.engine_decisions[0].decision == "selected"
            numerical_witnesses.append(
                {
                    "profile_id": profile.profile_id,
                    "profile_content_hash": profile.content_hash,
                    "problem_ref": input_record.design_problem_ref,
                    "input_ref": observation["n5_input_ref"],
                    "result_ref": observation["simulation_result_ref"],
                    "model_refs": [
                        ref.model_dump(mode="json")
                        for ref in (
                            profile.n5.ncm_plan_refs
                            if ordered_alternatives or supported_model_order is not None
                            else (profile.selected_ncm_ref,)
                        )
                    ],
                    "outcome": outcome,
                    "outcome_unit": units[outcome],
                    "target": assignment.variable,
                    "target_unit": units[assignment.variable],
                    "target_value": assignment.value,
                    "expected_effect": expected_effect,
                    "observed_effects": effects,
                    "supported_model_order": supported_model_order,
                    "model_coefficients": list(target_coefficients)
                    if supported_model_order is not None
                    else [],
                    "historical_join": {
                        "status": joined.status,
                        "leaf_context_ref": selected_node.leaf_context_ref.model_dump(mode="json"),
                        "controls": [
                            "parent_and_child_source_selected_family_inputs",
                            "legacy_profileless_capsule_unavailable",
                            "wrong_job",
                            "wrong_cell",
                            "foreign_selected_capsule_view",
                            "removed_selected_capsule_manifest",
                            "exact_manifest_restored",
                        ],
                    },
                    "numeric_oracle": (
                        {
                            "scope": "conditioned_affine_binary64_outcome_baseline_100",
                            "relative_tolerance": 0,
                            "absolute_tolerance": 8 * math.ulp(100.0),
                        }
                        if recording_mode == "served_tax_global_scalar"
                        else {"scope": "existing_generic_fixture", "absolute_tolerance": 0.02}
                    ),
                    "replication_seeds": list(sampling.seeds),
                    "scope_roles": [trajectory.run_level for trajectory in result.trajectories],
                    "physical_work_event_ids": list(
                        joint_trajectories[0].diagnostics["physical_work_event_ids"]
                    ),
                    "horizon": request.horizon.model_dump(mode="json"),
                    "comparator_refs": list(request.comparator_refs),
                    "budget_ref": request.budget_ref,
                    "engine_decisions": [
                        decision.model_dump(mode="json") for decision in result.engine_decisions
                    ],
                    "limitations": list(profile.limitations),
                }
            )
        assert observed_profiles == set(profiles_by_id)
        if recording_mode == "synthetic_n5_explicit_scope_capture":
            assert observed_child_semantics == {child.semantic_ref for child in served_children}
            assert observed_source_atom_refs == {
                str(ref) for child in served_children for ref in child.source_atom_refs
            }
            assert len(observed_child_semantics) == 2
            # This fixture deliberately serves two different source-derived
            # intervention targets. Check their actual fresh-reader results
            # against this fixture's independent linear oracle; do not impose
            # a general rule that every pair of children must differ numerically.
            distinct_child_witnesses = sorted(
                numerical_witnesses,
                key=lambda witness: float(witness["expected_effect"]),
            )
            assert len(distinct_child_witnesses) == 2
            assert [witness["target"] for witness in distinct_child_witnesses] == [
                "global.tax_rate",
                "cells.distress_score",
            ]
            assert [witness["target_unit"] for witness in distinct_child_witnesses] == [
                "ratio",
                "synthetic_score",
            ]
            assert {witness["outcome"] for witness in distinct_child_witnesses} == {
                "employment_retention"
            }
            assert {witness["outcome_unit"] for witness in distinct_child_witnesses} == {
                "synthetic_score"
            }
            expected_child_effects = (0.125, 0.15)
            assert tuple(
                float(witness["expected_effect"]) for witness in distinct_child_witnesses
            ) == pytest.approx(expected_child_effects, abs=1e-12)
            fresh_reader_child_effects = tuple(
                tuple(float(effect) for effect in witness["observed_effects"])
                for witness in distinct_child_witnesses
            )
            for observed, expected in zip(
                fresh_reader_child_effects,
                expected_child_effects,
                strict=True,
            ):
                assert observed == pytest.approx((expected, expected), abs=1e-12)
            assert fresh_reader_child_effects[0] != fresh_reader_child_effects[1]
    if recording_mode == "served_tax_global_scalar":
        assert prepared.recorded_problem.domain == "fiscal"
        assert prepared.recorded_problem.outcome_of_interest.target_variable == "government.balance"
        assert units["government.balance"] == "usd"
        assert units["global.tax_rate"] == "ratio"
    if quota_policy is not None:
        assert len(observed_budget_owners) == 1
        budget_owner = observed_budget_owners[0]
        bound_quota = budget_owner.invocation_quota_profile
        assert bound_quota is not None
        assert bound_quota.model_dump(mode="python", exclude={"run_binding"}) == (
            quota_policy.model_dump(mode="python")
        )
        assert budget_owner.invocation_purpose == "standard"
        assert budget_owner.invocation_guarantee == "protected_invocations"
        capacity = budget_owner.observe_standard_invocation_capacity()
        assert capacity.status == "exhausted"
        assert capacity.predicate_basis == "independently_reconciled"
        assert capacity.standard_limit_units == expected_standard_units
        assert capacity.standard_remaining_units == 0
        assert capacity.protected_limit_units == expected_protected_units
        assert capacity.protected_remaining_units == expected_protected_units
        assert len(capacity.terminal_witnesses) == expected_standard_units
        assert len(observed_quota_operation_ids) == expected_standard_units
        assert observed_quota_operation_ids == {
            operation_id for operation_id, _ in capacity.terminal_witnesses
        }
        probe_identity = uuid.uuid4().hex.encode("ascii")
        with (
            budget_owner.invocation_purpose_scope_from_selected_owner(
                quota_policy,
                purpose="standard",
            ),
            pytest.raises(
                BudgetExhaustedError,
                match="configured N5 invocation allocation exhausted",
            ),
        ):
            budget_owner.reserve_invocation(
                hashlib.sha256(b"cyc05-standard-capacity-probe:" + probe_identity).hexdigest(),
                hashlib.sha256(b"cyc05-standard-capacity-request:" + probe_identity).hexdigest(),
            )
        capacity_after_probe = budget_owner.observe_standard_invocation_capacity()
        assert capacity_after_probe.standard_remaining_units == 0
        assert capacity_after_probe.protected_remaining_units == expected_protected_units
        assert capacity_after_probe.terminal_witnesses == capacity.terminal_witnesses
    record_property(
        "ordinary_generic_question_witness",
        json.dumps(
            {
                "fixture_mode": recording_mode,
                "source_recording_id": prepared.source_recording_id,
                "source_recording_content_hash": prepared.source_recording_content_hash,
                "question_statement": prepared.recorded_problem.problem_statement,
                "preparation": {
                    "user": ["question", "explicit_simulate_only_intent"],
                    "server_profile": [
                        "ncm_resource",
                        "single_point_horizon",
                        "empty_comparator_set",
                        "budget_ref",
                        "candidate_scm_and_units",
                        "seed_and_replications",
                    ],
                    "route_qualified": "ncm_parallel_worlds",
                    "other_engine_labels": "unqualified_by_this_witness",
                    "reader": "new_store_and_index_empty_config_selected_cas_same_process",
                    "boundary": "declared_synthetic_not_empirically_grounded",
                },
                "observations": numerical_witnesses,
            },
            sort_keys=True,
        ),
    )
