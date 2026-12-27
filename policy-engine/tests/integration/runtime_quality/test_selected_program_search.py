"""Carry each source-bound whole-program option through native portfolio search."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.core.security import tenant_scope
from polisyos.ir.governance import ProblemFrame
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanismRegistryRead,
    CandidateMechanismRegistryRequest,
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRead,
    DesignSearchRequest,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.framing_case import FramingCaseContext, candidate_targets
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingReadback,
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
    problem_framing_selection_ref,
)
from polisyos.runtime.quality.program_composition import (
    PROGRAM_COMPOSITION_HINT,
    CandidateProgramAlternatives,
    CandidateProgramOption,
)
from polisyos.runtime.quality.program_review_source import (
    ProgramReviewChoice,
    read_program_review_source,
    write_program_review_source,
    write_program_selection_source,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import FiniteProgramAxis, FiniteProgramBudget
from tests._helpers.candidate_mechanism_registry import (
    CandidateMechanismCase,
    build_candidate_mechanism_case,
    district_funding_action,
    district_funding_policy,
)
from tests._helpers.design_search_portfolio import (
    ACCESS,
    BURDEN,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
)

_QUESTION = (
    "How can the district reach more eligible residents at the counter using either an income "
    "tax on resident income and the public balance or a subsidy for resident income and the "
    "public balance?"
)
_OUTER_QUOTE = (
    "either an income tax on resident income and the public balance or a subsidy for resident "
    "income and the public balance"
)
_OPTION_QUOTES = (
    "an income tax on resident income and the public balance",
    "a subsidy for resident income and the public balance",
)
_OPTIONS = (
    ("income_tax_0", "income_tax_1"),
    ("tax_subsidy_0", "tax_subsidy_1"),
)


def _selected_program_case(
    root: Path, store: FileSystemCAS
) -> tuple[CandidateMechanismCase, ProblemFramingSubmission]:
    """Provide a local compiler fixture shaped to the synthetic world and measurement."""
    case = build_candidate_mechanism_case(
        root,
        store=store,
        incomes=(8.0, 16.0),
        additional_objectives=(
            {
                "objective_id": "burden",
                "description": "Prefer fewer upper-bracket crossings in the protected group.",
                "metric_id": BURDEN,
                "direction": "minimize",
            },
        ),
        operator_kinds=("income_tax", "tax_subsidy"),
    )
    repository = ProblemFramingRepository(case.store)
    framing_context = case.problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    original_revision_ref = ArtifactRef.model_validate(framing_context["revision_ref"])
    original_revision = repository.read(
        original_revision_ref,
        tenant_id=case.request.tenant_id,
        cell_id=case.request.cell_id,
    ).revision

    proposal = CandidateProgramAlternatives(
        status="candidate_relation",
        relation="one_of_bundles",
        source_quote=_OUTER_QUOTE,
        member_ids=tuple(member for option in _OPTIONS for member in option),
        options=tuple(
            CandidateProgramOption(source_quote=quote, member_ids=members)
            for quote, members in zip(_OPTION_QUOTES, _OPTIONS, strict=True)
        ),
    )
    compiled_problem = case.problem.model_copy(
        update={
            "nl_provenance": case.problem.nl_provenance.model_copy(
                update={"raw_request": _QUESTION}
            ),
            "runtime_hints": {PROGRAM_COMPOSITION_HINT: proposal.model_dump(mode="json")},
        }
    )
    case_context = FramingCaseContext(
        case_id="selected_one_of_bundles_case",
        question_sha256="sha256:" + hashlib.sha256(_QUESTION.encode()).hexdigest(),
        compiler_input_sha256="sha256:"
        + hashlib.sha256(b"selected-one-of-bundles-compiler-input").hexdigest(),
        compiler_model="local-test-compiler",
        producer_kind="local_simulation",
        compiled_problem=compiled_problem,
        targets=candidate_targets(_QUESTION),
    )
    return case, ProblemFramingSubmission(
        question=_QUESTION,
        language=original_revision.submission.language,
        frames=tuple(
            frame.model_copy(update={"source_excerpt": _QUESTION})
            for frame in original_revision.submission.frames
        ),
        case_context=case_context,
    )


def _served_programs(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CandidateMechanismCase, str, tuple[ArtifactRef, ArtifactRef]]:
    """Use actual admission, worker and job reads for the parent and both choices."""
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import framing_proposals
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
    from tests.integration.runtime.http.test_nl_district_recovery import (
        _LAUNCH,
        _ordinary_request,
        _persist_two_district_snapshot,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(root / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "local-simulated-only")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(root / "cache"))
    principal = build_fixture_identity_claims()
    env = build_runtime_api_env(
        root, app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(root)}
    )
    try:
        service = env["app"].state._control_service
        stop_embedded_control_worker(service)
        client = env["client"]
        original, fixture = _selected_program_case(root, FileSystemCAS(Path(env["cas_root"])))
        assert fixture.case_context is not None
        case_id = fixture.case_context.case_id

        async def local_proposal(
            request: framing_proposals.FramingProposalRequest,
            *,
            actor_subject: str,
            **kwargs: object,
        ) -> ProblemFramingSubmission:
            assert (request.question, request.case_id, actor_subject) == (
                _QUESTION,
                case_id,
                principal.sub,
            )
            assert kwargs.get("live_profile") is None
            return fixture

        # Fix only the compiler output. Admission, current revision, worker and
        # every program source below are produced and reopened by Runtime.
        monkeypatch.setattr(framing_proposals, "_compile_proposal", local_proposal)
        submitted_frame = client.post(
            f"{_LAUNCH}/framing/proposal",
            headers={"Idempotency-Key": "selected-frame"},
            json={"question": _QUESTION, "language": "en", "case_id": case_id},
        )
        assert submitted_frame.status_code == 200, submitted_frame.text
        revision = ProblemFramingReadback.model_validate(submitted_frame.json())
        pointer = ProblemFramingSelectionRequest(
            revision_ref=revision.revision_ref,
            frame_id=original.problem.design_problem_id,
            frame_scope_ref=revision.frame_scope_refs[original.problem.design_problem_id],
        )
        tenant, cell = original.request.tenant_id, original.request.cell_id
        assert (tenant, cell) == (principal.tenant_id, principal.cell_id)
        snapshot = _persist_two_district_snapshot(
            root=original.store.root, tenant_id=tenant, cell_id=cell
        )
        body = {**_ordinary_request(snapshot), "request": _QUESTION}
        framing = {FRAMING_CONTEXT_KEY: pointer.model_dump(mode="json")}

        def execute(key: str, context: dict[str, object]) -> dict[str, Any]:
            submitted = client.post(
                _LAUNCH, headers={"Idempotency-Key": key}, json={**body, "context": context}
            )
            assert submitted.status_code == 200, submitted.text
            job_id = submitted.json()["job_id"]
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=job_id,
                )
                == job_id
            )
            read = client.get(f"/api/v1/control/jobs/{job_id}")
            assert read.status_code == 200, read.text
            job = read.json()
            assert job["job_id"] == job_id and job["state"] == "completed", job
            assert all(
                job["progress"][f"{step}_status"] == "not_run"
                for step in ("n4", "n5", "simulation", "publication")
            )
            return job

        parent = execute("selected-program-parent", framing)
        progress = parent["progress"]
        assert progress["program_review_options"] == [list(option) for option in _OPTIONS]
        review_ref = ArtifactRef.model_validate(progress["program_review_ref"])
        source = read_program_review_source(
            original.store.for_tenant(tenant, cell),
            review_ref,
            job_id=parent["job_id"],
            run_id=parent["run_id"],
            core_run_id=progress["core_run_id"],
            attempt=progress["core_run_attempt"],
            tenant_id=tenant,
            cell_id=cell,
            raw_request=_QUESTION,
        )
        selected = source.problem
        selected_ref = problem_framing_selection_ref(selected)
        assert selected_ref is not None
        case = replace(
            original,
            request=original.request.model_copy(
                update={
                    "selection_ref": selected_ref,
                    "job_id": source.job_id,
                    "run_id": source.run_id,
                }
            ),
            problem=selected,
            frame=ProblemFrame.model_validate(selected.to_ir_problem_frame()),
        )
        choices: list[ArtifactRef] = []
        for index, members in enumerate(_OPTIONS):
            choice = ProgramReviewChoice(
                parent_job_id=source.job_id, review_ref=review_ref, member_ids=members
            )
            child = execute(
                f"selected-program-child-{index}",
                {**framing, "program_review_choice": choice.model_dump(mode="json")},
            )
            observed = child["progress"]
            assert observed["program_selection_status"] == "selected_for_planning"
            assert observed["program_selection_choice"] == choice.model_dump(mode="json")
            assert observed["cost_events"] == []
            choices.append(ArtifactRef.model_validate(observed["program_selection_ref"]))
        return case, principal.sub, (choices[0], choices[1])
    finally:
        close_runtime_api_env(env)


def _program_selections(
    case: CandidateMechanismCase,
    actor_subject: str,
    *,
    review_core: str = "core-selected-one-of-bundles-review",
    reuse_job: bool = False,
) -> tuple[ArtifactRef, ArtifactRef]:
    """Persist both complete choices against the same reopened review source."""
    with tenant_scope(None, tenant_id=case.request.tenant_id, cell_id=case.request.cell_id):
        review_ref = write_program_review_source(
            case.store,
            problem=case.problem,
            job_id=case.request.job_id,
            run_id=case.request.run_id,
            core_run_id=review_core,
            attempt=1,
            tenant_id=case.request.tenant_id,
            cell_id=case.request.cell_id,
            raw_request=_QUESTION,
        )
        parent = read_program_review_source(
            case.store,
            review_ref,
            job_id=case.request.job_id,
            run_id=case.request.run_id,
            core_run_id=review_core,
            attempt=1,
            tenant_id=case.request.tenant_id,
            cell_id=case.request.cell_id,
            raw_request=_QUESTION,
        )
        refs = tuple(
            write_program_selection_source(
                case.store,
                choice=ProgramReviewChoice(
                    parent_job_id=parent.job_id,
                    review_ref=review_ref,
                    member_ids=members,
                ),
                parent=parent,
                actor_subject=actor_subject,
                job_id=f"job-one-of-bundles-choice-{1 if reuse_job else index}",
                run_id=f"run-one-of-bundles-choice-{index}",
                core_run_id=f"core-one-of-bundles-choice-{index}",
                attempt=1,
                tenant_id=case.request.tenant_id,
                cell_id=case.request.cell_id,
                raw_request=_QUESTION,
            )
            for index, members in enumerate(_OPTIONS, start=1)
        )
    return refs[0], refs[1]


def _selected_action(identifier: str, lever_id: str, slot: str, priority: int):
    """Attach one declared lever identity to its ordinary typed intervention."""
    action = district_funding_action(
        identifier,
        operator="income_tax" if lever_id.startswith("income_tax") else "tax_subsidy",
        slot=slot,
        rate=".20",
        priority=priority,
    )
    return action.model_copy(
        update={
            "params": {
                **action.params,
                "candidate_lever_id": lever_id,
            }
        }
    )


def _submit(
    root: Path,
    case: CandidateMechanismCase,
    request: CandidateMechanismRegistryRequest | DesignSearchRequest,
) -> str:
    """Submit a normal request in a new process over just the selected local store."""
    command = (
        "generate-policy-candidates"
        if isinstance(request, CandidateMechanismRegistryRequest)
        else "search-policy-designs"
    )
    trust = root / "selected-trust.json"
    payload = root / f"{command}.json"
    trust.write_text(case.trust.model_dump_json(), encoding="utf-8")
    payload.write_text(request.model_dump_json(), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            command,
            "--cas-root",
            str(case.store.root),
            "--trust",
            str(trust),
            "--request",
            str(payload),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.integration
def test_both_one_of_bundle_choices_reach_native_program_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run both authored alternatives through registry, compilation, and native search."""
    with monkeypatch.context() as local:
        case, actor_subject, selection_refs = _served_programs(tmp_path, local)
    baseline = read_temporal_policy_baseline(
        case.store, case.request.baseline_ref, trust=case.trust
    )
    world_ref = baseline.request.world_ref
    world = load_world_model_record(case.store, world_ref)
    views = world_model_artifact_views(world)
    model = ModelSpec.model_validate(load_core_json_artifact(case.store, views.model_spec_ref))
    definitions = {
        metric: _measurement(case.store, metric, baseline.measurement_version)
        for metric in (ACCESS, BURDEN, FLOOR)
    }
    decision_ref = _decision(case, definitions, scenario_worlds=(world_ref,))
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = tuple(
        DesignSearchMetric(
            metric_id=metric,
            definition_ref=definitions[metric],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=positions,
            threshold=threshold,
        )
        for metric, positions, threshold in (
            (ACCESS, (), 10.8),
            (BURDEN, (0,), 10.8),
            (FLOOR, (0,), 9.6),
        )
    )
    selected_programs = (
        (
            _OPTIONS[0],
            selection_refs[0],
            (
                ("resident_income_tax", "income_tax_0", "agents.income"),
                ("public_balance_tax", "income_tax_1", "government.balance"),
            ),
        ),
        (
            _OPTIONS[1],
            selection_refs[1],
            (
                ("resident_income_subsidy", "tax_subsidy_0", "agents.income"),
                ("public_balance_subsidy", "tax_subsidy_1", "government.balance"),
            ),
        ),
    )

    searches = []
    options = []
    for members, selection_ref, actions in selected_programs:
        policy = district_funding_policy(
            f"selected_{members[0]}",
            *(
                _selected_action(intervention_id, lever_id, slot, priority)
                for priority, (intervention_id, lever_id, slot) in enumerate(actions)
            ),
        )
        grammar_ref = case.persist_grammar(policy)
        options.append((policy.policy_id, selection_ref, actions, grammar_ref))
    for selected_id, selection_ref, actions, grammar_ref in options:
        registry_ref = asyncio.run(
            execute_candidate_mechanism_registry(
                case.store,
                case.request.model_copy(
                    update={
                        "program_selection_ref": selection_ref,
                        "grammar_refs": tuple(row[3] for row in options),
                    }
                ),
                trust=case.trust,
            )
        )
        registry = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
        assert registry.request.program_selection_ref == selection_ref
        assert {row.policy_id: row.reason_code for row in registry.excluded} == {
            name: "candidate_program_selection_membership_mismatch"
            for name, *_ in options
            if name != selected_id
        }
        assert len(registry.candidates) == 1
        candidate = registry.candidates[0]
        expected_mapping = {
            lever_id: intervention_id for intervention_id, lever_id, _slot in actions
        }
        assert candidate.selected_lever_interventions == expected_mapping
        assert candidate.source_ref == grammar_ref
        assert candidate.origin == "grammar"
        assert candidate.derivation == "authored"
        assert tuple(action.target_slot for action in candidate.actions) == tuple(
            slot for _intervention_id, _lever_id, slot in actions
        )

        compile_ref = _compile_program(case, candidate.policy, views, model)
        search_request = DesignSearchRequest(
            registry_ref=registry_ref,
            world_ref=world_ref,
            decision_ref=decision_ref,
            model_worlds={"controlled": world_ref},
            axes=(
                FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),
                FiniteProgramAxis(metric_id=BURDEN, unit="ratio", direction="minimize"),
            ),
            metrics=metrics,
            programs=(
                DesignSearchProgram(
                    candidate_id=candidate.candidate_id,
                    compile_reports={"controlled": compile_ref},
                    approximation=None,
                ),
            ),
            budget=FiniteProgramBudget(joint_trials=1, work_units=1),
        )
        search_ref = execute_design_search_portfolio(case.store, search_request, trust=case.trust)
        search = read_design_search_portfolio(
            FileSystemCAS(case.store.root), search_ref, trust=case.trust
        )
        assert search.authority_purpose == "candidate_portfolio_comparison"
        assert "publication_authority" in search.may_not_use_for
        searches.append(search)
        assert search.request.registry_ref == registry_ref
        assert len(search.trials) == 1
        assert search.trials[0].candidate_id == candidate.candidate_id
        assert search.native_result_refs[candidate.candidate_id].keys() == {"controlled"}
        assert search.composition_refs[candidate.candidate_id].keys() == {"controlled"}

    first, second = searches
    assert first.search_ref != second.search_ref
    assert first.trials[0].candidate_id != second.trials[0].candidate_id
    assert first.trials[0].model_values != second.trials[0].model_values
    for first_refs, second_refs in (
        (first.native_result_refs, second.native_result_refs),
        (first.composition_refs, second.composition_refs),
    ):
        assert (
            first_refs[first.trials[0].candidate_id]["controlled"]
            != second_refs[second.trials[0].candidate_id]["controlled"]
        )
    # The two choices belong to one authored menu. Evaluate both against one
    # candidate registry and one frozen decision basis so the result is an
    # actual side-by-side native comparison, rather than two isolated searches.
    menu_request = case.request.model_copy(
        update={
            "program_selection_ref": None,
            "program_selection_refs": selection_refs,
            "grammar_refs": tuple(row[3] for row in options),
        }
    )
    menu_registry = CandidateMechanismRegistryRead.model_validate_json(
        _submit(tmp_path, case, menu_request)
    )
    menu_registry_ref = menu_registry.registry_ref
    assert menu_registry.schema_version == "1.4"
    assert menu_registry.request.program_selection_refs == selection_refs
    assert menu_registry.provider.state == "disabled"
    assert menu_registry.provider.observed_calls == 0
    assert len(menu_registry.candidates) == 2
    for selection_ref, isolated_search in zip(selection_refs, searches, strict=True):
        selected = [
            candidate
            for candidate in menu_registry.candidates
            if candidate.program_selection_ref == selection_ref
        ]
        assert len(selected) == 1
        assert selected[0].candidate_id == isolated_search.trials[0].candidate_id

    other_review = _program_selections(case, actor_subject, review_core="core-different-review")
    reused_job = _program_selections(case, actor_subject, reuse_job=True)
    for invalid_refs in (
        tuple(reversed(selection_refs)),
        (selection_refs[0], other_review[1]),
        reused_job,
    ):
        with pytest.raises(ValueError, match="candidate_registry_program_menu_mismatch"):
            asyncio.run(
                execute_candidate_mechanism_registry(
                    case.store,
                    menu_request.model_copy(update={"program_selection_refs": invalid_refs}),
                    trust=case.trust,
                )
            )
    with pytest.raises(ValueError, match="candidate_registry_program_menu_unrepresented"):
        asyncio.run(
            execute_candidate_mechanism_registry(
                case.store,
                menu_request.model_copy(update={"grammar_refs": (options[0][3],)}),
                trust=case.trust,
            )
        )

    combined_request = searches[0].request.model_copy(
        update={
            "registry_ref": menu_registry_ref,
            "programs": tuple(search.request.programs[0] for search in searches),
            "budget": FiniteProgramBudget(joint_trials=2, work_units=2),
        }
    )
    combined = DesignSearchRead.model_validate_json(_submit(tmp_path, case, combined_request))
    assert combined.selected_program_refs == {
        search.trials[0].candidate_id: ref
        for search, ref in zip(searches, selection_refs, strict=True)
    }
    assert combined.actual_work_units == 2
    assert combined.completed_model_trials == 2
    assert combined.request == combined_request
    assert combined.authority_purpose == "candidate_portfolio_comparison"
    assert "publication_authority" in combined.may_not_use_for
    assert {row.candidate_id for row in combined.trials} == {
        search.trials[0].candidate_id for search in searches
    }
    observed_values = {row.candidate_id: row.model_values for row in combined.trials}
    isolated_values = {
        search.trials[0].candidate_id: search.trials[0].model_values for search in searches
    }
    assert observed_values == isolated_values
    assert set(combined.native_result_refs) == set(observed_values)
    assert set(combined.composition_refs) == set(observed_values)

    selection_bytes, _ = case.store._paths(selection_refs[0].artifact_id)
    held = tmp_path / "withheld-first-choice.blob"
    selection_bytes.rename(held)
    try:
        with pytest.raises(FileNotFoundError):
            read_design_search_portfolio(
                FileSystemCAS(case.store.root), first.search_ref, trust=case.trust
            )
        with pytest.raises(FileNotFoundError):
            read_design_search_portfolio(
                FileSystemCAS(case.store.root), combined.search_ref, trust=case.trust
            )
        assert (
            read_design_search_portfolio(
                FileSystemCAS(case.store.root), second.search_ref, trust=case.trust
            )
            == second
        )
    finally:
        held.rename(selection_bytes)
    assert (
        read_design_search_portfolio(
            FileSystemCAS(case.store.root), first.search_ref, trust=case.trust
        )
        == first
    )
    assert (
        read_design_search_portfolio(
            FileSystemCAS(case.store.root), combined.search_ref, trust=case.trust
        )
        == combined
    )
