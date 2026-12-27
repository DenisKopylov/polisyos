from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    MockFormalizerAgent,
    create_mock_draft,
)
from polisyos.scientist.agent.formalizer_composition import (
    ExactSourceSpan,
    FormalizedCandidateGroup,
    formalize_candidate_group,
    formalize_draft_composition,
    resolve_composition_source,
)
from polisyos.scientist.agent.protocols import DraftCompositionProposal, DraftResult


class _RecordingFormalizer(MockFormalizerAgent):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[DraftResult] = []

    async def formalize(self, draft: DraftResult, *, schema_version: str = "1.0") -> TrinityBundle:
        self.calls.append(deepcopy(draft))
        return await super().formalize(draft, schema_version=schema_version)


class _DivergingContextFormalizer(_RecordingFormalizer):
    def __init__(self, context: str) -> None:
        super().__init__()
        self.context = context

    async def formalize(self, draft: DraftResult, *, schema_version: str = "1.0") -> TrinityBundle:
        bundle = await super().formalize(draft, schema_version=schema_version)
        if len(self.calls) != 2:
            return bundle
        if self.context == "problem_frame":
            frame = bundle.problem_frame.model_copy(update={"narrative": "changed context"})
            return bundle.model_copy(update={"problem_frame": frame})
        environment = bundle.model_spec.environment_config.model_copy(update={"random_seed": 7})
        model = bundle.model_spec.model_copy(update={"environment_config": environment})
        return bundle.model_copy(update={"model_spec": model})


class _AddingUnregisteredParameterFormalizer(_RecordingFormalizer):
    async def formalize(self, draft: DraftResult, *, schema_version: str = "1.0") -> TrinityBundle:
        bundle = await super().formalize(draft, schema_version=schema_version)
        action = bundle.policy_spec.interventions[0]
        changed = action.model_copy(
            update={"params": {**action.params, "unbound_parameter": "extra"}}
        )
        policy = bundle.policy_spec.model_copy(
            update={"interventions": [changed, *bundle.policy_spec.interventions[1:]]}
        )
        return bundle.model_copy(update={"policy_spec": policy})


def _draft(actions: list[dict[str, Any]]) -> DraftResult:
    return create_mock_draft(
        draft_id="draft_composition_fixture",
        narrative="The source request declares a candidate relation.",
        interventions=actions,
    )


def _action(intervention_id: str, rate: str) -> dict[str, Any]:
    template = deepcopy(create_mock_draft().interventions[0])
    template["intervention_id"] = intervention_id
    template["params"] = {"rate": rate}
    return template


def _span(source: str, phrase: str) -> ExactSourceSpan:
    start = source.index(phrase)
    return ExactSourceSpan(start=start, end=start + len(phrase), text=phrase)


@pytest.mark.asyncio
async def test_one_of_formalizes_stable_sibling_candidates_and_round_trips() -> None:
    source = "Use either option alpha or option beta for this request."
    draft = _draft(
        [
            _action("income-support", "0.1"),
            _action("income_support", "0.2"),
        ]
    )
    member_ids = ("income-support", "income_support")
    agent = _RecordingFormalizer()

    group = await formalize_candidate_group(
        source,
        _span(source, "option alpha or option beta"),
        "one_of",
        member_ids,
        draft,
        agent,
    )

    assert len(agent.calls) == 2
    assert group.candidate_only is True
    assert group.source_meaning_status == "caller_supplied_candidate"
    assert group.relation_status == "caller_supplied_candidate"
    assert group.group_id_semantics == "declaration_only"
    assert group.member_ids == member_ids
    assert group.canonical_member_ids[0] == "income_support"
    assert group.canonical_member_ids[1].startswith("income_support_2_")
    assert group.bundle_member_ids() == ((member_ids[0],), (member_ids[1],))
    assert tuple(
        tuple(action.intervention_id for action in bundle.policy_spec.interventions)
        for bundle in group.bundles
    ) == tuple((member_id,) for member_id in group.canonical_member_ids)
    assert group.bundles[0].policy_spec.policy_id != group.bundles[1].policy_spec.policy_id
    assert group.verify_against(source, draft)

    restored = FormalizedCandidateGroup.model_validate_json(group.model_dump_json())
    assert restored.verify_against(source, draft)
    assert restored.group_id == group.group_id
    assert restored.bundle_member_ids() == group.bundle_member_ids()
    with pytest.raises(ValueError, match="source_digest_mismatch"):
        restored.verify_against(source + " changed", draft)
    changed_draft = deepcopy(draft)
    changed_draft.interventions[0]["params"] = {"rate": "0.3"}
    with pytest.raises(ValueError, match="original_draft_digest_mismatch"):
        restored.verify_against(source, changed_draft)


