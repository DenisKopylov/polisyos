"""Verify three open framing controls through CAS and the actual N4 request."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from polisyos.core import artifacts
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.quality.framing_case import (
    framing_compiler_output_sha256,
    framing_compiler_turn_sha256,
)
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingReadback,
    ProblemFramingSelectionRequest,
)
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient
from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord

_INTAKE = "/api/v1/control/runs/nl/framing"
_ANSWER = f"{_INTAKE}/answer"
_LAUNCH = "/api/v1/control/runs/nl"
_CLEAR_QUESTION = "Reduce the average decision wait for registered applicants."
_AMBIGUOUS_QUESTION = "From a 40% baseline, increase the outcome by 10%."
_AMBIGUOUS_EDIT = "From a 40% baseline, increase the outcome by 11%."
_NO_SUBSIDY_QUESTION = "Улучшить доступ к муниципальной поддержке. Нельзя предоставлять субсидии."
_SUBSIDY_EDIT = "Улучшить доступ к муниципальной поддержке. Разрешено предоставлять субсидии."


def _question_digest(question: str) -> str:
    return "sha256:" + hashlib.sha256(question.encode("utf-8")).hexdigest()


def _read(client: TestClient, ref: artifacts.ArtifactRef) -> ProblemFramingReadback:
    response = client.get(
        f"{_INTAKE}/{ref.artifact_id}",
        params={"manifest_profile_sha256": ref.manifest_profile_sha256},
    )
    assert response.status_code == 200, response.text
    return ProblemFramingReadback.model_validate(response.json())


def _selection(
    readback: ProblemFramingReadback, frame_id: str, *, scope_ref: str | None = None
) -> ProblemFramingSelectionRequest:
    return ProblemFramingSelectionRequest(
        revision_ref=readback.revision_ref,
        frame_id=frame_id,
        frame_scope_ref=scope_ref or readback.frame_scope_refs[frame_id],
    )


def _proposal_payload(
    case_id: str,
    question: str,
    *,
    language: str = "en",
    previous: artifacts.ArtifactRef | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {"case_id": case_id, "language": language, "question": question}
    if previous is not None:
        payload["previous_revision_ref"] = previous.model_dump(mode="json")
    return payload


@pytest.mark.integration
def test_three_open_framing_controls_reach_cas_and_actual_n4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve clear, ambiguous and no-subsidy scope through selection and N4."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "sk-synthetic-no-dispatch-test-key")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_PROVIDER", "openai")

    actor = build_fixture_identity_claims()
    monkeypatch.setattr(dev_identity_middleware, "build_fixture_identity_claims", lambda: actor)
    observed: list[dict[str, object]] = []
    composition_sources: list[dict[str, object]] = []
    external_dispatches = 0
    simulated_costs: list[float] = []
    simulated_generate = SimulatedGatewayLLMClient.generate

    async def refuse_external_dispatch(self: GatewayLLMClient, **kwargs: Any) -> Any:
        del self, kwargs
        nonlocal external_dispatches
        external_dispatches += 1
        raise AssertionError("framing_open_control_external_dispatch_forbidden")

    monkeypatch.setattr(GatewayLLMClient, "generate", refuse_external_dispatch)

    async def observe_simulated_n4(
        self: SimulatedGatewayLLMClient, *args: Any, **kwargs: Any
    ) -> Any:
        messages = kwargs.get("messages")
        prompt = (
            "\n\n".join(
                str(message.get("content") or "")
                for message in messages
                if isinstance(message, dict)
            )
            if isinstance(messages, list)
            else str(kwargs.get("user") or "")
        )
        marker = "PROBLEM FRAME:\n"
        if marker in prompt:
            frame_json, source_body = prompt.split(marker, 1)[1].split(
                "\n\nCOMPOSITION SOURCE:\n", 1
            )
            composition_sources.append(json.loads(source_body.split("\n\nPRIOR DRAFTS:", 1)[0]))
            observed.append(json.loads(frame_json))
        response = await simulated_generate(self, *args, **kwargs)
        simulated_costs.append(response.usage.cost_usd)
        return response

    monkeypatch.setattr(SimulatedGatewayLLMClient, "generate", observe_simulated_n4)
    env = build_runtime_api_env(
        tmp_path,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    try:
        client = env["client"]
        service = env["app"].state._control_service
        stop_embedded_control_worker(service)
        profile_registry = ModelProfileRegistry()
        profile_registry.register(
            ModelProfile(
                profile_id="nl_framing_sim",
                display_name="Synthetic framing profile",
                description="Local simulator only; no gateway dispatch is allowed.",
                provider="openai",
                model_id="policyos-framing-sim-v1",
                base_url="https://api.example.test/v1",
                capabilities=["chat", "tool_calling"],
            )
        )
        providers = service._registry_providers
        service._registry_providers = replace(providers, model_profiles=profile_registry)

        def append(action: str, payload: dict[str, object]) -> ProblemFramingReadback:
            response = client.post(
                f"{_INTAKE}/{action}",
                headers={"Idempotency-Key": uuid4().hex},
                json=payload,
            )
            assert response.status_code == 200, response.text
            readback = ProblemFramingReadback.model_validate(response.json())
            assert _read(client, readback.revision_ref) == readback
            case = readback.revision.submission.case_context
            assert case is not None
            assert case.schema_version == "polisyos.problem_framing.case.v2"
            assert case.compiler_actor_subject == actor.sub
            assert case.compiler_language == readback.revision.submission.language
            assert case.compiler_model == "policyos-framing-local-v1"
            assert case.producer_kind == "local_simulation"
            assert case.billing_status == "unrun"
            assert case.compiler_actor_subject is not None
            assert case.compiler_language is not None
            assert case.compiler_completed_at is not None
            assert case.compiler_output_sha256 is not None
            assert case.compiler_turn_sha256 is not None
            assert case.compiler_output_sha256 == framing_compiler_output_sha256(
                case.compiled_problem
            )
            assert case.compiler_turn_sha256 == framing_compiler_turn_sha256(
                case_id=case.case_id,
                question_sha256=case.question_sha256,
                actor_subject=case.compiler_actor_subject,
                language=case.compiler_language,
                parent_revision_ref=case.compiler_parent_revision_ref,
                completed_at=case.compiler_completed_at,
                model=case.compiler_model,
                input_sha256=case.compiler_input_sha256,
                output_sha256=case.compiler_output_sha256,
                producer_kind=case.producer_kind,
                billing_status=case.billing_status,
            )
            return readback

        def launch(
            question: str,
            selected: ProblemFramingSelectionRequest,
            *,
            refusal: str | None = None,
        ) -> tuple[ControlJobRecord | None, dict[str, Any]]:
            observed_before = len(observed)
            response = client.post(
                _LAUNCH,
                headers={"Idempotency-Key": uuid4().hex},
                json={
                    "request": question,
                    "llm_profile_ids": ["nl_framing_sim"],
                    "llm_model": "policyos-framing-sim-v1",
                    "max_iterations": 1,
                    "context": {"policy_problem_framing": selected.model_dump(mode="json")},
                },
            )
            if refusal is not None:
                assert response.status_code == 422, response.text
                assert refusal in response.text and "job_id" not in response.json()
                assert len(observed) == observed_before
                return None, response.json()
            assert response.status_code == 200, response.text
            job_id = response.json()["job_id"]
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=job_id,
                )
                == job_id
            )
            served = client.get(f"/api/v1/control/jobs/{job_id}")
            assert served.status_code == 200, served.text
            return service._control_store.get_job(job_id), served.json()

        def run_selected(readback: ProblemFramingReadback, frame_id: str) -> dict[str, object]:
            # Treat a follow-up launch as a resumed case: reconstruct the user's
            # choice from the durable revision, not the proposal response object.
            resumed = _read(client, readback.revision_ref)
            assert resumed == readback
            observed_before = len(observed)
            job, served = launch(
                resumed.revision.submission.question, _selection(resumed, frame_id)
            )
            assert job is not None, served
            progress = served["progress"]
            assert progress["execution_band"] == "candidate"
            assert progress["n9_status"] == "not_run"
            assert len(observed) > observed_before, progress
            assert composition_sources[-1] == {
                "source_kind": "caller_supplied_untrusted_request",
                "text": readback.revision.submission.question,
            }
            wire = observed[-1]
            scope = wire["success_criteria"]["conditional_planning_scope"]
            assert scope["current_question"] == readback.revision.submission.question
            assert wire["frame_id"] == frame_id
            frame = next(
                candidate
                for candidate in resumed.revision.submission.frames
                if candidate.frame_id == frame_id
            )
            assert wire["goals"] == [item.description for item in frame.objectives]
            expected_constraints = [item.description for item in frame.constraints]
            case = resumed.revision.submission.case_context
            assert case is not None
            for record in case.answers:
                answer = record.answer
                if (
                    answer.action == "refuse_source"
                    and answer.frame_id == frame_id
                    and answer.frame_scope_ref == readback.frame_scope_refs[frame_id]
                ):
                    assert answer.evidence_need_id is not None
                    expected_constraints.append(
                        f"Do not order, collect, monitor, or request evidence need "
                        f"'{answer.evidence_need_id}' under this case without separate "
                        "authorization. This refusal supplies no observation; the need remains "
                        "unresolved."
                    )
            assert wire["constraints"] == expected_constraints
            return wire

        clear = append("proposal", _proposal_payload("clear-goal", _CLEAR_QUESTION))
        clear_case = clear.revision.submission.case_context
        assert clear_case is not None
        assert clear_case.question_sha256 == _question_digest(_CLEAR_QUESTION)
        assert clear_case.compiled_problem.nl_provenance.raw_request == _CLEAR_QUESTION
        assert clear_case.targets == ()
        assert len(clear.revision.submission.frames) == 1
        assert clear.revision.submission.decision_questions() == ()
        assert observed == []
        clear_wire = run_selected(clear, "current_request")
        assert clear_wire["goals"] == [
            clear.revision.submission.frames[0].objectives[0].description
        ]
        assert (
            clear_wire["success_criteria"]["conditional_planning_scope"]["current_question"]
            == _CLEAR_QUESTION
        )

        ambiguous = append("proposal", _proposal_payload("ambiguous-percent", _AMBIGUOUS_QUESTION))
        ambiguous_case = ambiguous.revision.submission.case_context
        assert ambiguous_case is not None
        assert ambiguous_case.question_sha256 == _question_digest(_AMBIGUOUS_QUESTION)
        assert [int(target.target_percent) for target in ambiguous_case.targets] == [44, 50]
        assert len(ambiguous.revision.submission.frames) == 2
        relative_frame = next(
            frame
            for frame in ambiguous.revision.submission.frames
            if frame.frame_id == "relative_percent_change"
        )
        assert any(
            unknown.unknown_id == "percent_interpretation" for unknown in relative_frame.unknowns
        )
        _, unanswered = launch(
            _AMBIGUOUS_QUESTION,
            _selection(ambiguous, relative_frame.frame_id),
            refusal="nl_framing_selection_not_current",
        )
        assert "job_id" not in unanswered
        answered = append(
            "answer",
            {
                "case_id": "ambiguous-percent",
                "previous_revision_ref": ambiguous.revision_ref.model_dump(mode="json"),
                "frame_id": relative_frame.frame_id,
                "frame_scope_ref": ambiguous.frame_scope_refs[relative_frame.frame_id],
                "unknown_id": "percent_interpretation",
                "action": "select",
                "option_id": "relative_percent_change",
            },
        )
        answered_case = answered.revision.submission.case_context
        assert answered_case is not None
        assert answered_case.compiler_input_sha256 == ambiguous_case.compiler_input_sha256
        assert answered_case.compiled_problem == ambiguous_case.compiled_problem
        assert answered_case.answers[-1].answer.option_id == "relative_percent_change"
        ambiguous_wire = run_selected(answered, "relative_percent_change")
        assert "44%" in ambiguous_wire["goals"][0]
        assert "50%" not in ambiguous_wire["goals"][0]
        assert (
            ambiguous_wire["success_criteria"]["conditional_planning_scope"]["current_question"]
            == _AMBIGUOUS_QUESTION
        )

        points_frame = next(
            frame
            for frame in ambiguous.revision.submission.frames
            if frame.frame_id == "percentage_point_change"
        )
        points_answered = append(
            "answer",
            {
                "case_id": "ambiguous-percent",
                "previous_revision_ref": answered.revision_ref.model_dump(mode="json"),
                "frame_id": points_frame.frame_id,
                "frame_scope_ref": ambiguous.frame_scope_refs[points_frame.frame_id],
                "unknown_id": "percent_interpretation",
                "action": "select",
                "option_id": "percentage_point_change",
            },
        )
        points_case = points_answered.revision.submission.case_context
        assert points_case is not None
        assert points_case.compiler_input_sha256 == ambiguous_case.compiler_input_sha256
        assert points_case.answers[-1].answer.option_id == "percentage_point_change"
        points_wire = run_selected(points_answered, points_frame.frame_id)
        assert points_wire["goals"][0] == "40% → 50%"
        assert (
            points_wire["success_criteria"]["conditional_planning_scope"]["current_question"]
            == _AMBIGUOUS_QUESTION
        )

        changed_ambiguous = append(
            "proposal",
            _proposal_payload(
                "ambiguous-percent", _AMBIGUOUS_EDIT, previous=points_answered.revision_ref
            ),
        )
        assert changed_ambiguous.revision.submission.case_context is not None
        assert (
            changed_ambiguous.frame_scope_refs[relative_frame.frame_id]
            != (answered.frame_scope_refs[relative_frame.frame_id])
        )
        stale_answer = client.post(
            _ANSWER,
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "case_id": "ambiguous-percent",
                "previous_revision_ref": changed_ambiguous.revision_ref.model_dump(mode="json"),
                "frame_id": points_frame.frame_id,
                "frame_scope_ref": points_answered.frame_scope_refs[points_frame.frame_id],
                "unknown_id": "percent_interpretation",
                "action": "select",
                "option_id": "relative_percent_change",
            },
        )
        assert stale_answer.status_code == 422, stale_answer.text
        assert "framing_answer_scope_mismatch" in stale_answer.text
        _, stale_selection = launch(
            _AMBIGUOUS_QUESTION,
            _selection(points_answered, points_frame.frame_id),
            refusal="nl_framing_selection_not_current",
        )
        assert "job_id" not in stale_selection

        no_subsidy = append(
            "proposal",
            _proposal_payload("no-subsidies", _NO_SUBSIDY_QUESTION, language="ru"),
        )
        no_subsidy_case = no_subsidy.revision.submission.case_context
        assert no_subsidy_case is not None
        assert no_subsidy_case.question_sha256 == _question_digest(_NO_SUBSIDY_QUESTION)
        no_subsidy_frame = no_subsidy.revision.submission.frames[0]
        assert [row.description for row in no_subsidy_frame.constraints] == [
            "Нельзя предоставлять субсидии."
        ]
        assert no_subsidy_frame.constraints[0].source_text == "Нельзя предоставлять субсидии."
        evidence_need = no_subsidy_frame.evidence_needs[0]
        assert evidence_need.status == "required" and evidence_need.artifact_ref is None
        evidence_unknown = next(
            item for item in no_subsidy_frame.unknowns if item.unknown_id == "outcome_evidence"
        )
        assert evidence_unknown.resolution_kind == "external_fact"
        assert evidence_unknown.evidence_need_id == evidence_need.need_id
        assert evidence_unknown.hard is False
        assert "independent source" in evidence_unknown.next_work
        no_subsidy_wire = run_selected(no_subsidy, "current_request")
        assert no_subsidy_wire["constraints"] == ["Нельзя предоставлять субсидии."]
        no_subsidy_scope = no_subsidy_wire["success_criteria"]["conditional_planning_scope"]
        assert no_subsidy_scope["current_question"] == _NO_SUBSIDY_QUESTION
        assert no_subsidy_scope["evidence_needs"]["needs"][0]["artifact_ref"] is None
        assert any(
            item["unknown_id"] == "outcome_evidence" and item["hard"] is False
            for item in no_subsidy_scope["unknowns"]
        )

        wrong_need = client.post(
            _ANSWER,
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "case_id": "no-subsidies",
                "previous_revision_ref": no_subsidy.revision_ref.model_dump(mode="json"),
                "frame_id": no_subsidy_frame.frame_id,
                "frame_scope_ref": no_subsidy.frame_scope_refs[no_subsidy_frame.frame_id],
                "unknown_id": "outcome_evidence",
                "action": "refuse_source",
                "evidence_need_id": "different_need",
            },
        )
        assert wrong_need.status_code == 422, wrong_need.text
        assert "framing_source_refusal_need_not_open" in wrong_need.text
        assert _read(client, no_subsidy.revision_ref) == no_subsidy

        refused_source = append(
            "answer",
            {
                "case_id": "no-subsidies",
                "previous_revision_ref": no_subsidy.revision_ref.model_dump(mode="json"),
                "frame_id": no_subsidy_frame.frame_id,
                "frame_scope_ref": no_subsidy.frame_scope_refs[no_subsidy_frame.frame_id],
                "unknown_id": "outcome_evidence",
                "action": "refuse_source",
                "evidence_need_id": evidence_need.need_id,
            },
        )
        refused_case = refused_source.revision.submission.case_context
        assert refused_case is not None and len(refused_case.answers) == 1
        refusal_record = refused_case.answers[0]
        assert refusal_record.actor_subject == actor.sub
        assert refusal_record.answer.action == "refuse_source"
        assert refusal_record.answer.case_id == "no-subsidies"
        assert refusal_record.answer.frame_id == no_subsidy_frame.frame_id
        assert (
            refusal_record.answer.frame_scope_ref
            == no_subsidy.frame_scope_refs[no_subsidy_frame.frame_id]
        )
        assert refusal_record.answer.unknown_id == "outcome_evidence"
        assert refusal_record.answer.evidence_need_id == evidence_need.need_id
        refused_frame = refused_source.revision.submission.frames[0]
        assert refused_frame.unknowns == no_subsidy_frame.unknowns
        assert refused_frame.evidence_needs == no_subsidy_frame.evidence_needs
        assert refused_frame.constraints == no_subsidy_frame.constraints
        assert refused_frame.evidence_needs[0].status == "required"
        assert refused_frame.evidence_needs[0].artifact_ref is None

        refused_wire = run_selected(refused_source, "current_request")
        refusal_constraints = refused_wire["constraints"]
        assert any(
            "Do not order, collect, monitor, or request evidence need" in item
            and evidence_need.need_id in item
            and "no observation" in item
            and "unresolved" in item
            for item in refusal_constraints
        )
        refused_scope = refused_wire["success_criteria"]["conditional_planning_scope"]
        assert refused_scope["evidence_needs"]["needs"][0]["status"] == "required"
        assert refused_scope["evidence_needs"]["needs"][0]["artifact_ref"] is None
        assert any(
            item["unknown_id"] == "outcome_evidence"
            and item["resolution_kind"] == "external_fact"
            and item["evidence_need_id"] == evidence_need.need_id
            for item in refused_scope["unknowns"]
        )

        subsidy_edit = append(
            "proposal",
            _proposal_payload(
                "no-subsidies",
                _SUBSIDY_EDIT,
                language="ru",
                previous=refused_source.revision_ref,
            ),
        )
        assert subsidy_edit.revision.submission.frames[0].constraints == ()
        assert (
            subsidy_edit.frame_scope_refs["current_request"]
            != (no_subsidy.frame_scope_refs["current_request"])
        )
        changed_scope_selection = _selection(
            subsidy_edit,
            "current_request",
            scope_ref=no_subsidy.frame_scope_refs["current_request"],
        )
        _, changed_scope_refusal = launch(
            _SUBSIDY_EDIT,
            changed_scope_selection,
            refusal="nl_framing_selection_not_current",
        )
        assert "job_id" not in changed_scope_refusal
        _, old_selection_refusal = launch(
            _NO_SUBSIDY_QUESTION,
            _selection(no_subsidy, "current_request"),
            refusal="nl_framing_selection_not_current",
        )
        assert "job_id" not in old_selection_refusal

        constrained_goal = (
            "400 of 1,000 applications were completed on time. "
            "From a 40% baseline, increase the outcome by 10%. Do not hire new staff."
        )
        constrained = append(
            "proposal", _proposal_payload("goal-with-constraint", constrained_goal)
        )
        constrained_case = constrained.revision.submission.case_context
        assert constrained_case is not None
        assert [int(target.target_percent) for target in constrained_case.targets] == [44, 50]
        assert {frame.frame_id for frame in constrained.revision.submission.frames} == {
            "relative_percent_change",
            "percentage_point_change",
        }
        for frame in constrained.revision.submission.frames:
            assert frame.source_excerpt == constrained_goal
            assert [row.description for row in frame.constraints] == ["Do not hire new staff."]

        relative_constraint_frame = next(
            frame
            for frame in constrained.revision.submission.frames
            if frame.frame_id == "relative_percent_change"
        )
        selected_constraint = append(
            "answer",
            {
                "case_id": "goal-with-constraint",
                "previous_revision_ref": constrained.revision_ref.model_dump(mode="json"),
                "frame_id": relative_constraint_frame.frame_id,
                "frame_scope_ref": constrained.frame_scope_refs[relative_constraint_frame.frame_id],
                "unknown_id": "percent_interpretation",
                "action": "select",
                "option_id": "relative_percent_change",
            },
        )
        selected_constraint_wire = run_selected(selected_constraint, "relative_percent_change")
        assert "44%" in selected_constraint_wire["goals"][0]
        assert selected_constraint_wire["constraints"] == ["Do not hire new staff."]

        same_goal_without_constraint = (
            "400 of 1,000 applications were completed on time. "
            "From a 40% baseline, increase the outcome by 10%."
        )
        constraint_removed = append(
            "proposal",
            _proposal_payload(
                "goal-with-constraint",
                same_goal_without_constraint,
                previous=selected_constraint.revision_ref,
            ),
        )
        assert constraint_removed.revision.submission.case_context is not None
        assert constraint_removed.revision.submission.case_context.question_sha256 == (
            _question_digest(same_goal_without_constraint)
        )
        assert [
            int(target.target_percent)
            for target in constraint_removed.revision.submission.case_context.targets
        ] == [
            44,
            50,
        ]
        assert all(not frame.constraints for frame in constraint_removed.revision.submission.frames)
        assert (
            constraint_removed.frame_scope_refs["relative_percent_change"]
            != constrained.frame_scope_refs["relative_percent_change"]
        )
        stale_constraint_selection = _selection(
            selected_constraint, "relative_percent_change"
        ).model_copy(update={"revision_ref": constraint_removed.revision_ref})
        _, stale_constraint_refusal = launch(
            same_goal_without_constraint,
            stale_constraint_selection,
            refusal="nl_framing_selection_not_current",
        )
        assert "job_id" not in stale_constraint_refusal

        assert len(observed) == 6
        assert external_dispatches == 0
        assert simulated_costs and all(cost == 0.0 for cost in simulated_costs)
    finally:
        close_runtime_api_env(env)
