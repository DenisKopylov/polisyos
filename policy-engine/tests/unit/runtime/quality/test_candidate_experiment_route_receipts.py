"""Component controls for candidate-experiment receipt shape and closed history.

Selected references here are test values, not CAS ownership evidence. These
checks do not establish a protected action, source rights, or a live lease.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactManifest,
    ArtifactRef,
    IntegrityInfo,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_for_manifest,
)
from polisyos.runtime.http.services.control_plane_store import AcquisitionActionHeadRecord
from polisyos.runtime.quality.acquisition_evaluation import AcquisitionSelectedEvaluation
from polisyos.runtime.quality.acquisition_route_loop import (
    AcquisitionCandidateExperimentPhaseReceipt,
    AcquisitionCandidateExperimentTerminalReceipt,
    AcquisitionRouteClosureError,
    AcquisitionRouteLoop,
    AcquisitionRoutePhaseReceipt,
    parse_acquisition_route_loop_receipt,
    parse_acquisition_route_phase_receipt,
)
from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
    CandidateUnpricedPolicyScope,
)
from polisyos.runtime.quality.generation_cycle import LoopVOIDecision

NOW = datetime(2026, 11, 4, tzinfo=UTC)


def _hash(digit: str) -> str:
    return "sha256:" + digit * 64


def _ref(kind: str, digit: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=_hash(digit),
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256=_hash("f"),
    )


def _route_loop_manifest(receipt_ref: str) -> ArtifactManifest:
    """Build the exact selected-manifest type consumed by route readers."""
    artifact_id = ArtifactID.model_validate(receipt_ref)
    return ArtifactManifest(
        manifest_schema_version="v3",
        artifact_id=artifact_id,
        kind="runtime_quality.acquisition_route_loop_receipt",
        media_type="application/json",
        byte_size=0,
        artifact_schema=SchemaInfo(
            name="polisyos.runtime.AcquisitionRouteLoopReceipt", version="1.2"
        ),
        integrity=IntegrityInfo(sha256=artifact_id.root),
    )


def _scope() -> CandidateUnpricedPolicyScope:
    return CandidateUnpricedPolicyScope(
        tenant_id="tenant-a",
        cell_id="cell-a",
        run_id="run-a",
        source_job_id="source-a",
        design_problem_ref=_hash("1"),
        design_problem_basis_ref=_hash("2"),
        source_cycle_index=0,
        candidate_id="candidate-a",
        candidate_content_hash=_hash("3"),
        requirement_id="requirement-a",
        compiled_requirement_ref="compiled-requirement-a",
        candidate_digest=_hash("4"),
        planner_report_hash=_hash("5"),
        compiled_ref=_ref("runtime.compiled_recursive_generation_cycle", "6"),
        planner_report_ref=_ref("runtime.acquisition_planner_report", "7"),
        compiler_report_ref=_ref("runtime.data_requirement_compilation_report", "8"),
        configured_port_source_ref=_ref("runtime.quality.n7_configured_candidate_port_source", "9"),
    )


def _common() -> dict[str, object]:
    return {
        "receipt_id": "action-a.requested",
        "tenant_id": "tenant-a",
        "cell_id": "cell-a",
        "run_id": "run-a",
        "source_job_id": "source-a",
        "route_id": _hash("a"),
        "action_generation": 1,
        "job_id": "action-a",
        "source_payload_ref": _hash("b"),
        "capability_manifest_ref": _hash("c"),
        "request_content_hash": _hash("d"),
        "policy_scope": _scope(),
        "policy_ref": _ref("runtime_quality.candidate_unpriced_acquisition_policy", "e"),
        "authority_decision_ref": _ref("runtime_quality.agent_action_authority_decision", "0"),
        "voi_decision": LoopVOIDecision(
            candidate_id="candidate-a",
            terminal_kind="human_decision_required",
            scheduler_action="reject",
            scheduler_reason="roi_below_threshold",
            priority=0.0,
            next_action="escalate",
            reason="roi_below_threshold",
        ),
        "generated_at": NOW,
    }


def _phase(**updates: object) -> AcquisitionCandidateExperimentPhaseReceipt:
    return AcquisitionCandidateExperimentPhaseReceipt.model_validate(
        {
            **_common(),
            "coarse_phase": "requested",
            "receipt_phase": "requested",
            "recovery_state": "none",
            **updates,
        }
    )


def test_phase_roundtrip_keeps_selected_inputs_and_actual_roi_without_cost_claim() -> None:
    phase = _phase()
    wire = phase.model_dump(mode="json")
    assert parse_acquisition_route_phase_receipt(wire) == phase
    assert phase.compiled_ref == _scope().compiled_ref
    assert phase.planner_report_hash == _scope().planner_report_hash
    assert wire["voi_decision"]["scheduler_action"] == "reject"
    assert wire["voi_decision"]["scheduler_reason"] == "roi_below_threshold"
    assert wire["request_content_hash"] == _hash("d")
    assert wire["monetary_cost"] == wire["information_value"] == "not_established"
    assert wire["observed_data_authority"] is wire["publication_authority"] is False
    assert "cost_basis_hash" not in wire
    assert "decision_ref" not in wire


@pytest.mark.parametrize(
    "update",
    [
        {"action_generation": True},
        {"tenant_id": "foreign-tenant"},
        {"policy_ref": _ref("runtime_quality.other_policy", "e")},
        {
            "policy_ref": _ref(
                "runtime_quality.candidate_unpriced_acquisition_policy", "e"
            ).model_copy(update={"manifest_profile_sha256": None})
        },
        {"authority_decision_ref": _ref("runtime_quality.other_decision", "0")},
        {"publication_authority": True},
        {"observed_data_authority": 0},
        {"cost_basis_hash": _hash("1")},
        {"predecessor_receipt_ref": _hash("1")},
        {
            "candidate_receipt_ref": _ref(
                "runtime_quality.acquisition_candidate_action_receipt", "1"
            )
        },
    ],
)
def test_invalid_source_authority_or_requested_phase_is_refused(update: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _phase(**update)


@pytest.mark.parametrize(
    ("action", "reason", "candidate"),
    [
        ("advance", "roi_below_threshold", "candidate-a"),
        ("reject", "budget_exhausted", "candidate-a"),
        ("reject", "roi_below_threshold", "candidate-b"),
    ],
)
def test_nonmatching_scheduler_decisions_are_not_relabelled_as_roi_rejection(
    action: str, reason: str, candidate: str
) -> None:
    decision = _common()["voi_decision"]
    assert isinstance(decision, LoopVOIDecision)
    with pytest.raises(ValidationError, match="candidate_experiment_identity_invalid"):
        _phase(
            voi_decision=decision.model_copy(
                update={
                    "scheduler_action": action,
                    "scheduler_reason": reason,
                    "candidate_id": candidate,
                }
            )
        )


def test_phase_requires_selected_action_in_owner_refs_after_execution() -> None:
    action = _ref("runtime_quality.acquisition_candidate_action_receipt", "1")
    executing = _phase(
        receipt_phase="executing",
        coarse_phase="executing",
        predecessor_receipt_ref=_hash("2"),
    )
    assert executing.candidate_receipt_ref is None
    selected = _phase(
        receipt_phase="outcome_selected",
        coarse_phase="executing",
        predecessor_receipt_ref=_hash("3"),
        candidate_receipt_ref=action,
        owner_receipt_refs=(str(action.artifact_id),),
    )
    assert selected.candidate_receipt_ref == action
    pending = _phase(
        receipt_phase="candidate_input_reentry_pending",
        coarse_phase="candidate_input_prepared",
        recovery_state="reentry_recovery_required",
        predecessor_receipt_ref=_hash("4"),
        candidate_receipt_ref=action,
        owner_receipt_refs=(str(action.artifact_id),),
    )
    assert pending.recovery_state == "reentry_recovery_required"
    with pytest.raises(ValidationError, match="candidate_experiment_phase_action_owner_missing"):
        _phase(
            receipt_phase="outcome_selected",
            coarse_phase="executing",
            predecessor_receipt_ref=_hash("3"),
            candidate_receipt_ref=action,
            owner_receipt_refs=(_hash("4"),),
        )


def _terminal_base() -> dict[str, object]:
    action = _ref("runtime_quality.acquisition_candidate_action_receipt", "1")
    return {
        **_common(),
        "receipt_id": "action-a.terminal",
        "predecessor_receipt_ref": _hash("2"),
        "candidate_action_ref": action,
        "owner_receipt_refs": (str(action.artifact_id),),
    }


def test_blocked_terminal_keeps_a_selected_blocker_and_no_evaluation_claim() -> None:
    blocker = _ref("runtime_quality.candidate_source_reentry_receipt", "3")
    data = {
        **_terminal_base(),
        "terminal_outcome": "candidate_blocked",
        "blocker_ref": blocker,
        "blocker_reason": "source_unavailable",
        "owner_receipt_refs": (_hash("1"), str(blocker.artifact_id)),
    }
    terminal = AcquisitionCandidateExperimentTerminalReceipt.model_validate(data)
    assert parse_acquisition_route_loop_receipt(terminal.model_dump(mode="json")) == terminal
    assert terminal.selected_evaluation is None
    assert terminal.publication_authority is False
    with pytest.raises(
        ValidationError, match="candidate_experiment_terminal_blocker_owner_missing"
    ):
        AcquisitionCandidateExperimentTerminalReceipt.model_validate(
            {**data, "owner_receipt_refs": (_hash("1"),)}
        )


def test_reentry_terminal_without_evaluation_binds_exact_blocked_witness() -> None:
    decision = _ref("runtime_quality.acquisition_evaluation_decision", "3")
    reentry = _ref("runtime_quality.candidate_source_reentry_receipt", "4")
    data = {
        **_terminal_base(),
        "terminal_outcome": "candidate_reentry_completed",
        "owner_receipt_refs": (_hash("1"), str(decision.artifact_id)),
        "candidate_reentry_ref": reentry,
        "evaluation_decision_ref": decision,
        "selected_basis_ref": _ref("runtime_quality.acquisition_evaluation_basis", "5"),
        "selected_evaluation_witness_ref": reentry,
    }
    terminal = AcquisitionCandidateExperimentTerminalReceipt.model_validate(data)
    assert terminal.reentry_receipt_ref == str(reentry.artifact_id)
    assert terminal.selected_evaluation is None
    changed_view = reentry.model_copy(update={"manifest_profile_sha256": _hash("e")})
    with pytest.raises(
        ValidationError, match="candidate_experiment_terminal_blocked_witness_invalid"
    ):
        AcquisitionCandidateExperimentTerminalReceipt.model_validate(
            {**data, "selected_evaluation_witness_ref": changed_view}
        )


def test_retained_terminal_binds_selected_basis_and_execution_view() -> None:
    decision = _ref("runtime_quality.acquisition_evaluation_decision", "3")
    basis = _ref("runtime_quality.acquisition_evaluation_basis", "4")
    execution = _ref("runtime.quality.candidate_simulation_execution", "5")
    selected = AcquisitionSelectedEvaluation(
        candidate_id="candidate-a",
        candidate_content_hash=_hash("3"),
        design_problem_ref=_hash("2"),
        world_model_record_hash=_hash("6"),
        evaluation_job_id="evaluation-a",
        evaluation_run_id="run-a",
        generation_run_id="generation-a",
        cycle_index=0,
        n4_source_ref=_ref("runtime.quality.n4_candidate_scenario_source", "6"),
        context_job_ref=_ref("runtime.quality.cycle_substrate_context_job", "7"),
        n5_input_ref=_ref("runtime.quality.candidate_simulation_n5_input", "8"),
        n5_execution_ref=execution,
        n5_result_ref=_ref("polisyos.runtime.joint_simulation_result", "9"),
        basis_ref=basis,
    )
    data = {
        **_terminal_base(),
        "terminal_outcome": "candidate_evaluation_retained",
        "owner_receipt_refs": (_hash("1"), str(decision.artifact_id)),
        "evaluation_decision_ref": decision,
        "selected_basis_ref": basis,
        "selected_evaluation_witness_ref": execution,
        "selected_evaluation": selected,
        "current_continuation_ref": _ref(
            "runtime_quality.candidate_acquisition_retained_continuation", "a"
        ),
    }
    terminal = AcquisitionCandidateExperimentTerminalReceipt.model_validate(data)
    assert terminal.selected_evaluation == selected
    advanced_selected = selected.model_copy(
        update={"candidate_content_hash": _hash("b"), "cycle_index": 1}
    )
    advanced_terminal = AcquisitionCandidateExperimentTerminalReceipt.model_validate(
        {**data, "selected_evaluation": advanced_selected}
    )
    assert advanced_terminal.selected_evaluation == advanced_selected
    assert advanced_terminal.publication_authority is False
    changed_view = execution.model_copy(update={"manifest_profile_sha256": _hash("e")})
    with pytest.raises(ValidationError, match="candidate_experiment_terminal_evaluation_mismatch"):
        AcquisitionCandidateExperimentTerminalReceipt.model_validate(
            {**data, "selected_evaluation_witness_ref": changed_view}
        )
    for foreign in (
        {"candidate_id": "candidate-b"},
        {"design_problem_ref": _hash("1")},
        {"evaluation_run_id": "foreign-run"},
    ):
        with pytest.raises(
            ValidationError, match="candidate_experiment_terminal_evaluation_mismatch"
        ):
            AcquisitionCandidateExperimentTerminalReceipt.model_validate(
                {**data, "selected_evaluation": selected.model_copy(update=foreign)}
            )


def test_legacy_phase_uses_its_existing_versioned_reader() -> None:
    legacy = AcquisitionRoutePhaseReceipt(
        receipt_id="legacy",
        tenant_id="tenant-a",
        cell_id="cell-a",
        run_id="run-a",
        source_job_id="source-a",
        route_id=_hash("a"),
        action_generation=1,
        job_id="action-a",
        compiled_ref=_hash("1"),
        planner_report_hash=_hash("2"),
        cost_basis_hash=_hash("3"),
        decision_ref=_hash("4"),
        coarse_phase="requested",
        receipt_phase="requested",
        recovery_state="none",
        generated_at=NOW,
    )
    wire = legacy.model_dump(mode="json")
    reopened = parse_acquisition_route_phase_receipt(wire)
    assert type(reopened) is AcquisitionRoutePhaseReceipt
    assert reopened.model_dump(mode="json") == wire


def _head(*, route_id: str) -> AcquisitionActionHeadRecord:
    return AcquisitionActionHeadRecord(
        tenant_id="tenant-a",
        cell_id="cell-a",
        run_id="run-a",
        source_job_id="source-a",
        route_id=route_id,
        action_generation=1,
        head_generation=1,
        receipt_ref=_hash("1"),
        receipt_sha256=_hash("1"),
        durable_event_id="event-a",
        coarse_phase="requested",
        receipt_phase="requested",
        recovery_state="none",
        job_id="action-a",
        predecessor_receipt_ref=None,
        created_at=NOW,
    )


def test_fold_rejects_foreign_head_and_non_owner_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The incomplete source fixture samples refusal, not real-owner replay."""
    origin = SimpleNamespace(source_job_id="source-a", route_id=_hash("a"))
    monkeypatch.setattr(
        AcquisitionRouteLoop, "_resolve_candidate_experiment_source", lambda *_args, **_kw: origin
    )

    class Store:
        heads: tuple[AcquisitionActionHeadRecord, ...] = (_head(route_id=_hash("b")),)

        def list_acquisition_action_heads_for_source(self, **_scope: object) -> tuple:
            return self.heads

    class ClaimedReader:
        called = False

        def experiment_action_outcomes(self, **_scope: object) -> tuple:
            self.called = True
            return ()

    store = Store()
    claimed_reader = ClaimedReader()
    loop = object.__new__(AcquisitionRouteLoop)
    loop._tenant_id = "tenant-a"
    loop._cell_id = "cell-a"
    loop._control_store = store
    loop._artifact_store = object()
    loop._event_log = object()
    loop._core_source_resolver = object()
    loop._action_outcome_reader = claimed_reader
    with pytest.raises(
        AcquisitionRouteClosureError, match="candidate_experiment_foreign_action_head"
    ):
        loop.resolve_current_candidate_experiment(run_id="run-a")
    store.heads = ()
    with pytest.raises(
        AcquisitionRouteClosureError, match="candidate_experiment_history_owner_not_composed"
    ):
        loop.resolve_current_candidate_experiment(run_id="run-a")
    assert not claimed_reader.called


