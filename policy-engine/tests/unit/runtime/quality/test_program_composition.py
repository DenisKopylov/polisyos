"""Keep proposed program composition source-bound through the live NL compiler."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core.canon import to_canonical_bytes
from polisyos.pdc import gy_content_hash
from polisyos.runtime.http.services.control.nl_pipeline import (
    DesignProblemAuthorityError,
    design_problem_provider_constraint_schema,
    read_design_problem_compiler_response,
)
from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.program_composition import candidate_program_review
from tests.unit.runtime.http.test_nl_pipeline_materialization import (
    _design_problem_tool_args,
    _intent_context,
)

_RAW_REQUEST = (
    "Use credit guarantees and repayment subsidies together for eligible MSMEs in Ukraine "
    "within the stated UAH 10b budget cap."
)
_SOURCE_QUOTE = "credit guarantees and repayment subsidies together"
_LEVER_IDS = ("credit_access_guarantee", "repayment_subsidy")


def _compiler_arguments(
    *,
    status: str = "candidate_relation",
    relation: str | None = "all_of",
    source_quote: str = _SOURCE_QUOTE,
    member_ids: list[str] | None = None,
    include_composition: bool = True,
) -> dict[str, Any]:
    """Use the maintained compiler fixture and add two exact source-grounded levers."""
    payload = _design_problem_tool_args()
    payload["nl_provenance"]["raw_request"] = _RAW_REQUEST
    payload["candidate_lever_space"] = {
        "allowed_operator_kinds": ["credit_guarantee", "targeted_support"],
        "candidate_levers": [
            {
                "lever_id": _LEVER_IDS[0],
                "operator_kind": "credit_guarantee",
                "instrument": "state-backed credit guarantee",
                "target_slot": "credit_access",
            },
            {
                "lever_id": _LEVER_IDS[1],
                "operator_kind": "targeted_support",
                "instrument": "repayment subsidy",
                "target_slot": "repayment_support",
            },
        ],
    }
    if include_composition:
        composition: dict[str, object] = {
            "status": status,
            "relation": relation,
            "source_quote": source_quote,
            "member_ids": member_ids or list(_LEVER_IDS),
        }
        if status != "candidate_relation":
            composition["limitation"] = "The relationship needs review."
        payload["candidate_program_composition"] = composition
    return payload


def _read(
    arguments: dict[str, Any],
    *,
    raw_request: str = _RAW_REQUEST,
    context: dict[str, Any] | None = None,
) -> DesignProblem:
    """Read one provider-shaped compiler response through the production parser."""
    response = SimpleNamespace(
        tool_calls=[
            SimpleNamespace(
                name="emit_design_problem",
                arguments=arguments,
                error_envelope=None,
            )
        ],
        raw=None,
    )
    return read_design_problem_compiler_response(
        response=response,
        nl_request=raw_request,
        context=_intent_context(as_of="2026-05-12") if context is None else context,
    )


def test_provider_schema_exposes_optional_candidate_composition() -> None:
    schema = design_problem_provider_constraint_schema()
    properties = schema["properties"]

    assert "candidate_program_composition" in properties
    assert "candidate_program_composition" not in schema["required"]
    composition = properties["candidate_program_composition"]
    assert composition["properties"]["status"]["enum"] == [
        "candidate_relation",
        "conditional",
        "ambiguous",
    ]
    assert composition["properties"]["relation"]["anyOf"][0]["enum"] == ["one_of", "all_of"]
    assert "$defs" not in json.dumps(composition)
    assert "$ref" not in json.dumps(composition)


def test_live_compiler_binds_whole_option_and_relation_into_content_identity() -> None:
    all_of = _read(_compiler_arguments(relation="all_of"))
    one_of = _read(_compiler_arguments(relation="one_of"))

    all_review = candidate_program_review(all_of)
    one_review = candidate_program_review(one_of)
    assert all_review is not None and one_review is not None
    assert all_review.member_ids == _LEVER_IDS
    assert all_review.source_start is not None
    assert all_review.status == "candidate_relation"
    assert all_review.relation == "all_of"
    assert all_review.complete_options() == (_LEVER_IDS,)
    assert one_review.relation == "one_of"
    assert one_review.complete_options() == ((_LEVER_IDS[0],), (_LEVER_IDS[1],))
    assert all_of.nl_provenance.raw_request == _RAW_REQUEST
    assert one_of.nl_provenance.raw_request == _RAW_REQUEST
    assert gy_content_hash(all_of.model_dump(mode="json")) != gy_content_hash(
        one_of.model_dump(mode="json")
    )
    assert cycle_job_design_problem_ref(all_of) != cycle_job_design_problem_ref(one_of)


@pytest.mark.parametrize(
    ("status", "relation"),
    [("conditional", None), ("ambiguous", None)],
)
def test_unresolved_relations_never_create_independent_options(status: str, relation: None) -> None:
    problem = _read(_compiler_arguments(status=status, relation=relation))
    review = candidate_program_review(problem)

    assert review is not None
    assert review.status == status
    assert review.relation is None
    assert review.complete_options() == ()


@pytest.mark.parametrize("relation", ["all_of", "one_of"])
def test_partial_group_is_visible_but_not_a_complete_program(relation: str) -> None:
    """The middle lever is offered but belongs to no established program."""
    arguments = _compiler_arguments(relation=relation)
    raw_request = _RAW_REQUEST + " Also consider bridge loans."
    arguments["nl_provenance"]["raw_request"] = raw_request
    levers = arguments["candidate_lever_space"]["candidate_levers"]
    levers.insert(1, {**levers[0], "lever_id": "bridge", "instrument": "bridge loans"})
    problem = _read(arguments, raw_request=raw_request)
    review = candidate_program_review(DesignProblem.model_validate_json(problem.model_dump_json()))
    assert review is not None and review.proposal is not None
    assert review.proposal.member_ids == _LEVER_IDS
    assert review.unresolved_member_ids == ("bridge",)
    assert review.relation == relation
    assert review.complete_options() == ()
    arguments["candidate_program_composition"]["member_ids"] = list(reversed(_LEVER_IDS))
    with pytest.raises((DesignProblemAuthorityError, ValueError)):
        _read(arguments, raw_request=raw_request)


def test_multiple_levers_without_a_composition_are_explicitly_unresolved() -> None:
    problem = _read(_compiler_arguments(include_composition=False))
    review = candidate_program_review(problem)

    assert review is not None
    assert review.status == "not_established"
    assert review.relation is None
    assert review.member_ids == _LEVER_IDS
    assert review.complete_options() == ()


def test_single_legacy_lever_round_trips_without_new_composition_bytes() -> None:
    arguments = _design_problem_tool_args()
    raw_request = arguments["nl_provenance"]["raw_request"]
    problem = _read(arguments, raw_request=raw_request)
    before = to_canonical_bytes(problem.model_dump(mode="json"))
    reopened = DesignProblem.model_validate_json(problem.model_dump_json())

    assert candidate_program_review(reopened) is None
    assert "candidate_program_composition_v1" not in reopened.runtime_hints
    assert "candidate_program_composition" not in reopened.model_dump(mode="json")
    assert to_canonical_bytes(reopened.model_dump(mode="json")) == before


@pytest.mark.parametrize(
    "member_ids",
    [
        ["repayment_subsidy", "credit_access_guarantee"],
        ["credit_access_guarantee"],
        ["credit_access_guarantee", "unknown_lever"],
        ["credit_access_guarantee", "credit_access_guarantee"],
    ],
)
def test_compiler_rejects_composition_members_that_do_not_match_declared_levers(
    member_ids: list[str],
) -> None:
    with pytest.raises((DesignProblemAuthorityError, ValueError)):
        _read(_compiler_arguments(member_ids=member_ids))


@pytest.mark.parametrize(
    ("raw_request", "source_quote"),
    [
        (_RAW_REQUEST, "not in the request"),
        ("aaaa within the stated UAH 10b budget cap.", "aaa"),
    ],
)
def test_compiler_rejects_missing_and_overlapping_source_quotes(
    raw_request: str, source_quote: str
) -> None:
    arguments = _compiler_arguments(source_quote=source_quote)
    arguments["nl_provenance"]["raw_request"] = raw_request

    with pytest.raises((DesignProblemAuthorityError, ValueError)):
        _read(arguments, raw_request=raw_request)


def test_compiler_rejects_duplicate_candidate_lever_identity() -> None:
    arguments = _compiler_arguments(include_composition=False)
    arguments["candidate_lever_space"]["candidate_levers"][1]["lever_id"] = _LEVER_IDS[0]

    with pytest.raises((DesignProblemAuthorityError, ValueError)):
        _read(arguments)


@pytest.mark.parametrize(
    "unowned_key",
    ["candidate_program_composition", "candidate_program_composition_v1"],
)
def test_compiler_rejects_composition_in_context_or_runtime_hints(unowned_key: str) -> None:
    arguments = _compiler_arguments(include_composition=False)
    forged = {"status": "candidate_relation", "relation": "all_of"}
    context = _intent_context(as_of="2026-05-12")
    context[unowned_key] = forged
    with pytest.raises(
        DesignProblemAuthorityError, match="program_composition_request_context_input_refused"
    ):
        _read(deepcopy(arguments), context=context)

    arguments["runtime_hints"] = {unowned_key: forged}
    with pytest.raises(DesignProblemAuthorityError, match="program_composition_not_compiler_owned"):
        _read(arguments)
