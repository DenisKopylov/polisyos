"""Exercise candidate PDC framing through authenticated HTTP and actual N4 transport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from polisyos.core import artifacts
from polisyos.core.security import PolicyOSRole
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.quality.generation_source import (
    GenerationSourceRepository,
    N4CandidateProposalLocator,
    N4CandidateProposalRecordV3,
)
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingReadback,
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
    problem_framing_selection_ref,
)
from polisyos.scientist.orchestration.llm._n4_request import _read_payload
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    SyntheticCandidateProviderProfile,
    _controlled_procurement_recording,
    _current_compiler_problem,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import _RECORDING_ID, REPO_ROOT
from tests._helpers.local_nl_fixture import assert_local_nl_fixture_run, install_local_nl_fixture
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord

_INTAKE = "/api/v1/control/runs/nl/framing"
_LAUNCH = "/api/v1/control/runs/nl"
_RAW_QUESTION = "Як покращити доступ до муніципальної підтримки?"
_RAW_PARAPHRASE = "¿Cómo mejorar el acceso al programa de apoyo municipal?"
_N4_CASES = (
    (
        "speed",
        "Reduce wait for registered applicants",
        "municipal_registered_applicants",
        "Residents with a dated registration in the municipal register.",
        "decision_wait_days",
        "intake_wait_v1",
        "2026-03-31",
        "registration_and_review_timestamps",
    ),
    (
        "coverage",
        "Reach eligible unregistered residents",
        "municipal_all_eligible",
        "Residents meeting the program criteria, including the unregistered.",
        "eligible_reach_share",
        "eligible_coverage_v1",
        "2026-12-31",
        "eligible_population_denominator",
    ),
)


def _submit(
    client: TestClient,
    submission: dict[str, object] | ProblemFramingSubmission,
) -> ProblemFramingReadback:
    payload = (
        submission.model_dump(mode="json")
        if isinstance(submission, ProblemFramingSubmission)
        else submission
    )
    response = client.post(_INTAKE, json=payload)
    assert response.status_code == 200, response.text
    return ProblemFramingReadback.model_validate(response.json())


def _read(client: TestClient, ref: artifacts.ArtifactRef) -> ProblemFramingReadback:
    response = client.get(
        f"{_INTAKE}/{ref.artifact_id}",
        params={"manifest_profile_sha256": ref.manifest_profile_sha256},
    )
    assert response.status_code == 200, response.text
    return ProblemFramingReadback.model_validate(response.json())


def _selection(readback: ProblemFramingReadback, frame_id: str) -> ProblemFramingSelectionRequest:
    return ProblemFramingSelectionRequest.model_validate(
        {
            "revision_ref": readback.revision_ref,
            "frame_id": frame_id,
            "frame_scope_ref": readback.frame_scope_refs[frame_id],
            "assumptions": [
                {
                    "unknown_id": "timing_coverage",
                    "text": "Use the known dates conditional on the missing official register.",
                }
            ],
        }
    )


@pytest.mark.integration
def test_selected_framing_governs_live_n4_and_replays_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Any
) -> None:
    """Observe both candidate scopes and a same-ID cross-jurisdiction refusal."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")

    analyst = build_fixture_identity_claims()
    administrator = analyst.model_copy(
        update={
            "sub": "fixture-municipal-reviewer",
            "roles": frozenset({PolicyOSRole.ADMIN}),
            "jti": "fixture-framing-second-role",
        }
    )
    active_actor = analyst
    monkeypatch.setattr(
        dev_identity_middleware, "build_fixture_identity_claims", lambda: active_actor
    )
    recording = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row.get("design_problem_id") == _RECORDING_ID
    )
    base = _current_compiler_problem(recording)
    frames: list[dict[str, object]] = []
    for frame_id, goal, group, eligibility, metric, version, end, need_id in _N4_CASES:
        direction = "minimize" if frame_id == "speed" else "maximize"
        frames.append(
            {
                "frame_id": frame_id,
                "source_excerpt": _RAW_QUESTION,
                "problem_statement": goal,
                "domain": base.domain,
                "objectives": [
                    {
                        "objective_id": frame_id,
                        "description": goal,
                        "metric_id": metric,
                        "direction": direction,
                    }
                ],
                "target_population": [
                    {"population_id": group, "name": group, "eligibility": eligibility}
                ],
                "jurisdiction_time": {
                    "region": "UA",
                    "valid_time": "2026-01-01",
                    "as_of": "2026-01-01T00:00:00Z",
                    "policy_time": end,
                    "data_time": "2025-12-31",
                    "time_semantics": {
                        "frequency": "M",
                        "start_date": "2026-01-01",
                        "end_date": end,
                    },
                },
                "outcome": {
                    "target_variable": base.outcome_of_interest.target_variable,
                    "metric_id": metric,
                    "estimand": f"Candidate comparison in {group}.",
                    "direction": direction,
                },
                "measurement_version": version,
                "candidate_lever_space": base.candidate_lever_space.model_dump(mode="json"),
                "evidence_needs": [
                    {
                        "need_id": need_id,
                        "question": f"Which source can substantiate {need_id}?",
                        "required_for": metric,
                    }
                ],
                "unknowns": [
                    {
                        "unknown_id": "timing_coverage",
                        "question": "Is the training register complete?",
                        # Conditional candidate planning is meaningful without this register.
                        "hard": False,
                        "next_work": "Reconcile the registry with an independently sampled cohort.",
                    }
                ],
                "evidence_leads": [
                    {"kind": "url", "detail": "https://municipality.example/open-data"},
                    {"kind": "source_family", "detail": "local case registers"},
                    {"kind": "search_no_hits", "detail": "No local result for the withheld group"},
                ],
            }
        )
    initial_payload = {"question": _RAW_QUESTION, "language": "uk", "frames": frames}
    observed: list[dict[str, object]] = []
    completion = SyntheticCandidateProviderProfile.completion
    expected_subject: str | None = None

    def observe_candidate_provider(
        self: SyntheticCandidateProviderProfile,
        request: dict[str, Any],
        *,
        raw_request: bytes,
        compiled_problem_ref: str | None,
    ) -> dict[str, Any]:
        del compiled_problem_ref
        nonlocal expected_subject
        owner = _read_payload(request)
        if owner["stage"] == "draft":
            user = next(
                message["content"] for message in request["messages"] if message["role"] == "user"
            )
            frame_json = user.split("PROBLEM FRAME:\n", 1)[1].split("\n\nPRIOR DRAFTS:", 1)[0]
            observed.append(json.loads(frame_json))
            expected_subject = owner["subject_ref"]
        return completion(
            self, request, raw_request=raw_request, compiled_problem_ref=expected_subject
        )

    monkeypatch.setattr(SyntheticCandidateProviderProfile, "completion", observe_candidate_provider)
    with ControlledCandidateGateway() as gateway:
        for name, value in gateway.environment().items():
            monkeypatch.setenv(name, value)
        env = build_runtime_api_env(
            tmp_path,
            app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
        )
        try:
            client = env["client"]
            service = env["app"].state._control_service
            stop_embedded_control_worker(service)
            profile_id = install_local_nl_fixture(
                service,
                gateway,
                tmp_path,
                model_id=str(recording["model_id"]),
                questions=(_RAW_QUESTION, _RAW_PARAPHRASE),
                preselected_frame=True,
            )
            cas_root = Path(env["cas_root"])

            def launch(
                question: str,
                selection: ProblemFramingSelectionRequest,
                *,
                refusal: str | None = None,
                profile_ids: tuple[str, ...] | None = None,
                model_ids: tuple[str, ...] | None = None,
                request_client: TestClient | None = None,
            ) -> tuple[ControlJobRecord | None, dict[str, Any]]:
                selected_profiles = profile_ids or (profile_id,)
                selected_models = model_ids or (str(recording["model_id"]),)
                active_client = request_client or client
                response = active_client.post(
                    _LAUNCH,
                    headers={"Idempotency-Key": uuid4().hex},
                    json={
                        "request": question,
                        "llm_profile_ids": list(selected_profiles),
                        "llm_model": selected_models[0],
                        **(
                            {"llm_models": list(selected_models)}
                            if len(selected_models) > 1
                            else {}
                        ),
                        "max_iterations": 1,
                        "context": {"policy_problem_framing": selection.model_dump(mode="json")},
                    },
                )
                if refusal is not None:
                    assert response.status_code == 422, response.text
                    assert refusal in response.text and "job_id" not in response.json()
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
                served = active_client.get(f"/api/v1/control/jobs/{job_id}")
                assert served.status_code == 200, served.text
                return service._control_store.get_job(job_id), served.json()

            def run_selected(
                candidate: ProblemFramingReadback,
                selected: ProblemFramingSelectionRequest,
                trace_name: str,
            ) -> tuple[N4CandidateProposalRecordV3, N4CandidateProposalLocator, Path]:
                controlled = _controlled_procurement_recording(
                    recording, outcome_variable=base.outcome_of_interest.target_variable
                )
                profile_root = tmp_path / f"provider-{trace_name}"
                profile = synthetic_controlled_candidate_provider_profile(
                    recording, controlled, problem=base, evidence_root=profile_root
                )
                gateway.set_fixture(controlled, problem=base, provider_profile=profile)
                question = candidate.revision.submission.question
                job, served = launch(question, selected)
                assert job is not None and job.state == "completed", served
                assert_local_nl_fixture_run(
                    tmp_path, str(job.run_id), job.job_id, preselected_frame=True
                )
                progress = served["progress"]
                assert progress["execution_band"] == "candidate"
                assert progress["n9_status"] == "not_run"
                assert progress["candidate_proposal_ref"], progress
                locator = N4CandidateProposalLocator.model_validate(
                    progress["candidate_proposal_ref"]
                )
                proposal = GenerationSourceRepository(
                    artifacts.FileSystemCAS(cas_root)
                ).load_candidate_proposal_for_served_job(
                    locator,
                    job_id=job.job_id,
                    run_id=str(job.run_id),
                    tenant_id=active_actor.tenant_id,
                    cell_id=active_actor.cell_id,
                    raw_request=question,
                )
                assert isinstance(proposal, N4CandidateProposalRecordV3)
                return proposal, locator, profile_root

            initial: list[ProblemFramingReadback] = []
            kept: list[dict[str, object]] = []
            for actor, case in zip((analyst, administrator), _N4_CASES, strict=True):
                active_actor = actor
                candidate = _submit(client, initial_payload)
                initial.append(candidate)
                assert candidate.revision.actor_subject == actor.sub
                assert _read(client, candidate.revision_ref) == candidate
                frame_id, goal, group, _, metric, version, end, need_id = case
                selected = _selection(candidate, frame_id)
                proposal, locator, profile_root = run_selected(candidate, selected, frame_id)
                selected_ref = problem_framing_selection_ref(proposal.problem)
                assert selected_ref is not None
                store = artifacts.FileSystemCAS(cas_root)
                assert (
                    ProblemFramingRepository(store).read_selected_problem(
                        selected_ref,
                        tenant_id=actor.tenant_id,
                        cell_id=actor.cell_id,
                        job_id=proposal.job_id,
                        run_id=proposal.run_id,
                    )
                    == proposal.problem
                )
                assert proposal.problem.nl_provenance.raw_request == _RAW_QUESTION
                assert proposal.problem.objectives[0].metric_id == metric
                assert proposal.problem.stakeholders[0].stakeholder_id == group
                view = proposal.problem.nl_provenance.source_context["policy_problem_framing"]
                assert {lead["status"] for lead in view["evidence_leads"]} == {
                    "candidate_unverified"
                }
                wire = observed[-1]
                assert wire["frame_id"] == frame_id
                assert wire["goals"] == [goal]
                assert wire["actors"] == [group]
                criteria = wire["success_criteria"]
                assert criteria["outcome_of_interest"]["metric_id"] == metric
                scope = criteria["conditional_planning_scope"]
                assert scope["original_question"] == _RAW_QUESTION
                assert scope["original_language"] == "uk"
                assert scope["jurisdiction_time"]["time_semantics"]["end_date"] == end
                assert scope["measurement_version"] == version
                assert scope["evidence_needs"]["needs"][0]["need_id"] == need_id
                assert scope["unknowns"][0]["next_work"].startswith("Reconcile")
                assert wire["assumptions"] == [selected.assumptions[0].text]
                kept.append(
                    {
                        "revision_ref": candidate.revision_ref.model_dump(mode="json"),
                        "selection_ref": selected_ref.model_dump(mode="json"),
                        "proposal_ref": locator.artifact_ref.model_dump(mode="json"),
                        "job_id": proposal.job_id,
                        "run_id": proposal.run_id,
                        "actor_subject": actor.sub,
                        "actor_roles": sorted(role.value for role in actor.roles),
                        "raw_n4_input": wire,
                        "gateway_trace": str(profile_root),
                    }
                )
            assert initial[0].frame_scope_refs == initial[1].frame_scope_refs
            assert initial[0].revision_ref != initial[1].revision_ref
            assert len(observed) == 2
            assert gateway.compiler_request_bodies() == ()

            original = initial[0]
            active_actor = analyst
            paraphrase = original.revision.submission.model_dump(mode="json")
            paraphrase.update(
                question=_RAW_PARAPHRASE,
                language="es",
                previous_revision_ref=original.revision_ref.model_dump(mode="json"),
            )
            for frame in paraphrase["frames"]:
                frame["source_excerpt"] = _RAW_PARAPHRASE
            same = _submit(client, paraphrase)
            assert same.frame_scope_refs == original.frame_scope_refs
            assert same.revision.change == "same_scope"
            assert same.revision.original_language == "uk"
            assert same.revision.original_question == _RAW_QUESTION
            localized, _, _ = run_selected(same, _selection(same, "speed"), "paraphrase")
            localized_scope = observed[-1]["success_criteria"]["conditional_planning_scope"]
            assert localized.problem.nl_provenance.raw_request == _RAW_PARAPHRASE
            assert localized_scope["original_question"] == _RAW_QUESTION
            assert localized_scope["current_language"] == "es"
            assert localized_scope["target_population"][0]["eligibility"] == _N4_CASES[0][3]

            changed = same.revision.submission.model_dump(mode="json")
            changed["previous_revision_ref"] = same.revision_ref.model_dump(mode="json")
            changed["frames"][0]["target_population"][0]["eligibility"] = (
                "Only registered residents over 65 qualify."
            )
            cohort = _submit(client, changed)
            assert cohort.revision.change == "changed_scope"
            assert cohort.revision.revision_number == 3
            assert cohort.frame_scope_refs["speed"] != same.frame_scope_refs["speed"]
            assert cohort.frame_scope_refs["coverage"] == same.frame_scope_refs["coverage"]

            from fastapi.testclient import TestClient

            resumed_client = TestClient(env["app"])
            try:
                # Unmanaged submissions retain immutable revisions. A pointer to
                # the new cohort cannot reuse the earlier approval and scope.
                resumed = _read(resumed_client, same.revision_ref)
                assert resumed == same
                assert resumed.revision_ref == same.revision_ref
                assert resumed.frame_scope_refs == same.frame_scope_refs

                observed_before_stale_resume = len(observed)
                stale_job, stale_refusal = launch(
                    _RAW_PARAPHRASE,
                    _selection(resumed, "speed").model_copy(
                        update={"revision_ref": cohort.revision_ref}
                    ),
                    request_client=resumed_client,
                    refusal="nl_framing_selection_not_current",
                )
                assert stale_job is None, stale_refusal
                assert len(observed) == observed_before_stale_resume
            finally:
                resumed_client.close()

            foreign = same.revision.submission.model_dump(mode="json")
            foreign["previous_revision_ref"] = same.revision_ref.model_dump(mode="json")
            foreign["frames"][0]["jurisdiction_time"]["region"] = "PL"
            substitution = _submit(client, foreign)
            held_selection = _selection(same, "speed").model_copy(
                update={"revision_ref": substitution.revision_ref}
            )
            job, refused = launch(
                _RAW_PARAPHRASE, held_selection, refusal="nl_framing_selection_not_current"
            )
            assert job is None, refused
            assert len(observed) == 3

            revised, _, _ = run_selected(cohort, _selection(cohort, "speed"), "cohort")
            changed_scope = observed[-1]["success_criteria"]["conditional_planning_scope"]
            assert changed_scope["target_population"][0]["eligibility"] == (
                "Only registered residents over 65 qualify."
            )
            assert revised.design_problem_ref != localized.design_problem_ref
            switched, _, _ = run_selected(cohort, _selection(cohort, "coverage"), "switched")
            assert switched.problem.stakeholders[0].stakeholder_id == _N4_CASES[1][2]
            assert len(observed) == 5

            observed_before_multi = len(observed)
            refused_multi, refusal = launch(
                _RAW_QUESTION,
                _selection(original, "speed"),
                refusal="llm_multi_profile_comparison_not_orchestrated",
                profile_ids=(profile_id, "unresolved_second_profile"),
                model_ids=(str(recording["model_id"]), "unresolved-second-model"),
            )
            assert refused_multi is None, refusal
            assert len(observed) == observed_before_multi
            assert gateway.compiler_request_bodies() == ()

            old_problem = ProblemFramingRepository(
                artifacts.FileSystemCAS(cas_root)
            ).read_selected_problem(
                artifacts.ArtifactRef.model_validate(kept[0]["selection_ref"]),
                tenant_id=analyst.tenant_id,
                cell_id=analyst.cell_id,
                job_id=str(kept[0]["job_id"]),
                run_id=str(kept[0]["run_id"]),
            )
            assert old_problem.nl_provenance.raw_request == _RAW_QUESTION
            assert old_problem.to_scientist_problem_frame().assumptions == (
                _selection(original, "speed").assumptions[0].text,
            )
            assert _read(client, original.revision_ref) == original
            record_property(
                "L06.01",
                json.dumps(
                    {
                        "profile": "v32-local-pdc-framing-20261203",
                        "initial": kept,
                        "actual_n4_inputs": observed,
                        "paraphrase_ref": same.revision_ref.model_dump(mode="json"),
                        "changed_cohort_ref": cohort.revision_ref.model_dump(mode="json"),
                        "changed_jurisdiction_ref": substitution.revision_ref.model_dump(
                            mode="json"
                        ),
                        "refusal": refused,
                    },
                    ensure_ascii=False,
                ),
            )
        finally:
            close_runtime_api_env(env)