@pytest.mark.asyncio
async def test_all_of_keeps_the_complete_program_and_ordered_prerequisite() -> None:
    source = "Apply intake first and support after it."
    draft = _draft(
        [
            _action("intake-step", "0.1"),
            {
                **_action("support-step", "0.2"),
                "execution_prerequisites": ["intake-step"],
            },
        ]
    )
    member_ids = ("intake-step", "support-step")
    agent = _RecordingFormalizer()

    group = await formalize_candidate_group(
        source,
        _span(source, "intake first and support after it"),
        "all_of",
        member_ids,
        draft,
        agent,
    )

    assert len(agent.calls) == 1
    assert group.bundle_member_ids() == (member_ids,)
    actions = group.bundles[0].policy_spec.interventions
    assert tuple(item.intervention_id for item in actions) == group.canonical_member_ids
    assert actions[1].execution_prerequisites == [actions[0].intervention_id]
    assert group.verify_against(source, draft)
    assert FormalizedCandidateGroup.model_validate_json(group.model_dump_json()).verify_against(
        source, draft
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("context", ["problem_frame", "model_spec"])
async def test_one_of_rejects_siblings_with_different_shared_context(context: str) -> None:
    source = "Choose between support alpha and support beta."
    draft = _draft([_action("support-alpha", "0.1"), _action("support-beta", "0.2")])
    agent = _DivergingContextFormalizer(context)

    with pytest.raises(ValueError, match="shared_context_mismatch"):
        await formalize_candidate_group(
            source,
            _span(source, "support alpha and support beta"),
            "one_of",
            ("support-alpha", "support-beta"),
            draft,
            agent,
        )

    assert len(agent.calls) == 2


@pytest.mark.asyncio
async def test_unregistered_action_extra_parameter_is_refused() -> None:
    first = _action("custom-alpha", "0.1")
    second = _action("custom-beta", "0.2")
    for action in (first, second):
        action["kind"] = "unregistered_action"
        action["params"] = {"declared_parameter": "declared"}
    draft = _draft([first, second])
    agent = _AddingUnregisteredParameterFormalizer()
    source = "Use the two custom actions together."

    with pytest.raises(ValueError, match="unbound_or_changed_action_parameter"):
        await formalize_candidate_group(
            source,
            _span(source, "two custom actions"),
            "all_of",
            ("custom-alpha", "custom-beta"),
            draft,
            agent,
        )

    assert len(agent.calls) == 1


@pytest.mark.asyncio
async def test_overlapping_exact_source_span_is_ambiguous_before_formalizer_call() -> None:
    source = "aaa"
    draft = _draft([_action("support-alpha", "0.1"), _action("support-beta", "0.2")])
    agent = _RecordingFormalizer()

    with pytest.raises(ValueError, match="source_span_ambiguous"):
        await formalize_candidate_group(
            source,
            ExactSourceSpan(start=0, end=2, text="aa"),
            "one_of",
            ("support-alpha", "support-beta"),
            draft,
            agent,
        )

    assert agent.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "ambiguous_span",
        "open_members",
        "duplicate_members",
        "guard",
        "one_of_dependency",
        "unknown_prerequisite",
        "ambiguous_prerequisite_alias",
    ],
)
async def test_ambiguous_or_unsupported_groups_fail_before_formalizer_calls(failure: str) -> None:
    phrase = "apply support"
    source = f"{phrase} or keep current support; after review, {phrase}"
    actions = [_action("support", "0.1"), _action("keep", "0.0")]
    if failure == "unknown_prerequisite":
        actions[1]["execution_prerequisites"] = ["missing"]
    if failure == "ambiguous_prerequisite_alias":
        actions = [
            _action("income-support", "0.1"),
            _action("income_support", "0.2"),
            {
                **_action("follow-step", "0.3"),
                "execution_prerequisites": ["income_support"],
            },
        ]
    if failure == "guard":
        actions[1]["guard"] = {"queue": ">10"}
    if failure == "one_of_dependency":
        actions[1]["execution_prerequisites"] = ["support"]
    draft = _draft(actions)
    agent = _RecordingFormalizer()
    span = (
        ExactSourceSpan(
            start=source.index(phrase),
            end=source.index(phrase) + len(phrase),
            text=phrase,
        )
        if failure == "ambiguous_span"
        else _span(source, "or keep current support")
    )
    member_ids = (
        ("support",)
        if failure == "open_members"
        else ("support", "support")
        if failure == "duplicate_members"
        else ("income-support", "income_support", "follow-step")
        if failure == "ambiguous_prerequisite_alias"
        else ("support", "keep")
    )
    relation = (
        "all_of"
        if failure in {"unknown_prerequisite", "ambiguous_prerequisite_alias"}
        else "one_of"
    )

    with pytest.raises((FormalizerSchemaValidationError, ValueError)):
        await formalize_candidate_group(source, span, relation, member_ids, draft, agent)

    assert agent.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("relation", ["one_of", "all_of"])
