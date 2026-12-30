"""Ordinary NL jobs preserve source-bound program composition before N4."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.security import tenant_scope
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.http.services.adapters.core_run import (
    load_completed_control_job_core_run_source,
)
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
from tests.integration.runtime.http.test_nl_district_recovery import (
    _LAUNCH,
    _PROJECT_ROOT,
    _ordinary_request,
    _persist_two_district_snapshot,
)

_CASES = (
    {
        "case_id": "all-of",
        "request": (
            "For the fictional north and south districts, apply home repair and cash support "
            "together. Keep the options candidate-only."
        ),
        "proposal": {
            "status": "candidate_relation",
            "relation": "all_of",
            "source_quote": "home repair and cash support together",
            "member_ids": ["home_repair", "cash_support"],
        },
        "review_status": "candidate_relation",
        "relation": "all_of",
        "complete_options": (("home_repair", "cash_support"),),
    },
    {
        "case_id": "one-of",
        "request": (
            "For the fictional north and south districts, choose either home repair or cash "
            "support, but never both. Keep the options candidate-only."
        ),
        "proposal": {
            "status": "candidate_relation",
            "relation": "one_of",
            "source_quote": "either home repair or cash support",
            "member_ids": ["home_repair", "cash_support"],
        },
        "review_status": "candidate_relation",
        "relation": "one_of",
        "complete_options": (("home_repair",), ("cash_support",)),
    },
    {
        "case_id": "one-of-bundles",
        "request": (
            "For the fictional north and south districts, choose either home repair and cash "
            "support or cash support and relocation. Keep the options candidate-only."
        ),
        "proposal": {
            "status": "candidate_relation",
            "relation": "one_of_bundles",
            "source_quote": ("either home repair and cash support or cash support and relocation"),
            "member_ids": ["home_repair", "cash_support", "relocation"],
            "options": [
                {
                    "source_quote": "home repair and cash support",
                    "member_ids": ["home_repair", "cash_support"],
                },
                {
                    "source_quote": "cash support and relocation",
                    "member_ids": ["cash_support", "relocation"],
                },
            ],
        },
        "review_status": "candidate_relation",
        "relation": "one_of_bundles",
        "complete_options": (
            ("home_repair", "cash_support"),
            ("cash_support", "relocation"),
        ),
    },
    {
        "case_id": "partial-group",
        "request": (
            "For the fictional north and south districts, apply home repair and cash support "
            "together. Also consider relocation. Keep the options candidate-only."
        ),
        "proposal": {
            "status": "candidate_relation",
            "relation": "all_of",
            "source_quote": "home repair and cash support together",
            "member_ids": ["home_repair", "cash_support"],
        },
        "review_status": "candidate_relation",
        "relation": "all_of",
        "complete_options": (),
    },
    {
        "case_id": "missing-sidecar",
        "request": (
            "For the fictional north and south districts, compare home repair and cash support. "
            "Keep the options candidate-only."
        ),
        "proposal": None,
        "review_status": "not_established",
        "relation": None,
        "complete_options": (),
    },
    {
        "case_id": "conditional",
        "request": (
            "For the fictional north and south districts, consider home repair and cash support if a household "
            "reports structural damage. Keep the options candidate-only."
        ),
        "proposal": {
            "status": "conditional",
            "source_quote": "home repair and cash support if a household reports structural damage",
            "member_ids": ["home_repair", "cash_support"],
            "limitation": "The condition needs review against the current household record.",
        },
        "review_status": "conditional",
        "relation": None,
        "complete_options": (),
    },
)


def _two_lever_problem_payload(payload: dict[str, object]) -> dict[str, object]:
    """Expose two distinct candidate actions to the served compiler response."""
    payload["candidate_lever_space"] = {
        "allowed_operator_kinds": ["targeted_support"],
        "candidate_levers": [
            {
                "lever_id": "home_repair",
                "operator_kind": "targeted_support",
                "instrument": "home repair support",
                "target_slot": "target_population",
            },
            {
                "lever_id": "cash_support",
                "operator_kind": "targeted_support",
                "instrument": "cash support",
                "target_slot": "target_population",
            },
        ],
    }
    return payload


def _check_dashboard_bindings(
    client: TestClient,
    headers: Mapping[str, str],
    job_id: str,
    run_id: str,
    progress: Mapping[str, object],
    tenant_id: str,
    cell_id: str,
) -> None:
    """The recovery panel requires the same admitted attempt, job and visible Core run."""
    attempt = headers["X-Control-Admission-Attempt-ID"]
    response = client.get(f"/api/v1/control/admission-attempts/{attempt}")
    assert response.status_code == 200, response.text
    evidence = response.json()
    assert evidence["status"] == "admitted"
    assert evidence["effective_execution_profile"] == "dev"
    assert (evidence["job_id"], evidence["run_id"]) == (job_id, run_id)
    response = client.get(f"/api/v1/control/jobs/{job_id}")
    assert response.status_code == 200, response.text
    job = response.json()
    assert (job["job_id"], job["run_id"]) == (job_id, run_id)
    assert job["kind"] == "natural_language_run" and job["state"] == "completed"
    assert job["effective_execution_profile"] == "dev"
    served = job["progress"]
    assert served["run_id"] == run_id
    assert served["core_run_id"] == progress["core_run_id"]
    assert served["stage"] == progress["stage"] and served["state"] == "completed"
    assert served["execution_intent_band"] == "candidate_only"
    assert served["producer_cost_projection_status"] == "reconciled"
    assert isinstance(served["cost_events"], list)
    assert served["candidate_proposal_ref"] is None
    for step in ("n4", "n5", "n8", "n9", "s8", "simulation", "publication"):
        assert served[f"{step}_status"] == "not_run"
    response = client.get(f"/api/v1/runs/{run_id}")
    assert response.status_code == 200, response.text
    run = response.json()["run"]
    assert (run["run_id"], run["control_job_id"]) == (progress["core_run_id"], job_id)
    assert (run["tenant_id"], run["cell_id"]) == (tenant_id, cell_id)


# Each family gets a fresh API and its ordinary launch budget. Keep related
# choices in the same queue to exercise replay and cross-job isolation.
@pytest.mark.parametrize(
    ("cases", "dashboard"),
    [
        pytest.param(
            tuple(c for c in _CASES if c["case_id"] != "one-of-bundles"), False, id="single-group"
        ),
        pytest.param(
            tuple(c for c in _CASES if c["case_id"] == "one-of-bundles"), False, id="bundles"
        ),
        pytest.param(
            tuple(c for c in _CASES if c["case_id"] == "one-of-bundles"), True, id="dashboard"
        ),
    ],
)
def test_ordinary_nl_worker_persists_and_reopens_composition_reviews(
    cases: tuple[dict[str, object], ...],
    dashboard: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The durable worker keeps whole-program relations attached to the exact request."""
    from polisyos.runtime.http.services.control import run_lifecycle
    from polisyos.runtime.quality import program_review_source
    from polisyos.scientist.orchestration.llm import simulated_gateway

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "local-simulated-only")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))

    principal = build_fixture_identity_claims().model_copy(update={"cell_id": "cell-a"})
    monkeypatch.setattr(
        dev_identity_middleware,
        "build_fixture_identity_claims",
        lambda: principal,
    )

    async def forbid_provider_preflight(**kwargs):
        raise AssertionError("A local dev review or choice must never preflight a provider")

    monkeypatch.setattr(run_lifecycle, "run_provider_preflight", forbid_provider_preflight)
    assert cases
    cases_by_request = {str(case["request"]): case for case in cases}
    compiler_requests: list[str] = []
    simulated_stages: list[object] = []
    original_problem_payload = simulated_gateway._design_problem_payload
    original_simulated_payload = simulated_gateway._payload_for_prompt

    def observe_simulated_payload(prompt: str, *, system_prompt: str = "") -> dict[str, object]:
        payload = original_simulated_payload(prompt, system_prompt=system_prompt)
        simulated_stages.append(payload.get("_simulated_response_kind"))
        return payload

    monkeypatch.setattr(simulated_gateway, "_payload_for_prompt", observe_simulated_payload)

    def controlled_problem_payload(
        prompt: str,
        *,
        schema_version: str | None = None,
    ) -> dict[str, object]:
        payload = original_problem_payload(prompt, schema_version=schema_version)
        provenance = payload.get("nl_provenance")
        assert isinstance(provenance, dict)
        raw_request = provenance.get("raw_request")
        assert isinstance(raw_request, str)
        case = cases_by_request[raw_request]
        compiler_requests.append(raw_request)
        _two_lever_problem_payload(payload)
        if case["case_id"] in {"partial-group", "one-of-bundles"}:
            space = payload["candidate_lever_space"]
            assert isinstance(space, dict)
            levers = space["candidate_levers"]
            # The remainder case deliberately interleaves a missing action;
            # complete alternatives keep every lever in declared order.
            index = 1 if case["case_id"] == "partial-group" else len(levers)
            levers.insert(
                index, {**levers[0], "lever_id": "relocation", "instrument": "relocation"}
            )
        proposal = case["proposal"]
        if proposal is not None:
            assert isinstance(proposal, dict)
            source_quote = proposal.get("source_quote")
            assert isinstance(source_quote, str)
            assert raw_request.count(source_quote) == 1
            member_ids = proposal.get("member_ids")
            if member_ids:
                space = payload["candidate_lever_space"]
                assert isinstance(space, dict)
                offered = space["candidate_levers"]
                assert isinstance(offered, list)
                offered_ids = {lever["lever_id"] for lever in offered}
                assert len(member_ids) == len(set(member_ids))
                assert set(member_ids) <= offered_ids
            if case["case_id"] == "one-of-bundles":
                options = proposal["options"]
                assert isinstance(options, list) and len(options) == 2
                parent_quote = str(proposal["source_quote"])
                parent_start = raw_request.index(parent_quote)
                parent_end = parent_start + len(parent_quote)
                for option in options:
                    option_quote = str(option["source_quote"])
                    assert raw_request.count(option_quote) == 1
                    option_start = raw_request.index(option_quote)
                    assert parent_start <= option_start
                    assert option_start + len(option_quote) <= parent_end
            payload["candidate_program_composition"] = proposal
        return payload

    monkeypatch.setattr(simulated_gateway, "_design_problem_payload", controlled_problem_payload)
    env: dict[str, object] | None = None
    catalog = build_isolated_candidate_catalog(tmp_path)
    try:
        app_env = build_runtime_api_env(
            tmp_path,
            app_kwargs={"repo_root": _PROJECT_ROOT, "catalog_source_selection": catalog},
            cell_id=principal.cell_id,
        )
        env = app_env
        service = app_env["app"].state._control_service
        stop_embedded_control_worker(service)
        cas_root = Path(app_env["cas_root"])
        selected_snapshot = _persist_two_district_snapshot(
            root=cas_root,
            tenant_id=principal.tenant_id,
            cell_id=principal.cell_id,
        )
        request_fields = _ordinary_request(selected_snapshot)
        context_fields = {}
        if dashboard:
            profile = service._registry_providers.model_profiles.get("qwen3_235b_gonka")
            assert profile is not None
            context_fields = {"locale_preference": "en", "dynamic_text_policy": "source_text_only"}
            # The composer relies on the effective server profile and sends no profile override.
            request_fields.pop("execution_profile")
            request_fields.update(
                domain_hint=None,
                run_budget_usd=None,
                per_model_budget_usd=None,
                checkpoint_policy="strict",
                expected_outputs=[],
                governance_constraints=[],
                execution_plan={
                    "operator_intent": None,
                    "require_preflight": False,
                    "auto_materialization": False,
                },
                llm_model=profile.model_id,
                llm_models=[profile.model_id],
                llm_profile_ids=[profile.profile_id],
                max_parallel_models=1,
                context=context_fields,
            )
        client = app_env["client"]
        queue = service._control_store
        store = FileSystemCAS(cas_root).for_tenant(principal.tenant_id, principal.cell_id)
        reopen_rows: list[dict[str, object]] = []

        with client:
            for case in cases:
                raw_request = str(case["request"])
                response = client.post(
                    _LAUNCH,
                    headers={"Idempotency-Key": f"d15-program-review-{case['case_id']}"},
                    json={
                        **request_fields,
                        "request": raw_request,
                    },
                )
                assert response.status_code == 200, response.text
                job_id = response.json()["job_id"]
                stage_start = len(simulated_stages)
                assert (
                    dispatch_one_control_job(
                        store=queue,
                        handler=service._process_control_job,
                        expected_job_id=job_id,
                    )
                    == job_id
                )

                job = queue.get_job(job_id)
                assert job is not None and job.state == "completed", (
                    None if job is None else job.error_message,
                    None if job is None else job.progress,
                )
                progress = dict(job.progress)
                if dashboard:
                    _check_dashboard_bindings(
                        client,
                        response.headers,
                        job_id,
                        str(job.run_id),
                        progress,
                        principal.tenant_id,
                        principal.cell_id,
                    )
                if case["proposal"] is None:
                    # Absence permits atom exploration, never an inferred package.
                    assert progress["stage"] == "n4_proposal_only"
                    stages = simulated_stages[stage_start:]
                    assert progress.get("candidate_proposal_ref") is not None, (progress, stages)
                    assert stages.count("drafter_multipass_review") == 2, stages
                    assert stages.count("critic") == 1, stages
                    assert progress["program_review_status"] == "not_established"
                    assert progress["program_review_option_count"] == 0
                    assert progress.get("program_review_ref") is None
                    assert progress.get("capacity_candidate_handoff_ref") is None
                    assert progress["n5_status"] == "not_run"
                    response = client.get(f"/api/v1/control/jobs/{job_id}")
                    assert response.status_code == 200, response.text
                    limited = response.json()["progress"]
                    assert (
                        limited["program_review_limitation_code"]
                        == "program_membership_not_established"
                    )
                    assert limited["program_review_option_count"] == 0
                    continue
                assert progress["stage"] == "program_composition_review"
                assert progress["status"] == "not_established"
                assert progress["n4_status"] == "not_run"
                assert progress.get("capacity_candidate_handoff_ref") is None
                review_ref = ArtifactRef.model_validate(progress["program_review_ref"])
                assert review_ref.kind == "runtime.quality.program_composition_review"
                assert review_ref.manifest_profile_sha256

                status = client.get(f"/api/v1/control/jobs/{job_id}")
                assert status.status_code == 200, status.text
                assert (
                    status.json()["progress"]["program_review_ref"]
                    == progress["program_review_ref"]
                )
                assert status.json()["progress"]["n4_status"] == "not_run"

                terminal = load_completed_control_job_core_run_source(
                    store=store,
                    core_runs_root=cas_root / "runs",
                    job=job,
                    expected_control_run_id=str(job.run_id),
                    tenant_id=principal.tenant_id,
                    cell_id=principal.cell_id,
                )
                assert terminal.manifest.outputs == [review_ref]
                # A choice creates a new candidate planning run with the identical
                # question and inputs. It cannot launch a partial or ambiguous program.
                choice = {
                    "parent_job_id": job_id,
                    "review_ref": progress["program_review_ref"],
                    "member_ids": ["home_repair", "cash_support"],
                }
                if case["case_id"] == "one-of":
                    choice["member_ids"] = ["cash_support"]
                elif case["case_id"] == "one-of-bundles":
                    choice["member_ids"] = ["cash_support", "relocation"]
                selected_options = (tuple(choice["member_ids"]),)
                if case["case_id"] == "one-of-bundles":
                    selected_options = case["complete_options"]

                def submit_choice(key, selected, *, question=raw_request, origin=job_id):
                    return client.post(
                        _LAUNCH,
                        headers={"Idempotency-Key": f"d15-{origin}-{key}"},
                        json={
                            **request_fields,
                            "request": question,
                            "context": {**context_fields, "program_review_choice": selected},
                        },
                    )

                child_id = None
                if not case["complete_options"]:
                    refused = submit_choice("unresolved", choice)
                    assert refused.status_code == 422, refused.text
                    assert "nl_program_choice_not_admitted" in refused.text
                else:
                    if case["case_id"] == "one-of-bundles":
                        invalid_choices = (
                            ("split-first", ["home_repair"]),
                            ("split-shared", ["cash_support"]),
                            ("split-second", ["relocation"]),
                            ("hybrid", ["home_repair", "relocation"]),
                            ("whole-union", ["home_repair", "cash_support", "relocation"]),
                        )
                    else:
                        invalid = (
                            ["home_repair"]
                            if case["case_id"] == "all-of"
                            else ["home_repair", "cash_support"]
                        )
                        invalid_choices = (("split", invalid),)
                    invalid_rows = (
                        *(
                            (name, {**choice, "member_ids": member_ids})
                            for name, member_ids in invalid_choices
                        ),
                        ("foreign", {**choice, "parent_job_id": "not-the-origin"}),
                        ("unknown", {**choice, "member_ids": ["not-a-lever"]}),
                    )
                    for name, modified in invalid_rows:
                        refused = submit_choice(name, modified)
                        assert refused.status_code == 422, refused.text
                        assert "nl_program_choice_not_admitted" in refused.text
                    if dashboard:
                        changed_context = client.post(
                            _LAUNCH,
                            headers={"Idempotency-Key": f"d15-{job_id}-different-locale"},
                            json={
                                **request_fields,
                                "request": raw_request,
                                "context": {
                                    **context_fields,
                                    "locale_preference": "uk",
                                    "program_review_choice": choice,
                                },
                            },
                        )
                        assert changed_context.status_code == 422, changed_context.text
                        assert "nl_program_choice_not_admitted" in changed_context.text
                    changed = submit_choice("question", choice, question=raw_request + " Revised.")
                    assert changed.status_code == 422, changed.text
                    child_id = None
                    selected_children: list[
                        tuple[str, dict[str, object], list[dict[str, object]]]
                    ] = []
                    for option_index, member_ids in enumerate(selected_options):
                        selected_choice = {**choice, "member_ids": list(member_ids)}
                        key = f"selected-option-{option_index}"
                        child = submit_choice(key, selected_choice)
                        assert child.status_code == 200, child.text
                        selected_child_id = child.json()["job_id"]
                        assert selected_child_id != job_id
                        assert (
                            submit_choice(key, selected_choice).json()["job_id"]
                            == selected_child_id
                        )
                        assert (
                            dispatch_one_control_job(
                                store=queue,
                                handler=service._process_control_job,
                                expected_job_id=selected_child_id,
                            )
                            == selected_child_id
                        )
                        child_job = queue.get_job(selected_child_id)
                        assert child_job is not None and child_job.state == "completed", (
                            None if child_job is None else child_job.error_message
                        )
                        assert child_job.run_id != job.run_id
                        child_progress = client.get(
                            f"/api/v1/control/jobs/{selected_child_id}"
                        ).json()["progress"]
                        if dashboard:
                            _check_dashboard_bindings(
                                client,
                                child.headers,
                                selected_child_id,
                                str(child_job.run_id),
                                child_progress,
                                principal.tenant_id,
                                principal.cell_id,
                            )
                        assert child_progress["program_selection_status"] == "selected_for_planning"
                        assert (
                            child_progress["program_selection_authority_purpose"]
                            == "candidate_planning_only"
                        )
                        assert child_progress["program_selection_choice"] == selected_choice
                        assert child_progress["program_selection_relation"] == case["relation"]
                        assert [
                            lever["lever_id"]
                            for lever in child_progress["program_selection_levers"]
                        ] == list(member_ids)
                        assert child_progress["program_selection_ref"]["manifest_profile_sha256"]
                        assert child_progress["producer_cost_projection_status"] == "reconciled"
                        assert child_progress["cost_events"] == []
                        assert all(
                            child_progress[f"{stage}_status"] == "not_run"
                            for stage in (
                                "n4",
                                "n5",
                                "n8",
                                "n9",
                                "s8",
                                "simulation",
                                "publication",
                            )
                        )
                        child_id = selected_child_id
                        selected_children.append(
                            (
                                selected_child_id,
                                selected_choice,
                                child_progress["program_selection_levers"],
                            )
                        )
                    assert queue.get_job(job_id) == job
                    if case["case_id"] == "all-of":
                        # Loss between successful POST and worker lease must not
                        # allow a second child to reuse the first child's decision.
                        queued = submit_choice("lost-before-worker", choice)
                        assert queued.status_code == 200, queued.text
                        queued_id = queued.json()["job_id"]
                        assert queued_id != child_id
                        with tenant_scope(
                            None, tenant_id=principal.tenant_id, cell_id=principal.cell_id
                        ):
                            path = store._paths(review_ref.artifact_id)[0]
                            retained = path.with_name(path.name + ".before-worker")
                            path.rename(retained)
                            try:
                                assert (
                                    dispatch_one_control_job(
                                        store=queue,
                                        handler=service._process_control_job,
                                        expected_job_id=queued_id,
                                    )
                                    == queued_id
                                )
                            finally:
                                retained.rename(path)
                        failed = queue.get_job(queued_id)
                        assert failed is not None and failed.state == "failed"
                        assert "program_selection_ref" not in failed.progress
                        assert "program_selection_levers" not in failed.progress

                with tenant_scope(None, tenant_id=principal.tenant_id, cell_id=principal.cell_id):
                    reviewed = program_review_source.read_program_review_source(
                        store,
                        review_ref,
                        job_id=job_id,
                        run_id=str(job.run_id),
                        core_run_id=terminal.run_id,
                        attempt=job.attempt,
                        tenant_id=principal.tenant_id,
                        cell_id=principal.cell_id,
                        raw_request=raw_request,
                    )
                    assert reviewed.review.authority_purpose == "candidate_review_only"
                    assert len(reviewed.nl_preflight_cost_events) == 1
                    assert reviewed.nl_preflight_cost_events[0].amount == 0
                    assert reviewed.review.status == case["review_status"]
                    assert reviewed.review.relation == case["relation"]
                    assert reviewed.review.complete_options() == case["complete_options"]
                    if case["case_id"] == "one-of-bundles":
                        assert (
                            reviewed.schema_version
                            == "polisyos.runtime.program_composition_review.v2"
                        )
                        assert reviewed.review.proposal is not None
                        assert reviewed.review.proposal.model_dump(mode="json") == case["proposal"]
                    for override in (
                        {"attempt": job.attempt + 1},
                        {"raw_request": raw_request + " Changed after persistence."},
                    ):
                        binding = {
                            "job_id": job_id,
                            "run_id": str(job.run_id),
                            "core_run_id": terminal.run_id,
                            "attempt": job.attempt,
                            "tenant_id": principal.tenant_id,
                            "cell_id": principal.cell_id,
                            "raw_request": raw_request,
                        }
                        with pytest.raises(ValueError):
                            program_review_source.read_program_review_source(
                                store, review_ref, **(binding | override)
                            )
                    projected = status.json()["progress"]
                    assert projected["program_review_status"] == reviewed.review.status
                    assert projected["program_review_authority_purpose"] == "candidate_review_only"
                    assert projected["program_review_options"] == [
                        list(option) for option in reviewed.review.complete_options()
                    ]
                    if case["case_id"] == "one-of-bundles":
                        spans = projected["program_review_option_spans"]
                        assert [raw_request[row["start"] : row["end"]] for row in spans] == [
                            option["source_quote"] for option in case["proposal"]["options"]
                        ]
                    else:
                        assert "program_review_option_spans" not in projected
                    assert projected["program_review_option_count"] == len(
                        reviewed.review.complete_options()
                    )
                    assert projected["producer_cost_projection_status"] == "reconciled"
                    assert {row["event_id"] for row in projected["cost_events"]} == {
                        event.event_id for event in reviewed.nl_preflight_cost_events
                    }
                    if case["case_id"] == "partial-group":
                        assert projected["program_review_group_member_ids"] == [
                            "home_repair",
                            "cash_support",
                        ]
                        assert projected["program_review_unresolved_member_ids"] == ["relocation"]
                        assert projected["program_review_limitation_code"] == (
                            "program_membership_unresolved"
                        )
                        assert projected["n5_status"] == "not_run"
                    if case["case_id"] in {"all-of", "partial-group", "one-of-bundles"}:
                        # The durable job row still exists after losing this test's CAS bytes.
                        body_path = store._paths(review_ref.artifact_id)[0]
                        held = body_path.with_name(body_path.name + ".held")
                        body_path.rename(held)
                        try:
                            stale = client.get(f"/api/v1/control/jobs/{job_id}")
                            assert stale.status_code == 200, stale.text
                            withdrawn = stale.json()["progress"]
                            assert withdrawn["program_review_status"] == "not_established"
                            assert withdrawn["program_review_option_count"] == 0
                            assert "program_review_ref" not in withdrawn
                            assert "program_review_options" not in withdrawn
                            assert "program_review_option_spans" not in withdrawn
                            assert "program_review_group_member_ids" not in withdrawn
                            assert "program_review_unresolved_member_ids" not in withdrawn
                            assert "cost_events" not in withdrawn
                            if child_id is not None:
                                missing = client.get(f"/api/v1/control/jobs/{child_id}")
                                assert missing.status_code == 200
                                cut = missing.json()["progress"]
                                assert cut["program_selection_status"] == "not_established"
                                assert "program_selection_levers" not in cut
                                assert "program_selection_choice" not in cut
                                assert "program_selection_ref" not in cut
                                assert submit_choice("withdrawn", choice).status_code == 422
                        finally:
                            held.rename(body_path)
                        restored = client.get(f"/api/v1/control/jobs/{job_id}")
                        assert (
                            restored.json()["progress"]["program_review_ref"]
                            == projected["program_review_ref"]
                        )

                    if not case["complete_options"]:
                        continue
                    reopen_rows.append(
                        {
                            "case": case,
                            "job_id": job_id,
                            "raw_request": raw_request,
                            "review_ref": progress["program_review_ref"],
                            "options": projected["program_review_options"],
                            "option_spans": projected.get("program_review_option_spans"),
                            "children": selected_children,
                        }
                    )

        assert compiler_requests == [str(case["request"]) for case in cases]
        if reopen_rows:
            assert env is not None
            close_runtime_api_env(env)
            env = None
            reopened_app = create_runtime_api_app(
                cas_root=cas_root,
                core_runs_root=cas_root / "runs",
                repo_root=_PROJECT_ROOT,
                catalog_source_selection=catalog,
                allow_fixture_identity=True,
            )
            reopened_env: dict[str, object] = {"app": reopened_app, "client": None}
            try:
                with TestClient(reopened_app) as reopened_client:
                    reopened_env["client"] = reopened_client
                    reopened_service = reopened_app.state._control_service
                    assert reopened_service._control_store.backend == "sqlite"
                    reopened_store = FileSystemCAS(cas_root).for_tenant(
                        principal.tenant_id, principal.cell_id
                    )
                    jobs_before_reopen_checks = {
                        job_id: reopened_service._control_store.get_job(job_id)
                        for row in reopen_rows
                        for job_id in (
                            str(row["job_id"]),
                            *(child_id for child_id, _choice, _levers in row["children"]),
                        )
                    }
                    compiled_before_reopen_checks = len(compiler_requests)

                    for row in reopen_rows:
                        case = row["case"]
                        assert isinstance(case, dict)
                        parent_job_id = str(row["job_id"])
                        parent = reopened_service._control_store.get_job(parent_job_id)
                        assert parent is not None and parent.state == "completed"
                        served_parent = reopened_client.get(f"/api/v1/control/jobs/{parent_job_id}")
                        assert served_parent.status_code == 200, served_parent.text
                        parent_progress = served_parent.json()["progress"]
                        assert parent_progress["program_review_ref"] == row["review_ref"]
                        assert parent_progress["program_review_status"] == "candidate_relation"
                        assert parent_progress["program_review_relation"] == case["relation"]
                        assert parent_progress["program_review_options"] == row["options"]
                        assert (
                            parent_progress.get("program_review_option_spans")
                            == row["option_spans"]
                        )
                        if row["option_spans"] is not None:
                            proposal = case["proposal"]
                            assert isinstance(proposal, dict)
                            option_proposals = proposal["options"]
                            assert isinstance(option_proposals, list)
                            assert [
                                str(row["raw_request"])[span["start"] : span["end"]]
                                for span in row["option_spans"]
                            ] == [option["source_quote"] for option in option_proposals]
                        assert parent_progress["n4_status"] == "not_run"
                        assert parent_progress["n5_status"] == "not_run"

                        children = row["children"]
                        assert isinstance(children, list) and children
                        for child_id, selected_choice, expected_levers in children:
                            child = reopened_service._control_store.get_job(child_id)
                            assert child is not None and child.state == "completed"
                            served_child = reopened_client.get(f"/api/v1/control/jobs/{child_id}")
                            assert served_child.status_code == 200, served_child.text
                            child_progress = served_child.json()["progress"]
                            assert (
                                child_progress["program_selection_status"]
                                == "selected_for_planning"
                            )
                            assert child_progress["program_selection_choice"] == selected_choice
                            assert child_progress["program_selection_authority_purpose"] == (
                                "candidate_planning_only"
                            )
                            assert child_progress["program_selection_levers"] == expected_levers
                            assert all(
                                child_progress[f"{stage}_status"] == "not_run"
                                for stage in ("n4", "n5", "n8", "n9", "s8", "simulation")
                            )

                        review_ref = ArtifactRef.model_validate(row["review_ref"])
                        body_path = reopened_store._paths(review_ref.artifact_id)[0]
                        held = body_path.with_name(body_path.name + ".reopened-held")
                        body_path.rename(held)
                        try:
                            withdrawn_parent = reopened_client.get(
                                f"/api/v1/control/jobs/{parent_job_id}"
                            )
                            assert withdrawn_parent.status_code == 200
                            withdrawn = withdrawn_parent.json()["progress"]
                            assert withdrawn["program_review_status"] == "not_established"
                            assert "program_review_options" not in withdrawn
                            assert "program_review_option_spans" not in withdrawn
                            for child_id, selected_choice, _expected_levers in children:
                                withdrawn_child = reopened_client.get(
                                    f"/api/v1/control/jobs/{child_id}"
                                )
                                assert withdrawn_child.status_code == 200
                                cut = withdrawn_child.json()["progress"]
                                assert cut["program_selection_status"] == "not_established"
                                assert "program_selection_choice" not in cut
                                assert "program_selection_levers" not in cut
                                refused = reopened_client.post(
                                    _LAUNCH,
                                    headers={
                                        "Idempotency-Key": f"d15-reopened-withdrawn-{child_id}"
                                    },
                                    json={
                                        **request_fields,
                                        "request": row["raw_request"],
                                        "context": {
                                            **context_fields,
                                            "program_review_choice": selected_choice,
                                        },
                                    },
                                )
                                assert refused.status_code == 422, refused.text
                                assert "nl_program_choice_not_admitted" in refused.text
                        finally:
                            held.rename(body_path)

                        restored_parent = reopened_client.get(
                            f"/api/v1/control/jobs/{parent_job_id}"
                        )
                        assert restored_parent.status_code == 200
                        restored_progress = restored_parent.json()["progress"]
                        assert restored_progress["program_review_ref"] == row["review_ref"]
                        assert restored_progress["program_review_options"] == row["options"]
                        assert (
                            restored_progress.get("program_review_option_spans")
                            == row["option_spans"]
                        )
                        for child_id, selected_choice, expected_levers in children:
                            restored_child = reopened_client.get(f"/api/v1/control/jobs/{child_id}")
                            assert restored_child.status_code == 200
                            restored_selection = restored_child.json()["progress"]
                            assert (
                                restored_selection["program_selection_status"]
                                == "selected_for_planning"
                            )
                            assert restored_selection["program_selection_choice"] == selected_choice
                            assert restored_selection["program_selection_levers"] == expected_levers

                    assert len(compiler_requests) == compiled_before_reopen_checks
                    assert {
                        job_id: reopened_service._control_store.get_job(job_id)
                        for row in reopen_rows
                        for job_id in (
                            str(row["job_id"]),
                            *(child_id for child_id, _choice, _levers in row["children"]),
                        )
                    } == jobs_before_reopen_checks
            finally:
                close_runtime_api_env(reopened_env)
        assert compiler_requests == [str(case["request"]) for case in cases]
    finally:
        if env is not None:
            close_runtime_api_env(env)
