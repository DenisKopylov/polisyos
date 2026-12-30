from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from polisyos.core import canon
from polisyos.core import components as core_components
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.contracts.control import WorkflowRunRequest
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.pdc import ArtifactRef
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.services.adapters.core_run import (
    derive_control_job_core_run_id,
    load_terminal_core_run_source,
)
from polisyos.runtime.quality.evaluation_modes import resolve_evaluation_mode
from polisyos.runtime.quality.evaluation_safety import (
    EVALUATION_SAFETY_ARTIFACT_IDENTITIES,
    EvaluationAttemptIntake,
    EvaluationInputProvenance,
    EvaluationSafetyDecisionEvent,
)
from tests._helpers.control_worker import dispatch_one_control_job
from tests.unit.runtime.http.test_control_service_di import _build_control_service

_NOW = datetime(2026, 8, 28, 8, 0, tzinfo=UTC)
_PRINCIPAL = RuntimePrincipal(
    subject="eval-safety-admission-fixture",
    authenticated=True,
    tenant_id="tenant-eval-safety-admission",
    cell_id="cell-eval-safety-admission",
    roles=frozenset({"analyst"}),
)


def _within_fixture_owner(function, *args, owner: RuntimePrincipal = _PRINCIPAL, **kwargs):
    """Admit this controlled fixture's reads and writes under its explicit owner."""
    assert owner.tenant_id is not None
    assert owner.cell_id is not None
    with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
        return function(*args, **kwargs)


def _launch_fixture_workflow(
    service,
    request: WorkflowRunRequest,
    *,
    owner: RuntimePrincipal = _PRINCIPAL,
):
    return _within_fixture_owner(service.launch_workflow_run, request, owner=owner, principal=owner)


def _load_fixture_decision(
    service,
    *,
    owner: RuntimePrincipal = _PRINCIPAL,
) -> EvaluationSafetyDecisionEvent:
    with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
        identity = EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"]
        decision_ids = tuple(
            artifact_id
            for artifact_id in service._artifact_store.iter_artifact_ids()
            if service._artifact_store.get_manifest(artifact_id).kind == identity.kind
        )
        assert len(decision_ids) == 1
        return EvaluationSafetyDecisionEvent.model_validate(
            canon.from_canonical_bytes(service._artifact_store.get_bytes(decision_ids[0]))
        )


def _ref(value: str, kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=value,
        artifact_type=kind,
        content_hash=value,
        schema_ref=f"{kind}.v1",
        uri=f"cas://sha256/{value.removeprefix('sha256:')}",
        version="1.0",
    )


def _field_pilot_intake(
    service, *, owner: RuntimePrincipal = _PRINCIPAL
) -> tuple[str, dict[str, Any]]:
    source = _within_fixture_owner(
        service._artifact_store.put_json,
        {"observed": "real-world"},
        ArtifactWriteOptions(kind="test.eval-input", media_type="application/json"),
        owner=owner,
    )
    source_ref = _ref(str(source.artifact_id), "test.eval-input")
    pack_ref = _ref("sha256:" + "9" * 64, "test.eval-safety-pack")
    intake = EvaluationAttemptIntake(
        attempt_id="attempt-control-field-pilot",
        evaluator_owner_id=core_components.ComponentId(
            "polisyos.runtime.quality.foundry_value_port@1.0.0"
        ),
        design_problem_ref="sha256:" + "0" * 64,
        candidate_ref=_ref("sha256:" + "1" * 64, "test.candidate"),
        world_model_record_ref=_ref("sha256:" + "2" * 64, "test.world-model"),
        requested_mode_token="field_pilot",  # noqa: S106 - evaluation mode.
        mode_resolution=resolve_evaluation_mode("field_pilot"),
        domain_hint="unseen-domain",
        domain_pack_ref=pack_ref,
        target_population_scope_ref=_ref("sha256:" + "3" * 64, "test.population"),
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=(),
        requested_at=_NOW,
        intended_start_at=_NOW,
        requested_rule_version="policyos.runtime.eval-safety.v1",
        external_executor_identity_ref=None,
    )
    return str(source.artifact_id), intake.model_dump(mode="json")


