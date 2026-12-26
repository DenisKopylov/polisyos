"""Candidate-experiment N5 output stays bound to its blocked terminal and route head."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core import artifacts
from polisyos.core.contracts.runtime import RunCandidateSimulationN5ResultBody
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services.acquisition_action_service import (
    AcquisitionActionService,
    AcquisitionActionServiceError,
    CandidateExperimentN5ResultProjection,
)
from polisyos.runtime.http.services.control_plane_store import AcquisitionActionHeadRecord


def _ref(kind: str, fill: str, *, profile: str = "f") -> artifacts.ArtifactRef:
    """Create an exact selected test view."""
    return artifacts.ArtifactRef(
        artifact_id="sha256:" + fill * 64,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + profile * 64,
    )


def _head(generation: int) -> AcquisitionActionHeadRecord:
    """Create one route head with distinct action generations."""
    receipt_ref = "sha256:" + str(generation) * 64
    return AcquisitionActionHeadRecord(
        tenant_id="tenant-projection-test",
        cell_id="cell-projection-test",
        run_id="run-projection-test",
        source_job_id="source-job-stable",
        route_id="sha256:" + "a" * 64,
        action_generation=generation,
        head_generation=generation,
        receipt_ref=receipt_ref,
        receipt_sha256=receipt_ref,
        durable_event_id=f"event-projection-{generation}",
        coarse_phase="terminal",
        receipt_phase="terminal",
        recovery_state="complete",
        job_id=f"action-job-{generation}",
        predecessor_receipt_ref=None,
        created_at=datetime(2026, 11, 7, tzinfo=UTC),
        receipt_manifest_profile_sha256="sha256:" + "f" * 64,
    )


def _history() -> tuple[SimpleNamespace, RunCandidateSimulationN5ResultBody]:
    """Build a typed selected result at the already-verified history boundary."""
    from tests.unit.core.contracts.test_runtime_n5_bodies import _result_body_payload

    head = _head(1)
    terminal_ref = artifacts.ArtifactRef(
        artifact_id=head.receipt_ref,
        kind="runtime_quality.acquisition_route_loop_receipt",
        media_type="application/json",
        manifest_profile_sha256=head.receipt_manifest_profile_sha256,
    )
    reentry_ref = _ref("runtime_quality.candidate_source_reentry_receipt", "e")
    result_ref = _ref("polisyos.runtime.joint_simulation_result", "d", profile="b")
    result_body_payload = _result_body_payload(candidate=True)
    result_body_payload["artifact_ref"] = result_ref
    result_body_payload["selected_manifest_profile_sha256"] = result_ref.manifest_profile_sha256
    result_body = RunCandidateSimulationN5ResultBody.model_validate(result_body_payload)

    n4_ref = _ref("runtime.quality.n4_candidate_scenario_source", "4")
    context_ref = _ref("runtime.quality.cycle_substrate_context_job", "5")
    input_ref = _ref("runtime.quality.candidate_simulation_n5_input", "6")
    execution_ref = _ref("runtime.quality.candidate_simulation_execution", "7")
    selected = SimpleNamespace(
        design_problem_ref="sha256:" + "2" * 64,
        evaluation_job_id="action-job-1",
        evaluation_run_id="run-projection-test",
        generation_run_id="generation-run-1",
        cycle_index=1,
        n5_result_ref=result_ref,
        n5_input_ref=input_ref,
        n4_source_ref=n4_ref,
        context_job_ref=context_ref,
        n5_execution_ref=execution_ref,
    )
    execution = SimpleNamespace(
        job_id="action-job-1",
        run_id="run-projection-test",
        n5_result_ref=result_ref,
    )
    result = SimpleNamespace(
        physical_work_observations=(object(),),
        diagnostics={"physical_work_capture_status": "observed"},
    )
    evaluation = SimpleNamespace(
        selected=selected,
        execution=execution,
        result=result,
        source=SimpleNamespace(),
    )
    design_problem_basis_ref = selected.design_problem_ref
    reentry = SimpleNamespace(
        action_job_id="action-job-1",
        run_id="run-projection-test",
        design_problem_basis_ref=design_problem_basis_ref,
        new_cycle=SimpleNamespace(
            design_problem_basis_ref=design_problem_basis_ref,
            design_problem_ref="sha256:" + "3" * 64,
            cycle_index=1,
            simulation=SimpleNamespace(status="joint_simulated"),
        ),
        continued_generation_run=SimpleNamespace(run_id="generation-run-1"),
        n5_result_ref=result_ref,
        limitations=("currentness_not_established",),
    )
    terminal = SimpleNamespace(
        terminal_outcome="candidate_reentry_completed",
        selected_evaluation=None,
        candidate_reentry_ref=reentry_ref,
    )
    basis = SimpleNamespace(
        basis_role="blocked",
        reason_codes=("n5_prior_live_implementation_not_established",),
        prepared_n5_configuration=object(),
        limitations=("evaluation_basis_not_established",),
    )
    history = SimpleNamespace(
        head=head,
        terminal_ref=terminal_ref,
        terminal=terminal,
        reentry=reentry,
        reentry_evaluation=evaluation,
        selected_basis=basis,
        origin=SimpleNamespace(
            tenant_id="tenant-projection-test",
            cell_id="cell-projection-test",
        ),
    )
    return history, result_body


def _service(*, latest_heads: list[AcquisitionActionHeadRecord]) -> AcquisitionActionService:
    """Make a service adapter with a controlled post-read head set."""
    service = object.__new__(AcquisitionActionService)
    service.control_service = SimpleNamespace(
        _artifact_store=object(),
        _control_store=SimpleNamespace(
            list_acquisition_action_heads_for_source=lambda **_: tuple(latest_heads),
        ),
    )
    return service


def _patch_supported_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep this test at the already-resolved history boundary."""
    from polisyos.runtime.http.services import acquisition_n5_projection
    from polisyos.runtime.quality import n5_execution_basis

    monkeypatch.setattr(
        n5_execution_basis,
        "read_n5_execution_implementation_witness",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        n5_execution_basis,
        "_candidate_n5_experiment_observation_supported",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        acquisition_n5_projection,
        "build_candidate_n5_result_body",
        lambda **_kwargs: _history()[1],
    )


