"""Exercise O2 candidate selection through the ordinary authenticated NL route."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.artifacts.canonical_profile import read_core_json_artifact
from polisyos.core.contracts.control import ExploratoryQuestionSelection
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.quality import exploratory_monitoring
from polisyos.runtime.quality.exploratory_question_case_selection import (
    ExploratoryQuestionCaseSelectionOwner,
)
from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
from tests.integration.runtime_quality import test_l11_exploratory_questions as o2_fixture


def _candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    recipient: str = "fixture-analyst",
) -> tuple[FileSystemCAS, Any, dict[str, Any], str, dict[str, object], Any, dict[str, Any]]:
    """Run the native O2 producer in a separate, tenant-pinned fixture store."""
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "cell-a"
    now = datetime.now(UTC)
    monkeypatch.setattr(o2_fixture, "_BASE", now - timedelta(days=2))
    root = tmp_path / "o2-tenant-a"
    store = FileSystemCAS(root)
    plan, plan_ref, trust, keys = o2_fixture._new_case(store, windows_count=2)
    trust = trust.model_copy(update={"tenant_id": tenant_id, "cell_id": cell_id})

    assert plan.commission_ref is not None
    commission = o2_fixture.ExploratoryResearchCommission.model_validate_json(
        store.get_bytes(plan.commission_ref)
    ).model_copy(
        update={
            "recipient_identity": recipient,
            "deadline": plan.windows[-1].end + timedelta(days=3),
        }
    )
    commission_ref = o2_fixture._sign(
        store,
        o2_fixture.persist_exploratory_commission(store, commission),
        keys["task-owner"],
        "task-owner",
    )
    plan = plan.model_copy(update={"commission_ref": commission_ref})
    plan_ref = o2_fixture._sign(
        store, o2_fixture.persist_exploratory_plan(store, plan), keys["designer"], "designer"
    )

    trust_path = tmp_path / "o2-trust.json"
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")
    registration_path = tmp_path / "o2-registration.json"
    registration_path.write_text(
        o2_fixture.ExploratoryMonitoringRequest.model_validate(
            {"operation": {"kind": "register", "plan_ref": plan_ref}}
        ).model_dump_json(),
        encoding="utf-8",
    )
    o2_fixture._native_cli(root, trust_path, "--request", registration_path)

    look_path = tmp_path / "o2-look-1.json"
    look_path.write_text(
        o2_fixture._look_request(store, plan, plan_ref, 1, keys).model_dump_json(),
        encoding="utf-8",
    )
    observed = o2_fixture._native_cli(root, trust_path, "--request", look_path)
    candidate_id = str(observed["hypothesis_ledger"]["entries"][0]["candidate_id"])
    return (
        store,
        trust,
        observed,
        candidate_id,
        {"tenant_id": tenant_id, "cell_id": cell_id, "recipient": recipient},
        plan,
        {"keys": keys, "plan_ref": plan_ref, "trust_path": trust_path},
    )


def _post_launch(client: Any, body: dict[str, object], *, key: str) -> tuple[Any, bytes]:
    """Send known request bytes so the durable route receipt can be checked exactly."""
    request_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    response = client.post(
        "/api/v1/control/runs/nl",
        headers={"Idempotency-Key": key, "Content-Type": "application/json"},
        content=request_bytes,
    )
    return response, request_bytes


@pytest.mark.integration
def test_o2_selection_opens_candidate_through_served_nl_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Select a signed O2 question, reject forged context, and recheck a queued stop."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", (tmp_path / "control.sqlite3").as_posix())
    monkeypatch.setenv("POLISYOS_CACHE_HOME", (tmp_path / "runtime-cache").as_posix())
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")

    o2_store, trust, observed, candidate_id, owner_scope, plan, producer = _candidate(
        tmp_path, monkeypatch
    )
    compiler_contexts: list[dict[str, object]] = []
    original_generate = SimulatedGatewayLLMClient.generate

    async def capture_compiler_context(self: Any, *args: Any, **kwargs: Any) -> Any:
        user = kwargs.get("user")
        if isinstance(user, str):
            try:
                compiler_request = json.loads(user)
            except json.JSONDecodeError:
                compiler_request = None
            if isinstance(compiler_request, dict) and "required_semantics" in compiler_request:
                context = compiler_request.get("context")
                if isinstance(context, dict):
                    compiler_contexts.append(context)
        return await original_generate(self, *args, **kwargs)

    monkeypatch.setattr(SimulatedGatewayLLMClient, "generate", capture_compiler_context)
    result_ref = o2_fixture.ArtifactRef.model_validate(observed["result_ref"])
    question = next(
        row["content"]["research_question"]
        for row in observed["hypothesis_ledger"]["entries"]
        if row["candidate_id"] == candidate_id
    )
    owner = ExploratoryQuestionCaseSelectionOwner(
        store=o2_store, trust=trust, candidate_model_id="simulated-qwen"
    )
    overrides = RuntimeContainerOverrides(exploratory_question_case_selection_owner=owner)
    env = build_runtime_api_env(
        tmp_path / "runtime",
        app_kwargs={"container_overrides": overrides},
    )
    try:
        client = env["client"]
        app = env["app"]
        assert client is not None and app is not None
        service = app.state._control_service
        stop_embedded_control_worker(service)

        selection = {
            "action": "open_candidate_case",
            "result_ref": result_ref.model_dump(mode="json"),
            "candidate_id": candidate_id,
        }
        body = {
            "request": question["display_label"],
            "max_iterations": 1,
            "llm_model": "simulated-qwen",
            "exploratory_question_selection": selection,
        }
        conflict, _ = _post_launch(
            client,
            {**body, "context": {"research_question": "unauthorized replacement"}},
            key=uuid.uuid4().hex,
        )
        assert conflict.status_code == 422, conflict.text
        assert conflict.json()["code"] == "nl_o2_research_question_context_conflict"

        # The exact same fixture principal and candidate fail under a wrong tenant or cell.
        for scope in (
            {
                "tenant_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "cell_id": owner_scope["cell_id"],
            },
            {"tenant_id": owner_scope["tenant_id"], "cell_id": "cell-b"},
        ):
            with pytest.raises(ValueError, match="research_question_case_trust_scope_mismatch"):
                owner.resolve(
                    ExploratoryQuestionSelection.model_validate(selection),
                    recipient_identity=str(owner_scope["recipient"]),
                    **scope,
                )

        launched, body_bytes = _post_launch(client, body, key=uuid.uuid4().hex)
        assert launched.status_code == 200, launched.text
        job_id = str(launched.json()["job_id"])
        job = service._control_store.get_job(job_id)
        assert job is not None
        created_event = service._control_store.get_job_created_event_payload(job_id)
        assert created_event["payload_ref"] == job.payload_ref

        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=job_id,
            )
            == job_id
        )
        completed = service._control_store.get_job(job_id)
        assert completed is not None and completed.state == "completed", getattr(
            completed, "error_message", None
        )
        execution_scope = service._control_store.historical_completed_job_execution_scope(
            job_id=job_id, expected_run_id=str(completed.run_id)
        )
        progress = dict(completed.progress)
        with service._install_execution_scope(execution_scope):
            completed_payload = service._load_control_nl_job_payload(completed)
            from polisyos.runtime.quality.generation_source import (
                N4CandidateProposalLocator,
                N4CandidateProposalRecordV3,
            )

            proposal_locator = N4CandidateProposalLocator.model_validate(
                progress["candidate_proposal_ref"], strict=True
            )
            proposal = N4CandidateProposalRecordV3.model_validate(
                read_core_json_artifact(
                    service._artifact_store, proposal_locator.artifact_ref
                ).value
            )
        assert completed_payload["exploratory_question_selection"] == selection
        receipt = completed_payload["nl_authorization_receipt"]
        assert receipt["permission_snapshot"]["body_sha256"] == (
            "sha256:" + hashlib.sha256(body_bytes).hexdigest()
        )
        assert progress["execution_intent_band"] == "candidate_only"
        assert proposal.job_id == completed.job_id
        assert proposal.run_id == completed.run_id
        assert proposal.design_problem_ref
        assert proposal.problem.nl_provenance.raw_request == question["display_label"]
        assert proposal.problem.nl_provenance.source_context["job_id"] == completed.job_id
        assert compiler_contexts
        compiler_context = compiler_contexts[-1]
        assert compiler_context["research_question"] == question["display_label"]
        opening = compiler_context["candidate_context"]["exploratory_question_case_opening"]
        assert opening["candidate_id"] == candidate_id
        assert opening["admission_state"] == "candidate_unverified"

        quote = opening["natively_recomputed_measurement_value"]["objective"]["request"]
        quote_deadline = datetime.fromisoformat(quote["deadline"])
        assert quote_deadline < datetime.fromisoformat(opening["commission_deadline"])
        expiring, _ = _post_launch(client, body, key=uuid.uuid4().hex)
        assert expiring.status_code == 200, expiring.text
        expiring_job_id = str(expiring.json()["job_id"])
        compiler_calls = len(compiler_contexts)

        class QuoteExpiryClock(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:
                if tz is None:
                    return quote_deadline.replace(tzinfo=None)
                return quote_deadline.astimezone(tz)

        with monkeypatch.context() as expired_clock:
            expired_clock.setattr(exploratory_monitoring, "datetime", QuoteExpiryClock)
            refused, _ = _post_launch(client, body, key=uuid.uuid4().hex)
            assert refused.status_code == 422, refused.text
            assert refused.json()["code"] == "research_question_case_measurement_deadline_elapsed"
            historical = exploratory_monitoring.read_exploratory_monitoring(
                o2_store, result_ref, trust=trust
            )
            assert historical.result_ref == result_ref
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=expiring_job_id,
                )
                == expiring_job_id
            )
        expired = service._control_store.get_job(expiring_job_id)
        assert expired is not None
        assert expired.state == "failed"
        assert "research_question_case_measurement_deadline_elapsed" in (
            str(expired.error_message) + json.dumps(dict(expired.progress), sort_keys=True)
        )
        assert len(compiler_contexts) == compiler_calls

        queued_stop, _ = _post_launch(client, body, key=uuid.uuid4().hex)
        assert queued_stop.status_code == 200, queued_stop.text
        stopped_job_id = str(queued_stop.json()["job_id"])
        assert stopped_job_id != job_id

        stop = o2_fixture.ExploratoryResearchStop(
            stop_id="integration-stop-before-worker",
            commission_ref=plan.commission_ref,
            plan_ref=producer["plan_ref"],
            prior_ref=result_ref,
            reason="source_permission_revoked",
            stopped_at=datetime.now(UTC),
        )
        stop_ref = o2_fixture._sign(
            o2_store,
            o2_fixture.persist_exploratory_task_stop(o2_store, stop),
            producer["keys"]["task-owner"],
            "task-owner",
        )
        stop_request = tmp_path / "o2-stop.json"
        stop_request.write_text(
            o2_fixture.ExploratoryMonitoringRequest.model_validate(
                {"operation": {"kind": "stop", "stop_ref": stop_ref}}
            ).model_dump_json(),
            encoding="utf-8",
        )
        o2_fixture._native_cli(o2_store.root, producer["trust_path"], "--request", stop_request)
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=stopped_job_id,
            )
            == stopped_job_id
        )
        stopped = service._control_store.get_job(stopped_job_id)
        assert stopped is not None and stopped.state == "failed"
        assert "research_question_case_task_stopped" in str(
            getattr(stopped, "error_message", "")
        ) or "research_question_case_task_stopped" in json.dumps(
            dict(stopped.progress), sort_keys=True
        )
    finally:
        close_runtime_api_env(env)