async def test_proposed_group_never_enters_single_program_fallback(relation: str) -> None:
    quote = "alpha or beta" if relation == "one_of" else "alpha and beta"
    source = "Evaluate " + quote + "."
    draft = _draft([_action("a", "0.1"), _action("b", "0.2")])
    draft.composition_proposal = DraftCompositionProposal(
        status="candidate_relation", relation=relation, member_ids=("a", "b"), source_quote=quote
    )
    other = "all_of" if relation == "one_of" else "one_of"
    with pytest.raises(FormalizerSchemaValidationError):
        await MockFormalizerAgent().formalize(draft)
    agent = _RecordingFormalizer()
    with pytest.raises(FormalizerSchemaValidationError):
        await formalize_candidate_group(
            source, _span(source, quote), other, ("a", "b"), draft, agent
        )
    for invalid_source in ("text changed", source + source):
        with pytest.raises(ValueError, match="candidate_group_source_span"):
            await formalize_draft_composition(invalid_source, draft, agent)
    assert agent.calls == []
    group = await formalize_draft_composition(source, draft, agent)
    assert group is not None and group.relation == relation and group.candidate_only
    assert len(agent.calls) == (2 if relation == "one_of" else 1)
    assert all(call.composition_proposal is None for call in agent.calls)
    assert draft.composition_proposal is not None
    reopened = FormalizedCandidateGroup.model_validate_json(group.model_dump_json())
    assert reopened.verify_against(source, draft)
    assert reopened.original_draft.composition_proposal == draft.composition_proposal