def test_candidate_n5_projection_binds_candidate_result_and_refuses_head_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new route generation during the result read prevents a stale current result."""
    history, body = _history()
    _patch_supported_observation(monkeypatch)
    monkeypatch.setattr(
        "polisyos.runtime.http.services.acquisition_n5_projection.build_candidate_n5_result_body",
        lambda **_kwargs: body,
    )
    service = _service(latest_heads=[history.head])

    projection = service._candidate_experiment_n5_result_projection(history)

    assert projection is not None
    assert projection.result_body.artifact_ref == history.reentry.n5_result_ref
    assert projection.configuration_use == "not_established"
    assert projection.implementation_currentness == "not_established"
    assert projection.authoritative_for == ("api_display",)
    assert projection.may_not_use_for == (
        "n5_evaluation_retention",
        "claim_authority",
        "publication_authority",
    )

    payload = projection.model_dump(mode="python")
    payload["implementation_currentness"] = "recomputed"
    with pytest.raises(ValidationError):
        CandidateExperimentN5ResultProjection.model_validate(payload)

    service = _service(latest_heads=[history.head, _head(2)])
    with pytest.raises(AcquisitionActionServiceError) as changed:
        service._candidate_experiment_n5_result_projection(history)
    assert changed.value.code == "candidate_experiment_current_action_head_changed"

    foreign_route = replace(_head(2), route_id="sha256:" + "b" * 64)
    service = _service(latest_heads=[history.head, foreign_route])
    with pytest.raises(AcquisitionActionServiceError) as foreign:
        service._candidate_experiment_n5_result_projection(history)
    assert foreign.value.code == "candidate_experiment_action_history_conflict"


def test_candidate_n5_projection_refuses_malformed_v3_without_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid present observation cannot borrow a legacy display witness."""
    history, _ = _history()
    _patch_supported_observation(monkeypatch)
    history.reentry_evaluation.result.diagnostics["candidate_n5_execution_content_observation"] = {}
    service = _service(latest_heads=[history.head])
    assert service._candidate_experiment_n5_result_projection(history) is None