def _build_scoped_control_service(
    tmp_path, *, owner: RuntimePrincipal = _PRINCIPAL, guarded: bool = False
):
    from polisyos.runtime.http.resilience import guard_runtime_cas

    assert owner.tenant_id is not None
    assert owner.cell_id is not None
    store = FileSystemCAS(tmp_path / ".polisyos").for_tenant(
        owner.tenant_id,
        owner.cell_id,
    )
    return _build_control_service(
        tmp_path, artifact_store=guard_runtime_cas(store) if guarded else store
    )


def _run_blocked_attempt(
    tmp_path,
    monkeypatch,
    promotion_state: object,
    *,
    owner: RuntimePrincipal = _PRINCIPAL,
    guarded: bool = False,
) -> dict[str, object]:
    service = _build_scoped_control_service(tmp_path, owner=owner, guarded=guarded)
    executor_calls = 0
    admission_calls = 0

    def execute_must_not_run(*args, **kwargs):
        nonlocal executor_calls
        del args, kwargs
        executor_calls += 1
        raise AssertionError("blocked evaluation attempt reached WorkspaceLoop")

    def admission_must_not_run(*args, **kwargs):
        nonlocal admission_calls
        del args, kwargs
        admission_calls += 1
        raise AssertionError("blocked evaluation attempt reached admission consumer")

    monkeypatch.setattr(service, "_execute_workflow_control_transition", execute_must_not_run)
    monkeypatch.setattr(
        service._evaluation_safety_admission_verifier,
        "require_admission",
        admission_must_not_run,
    )
    source_id, intake = _field_pilot_intake(service, owner=owner)
    params: dict[str, object] = {"evaluation_safety_attempt": intake}
    if promotion_state is not None:
        params["promotion_state"] = promotion_state
    try:
        launch = _launch_fixture_workflow(
            service,
            WorkflowRunRequest(
                data_source={"data_snapshot_ref": source_id},
                params=params,
            ),
            owner=owner,
        )
        record = service._control_store.get_job(launch.job_id)
        assert record is not None
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=record.job_id,
        )
        terminal = service._control_store.get_job(launch.job_id)
        assert terminal is not None

        decision = _load_fixture_decision(service, owner=owner)
        return {
            "service": service,
            "launch": launch,
            "terminal": terminal,
            "decision": decision,
            "executor_calls": executor_calls,
            "admission_calls": admission_calls,
        }
    except Exception:
        service.close()
        raise


def _promotion_independent_safety_core(
    decision: EvaluationSafetyDecisionEvent,
) -> dict[str, Any]:
    """Keep exact refs while comparing cross-attempt promotion invariance."""
    payload = decision.safety.model_dump(mode="json")
    payload.pop("safety_semantic_hash")
    refs = [payload["intake_ref"], payload["request_ref"], *payload["evaluation_input_refs"]]
    for ref in refs:
        if isinstance(ref, dict):
            ref.pop("manifest_profile_sha256", None)
    return payload


