"""Exercise the locally scoped iteration-history reader against a durable control job."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.execution_plan import (
    EvaluatorObjection,
    EvaluatorReport,
    IterationDecisionRecord,
    IterationState,
)
from polisyos.core.contracts.resource_policy import resolve_limit
from polisyos.core.security import AccessScope, PIIAccessLevel, tenant_scope
from polisyos.runtime.http.resource_limits import nl_resume_audit_read_profile
from polisyos.scientist.orchestration.llm.cycle import (
    load_iteration_resume_assessment,
    persist_evaluator_report,
    persist_iteration_state,
)
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests.integration.runtime.http.test_control_job_status_audience import (
    _CanonicalPolicy,
    _headers,
)
from tests.unit.runtime.http.test_runtime_api_authz import _build_secure_client, _claims

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.integration
def test_iteration_history_readback_is_job_scoped_fresh_and_data_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopen current pages from durable job bindings, never from a stored cursor."""
    from polisyos.runtime.http.services.control.nl_pipeline import _nl_objective_fingerprint

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW", "1")
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE", "1")

    tenant = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    other_tenant = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    client, cell, identities = _build_secure_client(
        {
            "cas_root": tmp_path / "cas",
            "tenant_a": tenant,
            "tenant_b": other_tenant,
        },
        opa_client=_CanonicalPolicy(),
        claims_by_token={},
        catalog_source_selection=catalog,
        repo_root=tmp_path,
    )
    author = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="resume-page-owner")
    identities.put_claim("author", author)

    request = "Review the fiscal policy and preserve unresolved findings."
    with client:
        accepted = client.post(
            "/api/v1/control/runs/nl",
            headers={**_headers("author", tenant), "Idempotency-Key": "resume-page-test"},
            json={
                "request": request,
                "domain_hint": "fiscal",
                "llm_model": "gpt-5-mini",
                "execution_profile": "dev",
                "max_iterations": 2,
            },
        )
        assert accepted.status_code == 200, accepted.text
        job_id = accepted.json()["job_id"]
        run_id = accepted.json()["run_id"]
        service = client.app.state._control_service
        control_store = service._control_store
        worker_id = f"iteration-resume-readback:{job_id}"
        leased = control_store.lease_next_job(worker_id=worker_id, lease_seconds=60)
        assert leased is not None and leased.job_id == job_id

        objective = _nl_objective_fingerprint(request, "fiscal")
        iteration_profile = resolve_limit(
            operation="nl.iterations",
            unit="iterations",
            constraints={"deployment": 2, "protocol": 10},
            requested=2,
        )
        parallel_profile = resolve_limit(
            operation="nl.parallel",
            unit="models",
            constraints={"deployment": 2, "protocol": 16},
            requested=1,
        )
        report_refs = []
        decisions = []
        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            for iteration in (1, 2):
                objection_id = f"resume-objection-{iteration}"
                report_ref = persist_evaluator_report(
                    service._artifact_store,
                    EvaluatorReport(
                        schema_version="1.1",
                        run_id=run_id,
                        iteration=iteration,
                        objective_fingerprint=objective,
                        verdict="REPLAN_METHOD",
                        reasons=["issue_count:1"],
                        objections=[
                            EvaluatorObjection(
                                objection_id=objection_id,
                                category="consistency",
                                severity="warning",
                                message=f"Retain finding from iteration {iteration}.",
                            )
                        ],
                    ),
                )
                report_refs.append(report_ref)
                decisions.append(
                    IterationDecisionRecord(
                        iteration=iteration,
                        evaluator_report_ref=report_ref,
                        verdict="REPLAN_METHOD",
                        issue_count=1,
                        objection_ids=[objection_id],
                        disposition=(
                            "iteration_limit_reached" if iteration == 2 else "replan_required"
                        ),
                    )
                )
            state_ref = persist_iteration_state(
                service._artifact_store,
                IterationState(
                    run_id=run_id,
                    iteration=2,
                    lifecycle_state="stopped_iteration_limit",
                    stop_reason="iteration_limit",
                    last_verdict="REPLAN_METHOD",
                    evaluator_report_ref=report_refs[-1],
                    decision_history=decisions,
                    objective_fingerprint=objective,
                    requested_max_iterations=2,
                    plan_max_iterations=2,
                    effective_max_iterations=2,
                    requested_max_parallel_models=1,
                    effective_max_parallel_models=1,
                    iteration_limit_profile=iteration_profile,
                    parallel_models_limit_profile=parallel_profile,
                    resume_iteration=3,
                ),
            )
            read_profile = nl_resume_audit_read_profile()
            assessment = load_iteration_resume_assessment(
                service._artifact_store,
                state_ref,
                current_objective_fingerprint=objective,
                trusted_original_iteration_limit_profile=iteration_profile,
                trusted_original_parallel_models_limit_profile=parallel_profile,
                refreshed_iteration_limit_profile=iteration_profile,
                refreshed_parallel_models_limit_profile=parallel_profile,
                history_window_size=read_profile.history_window_size,
                history_page_size=read_profile.page_size,
                history_read_profile=read_profile,
            )

        public_assessment = assessment.model_dump(
            mode="json",
            exclude={
                "recovered_decision_history",
                "working_context",
                "outstanding_objections",
                "missing_decision_refs",
                "selected_state_ref",
                "source_objective_fingerprint",
                "history_snapshot_fingerprint",
                "read_profile_fingerprint",
                "decision_history_continuation",
                "outstanding_objections_continuation",
                "missing_decision_refs_continuation",
            },
        )
        # Neither a status claim nor an embedded portable cursor controls the local reader.
        public_assessment["status"] = "resumable"
        public_assessment["decision_history_continuation"] = {
            "selected_state_ref": {"artifact_id": "sha256:" + "f" * 64}
        }
        selected_ref = state_ref.model_dump(mode="json")
        progress = {
            "state": "failed",
            "phase": "model_variants_failed",
            "job_id": job_id,
            "run_id": run_id,
            "attempt": leased.attempt,
            "variants": {
                "variant-one": {
                    "model_variant_id": "variant-one",
                    "iteration_state_ref": selected_ref,
                }
            },
            "failure": {
                "code": "nl_iteration_limit_reached",
                "variants": [
                    {
                        "model_variant_id": "variant-one",
                        "iteration_state_ref": selected_ref,
                        "iteration_resume_assessment": public_assessment,
                    }
                ],
            },
        }
        control_store.complete_job(
            job_id=job_id,
            run_id=run_id,
            progress=progress,
            expected_lease_owner=worker_id,
            expected_attempt=leased.attempt,
        )

        owner_scope = AccessScope(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            principal_type="user",
            user_sub=author.sub,
            roles=frozenset(),
            max_pii_tier=PIIAccessLevel.NONE,
            mfa_verified=False,
        )
        page = service.read_job_iteration_resume_page(
            job_id,
            "variant-one",
            "decision_history",
            1,
            reader_scope=owner_scope,
        )
        assert page.run_id == run_id
        assert page.decision_history[0].iteration == 2
        assert page.total_count == 2 and page.remaining_count == 0
        assert page.next_cursor is None
        assert not hasattr(page, "status")

        with pytest.raises(KeyError):
            service.read_job_iteration_resume_page(
                job_id,
                "variant-one",
                "decision_history",
                0,
                reader_scope=replace(owner_scope, user_sub="same-tenant-sibling"),
            )
        with pytest.raises(KeyError):
            service.read_job_iteration_resume_page(
                job_id,
                "variant-one",
                "decision_history",
                0,
                reader_scope=replace(owner_scope, tenant_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
            )

        monkeypatch.setenv("POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE", "2")
        with pytest.raises(ValueError, match="read_profile_changed"):
            service.read_job_iteration_resume_page(
                job_id,
                "variant-one",
                "decision_history",
                0,
                reader_scope=owner_scope,
            )

        monkeypatch.setenv("POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE", "1")
        raw_cas = FileSystemCAS(tmp_path / "cas")
        report_blob, report_manifest = raw_cas._paths(report_refs[0].artifact_id)
        report_blob.unlink()
        report_manifest.unlink()
        with pytest.raises(
            ValueError, match=r"projection_stale|source_unavailable|history_not_current"
        ):
            service.read_job_iteration_resume_page(
                job_id,
                "variant-one",
                "decision_history",
                0,
                reader_scope=owner_scope,
            )


@pytest.mark.integration
def test_iteration_history_readback_follows_real_local_nl_failure_to_terminal_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep producer-selected history readable after a simulated NL failure is terminal."""
    from polisyos.scientist.agent.protocols import (
        CritiqueCategory,
        CritiqueIssue,
        CritiqueReport,
        CritiqueSeverity,
        ProblemFrame,
    )

    def _blocked_gateway_constructor(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("local NL simulation must not construct a real gateway client")

    monkeypatch.setattr(
        "polisyos.scientist.orchestration.llm.factory.GatewayLLMClient",
        _blocked_gateway_constructor,
    )
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.llm.factory.FallbackRouter",
        _blocked_gateway_constructor,
    )
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW", "3")
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE", "3")

    async def _replan_with_objection(
        self: object,
        ir: object,
        problem_frame: ProblemFrame,
        **kwargs: object,
    ) -> CritiqueReport:
        del self, ir, kwargs
        return CritiqueReport(
            report_id="terminal-resume-producer-test",
            ir_ref="candidate-ir",
            problem_frame_ref=problem_frame.frame_id,
            verdict="NEEDS_REVISION",
            issues=[
                CritiqueIssue(
                    issue_id="terminal-resume-objection",
                    category=CritiqueCategory.ALIGNMENT,
                    severity=CritiqueSeverity.BLOCKER,
                    message="The unresolved objection must survive terminal failure.",
                    location="problem_frame.objectives[0]",
                )
            ],
        )

    monkeypatch.setattr(
        "polisyos.scientist.agent.critic.LLMCriticAgent.critique",
        _replan_with_objection,
    )
    tenant = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    other_tenant = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    client, cell, identities = _build_secure_client(
        {
            "cas_root": tmp_path / "cas",
            "tenant_a": tenant,
            "tenant_b": other_tenant,
        },
        opa_client=_CanonicalPolicy(),
        claims_by_token={},
        catalog_source_selection=catalog,
        repo_root=tmp_path,
    )
    author = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="resume-producer-author")
    identities.put_claim("author", author)

    request = "Review the policy and preserve every unresolved objection."
    context = {
        "tenant_id": tenant,
        "cell_id": cell.cell_id,
        "jurisdiction": "US",
        "target_population": "policy-affected residents",
        "policy_time": "2026-01-01",
        "data_time": "2024-2025",
        "policy_problem": "The policy needs review with uncertain effects.",
        "desired_outcome": "reduce avoidable harm",
        "proposed_intervention": "evaluate the current policy",
        "requester_preferred_conclusion": None,
        "requested_authority_level": "research",
    }
    with client:
        accepted = client.post(
            "/api/v1/control/runs/nl",
            headers={**_headers("author", tenant), "Idempotency-Key": "resume-producer-test"},
            json={
                "request": request,
                "domain_hint": "fiscal",
                "context": context,
                "llm_model": "gpt-5-mini",
                "execution_profile": "dev",
                "max_iterations": 1,
            },
        )
        assert accepted.status_code == 200, accepted.text
        job_id = accepted.json()["job_id"]
        run_id = accepted.json()["run_id"]
        service = client.app.state._control_service
        control_store = service._control_store
        worker_id = f"iteration-resume-producer:{job_id}"
        leased = control_store.lease_next_job(worker_id=worker_id, lease_seconds=180)
        assert leased is not None and leased.job_id == job_id
        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            payload = service._load_control_nl_job_payload(leased)
        assert payload["request"] == request
        assert payload["context"] == context

        # Run the real producer under the admitted route job's active worker lease.
        with control_store.job_execution_fence(
            job_id=job_id,
            worker_id=worker_id,
            attempt=leased.attempt,
        ):
            with pytest.raises(RuntimeError, match="nl_iteration_limit_reached:") as failure_error:
                service._execute_nl_pipeline(
                    run_id=run_id,
                    nl_request=request,
                    context=context,
                    domain_hint="fiscal",
                    data_source=None,
                    max_iterations=1,
                    llm_models=list(payload["llm_models"]),
                    max_parallel_models=int(payload["max_parallel_models"]),
                    run_budget_usd=payload.get("run_budget_usd"),
                    per_model_budget_usd=payload.get("per_model_budget_usd"),
                    checkpoint_policy=str(payload["checkpoint_policy"]),
                    execution_plan_ref=payload.get("execution_plan_ref"),
                    execution_plan_payload=payload.get("execution_plan"),
                    stop_criteria_payload=payload.get("stop_criteria"),
                    governance_constraints_payload=payload.get("governance_constraints"),
                    expected_outputs_payload=payload.get("expected_outputs"),
                    control_job_id=job_id,
                    execution_profile=leased.effective_execution_profile,
                    capability_manifest_ref=leased.capability_manifest_ref,
                    provider_preflight_payload=payload.get("provider_preflight"),
                )
            current = control_store.current_execution_job_record()
            progress = dict(current.progress)
            assert progress["job_id"] == job_id
            assert progress["run_id"] == run_id
            assert progress["attempt"] == leased.attempt
            assert progress["failure"]["code"] == "nl_iteration_limit_reached"
            control_store.fail_job(
                job_id=job_id,
                error_message=str(failure_error.value),
                progress=progress,
                expected_lease_owner=worker_id,
                expected_attempt=leased.attempt,
            )

        terminal = control_store.get_job(job_id)
        assert terminal is not None and terminal.state == "failed"
        assert terminal.run_id == run_id and terminal.attempt == leased.attempt
        assert terminal.progress["job_id"] == job_id
        assert terminal.progress["run_id"] == run_id
        assert terminal.progress["attempt"] == leased.attempt
        failure = terminal.progress["failure"]
        assert failure["code"] == "nl_iteration_limit_reached"
        assert len(failure["variants"]) == 1
        failure_variant = failure["variants"][0]
        variant_id = failure_variant["model_variant_id"]
        progress_variant = terminal.progress["variants"][variant_id]
        selected_ref = progress_variant["iteration_state_ref"]
        assert selected_ref == failure_variant["iteration_state_ref"]
        assert failure_variant["iteration_resume_assessment"]["decision_history_total"] == 1

        owner_scope = AccessScope(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            principal_type="user",
            user_sub=author.sub,
            roles=frozenset(),
            max_pii_tier=PIIAccessLevel.NONE,
            mfa_verified=False,
        )
        page = service.read_job_iteration_resume_page(
            job_id,
            variant_id,
            "decision_history",
            0,
            reader_scope=owner_scope,
        )
        assert page.run_id == run_id
        assert page.selected_state_ref.model_dump(mode="json") == selected_ref
        assert len(page.decision_history) == 1
        assert page.decision_history[0].iteration == 1
        assert page.next_cursor is None

        with pytest.raises(ValueError, match="variant_projection_missing"):
            service.read_job_iteration_resume_page(
                job_id,
                "unselected-variant",
                "decision_history",
                0,
                reader_scope=owner_scope,
            )

        evaluator_ref = page.decision_history[0].evaluator_report_ref
        raw_cas = FileSystemCAS(tmp_path / "cas")
        evaluator_blob, evaluator_manifest = raw_cas._paths(evaluator_ref.artifact_id)
        evaluator_blob.unlink()
        evaluator_manifest.unlink()
        with pytest.raises(
            ValueError, match=r"projection_stale|source_unavailable|history_not_current"
        ):
            service.read_job_iteration_resume_page(
                job_id,
                variant_id,
                "decision_history",
                0,
                reader_scope=owner_scope,
            )