def test_historical_cutoff_refuses_until_exclusive_fold_is_available() -> None:
    loop = object.__new__(AcquisitionRouteLoop)
    for cutoff in (1, 2, True):
        with pytest.raises(
            AcquisitionRouteClosureError,
            match="candidate_experiment_historical_cutoff_not_established",
        ):
            loop.resolve_current_candidate_experiment(
                run_id="run-a", before_action_generation=cutoff
            )


@dataclass(frozen=True)
class _FoldSourceCycle:
    voi_decision: LoopVOIDecision


@dataclass(frozen=True)
class _FoldBasis:
    limitations: tuple[str, ...] = ("source_currentness_not_established",)


@dataclass(frozen=True)
class _FoldEvaluation:
    selected: AcquisitionSelectedEvaluation


@dataclass(frozen=True)
class _FoldDecision:
    prior_basis_ref: ArtifactRef | None = None
    prior_evaluation: AcquisitionSelectedEvaluation | None = None
    expected_frontier_revision: int = 0
    expected_frontier_ref: str | None = None
    comparison_result: str = "not_established"
    predicate_provenance: str = "not_established"


@pytest.mark.parametrize("current", ["retained", "pending", "blocked", "foreign_profile"])
def test_current_fold_uses_exact_v2_history_for_the_selected_head(
    monkeypatch: pytest.MonkeyPatch, current: str
) -> None:
    """Fold typed owner outcomes without reissuing a permit or invoking N5."""
    from polisyos.runtime.http.services.control.run_lifecycle import (
        AcquisitionRouteLoopAuthoritySink,
        ControlPlaneService,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        AcquisitionEvaluationFrontierKey,
        AcquisitionEvaluationFrontierRecord,
    )
    from polisyos.runtime.quality import acquisition_evaluation_history
    from tests.unit.runtime.quality.test_acquisition_route_loop import _reuse_effective_source_case
    from tests.unit.runtime.quality.test_candidate_experiment_current_outcome import _outcome

    blocked = current == "blocked"
    seed, _, _, _, _ = _reuse_effective_source_case(
        "candidate_blocked" if blocked else "candidate_evaluation_retained"
    )
    first, reuse = seed.candidate_terminal_history_chain
    physical = AcquisitionCandidateExperimentTerminalReceipt.model_validate(
        {
            **first.terminal.model_dump(mode="python"),
            "terminal_outcome": "candidate_reentry_completed",
            "candidate_reentry_ref": _ref("runtime_quality.candidate_source_reentry_receipt", "7"),
            "current_continuation_ref": None,
        }
    )
    origin = replace(
        first.origin,
        source_cycle=_FoldSourceCycle(physical.voi_decision),
    )
    # The per-terminal reader owns CAS, PA2 and frontier verification. Supply
    # its already-verified values while exercising the real enclosing fold.
    first_outcome = _outcome(physical, 1)
    assert physical.selected_evaluation is not None
    evaluation = _FoldEvaluation(physical.selected_evaluation)
    basis = _FoldBasis()
    frontier = AcquisitionEvaluationFrontierRecord(
        key=AcquisitionEvaluationFrontierKey(
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            source_job_id=origin.source_job_id,
            design_problem_ref=origin.policy_scope.design_problem_ref,
            candidate_id=origin.policy_scope.candidate_id,
        ),
        revision=1,
        selected_evaluation_witness_ref=str(evaluation.selected.n5_execution_ref.artifact_id),
        selected_evaluation_content_hash=_hash("7"),
        basis_ref=str(evaluation.selected.basis_ref.artifact_id),
        basis_content_hash=_hash("b"),
        decision_ref=str(physical.evaluation_decision_ref.artifact_id),
        frontier_ref=_hash("8"),
    )
    first = replace(
        first,
        head=first_outcome.head,
        terminal=physical,
        origin=origin,
        phase_chain=first_outcome.phase_chain,
        decision=_FoldDecision(),
        selected_basis=basis,
        evaluation=evaluation,
        continuation=None,
        frontier_after=frontier,
    )
    terminal = reuse.terminal
    if blocked:
        terminal = type(terminal).model_validate(
            {
                **terminal.model_dump(mode="python"),
                "blocker_ref": _ref("runtime_quality.acquisition_evaluation_decision", "b"),
                "blocker_reason": "candidate_experiment_reuse_numerical_basis_not_established",
            }
        )
    reuse_outcome = _outcome(terminal, 2)
    reuse = replace(
        reuse,
        head=reuse_outcome.head,
        terminal=terminal,
        origin=replace(
            origin, current_terminal_history=first, candidate_terminal_history_chain=(first,)
        ),
        phase_chain=reuse_outcome.phase_chain,
        decision=_FoldDecision(
            prior_basis_ref=physical.selected_basis_ref,
            prior_evaluation=physical.selected_evaluation,
            expected_frontier_revision=frontier.revision,
            expected_frontier_ref=frontier.frontier_ref,
            comparison_result="not_established" if blocked else "equivalent",
            predicate_provenance="not_established" if blocked else "recomputed",
        ),
        current_basis=basis,
        selected_basis=None if blocked else basis,
        evaluation=None if blocked else evaluation,
        continuation=None if blocked else basis,
        frontier_before=frontier,
        frontier_after=(
            frontier if blocked else replace(frontier, revision=2, frontier_ref=_hash("9"))
        ),
    )
    outcomes = (first_outcome, reuse_outcome)
    if current == "pending":
        pending = _phase(action_generation=3, job_id="changed-source-action")
        outcomes = (*outcomes, _outcome(pending, 3))

    manifests_by_ref = {
        outcome.head.receipt_ref: _route_loop_manifest(outcome.head.receipt_ref)
        for outcome in outcomes
    }
    selected_refs_by_ref = {
        receipt_ref: artifact_ref_for_manifest(manifest)
        for receipt_ref, manifest in manifests_by_ref.items()
    }
    outcomes = tuple(
        replace(
            outcome,
            head=replace(
                outcome.head,
                receipt_manifest_profile_sha256=selected_refs_by_ref[
                    outcome.head.receipt_ref
                ].manifest_profile_sha256,
            ),
        )
        for outcome in outcomes
    )
    by_ref = {outcome.head.receipt_ref: outcome for outcome in outcomes}
    heads = tuple(outcome.head for outcome in outcomes)
    first = replace(
        first,
        head=by_ref[first.head.receipt_ref].head,
        terminal_ref=selected_refs_by_ref[first.head.receipt_ref],
    )
    reuse = replace(
        reuse,
        head=by_ref[reuse.head.receipt_ref].head,
        terminal_ref=selected_refs_by_ref[reuse.head.receipt_ref],
        origin=replace(
            reuse.origin,
            current_terminal_history=first,
            candidate_terminal_history_chain=(first,),
        ),
    )
    wrong_profile = (
        _hash("0")
        if _hash("0") != selected_refs_by_ref[reuse.head.receipt_ref].manifest_profile_sha256
        else _hash("1")
    )
    if current == "foreign_profile":
        reuse = replace(
            reuse,
            terminal_ref=reuse.terminal_ref.model_copy(
                update={"manifest_profile_sha256": wrong_profile}
            ),
        )
    histories = {item.head.action_generation: item for item in (first, reuse)}

    store = SimpleNamespace(
        list_acquisition_action_heads_for_source=lambda **_: heads,
        list_acquisition_action_heads=lambda **_: heads,
        get_acquisition_action_head=lambda *, action_generation, **_: heads[action_generation - 1],
    )

    def unexpected_cas_access(*_args, **_kwargs) -> None:
        pytest.fail("current fold bypassed the preverified component boundary")

    cas = SimpleNamespace(
        has=unexpected_cas_access,
        get_bytes=unexpected_cas_access,
        get_manifest=unexpected_cas_access,
    )
    service = object.__new__(ControlPlaneService)
    sink = object.__new__(AcquisitionRouteLoopAuthoritySink)
    sink._control_store = store
    sink._artifact_store = cas
    sink._event_log = object()
    sink._core_source_resolver = service.resolve_completed_control_job_core_run_source
    service._control_store = store
    service._artifact_store = cas
    service._diagnostic_event_log = sink._event_log
    service._acquisition_route_sink = sink
    loop = AcquisitionRouteLoop(
        control_store=store,
        artifact_store=cas,
        event_log=sink._event_log,
        core_source_resolver=sink._core_source_resolver,
        tenant_id=origin.tenant_id,
        cell_id=origin.cell_id,
        action_outcome_reader=sink,
    )
    monkeypatch.setattr(
        AcquisitionRouteLoop, "_resolve_candidate_experiment_source", lambda *_args, **_: origin
    )
    # Selected manifests belong to the same explicit upstream component seam
    # as the phase/history adapters. Resolve the exact fixture profile here;
    # no CAS custody or current permission is claimed by these typed values.
    from polisyos.runtime.http.services.control import run_lifecycle

    def selected_profile_adapter(selected_store, receipt_ref, profile):
        assert selected_store is cas
        manifest = manifests_by_ref[receipt_ref]
        if (
            type(manifest) is not ArtifactManifest
            or profile != artifact_manifest_profile_sha256(manifest)
        ):
            raise ValueError("component_receipt_profile_mismatch")
        return manifest

    monkeypatch.setattr(
        run_lifecycle.artifacts, "resolve_manifest_by_profile", selected_profile_adapter
    )
    monkeypatch.setattr(
        AcquisitionRouteLoopAuthoritySink,
        "_read_verified_action_phase",
        lambda _sink, receipt_ref, **_: by_ref[receipt_ref].phase_chain[-1],
    )
    monkeypatch.setattr(
        AcquisitionRouteLoopAuthoritySink,
        "_verified_candidate_experiment_phase_chain",
        lambda _sink, head, **_: by_ref[head.receipt_ref].phase_chain,
    )
    generation_reads: list[int] = []
    receipt_memos: list[object] = []

    def replay_generation(*, head, history_prefix, **_):
        from polisyos.runtime.quality.joint_simulation_horizon import _RECEIPT_MEMO

        # This component adapter stands in for the real immutable-history
        # owner. It proves ordered prefix plumbing and replay count only.
        assert history_prefix.origin.candidate_terminal_history_chain == tuple(
            histories[index] for index in range(1, head.action_generation)
        )
        generation_reads.append(head.action_generation)
        receipt_memos.append(_RECEIPT_MEMO.get())
        return histories[head.action_generation]

    monkeypatch.setattr(
        acquisition_evaluation_history,
        "_verify_candidate_experiment_terminal_history_generation",
        replay_generation,
    )

    job_id = heads[-1].job_id if current == "pending" else None
    if current == "foreign_profile":
        with pytest.raises(ValueError, match=r"^component_receipt_profile_mismatch$"):
            selected_profile_adapter(cas, heads[-1].receipt_ref, wrong_profile)
        with pytest.raises(
            AcquisitionRouteClosureError,
            match=r"^candidate_experiment_terminal_history_not_verified$",
        ):
            loop.resolve_current_candidate_experiment(run_id=origin.run_id)
        return
    selected = loop.resolve_current_candidate_experiment(run_id=origin.run_id, action_job_id=job_id)
    assert generation_reads == [1, 2, 1, 2]
    assert receipt_memos[0] is receipt_memos[1]
    assert receipt_memos[2] is receipt_memos[3]
    assert receipt_memos[0] is not receipt_memos[2]
    assert selected.current_action_head == heads[-1]
    assert selected.current_terminal_history is reuse
    assert selected.candidate_terminal_history_chain == (first, reuse)
    assert selected.source_attempt_prefix == (first.action.attempt_id,)
    assert selected.action_authority == "not_established"
    generation_reads.clear()
    unpinned = sink.experiment_action_outcomes(
        tenant_id=origin.tenant_id,
        cell_id=origin.cell_id,
        run_id=origin.run_id,
        source_job_id=origin.source_job_id,
        route_id=origin.route_id,
    )
    assert generation_reads == [1, 2, 1, 2]
    assert tuple(item.head for item in unpinned) == heads
    assert unpinned[1].candidate_experiment_terminal_history is reuse
    _assert_terminal_anchored_historical_fold(
        monkeypatch=monkeypatch,
        sink=sink,
        origin=origin,
        terminal_history=reuse,
        heads=heads,
        by_ref=by_ref,
        generation_reads=generation_reads,
    )
    if blocked:
        assert reuse.evaluation is None
        assert reuse.frontier_after == first.frontier_after
    else:
        assert reuse.terminal.selected_evaluation == physical.selected_evaluation


