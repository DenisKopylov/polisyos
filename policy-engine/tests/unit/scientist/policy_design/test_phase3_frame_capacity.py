"""Phase 3 reads a large frame only under a caller-selected capacity."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.foundry._internal.quickstart import build_trivial_trinity_bundle
from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    problem_frame_capacity_scope,
)
from polisyos.scientist.nodes.builtins.state_keys import INPUT_TRINITY_BUNDLE_REF
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.phase3 import _resolve_candidate, resolve_phase3_gate
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
    persist_policy_candidate_trinity_bundle,
)


def _setup(tmp_path: Path) -> tuple[ExecutionContext, PolicyCandidateSchema, ProblemFrameCapacity]:
    store = FileSystemCAS(tmp_path / "cas")
    registry = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry, run_id="phase3_capacity")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.phase3.capacity"))
    profile = ProblemFrameCapacity(profile_id="phase3_profile", version="1", max_kpis=31)
    frame = ProblemFrame.model_validate(
        {
            "schema_version": "1.1",
            "problem_id": "case",
            "domain": "custom",
            "capacity_profile": profile.model_dump(),
            "kpis": [
                {"kpi_id": f"k{i}", "metric_id": f"metric{i}", "direction": "maximize"}
                for i in range(31)
            ],
        },
        context={"problem_frame_capacity": profile},
    )
    base = PolicyCandidateSchema.from_trinity_bundle(
        build_trivial_trinity_bundle("sha256:" + "0" * 64), candidate_id="candidate"
    )
    payload = base.model_dump(mode="python")
    payload["trinity_bundle"]["problem_frame"] = frame.model_dump(mode="python")
    candidate = PolicyCandidateSchema.model_validate(
        payload, context={"problem_frame_capacity": profile}
    )
    return ctx, candidate, profile


def _unreadable(gate: object) -> bool:
    return any(
        reason.startswith("phase3.selected_candidate_unreadable:")
        for reason in gate.blocking_reasons
    )


def test_candidate_and_trinity_cas_reach_phase3_with_trusted_profile(tmp_path: Path) -> None:
    ctx, candidate, profile = _setup(tmp_path)
    other = profile.model_copy(update={"profile_id": "other"})
    ref = persist_policy_candidate_schema(
        ctx.store, candidate, return_selected_profile=True, problem_frame_capacity=profile
    )
    candidate_state = ExperimentState(
        run_id="phase3_capacity", params={"policy_candidate_ref": ref.model_dump(mode="json")}
    )
    trinity_ref = persist_policy_candidate_trinity_bundle(
        ctx.store, ref, problem_frame_capacity=profile
    )
    trinity_state = ExperimentState(
        run_id="phase3_capacity", inputs={INPUT_TRINITY_BUNDLE_REF: trinity_ref}
    )
    for state in (candidate_state, trinity_state):
        assert _unreadable(resolve_phase3_gate(ctx, state, create_deterministic_ambiguity=False))
        assert _unreadable(
            resolve_phase3_gate(
                ctx, state, problem_frame_capacity=other, create_deterministic_ambiguity=False
            )
        )
        gate = resolve_phase3_gate(
            ctx, state, problem_frame_capacity=profile, create_deterministic_ambiguity=False
        )
        assert not _unreadable(gate)
        assert not gate.gate_passed  # The test did not provide welfare or ambiguity evidence.
        with problem_frame_capacity_scope(profile):
            assert not _unreadable(
                resolve_phase3_gate(ctx, state, create_deterministic_ambiguity=False)
            )
            resolved = _resolve_candidate(ctx, state)
            assert resolved is not None
            assert resolved.trinity_bundle.problem_frame.kpis[-1].kpi_id == "k30"
        assert _unreadable(resolve_phase3_gate(ctx, state, create_deterministic_ambiguity=False))


def test_direct_candidate_is_revalidated_and_parent_capacity_cannot_expand(tmp_path: Path) -> None:
    ctx, candidate, profile = _setup(tmp_path)
    state = ExperimentState(run_id="phase3_capacity")
    assert _unreadable(
        resolve_phase3_gate(ctx, state, candidate=candidate, create_deterministic_ambiguity=False)
    )
    assert not _unreadable(
        resolve_phase3_gate(
            ctx,
            state,
            candidate=candidate,
            problem_frame_capacity=profile,
            create_deterministic_ambiguity=False,
        )
    )
    narrow = profile.model_copy(update={"max_kpis": 30})
    with problem_frame_capacity_scope(narrow), pytest.raises(ValueError, match="cannot expand"):
        resolve_phase3_gate(ctx, state, candidate=candidate, problem_frame_capacity=profile)