@pytest.mark.asyncio
async def test_partial_group_stays_unresolved_and_never_reaches_formalizer(
    tmp_path: Path,
) -> None:
    """Keep the whole draft while refusing to formalize or select its partial group."""
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.scientist.policy_design.program_groups import (
        bind_reviewed_program_group,
        persist_program_review,
        prepare_reviewed_program_for_analysis,
        read_program_review,
    )

    source = "Bundle alpha and beta together; keep gamma under review."
    draft = _draft(
        [
            _action("alpha", "0.1"),
            _action("beta", "0.2"),
            _action("gamma", "0.3"),
        ]
    )
    draft.composition_proposal = DraftCompositionProposal(
        status="candidate_relation",
        relation="all_of",
        member_ids=("alpha", "beta"),
        source_quote="alpha and beta together",
    )
    agent = _RecordingFormalizer()

    proposal, _ = resolve_composition_source(source, draft)
    assert proposal.unresolved_members(("alpha", "beta", "gamma")) == ("gamma",)
    assert await formalize_draft_composition(source, draft, agent) is None
    assert agent.calls == []
    with pytest.raises(FormalizerSchemaValidationError) as failure:
        await formalize_candidate_group(
            source,
            _span(source, "alpha and beta together"),
            "all_of",
            ("alpha", "beta"),
            draft,
            agent,
        )
    assert failure.value.field_errors == [
        {"path": "member_ids", "error": "closed_membership_mismatch"}
    ]
    assert agent.calls == []

    store = FileSystemCAS(tmp_path / "program-review-cas")
    review_ref = persist_program_review(
        store,
        original_source=source,
        draft=draft,
        group=None,
    )
    review = read_program_review(store, review_ref, original_source=source)
    assert review.status == "membership_unresolved"
    assert review.relation == "all_of"
    assert review.member_ids == ("alpha", "beta")
    assert review.unresolved_member_ids == ("gamma",)
    assert review.complete_options() == ()
    assert review.draft == draft
    assert review.draft.composition_proposal == draft.composition_proposal

    data_ref = ArtifactRef(
        artifact_id="sha256:" + "1" * 64,
        kind="data.snapshot",
        media_type="application/json",
    )
    registry_ref = ArtifactRef(
        artifact_id="sha256:" + "2" * 64,
        kind="registry.bundle",
        media_type="application/json",
    )
    with pytest.raises(ValueError, match="program_review_not_bindable"):
        bind_reviewed_program_group(
            store,
            review_ref,
            original_source=source,
            data_snapshot_ref=data_ref,
            registry_bundle_ref=registry_ref,
        )
    with pytest.raises(ValueError, match="selection_not_a_complete_option"):
        prepare_reviewed_program_for_analysis(
            store,
            review_ref,
            original_source=source,
            selected_members=("alpha", "beta"),
            data_snapshot_ref=data_ref,
            registry_bundle_ref=registry_ref,
        )


def test_partial_group_member_order_must_follow_the_original_draft() -> None:
    source = "Bundle alpha and beta together; keep gamma under review."
    draft = _draft(
        [
            _action("alpha", "0.1"),
            _action("beta", "0.2"),
            _action("gamma", "0.3"),
        ]
    )
    draft.composition_proposal = DraftCompositionProposal(
        status="candidate_relation",
        relation="all_of",
        member_ids=("beta", "alpha"),
        source_quote="alpha and beta together",
    )

    with pytest.raises(ValueError, match="program_composition_binding_invalid"):
        resolve_composition_source(source, draft)


@pytest.mark.asyncio
async def test_cyclic_order_never_reaches_the_formalizer() -> None:
    source = "An interdependent group"
    agent = _RecordingFormalizer()
    draft = _draft(
        [
            {**_action("alpha", "0.1"), "execution_prerequisites": ["gamma"]},
            {**_action("beta", "0.2"), "execution_prerequisites": ["alpha"]},
            {**_action("gamma", "0.3"), "execution_prerequisites": ["beta"]},
        ]
    )
    with pytest.raises(FormalizerSchemaValidationError) as refusal:
        await formalize_candidate_group(
            source, _span(source, source), "all_of", ("alpha", "beta", "gamma"), draft, agent
        )
    assert refusal.value.field_errors[0]["error"] == "cyclic_prerequisites"
    assert not agent.calls