def test_ambiguous_percentage_target_keeps_both_candidate_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopen a refusal, a language change and a clarified target via the real API."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    env = build_runtime_api_env(tmp_path)
    try:
        client = env["client"]

        def append(action: str, payload: dict[str, Any]) -> ProblemFramingReadback:
            response = client.post(
                f"{_INTAKE}/{action}", headers={"Idempotency-Key": str(uuid4())}, json=payload
            )
            assert response.status_code == 200, response.text
            loaded = ProblemFramingReadback.model_validate(response.json())
            assert _read(client, loaded.revision_ref) == loaded
            return loaded

        request = {
            "case_id": "service_access",
            "language": "en",
            "question": "From a 40% baseline, increase the outcome by 10%.",
        }
        first = append("proposal", request)
        relative = "relative_percent_change"
        denied = append(
            "answer",
            {
                "case_id": request["case_id"],
                "previous_revision_ref": first.revision_ref.model_dump(mode="json"),
                "frame_id": relative,
                "frame_scope_ref": first.frame_scope_refs[relative],
                "unknown_id": "percent_interpretation",
                "action": "decline",
            },
        )
        decline = denied.revision.submission.case_context
        assert decline and decline.answers[-1].answer.action == "decline"
        assert decline.answers[-1].answer.option_id is None
        russian = append(
            "proposal",
            {
                **request,
                "language": "ru",
                "question": "От базового уровня 40% увеличить результат на 10%.",
                "previous_revision_ref": denied.revision_ref.model_dump(mode="json"),
            },
        )
        assert russian.revision.submission.language == "ru"
        for turn in (first, russian):
            submission = turn.revision.submission
            case = submission.case_context
            assert case and case.status == "candidate_unverified" and not case.answers
            assert [t.target_percent for t in case.targets] == [44, 50]
            assert all(f.source_excerpt == submission.question for f in submission.frames)
            assert all(f.outcome.direction == "maximize" for f in submission.frames)
            assert all(f.unknowns[0].hard for f in submission.frames)
            assert len(set(turn.frame_scope_refs.values())) == 2
            assert case.question_sha256 != decline.question_sha256 or turn == first
        explicit = append(
            "proposal",
            {
                **request,
                "question": "From a 40% baseline, increase by 10 percentage points.",
                "previous_revision_ref": russian.revision_ref.model_dump(mode="json"),
            },
        )
        current = explicit.revision.submission.case_context
        assert current and [t.target_percent for t in current.targets] == [50]
        assert current.compiler_input_sha256 != decline.compiler_input_sha256
        assert explicit.revision.revision_number == 4
        assert explicit.revision.original_question == request["question"]
        assert _read(client, denied.revision_ref) == denied
    finally:
        close_runtime_api_env(env)