def _assert_terminal_anchored_historical_fold(
    *, monkeypatch, sink, origin, terminal_history, heads, by_ref, generation_reads
) -> None:
    """Exercise purpose/selector fences over explicit upstream owner adapters.

    This component control does not establish immutable source custody. The real
    retained three-generation control must reopen actual CAS, SQL and events.
    """
    from polisyos.runtime.quality import acquisition_route_loop as route_owner
    from polisyos.runtime.quality import acquisition_unpriced_candidate_policy as policy_owner

    terminal_head = terminal_history.head
    terminal_ref = terminal_history.terminal_ref
    source_reads = []
    from polisyos.scientist.orchestration.engine import BudgetLedgerProducerRunBinding
    from tests.unit.runtime.quality.test_candidate_acquisition_action import (
        _recorded_component_experiment_policy,
    )
    from tests.unit.runtime.quality.test_candidate_unpriced_policy import _live_authorization

    recorded_policy = _recorded_component_experiment_policy(
        scope=origin.policy_scope,
        authorization=_live_authorization(),
        source_payload_ref=origin.source_payload_ref,
        request_content_hash=origin.request_content_hash,
        run_binding=BudgetLedgerProducerRunBinding(
            run_id=origin.run_id,
            tenant_id=origin.tenant_id,
            cell_id=origin.cell_id,
            profile_id="component-history",
            control_job_id=origin.source_job_id,
        ),
        fresh_limit_usd=Decimal("1"),
    )

    def source_adapter(_loop, *, run_id, historical_policy_ref=None):
        source_reads.append(historical_policy_ref)
        assert run_id == origin.run_id
        if historical_policy_ref is None:
            raise AcquisitionRouteClosureError("component_current_policy_deselected")
        assert historical_policy_ref == terminal_history.terminal.policy_ref
        return origin

    def selected_receipt_adapter(*, artifact_store, event_log, head):
        assert artifact_store is sink._artifact_store
        assert event_log is sink._event_log
        assert head == heads[head.action_generation - 1]
        return by_ref[head.receipt_ref].latest_receipt

    def policy_adapter(*, store, event_log, ref):
        assert store is sink._artifact_store
        assert event_log is sink._event_log
        assert ref == terminal_history.terminal.policy_ref
        return recorded_policy

    with monkeypatch.context() as historical:
        historical.setattr(
            AcquisitionRouteLoop, "_resolve_candidate_experiment_source", source_adapter
        )
        historical.setattr(
            route_owner,
            "_read_selected_candidate_experiment_receipt_historical",
            selected_receipt_adapter,
        )
        historical.setattr(policy_owner, "read_candidate_unpriced_policy", policy_adapter)
        scope = {
            "tenant_id": origin.tenant_id,
            "cell_id": origin.cell_id,
            "run_id": origin.run_id,
            "source_job_id": origin.source_job_id,
            "route_id": origin.route_id,
        }
        generation_reads.clear()
        with pytest.raises(
            AcquisitionRouteClosureError, match=r"^component_current_policy_deselected$"
        ):
            sink.experiment_action_outcomes(**scope)
        assert generation_reads == []
        assert source_reads == [None]
        source_reads.clear()
        recorded = sink.experiment_action_history_for_terminal(
            head=terminal_head, terminal_ref=terminal_ref
        )
        assert generation_reads == [1, 2, 1, 2]
        assert tuple(item.head for item in recorded.outcomes) == heads[:2]
        assert source_reads == [terminal_history.terminal.policy_ref] * 4
        assert recorded.purpose == "historical_terminal_evidence_only"
        assert recorded.current_authority == recorded.current_lease == "not_revalidated"
        assert recorded.policy is recorded_policy
        assert type(recorded.policy) is policy_owner.CandidateUnpricedAcquisitionPolicy
        assert recorded.policy.scope == origin.policy_scope
        assert "recorded_expiry_not_renewed" in recorded.limitations
        assert "current_policy_selection_not_revalidated" in recorded.limitations
        assert "historical_policy_does_not_admit_current_use" in recorded.limitations

        for changed_head, changed_ref in (
            (
                terminal_head,
                terminal_ref.model_copy(update={"manifest_profile_sha256": _hash("a")}),
            ),
            (terminal_head, terminal_ref.model_copy(update={"manifest_profile_sha256": None})),
            (replace(terminal_head, job_id="foreign-action"), terminal_ref),
            (replace(terminal_head, tenant_id="foreign-tenant"), terminal_ref),
        ):
            with pytest.raises(
                ValueError, match=r"^candidate_experiment_historical_terminal_not_selected$"
            ):
                sink.experiment_action_history_for_terminal(
                    head=changed_head, terminal_ref=changed_ref
                )

        # Returning a different historical source cannot be laundered through
        # the selected terminal policy, even though today's policy is expired.
        def wrong_historical_source(*_args, **_kwargs):
            return replace(
                origin,
                policy_ref=_ref("runtime_quality.candidate_unpriced_acquisition_policy", "a"),
            )

        with historical.context() as changed:
            changed.setattr(
                AcquisitionRouteLoop,
                "_resolve_candidate_experiment_source",
                wrong_historical_source,
            )
            with pytest.raises(
                ValueError, match=r"^candidate_experiment_historical_source_mismatch$"
            ):
                sink.experiment_action_history_for_terminal(
                    head=terminal_head, terminal_ref=terminal_ref
                )
        restored = sink.experiment_action_history_for_terminal(
            head=terminal_head, terminal_ref=terminal_ref
        )
        assert restored == recorded
        with pytest.raises(
            AcquisitionRouteClosureError, match=r"^component_current_policy_deselected$"
        ):
            sink.experiment_action_outcomes(**scope)


