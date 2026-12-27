"""Carry each source-bound whole-program option through native portfolio search."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.core.security import tenant_scope
from polisyos.ir.governance import ProblemFrame
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.framing_case import FramingCaseContext, candidate_targets
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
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
_JOB = "job-selected-one-of-bundles"
_RUN = "run-selected-one-of-bundles"


def _selected_program_case(root: Path) -> tuple[CandidateMechanismCase, str]:
    """Bind two explicit two-lever alternatives to one selected framing."""
    case = build_candidate_mechanism_case(
        root,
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
    actor_subject = original_revision.actor_subject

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
    revision = repository.submit(
        ProblemFramingSubmission(
            question=_QUESTION,
            language=original_revision.submission.language,
            frames=tuple(
                frame.model_copy(update={"source_excerpt": _QUESTION})
                for frame in original_revision.submission.frames
            ),
            case_context=case_context,
        ),
        tenant_id=case.request.tenant_id,
        cell_id=case.request.cell_id,
        actor_subject=actor_subject,
    )
    selected = repository.resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=revision.revision_ref,
            frame_id=case.problem.design_problem_id,
            frame_scope_ref=revision.frame_scope_refs[case.problem.design_problem_id],
        ),
        question=_QUESTION,
        tenant_id=case.request.tenant_id,
        cell_id=case.request.cell_id,
        actor_subject=actor_subject,
        job_id=_JOB,
        run_id=_RUN,
    )
    selected_ref = problem_framing_selection_ref(selected)
    assert selected_ref is not None
    selected_case = replace(
        case,
        request=case.request.model_copy(
            update={"selection_ref": selected_ref, "job_id": _JOB, "run_id": _RUN}
        ),
        problem=selected,
        frame=ProblemFrame.model_validate(selected.to_ir_problem_frame()),
    )
    return selected_case, actor_subject


def _program_selections(
    case: CandidateMechanismCase, actor_subject: str
) -> tuple[ArtifactRef, ArtifactRef]:
    """Persist both complete choices against the same reopened review source."""
    with tenant_scope(None, tenant_id=case.request.tenant_id, cell_id=case.request.cell_id):
        review_ref = write_program_review_source(
            case.store,
            problem=case.problem,
            job_id=_JOB,
            run_id=_RUN,
            core_run_id="core-selected-one-of-bundles-review",
            attempt=1,
            tenant_id=case.request.tenant_id,
            cell_id=case.request.cell_id,
            raw_request=_QUESTION,
        )
        parent = read_program_review_source(
            case.store,
            review_ref,
            job_id=_JOB,
            run_id=_RUN,
            core_run_id="core-selected-one-of-bundles-review",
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
                job_id=f"job-one-of-bundles-choice-{index}",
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


@pytest.mark.integration
def test_both_one_of_bundle_choices_reach_native_program_search(tmp_path: Path) -> None:
    """Run both authored alternatives through registry, compilation, and native search."""
    case, actor_subject = _selected_program_case(tmp_path)
    selection_refs = _program_selections(case, actor_subject)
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
    selection_bytes, _ = case.store._paths(selection_refs[0].artifact_id)
    held = tmp_path / "withheld-first-choice.blob"
    selection_bytes.rename(held)
    try:
        with pytest.raises(FileNotFoundError):
            read_design_search_portfolio(
                FileSystemCAS(case.store.root), first.search_ref, trust=case.trust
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