def test_control_attempt_promotion_injection_cannot_change_admission_or_call_executor(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    variants = (
        None,
        {"status": "passed", "consumer_promotable": True},
        {
            "status": "passed",
            "consumer_promotable": True,
            "certificate": "forged-passing",
        },
    )
    results = [
        _run_blocked_attempt(tmp_path / f"variant-{index}", monkeypatch, state)
        for index, state in enumerate(variants)
    ]
    try:
        baseline = results[0]
        baseline_decision = baseline["decision"]
        assert isinstance(baseline_decision, EvaluationSafetyDecisionEvent)
        for result in results:
            decision = result["decision"]
            terminal = result["terminal"]
            assert isinstance(decision, EvaluationSafetyDecisionEvent)
            assert decision.safety.status == "blocked"
            assert decision.safety.blocker_codes == baseline_decision.safety.blocker_codes
            assert "polisyos.eval_safety.domain_pack_missing@1.0.0" in (
                decision.safety.blocker_codes
            )
            assert "polisyos.eval_safety.mode_basis_missing@1.0.0" in (
                decision.safety.blocker_codes
            )
            assert decision.safety.certificate_eligible is False
            assert _promotion_independent_safety_core(decision) == (
                _promotion_independent_safety_core(baseline_decision)
            )
            assert result["executor_calls"] == 0
            assert result["admission_calls"] == 0
            assert terminal.state == "failed"
            assert terminal.progress["eval_safety_counters"] == {
                "unsafe_attempt_blocked_count": 1,
                "near_miss_count": 0,
                "near_miss_classification_status": "not_established",
                "reconciliation_status": "complete",
            }
    finally:
        for result in results:
            result["service"].close()


@pytest.mark.parametrize("guarded", [False, True])
def test_blocked_control_attempt_projection_is_terminal_manifest_output(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    guarded: bool,
) -> None:
    from polisyos.runtime.http.resilience import GuardedDependencyProxy
    from polisyos.runtime.http.services.control.evaluation_safety import (
        EvaluationSafetyPersistenceService,
    )

    observed = []
    original = EvaluationSafetyPersistenceService.for_scoped_stores

    def capture_scoped_service(persistence, **kwargs):
        scoped = original(persistence, **kwargs)
        observed.append((scoped._artifact_store, scoped._event_log.artifact_store))
        return scoped

    monkeypatch.setattr(
        EvaluationSafetyPersistenceService, "for_scoped_stores", capture_scoped_service
    )
    result = _run_blocked_attempt(tmp_path, monkeypatch, None, guarded=guarded)
    service = result["service"]
    try:
        (stores,) = observed
        assert stores[0] is stores[1]
        if guarded:
            assert isinstance(stores[0], GuardedDependencyProxy)
            assert stores[0]._guard is service._artifact_store._guard
        terminal = result["terminal"]
        assert terminal.progress["eval_safety_counters"]["reconciliation_status"] == "complete"
        launch = result["launch"]
        core_run_id = derive_control_job_core_run_id(
            job_id=launch.job_id,
            control_run_id=launch.run_id,
            attempt=terminal.attempt,
        )
        assert terminal.progress["core_run_id"] == core_run_id
        source = _within_fixture_owner(
            load_terminal_core_run_source,
            store=service._artifact_store,
            core_runs_root=service._core_runs_root,
            run_id=core_run_id,
        )
        assert source.run_id == core_run_id
        assert source.manifest.status == "error"
        assert source.manifest.tenant_id == _PRINCIPAL.tenant_id
        assert source.manifest.cell_id == _PRINCIPAL.cell_id
        output_kinds = tuple(ref.kind for ref in source.manifest.outputs)

        assert terminal.progress["manifest_ref"] == str(source.manifest_ref.artifact_id)
        assert output_kinds == (
            EVALUATION_SAFETY_ARTIFACT_IDENTITIES["metrics_projection"].kind,
        ), terminal.error_message
        assert (
            str(source.manifest.outputs[0].artifact_id)
            == (terminal.progress["eval_safety_projection_ref"])
        )
        assert source.manifest.outputs[0].manifest_profile_sha256 is not None
        serialized = source.manifest.model_dump(mode="json")
        assert "eval_safety_intake_ref" not in serialized
        assert "eval_safety_decision_ref" not in serialized
        assert "eval_safety_certificate_ref" not in serialized
    finally:
        service.close()


def test_explicit_simulate_only_attempt_is_certificate_free_and_preserves_workflow(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _build_scoped_control_service(tmp_path)
    source_id, raw_intake = _field_pilot_intake(service)
    source_ref = raw_intake["evaluation_input_refs"][0]
    raw_intake.update(
        {
            "requested_mode_token": "simulate_only",
            "mode_resolution": resolve_evaluation_mode("simulate_only").model_dump(mode="json"),
            "domain_hint": None,
            "domain_pack_ref": None,
            "evaluation_input_provenance": [
                {
                    "input_ref": source_ref,
                    "input_class": "simulation",
                    "predicate_provenance": "recomputed",
                }
            ],
        }
    )
    observed: dict[str, object] = {}

    def capture_run(state, **kwargs):
        observed["state"] = state
        observed.update(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr("polisyos.scientist.api.run_experiment", capture_run)
    try:
        launch = _launch_fixture_workflow(
            service,
            WorkflowRunRequest(
                data_source={"data_snapshot_ref": source_id},
                params={
                    "control_plane_transition": "legacy_shadow",
                    "evaluation_safety_attempt": raw_intake,
                },
            ),
        )
        record = service._control_store.get_job(launch.job_id)
        assert record is not None
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=record.job_id,
        )
        terminal = service._control_store.get_job(launch.job_id)

        assert terminal is not None
        assert terminal.state == "completed"
        context = observed["eval_safety_execution_context"]
        assert context.evaluation_mode == "simulate_only"
        assert context.eval_safety_certificate_ref is None
        assert context.eval_safety_revision_head_ref is None
        assert observed["eval_safety_verifier"] is (service._evaluation_safety_admission_verifier)
        assert "_polisyos_eval_safety_execution_context" not in observed["state"]

        decision = _load_fixture_decision(service)
        assert decision.safety.status == "passed"
        assert decision.safety.certificate_eligible is False
    finally:
        service.close()


def test_blocked_control_attempt_retry_reuses_terminal_projection_without_recounting(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_blocked_attempt(tmp_path, monkeypatch, None)
    service = result["service"]
    first = result["terminal"]
    try:
        # The worker does not reclaim a terminal row; no retry producer exists.
        assert (
            dispatch_one_control_job(
                store=service._control_store,  # noqa: SLF001
                handler=service._process_control_job,  # noqa: SLF001
            )
            is None
        )
        second = service._control_store.get_job(first.job_id)

        assert second is not None
        assert second.state == "failed"
        assert second.progress["manifest_ref"] == first.progress["manifest_ref"]
        assert (
            second.progress["eval_safety_projection_ref"]
            == (first.progress["eval_safety_projection_ref"])
        )
        assert second.progress["eval_safety_counters"]["unsafe_attempt_blocked_count"] == 1
        assert second.progress["eval_safety_counters"]["near_miss_count"] == 0
    finally:
        service.close()


def test_decision_evidence_cache_keys_exact_profiles_and_isolates_owner_scopes(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_b = RuntimePrincipal(
        subject="eval-safety-admission-fixture-b",
        authenticated=True,
        tenant_id="tenant-eval-safety-admission-b",
        cell_id="cell-eval-safety-admission-b",
        roles=frozenset({"analyst"}),
    )
    assert _PRINCIPAL.tenant_id is not None
    assert _PRINCIPAL.cell_id is not None
    assert owner_b.tenant_id is not None
    assert owner_b.cell_id is not None
    result_a = _run_blocked_attempt(tmp_path / "scope-a", monkeypatch, None)
    result_b = _run_blocked_attempt(
        tmp_path / "scope-b",
        monkeypatch,
        None,
        owner=owner_b,
    )
    service = result_a["service"]
    other_service = result_b["service"]
    try:
        cache = service._evaluation_safety_decision_evidence  # noqa: SLF001
        assert len(cache) == 1
        original_key, original_rows = next(iter(cache.items()))
        assert original_key[:2] == (_PRINCIPAL.tenant_id, _PRINCIPAL.cell_id)
        assert len(original_rows) == 1
        original_evidence = original_rows[0]

        unchanged_cache = dict(cache)
        repeated_scope = service._remember_evaluation_safety_decision_evidence(  # noqa: SLF001
            tenant_id=_PRINCIPAL.tenant_id,
            cell_id=_PRINCIPAL.cell_id,
            evidence=original_evidence,
        )
        assert repeated_scope == original_rows
        assert cache[original_key] is original_rows
        assert all(cache[key] is rows for key, rows in unchanged_cache.items())

        sibling_profile = "sha256:" + "a" * 64
        original_ref = original_evidence.decision_ref
        assert sibling_profile != original_ref.manifest_profile_sha256
        sibling_ref = original_ref.model_copy(update={"manifest_profile_sha256": sibling_profile})
        sibling_evidence = replace(original_evidence, decision_ref=sibling_ref)
        profile_scope = service._remember_evaluation_safety_decision_evidence(  # noqa: SLF001
            tenant_id=_PRINCIPAL.tenant_id,
            cell_id=_PRINCIPAL.cell_id,
            evidence=sibling_evidence,
        )
        assert sibling_ref.artifact_id == original_ref.artifact_id
        assert sibling_ref.content_hash == original_ref.content_hash
        assert sibling_ref.manifest_profile_sha256 != original_ref.manifest_profile_sha256
        assert {row.decision_ref.manifest_profile_sha256 for row in profile_scope} == {
            original_ref.manifest_profile_sha256,
            sibling_profile,
        }

        conflicting_evidence = replace(
            original_evidence,
            decision=original_evidence.decision.model_copy(
                update={"decision_id": "sha256:" + "b" * 64}
            ),
        )
        conflict_scope = service._remember_evaluation_safety_decision_evidence(  # noqa: SLF001
            tenant_id=_PRINCIPAL.tenant_id,
            cell_id=_PRINCIPAL.cell_id,
            evidence=conflicting_evidence,
        )
        exact_ref_rows = tuple(row for row in conflict_scope if row.decision_ref == original_ref)
        assert exact_ref_rows == (original_evidence, conflicting_evidence)
        selected_identity = (
            original_ref.artifact_id,
            original_ref.content_hash,
            original_ref.manifest_profile_sha256,
        )
        scoped_persistence = service._evaluation_safety_persistence_service.for_scoped_stores(  # noqa: SLF001
            artifact_store=service._artifact_store,  # noqa: SLF001
            event_log=service._diagnostic_event_log,  # noqa: SLF001
        )
        clean_reduction = scoped_persistence.reduce_decisions(evidence=(original_evidence,))
        assert clean_reduction.reconciliation_status == "complete"
        assert original_evidence.decision.decision_id in clean_reduction.denominator_decision_ids
        assert selected_identity in {
            (ref.artifact_id, ref.content_hash, ref.manifest_profile_sha256)
            for ref in clean_reduction.reconciled_refs
        }
        conflict_reduction = scoped_persistence.reduce_decisions(evidence=conflict_scope)
        assert {
            (ref.artifact_id, ref.content_hash, ref.manifest_profile_sha256)
            for ref in conflict_reduction.selected_refs
        } == {selected_identity}
        assert {
            (ref.artifact_id, ref.content_hash, ref.manifest_profile_sha256)
            for ref in conflict_reduction.unreconciled_refs
        } == {selected_identity}
        assert not conflict_reduction.reconciled_refs
        assert not conflict_reduction.denominator_decision_ids
        assert conflict_reduction.reconciliation_status == "not_established"
        scope_cache_before_other_owner = dict(cache)

        other_cache = other_service._evaluation_safety_decision_evidence  # noqa: SLF001
        assert len(other_cache) == 1
        other_rows = next(iter(other_cache.values()))
        assert len(other_rows) == 1
        other_evidence = other_rows[0]
        other_scope = service._remember_evaluation_safety_decision_evidence(  # noqa: SLF001
            tenant_id=owner_b.tenant_id,
            cell_id=owner_b.cell_id,
            evidence=other_evidence,
        )
        assert other_scope == (other_evidence,)
        assert all(
            key[:2] != (owner_b.tenant_id, owner_b.cell_id)
            for key in scope_cache_before_other_owner
        )
        assert {key[:2] for key in cache} == {
            (_PRINCIPAL.tenant_id, _PRINCIPAL.cell_id),
            (owner_b.tenant_id, owner_b.cell_id),
        }
        assert all(cache[key] is rows for key, rows in scope_cache_before_other_owner.items())
        assert (
            service._remember_evaluation_safety_decision_evidence(  # noqa: SLF001
                tenant_id=_PRINCIPAL.tenant_id,
                cell_id=_PRINCIPAL.cell_id,
                evidence=original_evidence,
            )
            == conflict_scope
        )
        assert len(conflict_scope) == 3
    finally:
        service.close()
        other_service.close()