def test_candidate_n5_body_keeps_receipt_and_world_uncertainty_separate(
    tmp_path: Path,
) -> None:
    """Fresh candidate projection retains K_sim boundaries when a real effect is removed."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.http.services.acquisition_n5_projection import (
        build_candidate_simulation_result_payload,
    )
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        persist_joint_simulation_result,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        HorizonSpec,
        JointSimulationHorizonController,
    )
    from tests.unit.runtime.quality.test_joint_simulation_horizon import _atom, _request

    request = _request().model_copy(update={"horizon": HorizonSpec(start=0, end=0, step=1)})
    store = FileSystemCAS(tmp_path / "n5-evidence-boundary")
    controller = JointSimulationHorizonController()
    baseline = controller.run(request)
    baseline_ref = persist_joint_simulation_result(baseline, store=store)
    fresh_baseline = load_joint_simulation_result(
        baseline_ref, store=store, expected_request=request
    )
    baseline_body = RunCandidateSimulationN5ResultBody.model_validate(
        build_candidate_simulation_result_payload(
            ref=baseline_ref,
            manifest=store.get_manifest(baseline_ref),
            result=fresh_baseline,
            authority_purpose="candidate_scenario_n5_only",
            include_candidate_evidence_boundary=True,
        )
    )
    baseline_boundary = baseline_body.evidence_boundary
    assert baseline_boundary is not None
    assert baseline_boundary.simulation_receipt_payload_hash == fresh_baseline.receipt.payload_hash
    assert (
        baseline_boundary.simulation_receipt_trajectory_hash
        == fresh_baseline.receipt.trajectory_hash
    )
    assert baseline_boundary.simulation_receipt_metrics_hash == fresh_baseline.receipt.metrics_hash
    assert (
        baseline_boundary.simulation_receipt_diagnostics_hash
        == fresh_baseline.receipt.diagnostics_hash
    )
    assert baseline_boundary.simulation_receipt_trajectory_count == len(fresh_baseline.trajectories)
    assert baseline_boundary.selected_engine_kind == fresh_baseline.receipt.engine_kind
    assert baseline_boundary.requested_replication_count == 1
    assert baseline_boundary.observed_replication_seed_count == 1
    assert baseline_boundary.world_uncertainty_relation == "unchanged"
    assert "simulation_only_k_sim_not_world_evidence" in baseline_boundary.authority_blockers
    assert "world_credal_state_shrinkage" in baseline_boundary.simulation_receipt_may_not_use_for
    assert baseline_body.publication_authority is False

    first_atom = request.intervention_atoms[0]
    removed_atom = _atom(
        intervention_id=first_atom.intervention_id,
        causal_variable="agents.income",
        engine_variable="income_delta",
        value=0.0,
        world_model_record_ref=request.world_model_record_ref,
    )
    removed_request = request.model_copy(
        update={"intervention_atoms": (removed_atom, *request.intervention_atoms[1:])}
    )
    removed = controller.run(removed_request)
    removed_ref = persist_joint_simulation_result(removed, store=store)
    fresh_removed = load_joint_simulation_result(
        removed_ref, store=store, expected_request=removed_request
    )
    removed_body = RunCandidateSimulationN5ResultBody.model_validate(
        build_candidate_simulation_result_payload(
            ref=removed_ref,
            manifest=store.get_manifest(removed_ref),
            result=fresh_removed,
            authority_purpose="candidate_scenario_n5_only",
            include_candidate_evidence_boundary=True,
        )
    )
    assert fresh_removed.atom_ids == fresh_baseline.atom_ids
    assert removed_ref.artifact_id != baseline_ref.artifact_id
    assert removed_body.evidence_boundary is not None
    assert (
        removed_body.evidence_boundary.simulation_receipt_payload_hash
        != baseline_boundary.simulation_receipt_payload_hash
    )
    assert (
        fresh_removed.trajectory_for("individual", ("income_subsidy",))
        .points[0]
        .outcomes["firm_survival"]
        == 1.0
    )
    assert "simulation_only_k_sim_not_world_evidence" in (
        removed_body.evidence_boundary.authority_blockers
    )


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (
            artifacts.ArtifactOwnershipError("foreign tenant"),
            "candidate_experiment_n5_result_scope_refused",
        ),
        (
            artifacts.ArtifactReadOnlyUnavailableError("CAS reader unavailable"),
            "candidate_experiment_n5_result_storage_unavailable",
        ),
        (
            ValueError("selected manifest mismatch"),
            "candidate_experiment_n5_result_selected_view_not_established",
        ),
    ],
)
def test_candidate_n5_projection_maps_post_history_read_failures(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_code: str,
) -> None:
    """A raced foreign, unavailable, or invalid result read returns a typed refusal."""
    from polisyos.runtime.http.services import acquisition_n5_projection

    history, _ = _history()
    _patch_supported_observation(monkeypatch)

    def fail_after_history(**_kwargs: Any) -> RunCandidateSimulationN5ResultBody:
        raise error

    monkeypatch.setattr(
        acquisition_n5_projection,
        "build_candidate_n5_result_body",
        fail_after_history,
    )
    service = _service(latest_heads=[history.head])
    with pytest.raises(AcquisitionActionServiceError) as refused:
        service._candidate_experiment_n5_result_projection(history)
    assert refused.value.code == expected_code


def test_unavailable_wrapper_still_surfaces_a_nested_ownership_refusal() -> None:
    """Typed storage unavailability does not hide a nested foreign-owner denial."""
    from polisyos.runtime.http.services.acquisition_action_service import (
        _candidate_experiment_n5_result_read_error_code,
    )

    unavailable = artifacts.ArtifactReadOnlyUnavailableError("wrapped CAS reader failure")
    try:
        raise artifacts.ArtifactOwnershipError("foreign tenant")
    except artifacts.ArtifactOwnershipError as denied:
        unavailable.__cause__ = denied

    assert _candidate_experiment_n5_result_read_error_code(unavailable) == (
        "candidate_experiment_n5_result_scope_refused"
    )

    wrapped_unavailable = ValueError("selected CAS read was not established")
    wrapped_unavailable.__cause__ = artifacts.ArtifactReadOnlyUnavailableError("CAS offline")
    assert _candidate_experiment_n5_result_read_error_code(wrapped_unavailable) == (
        "candidate_experiment_n5_result_storage_unavailable"
    )


@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        ("candidate_experiment_n5_result_scope_refused", 403),
        ("candidate_experiment_n5_result_storage_unavailable", 503),
        ("candidate_experiment_n5_result_selected_view_not_established", 409),
    ],
)
def test_candidate_experiment_result_read_errors_keep_http_classification(
    code: str,
    status_code: int,
) -> None:
    """Foreign scope, unavailable storage, and invalid selected views stay distinct."""
    from polisyos.runtime.http.routes.acquisitions import _raise_service_error

    with pytest.raises(RuntimeHTTPError) as raised:
        _raise_service_error(AcquisitionActionServiceError(code))
    assert raised.value.status_code == status_code
    assert raised.value.code == code


@pytest.mark.parametrize("allowance", [0, 1, 3, 5, 6])
def test_candidate_work_groups_reconcile_saved_roles_with_the_native_ledger(
    tmp_path: Path, allowance: int
) -> None:
    """A partial specification is visible even when it produced no trajectory."""
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.runtime.http.services.acquisition_n5_projection import (
        build_candidate_simulation_result_payload,
    )
    from polisyos.runtime.quality.generation_cycle import (
        _load_candidate_quota_interrupted_joint_simulation_result,
        load_joint_simulation_result,
        persist_joint_simulation_result,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from tests.unit.runtime.quality.test_n5_invocation_quota import (
        _native_request,
        _observer,
        _quota_owner,
    )

    request = _native_request()
    assert request.replications == len(request.intervention_atoms) == 2
    owner = tmp_path / "owner"
    observer = _observer(*_quota_owner(owner, total=allowance + 1, protected=1))
    result = JointSimulationHorizonController(producer_budget_observer=observer).run(request)
    path = tmp_path / "cas"
    ref = persist_joint_simulation_result(result, store=FileSystemCAS(path))
    reader = FileSystemCAS.open_existing_read_only(path)
    if allowance < 2:
        fresh = _load_candidate_quota_interrupted_joint_simulation_result(
            ref,
            store=reader,
            expected_request=request,
            expected_receipt_payload_hash=result.receipt.payload_hash,
        )
    else:
        fresh = load_joint_simulation_result(ref, store=reader, expected_request=request)
    ledger = FileBudgetLedger(owner / "ledger.json").snapshot()
    events = fresh.physical_work_observations
    assert len(events) == len(ledger.invocation_reservations) == allowance
    assert {event.invocation_quota_operation_id for event in events} == set(
        ledger.invocation_reservations
    )
    assert all(row.status == "completed" for row in ledger.invocation_reservations.values())

    def project() -> RunCandidateSimulationN5ResultBody:
        return RunCandidateSimulationN5ResultBody.model_validate(
            build_candidate_simulation_result_payload(
                ref=ref,
                manifest=reader.get_manifest(ref),
                result=fresh,
                authority_purpose="candidate_scenario_n5_only",
                include_candidate_evidence_boundary=True,
            )
        )

    if allowance < 2:
        assert not fresh.trajectories
        with pytest.raises(ValueError, match="candidate_n5_result_body_execution_not_successful"):
            project()
        return
    body = project()
    boundary = body.evidence_boundary
    assert boundary is not None and not body.publication_authority
    assert boundary.world_uncertainty_relation == "unchanged"
    assert boundary.observed_replication_seed_count == boundary.requested_replication_count == 2
    assert boundary.physical_work_interruption == (
        "n5_invocation_quota_exhausted" if allowance < 6 else None
    )
    groups = boundary.observed_work_groups
    assert groups is not None
    # The two singleton roles precede a shared pair/joint run. One completed
    # seed of a new specification creates no numerical role or failed event.
    expected = {
        3: [(2, (0,)), (1, ())],
        5: [(2, (0,)), (2, (1,)), (1, ())],
        6: [(2, (0,)), (2, (1,)), (2, (2, 3))],
    }[allowance]
    assert [(g.completed_units, g.trajectory_indices) for g in groups] == expected
    assert all(g.failed_units == 0 for g in groups)
    assert [g.physical_spec_ref for g in groups] == list(
        dict.fromkeys(event.physical_spec_ref for event in events)
    )
    assert sum(g.completed_units for g in groups) == allowance
    assert [item.run_level for item in body.trajectories] == (
        ["individual", "individual", "pairwise", "joint"][: len(body.trajectories)]
    )
    assert ("joint" in {item.run_level for item in body.trajectories}) == (allowance == 6)

    assert boundary.planned_units_by_spec is None
    invalid = body.model_dump(mode="json")
    invalid["evidence_boundary"]["observed_work_groups"][0]["trajectory_indices"] = []
    with pytest.raises(ValidationError, match="candidate_n5_work_group_trajectory_binding_invalid"):
        RunCandidateSimulationN5ResultBody.model_validate(invalid)


def test_interrupted_candidate_groups_include_the_unreached_source_plan(
    tmp_path: Path,
) -> None:
    """A new reader checks the recorded denominator against the selected numerical request."""
    from polisyos.runtime.http.services.acquisition_n5_projection import (
        build_candidate_simulation_result_payload,
    )
    from polisyos.runtime.quality import n5_candidate_content as content
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        persist_joint_simulation_result,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
    from tests.unit.runtime.quality.test_n5_invocation_quota import (
        _native_request,
        _observer,
        _quota_owner,
    )

    path = tmp_path / "cas"
    store = artifacts.FileSystemCAS(path)
    request = _native_request()
    # The numerical binding is under test. The V5 source owner separately
    # reconstructs the request from its historical input and custody scope.
    input_ref = store.put_bytes(
        request.model_dump_json().encode(),
        artifacts.ArtifactWriteOptions(kind="test.n5.work_plan", media_type="application/json"),
        return_selected_profile=True,
    )
    observer = _observer(*_quota_owner(tmp_path / "owner", total=4, protected=1))
    controller = JointSimulationHorizonController(producer_budget_observer=observer)
    scope = content.CandidateN5ContentRun(
        controller=controller, request=request, input_ref=input_ref
    )
    token = content._ACTIVE.set(scope)
    try:
        raw = controller.run(request)
    finally:
        content._ACTIVE.reset(token)
    result = content.bind_candidate_n5_content_observation(raw, scope=scope)
    ref = persist_joint_simulation_result(result, store=store)
    reader = artifacts.FileSystemCAS.open_existing_read_only(path)
    fresh = load_joint_simulation_result(ref, store=reader, expected_request=request)

    def project(selected: Any) -> RunCandidateSimulationN5ResultBody:
        return RunCandidateSimulationN5ResultBody.model_validate(
            build_candidate_simulation_result_payload(
                ref=ref,
                manifest=reader.get_manifest(ref),
                result=fresh,
                authority_purpose="candidate_scenario_n5_only",
                include_candidate_evidence_boundary=True,
                selected_work=(input_ref, selected),
            )
        )

    body = project(request)
    boundary = body.evidence_boundary
    assert boundary is not None
    planned = boundary.planned_units_by_spec
    groups = boundary.observed_work_groups
    assert groups is not None and planned is not None
    assert list(planned.values()) == [2, 2, 2]
    assert [group.completed_units for group in groups] == [2, 1]
    assert len(set(planned).difference(group.physical_spec_ref for group in groups)) == 1
    assert boundary.physical_work_interruption == "n5_invocation_quota_exhausted"
    assert body.publication_authority is False
    with pytest.raises(ValueError, match="candidate_n5_content_source_plan_mismatch"):
        project(request.model_copy(update={"seed": request.seed + 1}))
    changed = body.model_dump(mode="json")
    del changed["evidence_boundary"]["planned_units_by_spec"][groups[0].physical_spec_ref]
    with pytest.raises(ValidationError, match="candidate_n5_observed_work_outside_plan"):
        RunCandidateSimulationN5ResultBody.model_validate(changed)
    changed = body.model_dump(mode="json")
    del changed["evidence_boundary"]["physical_work_interruption"]
    with pytest.raises(ValidationError, match="candidate_n5_incomplete_work_without_interruption"):
        RunCandidateSimulationN5ResultBody.model_validate(changed)
    changed = body.model_dump(mode="json")
    del changed["evidence_boundary"]["observed_work_groups"]
    with pytest.raises(ValidationError, match="candidate_n5_planned_work_unobserved"):
        RunCandidateSimulationN5ResultBody.model_validate(changed)


def test_failed_call_counts_as_attempted_work_without_a_numerical_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real second call with a missing output keeps the first trajectory limited."""
    from polisyos.foundry.methods.catalog.causal.ncm_engine import NCMEngineMethod
    from polisyos.runtime.http.services.acquisition_n5_projection import (
        build_candidate_simulation_result_payload,
    )
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        persist_joint_simulation_result,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
    from tests.unit.runtime.quality.test_n5_invocation_quota import _native_request

    native = NCMEngineMethod.pure_step
    calls = 0

    def lose_second_output(state: Any, params: Any) -> dict[str, Any]:
        nonlocal calls
        output = native(state, params)
        calls += 1
        return {"counterfactual_result": {"world_summaries": []}} if calls == 2 else output

    monkeypatch.setattr(NCMEngineMethod, "pure_step", staticmethod(lose_second_output))
    request = _native_request().model_copy(update={"replications": 1})
    result = JointSimulationHorizonController().run(request)
    path = tmp_path / "cas"
    ref = persist_joint_simulation_result(result, store=artifacts.FileSystemCAS(path))
    reader = artifacts.FileSystemCAS.open_existing_read_only(path)
    fresh = load_joint_simulation_result(ref, store=reader, expected_request=request)
    body = RunCandidateSimulationN5ResultBody.model_validate(
        build_candidate_simulation_result_payload(
            ref=ref,
            manifest=reader.get_manifest(ref),
            result=fresh,
            authority_purpose="candidate_scenario_n5_only",
            include_candidate_evidence_boundary=True,
        )
    )
    assert calls == 2
    boundary = body.evidence_boundary
    assert boundary is not None and boundary.physical_work_interruption == "n5_physical_work_failed"
    assert boundary.observed_work_groups is not None
    assert [
        (g.completed_units, g.failed_units, g.trajectory_indices)
        for g in boundary.observed_work_groups
    ] == [(1, 0, (0,)), (0, 1, ())]
    assert len(body.trajectories) == 1 and not body.publication_authority