@pytest.mark.parametrize(
    "change", [None, "source", "profile", "missing_ancestor", "head", "body_error"]
)
def test_current_resolution_brackets_context_with_two_fresh_owner_cuts(
    monkeypatch: pytest.MonkeyPatch, change: str | None, tmp_path: Path
) -> None:
    """A first-B read shares no permission and still reopens both complete cuts.

    Deep phase/source semantics are explicit component adapters. The canonical
    route, sink sweep, separate receipt memos, source/head boundary reads and
    propagation of an upstream missing-ancestor refusal are real. This is not a
    claim that test-owned refs establish CAS custody or production authority.
    """
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.http.services.control.run_lifecycle import (
        AcquisitionRouteLoopAuthoritySink,
        ControlPlaneService,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import _RECEIPT_MEMO
    from tests.unit.runtime.quality.test_candidate_experiment_current_outcome import (
        _outcome,
        _selection_case,
    )
    from tests.unit.runtime.quality.test_candidate_experiment_terminal_history import (
        _requested_phase,
    )

    origin, _ = _selection_case(1)
    phase = _requested_phase()
    origin = replace(
        origin,
        generation_run=None,
        source_cycle=_FoldSourceCycle(phase.voi_decision),
        design_problem_basis=None,
    )
    outcome = _outcome(phase, 1)
    state = {"changed": False}
    reads: list[object] = []
    source_reads: list[object] = []
    original_heads = (outcome.head,)

    def current_heads(**_scope):
        if state["changed"] and change == "head":
            return (replace(outcome.head, receipt_ref=_hash("0")),)
        return original_heads

    store = SimpleNamespace(
        list_acquisition_action_heads_for_source=current_heads,
        list_acquisition_action_heads=current_heads,
    )
    service = object.__new__(ControlPlaneService)
    sink = object.__new__(AcquisitionRouteLoopAuthoritySink)
    sink._control_store = service._control_store = store
    sink._artifact_store = service._artifact_store = FileSystemCAS(tmp_path / "cas")
    sink._event_log = service._diagnostic_event_log = object()
    sink._core_source_resolver = service.resolve_completed_control_job_core_run_source
    service._acquisition_route_sink = sink
    loop = AcquisitionRouteLoop(
        control_store=store,
        artifact_store=sink._artifact_store,
        event_log=sink._event_log,
        core_source_resolver=sink._core_source_resolver,
        tenant_id=origin.tenant_id,
        cell_id=origin.cell_id,
        action_outcome_reader=sink,
    )

    def source_adapter(_loop, **_scope):
        source_reads.append(object())
        return (
            replace(origin, request_content_hash=_hash("0"))
            if state["changed"] and change == "source"
            else origin
        )

    def phase_adapter(_sink, _head, **_scope):
        reads.append(_RECEIPT_MEMO.get())
        if state["changed"] and change == "missing_ancestor":
            raise ValueError("component_selected_ancestor_missing")
        return replace(
            outcome,
            head=(
                replace(outcome.head, receipt_manifest_profile_sha256=_hash("0"))
                if state["changed"] and change == "profile"
                else outcome.head
            ),
        )

    monkeypatch.setattr(
        AcquisitionRouteLoop, "_resolve_candidate_experiment_source", source_adapter
    )
    monkeypatch.setattr(
        AcquisitionRouteLoopAuthoritySink, "_verify_action_head_with_origin", phase_adapter
    )

    def read_context():
        with loop._current_candidate_experiment_resolution_read_operation(
            run_id=origin.run_id
        ) as resolution:
            assert len(reads) == 1
            assert len(source_reads) == 3  # Route entry plus the first sweep's two boundaries.
            assert resolution.outcomes == (outcome,)
            state["changed"] = True
            if change == "body_error":
                raise ValueError("component_body_refusal")
        return resolution

    if change is None:
        resolved = read_context()
        assert resolved.outcomes == (outcome,)
        assert len(source_reads) == 6  # Both sweeps plus the route's closing source fence.
        assert len(reads) == 2 and reads[0] is not reads[1]
    else:
        reason = (
            "component_body_refusal"
            if change == "body_error"
            else (
                "candidate_experiment_action_history_changed"
                if change == "head"
                else "candidate_experiment_action_history_not_verified"
            )
        )
        with pytest.raises(ValueError, match="^" + reason + "$") as refused:
            read_context()
        assert state["changed"] is True  # An earlier refusal cannot satisfy this control.
        if change == "body_error":
            assert len(reads) == 1  # No successful context escapes an early refusal.
        elif change in {"source", "profile", "missing_ancestor"}:
            assert (
                str(refused.value.__cause__)
                == {
                    "source": "candidate_experiment_source_changed",
                    "profile": "candidate_experiment_action_history_changed",
                    "missing_ancestor": "component_selected_ancestor_missing",
                }[change]
            )
