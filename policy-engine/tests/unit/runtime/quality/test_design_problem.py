from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from polisyos.data_requirement import DataRequirementTimeRole
from polisyos.ir.kernel.time_semantics import TimeSemantics
from polisyos.runtime.quality.assurance_case import build_policy_intent_envelope
from polisyos.runtime.quality.design_problem import (
    CandidateAcquisitionIntentV1,
    CandidateAcquisitionTimeRoleV1,
    DesignProblem,
    OutcomeOfInterest,
    _derive_candidate_baseline_goal_intent,
)


@pytest.mark.parametrize(
    "question",
    [
        "From a 40% baseline, increase the outcome by 10%.",
        "От базового уровня 40% увеличить результат на 10%.",
    ],
)
def test_candidate_baseline_goal_intent_keeps_both_percent_readings_unselected(
    question: str,
) -> None:
    intent = _derive_candidate_baseline_goal_intent(question)

    assert intent is not None
    assert intent.status == "candidate_unselected"
    assert intent.baseline.role == "observed_baseline"
    assert intent.baseline.value == Decimal("40")
    assert intent.requested_change.role == "requested_change"
    assert intent.requested_change.value == Decimal("10")
    assert intent.selected_target is None
    assert [candidate.value for candidate in intent.target_candidates] == [
        Decimal("44"),
        Decimal("50"),
    ]
    assert [candidate.interpretation for candidate in intent.target_candidates] == [
        "relative_percent_change",
        "percentage_point_change",
    ]
    assert intent.baseline.source_span.binds_to(question)
    assert all(span.binds_to(question) for span in intent.target_candidates[0].source_spans)


@pytest.mark.parametrize(
    ("question", "expected_interpretation", "expected_target"),
    [
        (
            "From a 40% baseline, increase by 10 percentage points.",
            "percentage_point_change",
            Decimal("50"),
        ),
        (
            "From a 40% baseline, increase by 10% relative to baseline.",
            "relative_percent_change",
            Decimal("44"),
        ),
        (
            "От базового уровня 40% увеличить результат на 10% относительно базы.",
            "relative_percent_change",
            Decimal("44"),
        ),
        (
            "From a 40.5% baseline, increase by 10% relative to baseline.",
            "relative_percent_change",
            Decimal("44.55"),
        ),
    ],
)
def test_candidate_baseline_goal_intent_respects_explicit_language_without_selecting(
    question: str, expected_interpretation: str, expected_target: Decimal
) -> None:
    intent = _derive_candidate_baseline_goal_intent(question)

    assert intent is not None
    assert intent.selected_target is None
    assert [candidate.interpretation for candidate in intent.target_candidates] == [
        expected_interpretation
    ]
    assert intent.target_candidates[0].value == expected_target
    assert intent.baseline.source_span.binds_to(question)
    assert intent.requested_change.source_span.binds_to(question)


@pytest.mark.parametrize(
    "question",
    [
        "The observed value is 40%, and the desired goal is 50%.",
        "From a 40% baseline, increase by 10% and reduce spending by 5%.",
        "From a 40% baseline, increase by 10% and then by 5%.",
        "The budget cap is 40%; increase the outcome by 10%.",
        "From a 40% baseline, increase by 10 units.",
        "From a 40% baseline, increase by 10 percentage points relative to baseline.",
    ],
)
def test_candidate_baseline_goal_intent_does_not_infer_competing_or_unbound_values(
    question: str,
) -> None:
    assert _derive_candidate_baseline_goal_intent(question) is None


def test_candidate_acquisition_time_role_uses_public_data_requirement_owner() -> None:
    """The shared public vocabulary remains the type used by the runtime DTO."""
    assert CandidateAcquisitionTimeRoleV1.model_fields["value"].annotation is (
        DataRequirementTimeRole
    )


def _sha(char: str) -> str:
    return "sha256:" + char * 64


def _design_problem(**overrides: Any) -> DesignProblem:
    payload: dict[str, Any] = {
        "design_problem_id": "design_problem_ua_msme_credit",
        "problem_statement": "Wartime MSMEs face liquidity constraints.",
        "domain": "social",
        "nl_provenance": {
            "raw_request": (
                "Design a wartime MSME credit guarantee for Ukraine within the stated "
                "UAH 10b budget cap."
            ),
            "source_surface": "runtime.control.nl_request",
            "source_context": {"run_id": "run-design-problem"},
        },
        "authority_profile": {
            "requester_authority": "research",
            "requested_authority_level": "research",
            "mandate": "Cabinet research mandate; budget cap is requester supplied.",
        },
        "jurisdiction_time": {
            "region": "UA",
            "valid_time": "2026-05-15",
            "as_of": "2026-05-12",
            "policy_time": "2026-05-15",
            "data_time": "2024-2026",
            "time_semantics": {
                "frequency": "Q",
                "start_date": "2024-01-01",
                "step_count": 8,
            },
        },
        "objectives": [
            {
                "objective_id": "increase_msme_survival",
                "description": "Increase MSME survival.",
                "metric_id": "msme_survival_rate",
                "direction": "maximize",
            }
        ],
        "constraints": [
            {
                "constraint_id": "budget_cap",
                "description": "Stay within the stated UAH 10b budget cap.",
                "hard": True,
                "admissibility_basis": "request_text",
                "source_text": "UAH 10b budget cap",
            }
        ],
        "stakeholders": [
            {"stakeholder_id": "wartime_msmes", "name": "wartime MSMEs", "role": "beneficiary"}
        ],
        "outcome_of_interest": {
            "target_variable": "firm_survival",
            "metric_id": "msme_survival_rate",
            "estimand": "P(firm_survival | do(credit_access))",
            "direction": "maximize",
        },
        "candidate_lever_space": {
            "allowed_operator_kinds": ["credit_guarantee"],
            "candidate_levers": [
                {
                    "lever_id": "credit_access_guarantee",
                    "operator_kind": "credit_guarantee",
                    "instrument": "state-backed credit guarantee",
                    "target_slot": "credit_access",
                }
            ],
        },
        "evidence_acquisition_needs": {
            "needs": [
                {
                    "need_id": "credit_panel",
                    "question": "Measure credit access and firm survival for eligible MSMEs.",
                    "required_for": "outcome_of_interest",
                    "status": "required",
                    "source_hint": "measurement_root",
                }
            ]
        },
        "model_spec_ref": "sha256:" + "2" * 64,
    }
    payload.update(overrides)
    return DesignProblem.model_validate(payload)


def _projection_signature(problem: DesignProblem) -> dict[str, Any]:
    return {
        "design_problem_id": problem.design_problem_id,
        "problem_statement": problem.problem_statement,
        "domain": problem.domain,
        "nl_provenance": problem.nl_provenance.model_dump(mode="json"),
        "authority_profile": problem.authority_profile.model_dump(mode="json"),
        "jurisdiction_time": problem.jurisdiction_time.model_dump(mode="json"),
        "objectives": [item.model_dump(mode="json") for item in problem.objectives],
        "constraints": [item.model_dump(mode="json") for item in problem.constraints],
        "stakeholders": [item.model_dump(mode="json") for item in problem.stakeholders],
        "outcome_of_interest": problem.outcome_of_interest.model_dump(mode="json"),
        "candidate_lever_space": problem.candidate_lever_space.model_dump(mode="json"),
        "evidence_acquisition_needs": problem.evidence_acquisition_needs.model_dump(mode="json"),
        "model_spec_ref": problem.model_spec_ref,
    }


def test_design_problem_spans_owner_surfaces_and_projects_shared_fields() -> None:
    problem = _design_problem()

    scientist_frame = problem.to_scientist_problem_frame()
    assert scientist_frame.problem_statement == problem.problem_statement
    assert scientist_frame.domain == "social"
    assert scientist_frame.goals == ("Increase MSME survival.",)
    assert scientist_frame.constraints == ("Stay within the stated UAH 10b budget cap.",)
    assert scientist_frame.context["design_problem_id"] == problem.design_problem_id
    assert scientist_frame.context["outcome_of_interest"]["target_variable"] == "firm_survival"

    ir_frame = problem.to_ir_problem_frame()
    assert ir_frame.problem_id == problem.design_problem_id
    assert ir_frame.domain.value == "social"
    assert ir_frame.objectives[0].metric_id == "msme_survival_rate"
    assert ir_frame.hard_constraints[0].constraint_id == "budget_cap"
    assert ir_frame.stakeholders[0].stakeholder_id == "wartime_msmes"

    policy_request = problem.to_policy_request_frame()
    assert policy_request.policy_question == problem.problem_statement
    assert policy_request.jurisdiction == "UA"
    assert policy_request.goals == ["Increase MSME survival."]
    assert policy_request.constraints == ["Stay within the stated UAH 10b budget cap."]

    model_spec = problem.to_model_spec(data_snapshot_ref=_sha("3"))
    assert isinstance(model_spec.time_semantics, TimeSemantics)
    assert model_spec.time_semantics == problem.jurisdiction_time.time_semantics
    assert problem.model_spec_ref == _sha("2")


def test_design_problem_v1_keeps_its_historical_unqualified_slot_grammar() -> None:
    """A current parser must not widen the vocabulary of saved v1 problems."""

    payload = _design_problem().model_dump(mode="json")
    payload["schema_version"] = "policyos.runtime.design_problem.v1"
    payload["candidate_lever_space"]["candidate_levers"][0]["target_slot"] = "government.balance"

    with pytest.raises(ValueError, match="design_problem_v1_target_slot_invalid"):
        DesignProblem.model_validate(payload)


def test_design_problem_default_remains_v1_for_historical_hash_compatibility() -> None:
    """Newly constructed generic models retain the prior source-hash default."""

    assert _design_problem().schema_version == "policyos.runtime.design_problem.v1"


def test_design_problem_v2_accepts_canonical_qualified_slot_and_v1_control() -> None:
    """The current schema admits canonical dotted slots while v1 stays readable."""

    payload = _design_problem().model_dump(mode="json")
    payload["schema_version"] = "policyos.runtime.design_problem.v2"
    payload["candidate_lever_space"]["candidate_levers"][0]["target_slot"] = "government.balance"
    current = DesignProblem.model_validate(payload)
    assert current.candidate_lever_space.candidate_levers[0].target_slot == ("government.balance")

    legacy_payload = _design_problem().model_dump(mode="json")
    legacy_payload["schema_version"] = "policyos.runtime.design_problem.v1"
    legacy = DesignProblem.model_validate(legacy_payload)
    assert legacy.candidate_lever_space.candidate_levers[0].target_slot == ("credit_access")


def test_v2_projection_decoder_remains_supported_after_v3_becomes_current() -> None:
    """Explicit v2 projections remain reconstructable after the current bump."""

    problem = _design_problem(schema_version="policyos.runtime.design_problem.v2")
    projected = DesignProblem._from_projection_payload(problem.model_dump(mode="json"))
    assert projected == problem


def test_design_problem_v3_accepts_qualified_outcome_without_widening_v1_v2() -> None:
    """Only v3 problems can bind qualified canonical outcome identifiers."""

    payload = _design_problem().model_dump(mode="json")
    payload["outcome_of_interest"]["target_variable"] = "government.balance"
    for schema_version in (
        "policyos.runtime.design_problem.v1",
        "policyos.runtime.design_problem.v2",
        "policyos.runtime.design_problem.legacy-import",
    ):
        payload["schema_version"] = schema_version
        with pytest.raises(ValueError):
            DesignProblem.model_validate(payload)

    payload["schema_version"] = "policyos.runtime.design_problem.v3"
    problem = DesignProblem.model_validate(payload)
    assert problem.outcome_of_interest.target_variable == "government.balance"
    assert problem.schema_version == "policyos.runtime.design_problem.v3"


def test_design_problem_outcome_json_schema_matches_versioned_runtime_grammar() -> None:
    """The exported DesignProblem schema applies the same parent-version grammar."""

    from jsonschema import Draft202012Validator

    schema = DesignProblem.model_json_schema()
    validator = Draft202012Validator(schema)
    for schema_version, target_variable, expected in (
        ("policyos.runtime.design_problem.v1", "firm_survival", True),
        ("policyos.runtime.design_problem.v1", "government.balance", False),
        ("policyos.runtime.design_problem.v2", "firm_survival", True),
        ("policyos.runtime.design_problem.v2", "government.balance", False),
        ("policyos.runtime.design_problem.v3", "firm_survival", True),
        ("policyos.runtime.design_problem.v3", "government.balance", True),
        ("policyos.runtime.design_problem.legacy-import", "government.balance", False),
    ):
        payload = _design_problem().model_dump(mode="json")
        payload["schema_version"] = schema_version
        payload["outcome_of_interest"]["target_variable"] = target_variable
        assert validator.is_valid(payload) is expected, (schema_version, target_variable)

    for schema_version, target_slot, expected in (
        ("policyos.runtime.design_problem.v1", "credit_access", True),
        ("policyos.runtime.design_problem.v1", "government.balance", False),
        ("policyos.runtime.design_problem.v2", "credit_access", True),
        ("policyos.runtime.design_problem.v2", "government.balance", True),
        ("policyos.runtime.design_problem.v3", "credit_access", True),
        ("policyos.runtime.design_problem.v3", "government.balance", True),
        ("policyos.runtime.design_problem.legacy-import", "government.balance", False),
    ):
        payload = _design_problem().model_dump(mode="json")
        payload["schema_version"] = schema_version
        payload["candidate_lever_space"]["candidate_levers"][0]["target_slot"] = target_slot
        assert validator.is_valid(payload) is expected, (schema_version, target_slot)


def test_standalone_outcome_of_interest_remains_unqualified() -> None:
    """The nested v3 capability does not widen the standalone outcome contract."""

    from jsonschema import Draft202012Validator

    payload = {
        "target_variable": "government.balance",
        "metric_id": "government_balance",
        "estimand": "cash balance after acquisition",
        "direction": "maximize",
    }
    with pytest.raises(ValueError):
        OutcomeOfInterest.model_validate(payload)
    assert not Draft202012Validator(OutcomeOfInterest.model_json_schema()).is_valid(payload)

    valid = OutcomeOfInterest.model_validate(
        {
            **payload,
            "target_variable": "government_balance",
        }
    )
    forged_instance = valid.model_copy(update={"target_variable": "government.balance"})
    with pytest.raises(ValueError):
        OutcomeOfInterest.model_validate(forged_instance)

    problem_payload = _design_problem(
        schema_version="policyos.runtime.design_problem.v3"
    ).model_dump(mode="python")
    problem_payload["outcome_of_interest"] = forged_instance
    with pytest.raises(ValueError):
        DesignProblem.model_validate(problem_payload)


def test_design_problem_unknown_historical_schema_keeps_legacy_slot_grammar() -> None:
    """Unknown historical schema strings remain readable without widening slots."""

    payload = _design_problem().model_dump(mode="json")
    payload["schema_version"] = "policyos.runtime.design_problem.legacy-import"
    assert DesignProblem.model_validate(payload).schema_version == payload["schema_version"]

    payload["candidate_lever_space"]["candidate_levers"][0]["target_slot"] = "government.balance"
    with pytest.raises(ValueError, match="design_problem_legacy_target_slot_invalid"):
        DesignProblem.model_validate(payload)


def test_design_problem_json_schema_matches_versioned_slot_grammar() -> None:
    """The exported schema and runtime parser agree for legacy and current slots."""

    from jsonschema import Draft202012Validator

    schema = DesignProblem.model_json_schema()
    validator = Draft202012Validator(schema)
    cases = (
        (None, "government.balance", False),
        ("policyos.runtime.design_problem.v1", "government.balance", False),
        ("policyos.runtime.design_problem.v1", "credit_access", True),
        ("policyos.runtime.design_problem.v2", "government.balance", True),
        ("policyos.runtime.design_problem.legacy-import", "credit_access", True),
        ("policyos.runtime.design_problem.legacy-import", "government.balance", False),
    )
    for schema_version, target_slot, expected in cases:
        payload = _design_problem().model_dump(mode="json")
        if schema_version is None:
            payload.pop("schema_version", None)
        else:
            payload["schema_version"] = schema_version
        payload["candidate_lever_space"]["candidate_levers"][0]["target_slot"] = target_slot
        assert validator.is_valid(payload) is expected, (
            schema_version,
            target_slot,
        )


def test_candidate_lever_accepts_canonical_qualified_ir_slot() -> None:
    problem = _design_problem(
        schema_version="policyos.runtime.design_problem.v2",
        candidate_lever_space={
            "allowed_operator_kinds": ["credit_guarantee"],
            "candidate_levers": [
                {
                    "lever_id": "credit_access_guarantee",
                    "operator_kind": "credit_guarantee",
                    "instrument": "state-backed credit guarantee",
                    "target_slot": "credit_access",
                },
                {
                    "lever_id": "government_balance_guarantee",
                    "operator_kind": "credit_guarantee",
                    "instrument": "state-backed credit guarantee",
                    "target_slot": "government.balance",
                },
            ],
        },
    )

    assert tuple(lever.target_slot for lever in problem.candidate_lever_space.candidate_levers) == (
        "credit_access",
        "government.balance",
    )


def test_candidate_lever_rejects_noncanonical_hyphenated_slot() -> None:
    with pytest.raises(ValueError, match="target_slot"):
        _design_problem(
            candidate_lever_space={
                "allowed_operator_kinds": ["credit_guarantee"],
                "candidate_levers": [
                    {
                        "lever_id": "credit_access_guarantee",
                        "operator_kind": "credit_guarantee",
                        "instrument": "state-backed credit guarantee",
                        "target_slot": "government.balance-sheet",
                    }
                ],
            }
        )


def test_design_problem_round_trips_policy_intent_shared_fields() -> None:
    intent = build_policy_intent_envelope(
        intent_id="intent-run-1",
        run_id="run-1",
        job_id="job-1",
        tenant_id="tenant-1",
        policy_problem="Wartime MSMEs face liquidity constraints.",
        desired_outcome="Increase MSME survival.",
        proposed_intervention="Targeted credit guarantee.",
        jurisdiction="UA",
        target_population="wartime MSMEs",
        policy_time="2026-05-15",
        data_time="2024-2026",
        requester_preferred_conclusion=None,
        requested_authority_level="research",
        affected_stakeholders=["wartime MSMEs"],
        constraints=["UAH 10b budget cap"],
        objectives=["Increase MSME survival."],
        evidence_expectations=["audited credit panel"],
        authoring_provenance={"captured_by": "test"},
    )

    problem = DesignProblem.from_policy_intent_envelope(
        intent,
        raw_request="Design a targeted credit guarantee under the UAH 10b budget cap.",
        outcome_of_interest={
            "target_variable": "firm_survival",
            "metric_id": "msme_survival_rate",
            "estimand": "P(firm_survival | do(credit_access))",
            "direction": "maximize",
        },
        candidate_lever_space={
            "allowed_operator_kinds": ["credit_guarantee"],
            "candidate_levers": [
                {
                    "lever_id": "credit_access_guarantee",
                    "operator_kind": "credit_guarantee",
                    "instrument": "credit guarantee",
                    "target_slot": "credit_access",
                }
            ],
        },
    )
    projected = problem.to_policy_intent_envelope()

    assert projected["policy_problem"] == intent["policy_problem"]
    assert projected["desired_outcome"] == intent["desired_outcome"]
    assert projected["jurisdiction"] == intent["jurisdiction"]
    assert projected["policy_time"] == intent["policy_time"]
    assert projected["data_time"] == intent["data_time"]
    assert projected["requested_authority_level"] == intent["requested_authority_level"]


def test_design_problem_projection_round_trips_preserve_shared_fields() -> None:
    problem = _design_problem(
        objectives=[
            {
                "objective_id": "increase_msme_survival",
                "description": "Increase MSME survival.",
                "metric_id": "msme_survival_rate",
                "direction": "maximize",
            },
            {
                "objective_id": "reduce_defaults",
                "description": "Reduce guarantee defaults.",
                "metric_id": "default_rate",
                "direction": "minimize",
            },
        ],
        constraints=[
            {
                "constraint_id": "budget_cap",
                "description": "Stay within the stated UAH 10b budget cap.",
                "hard": True,
                "admissibility_basis": "request_text",
                "source_text": "UAH 10b budget cap",
            },
            {
                "constraint_id": "no_bank_only",
                "description": "Avoid bank-only eligibility.",
                "hard": False,
                "admissibility_basis": "request_text",
                "source_text": "MSME credit guarantee",
            },
        ],
        stakeholders=[
            {
                "stakeholder_id": "wartime_msmes",
                "name": "wartime MSMEs",
                "role": "beneficiary",
            },
            {
                "stakeholder_id": "fiscal_authority",
                "name": "fiscal authority",
                "role": "budget_owner",
            },
        ],
        authority_profile={
            "requester_authority": "cabinet research unit",
            "requested_authority_level": "research",
            "mandate": "Cabinet research mandate; budget cap is requester supplied.",
            "authority_refs": ["cabinet://research/credit-guarantees"],
        },
    )
    expected = _projection_signature(problem)

    intent_round_trip = DesignProblem.from_policy_intent_envelope(
        problem.to_policy_intent_envelope(),
        raw_request=problem.nl_provenance.raw_request,
        outcome_of_interest=problem.outcome_of_interest.model_dump(mode="json"),
        candidate_lever_space=problem.candidate_lever_space.model_dump(mode="json"),
    )
    scientist_round_trip = DesignProblem.from_scientist_problem_frame(
        problem.to_scientist_problem_frame(),
        authority_profile=problem.authority_profile.model_dump(mode="json"),
        jurisdiction_time=problem.jurisdiction_time.model_dump(mode="json"),
        outcome_of_interest=problem.outcome_of_interest.model_dump(mode="json"),
        candidate_lever_space=problem.candidate_lever_space.model_dump(mode="json"),
    )
    ir_round_trip = DesignProblem.from_ir_problem_frame(problem.to_ir_problem_frame())
    model_round_trip = DesignProblem.from_model_spec(
        problem.to_model_spec(data_snapshot_ref=_sha("3"))
    )
    request_round_trip = DesignProblem.from_policy_request_frame(
        problem.to_policy_request_frame(),
        authority_profile=problem.authority_profile.model_dump(mode="json"),
        outcome_of_interest=problem.outcome_of_interest.model_dump(mode="json"),
        candidate_lever_space=problem.candidate_lever_space.model_dump(mode="json"),
    )

    assert _projection_signature(intent_round_trip) == expected
    assert _projection_signature(scientist_round_trip) == expected
    assert _projection_signature(ir_round_trip) == expected
    assert _projection_signature(model_round_trip) == expected
    assert _projection_signature(request_round_trip) == expected
    assert DesignProblem.projection_lossy_fields("policy_intent_envelope") == ()
    assert DesignProblem.projection_lossy_fields("scientist_problem_frame") == ()
    assert DesignProblem.projection_lossy_fields("ir_problem_frame") == ()
    assert DesignProblem.projection_lossy_fields("model_spec") == ()
    assert DesignProblem.projection_lossy_fields("policy_request_frame") == ()


def test_design_problem_rejects_invented_admissibility() -> None:
    with pytest.raises(ValueError, match="invented_admissibility"):
        _design_problem(
            constraints=[
                {
                    "constraint_id": "wto_compliance",
                    "description": "Must satisfy an unstated WTO compliance rule.",
                    "hard": True,
                    "admissibility_basis": "llm_inferred",
                    "source_text": "WTO compliance",
                }
            ]
        )


def test_design_problem_rejects_empty_required_span_dimensions() -> None:
    with pytest.raises(ValueError, match="design_problem_stakeholders_empty"):
        _design_problem(stakeholders=[])


def test_optional_outcome_query_fields_preserve_legacy_bytes_and_exact_declared_roles() -> None:
    """New source-row queries are explicit and absent from historical default bytes."""
    legacy = {
        "target_variable": "income",
        "metric_id": "income",
        "estimand": "ATE",
        "direction": "maximize",
    }
    assert OutcomeOfInterest.model_validate(legacy).model_dump(mode="json") == legacy
    for schema_mode in ("validation", "serialization"):
        schema = OutcomeOfInterest.model_json_schema(mode=schema_mode)
        assert "conditioning_variables" not in schema.get("required", [])
        assert "default" not in schema["properties"]["conditioning_variables"]
    declared = {
        **legacy,
        "conditioning_variables": ["baseline_covariate"],
        "measurement_unit": "USD",
    }
    query = OutcomeOfInterest.model_validate(declared)
    assert query.conditioning_variables == ("baseline_covariate",)
    assert query.measurement_unit == "USD"
    assert OutcomeOfInterest.model_validate_json(query.model_dump_json()) == query
    with pytest.raises(ValueError, match="outcome_conditioning_variables_not_unique"):
        OutcomeOfInterest.model_validate(
            {**declared, "conditioning_variables": ["baseline_covariate", "baseline_covariate"]}
        )
    with pytest.raises(ValueError, match="outcome_measurement_unit_not_canonical"):
        OutcomeOfInterest.model_validate({**declared, "measurement_unit": " USD "})


def _candidate_acquisition_intent_for_text_checks(
    *,
    geography_value: str = "UA",
    geography_excerpt: str = "in Ukraine",
    coordinate_overrides: dict[str, tuple[str, str]] | None = None,
) -> CandidateAcquisitionIntentV1:
    coordinates = {
        "construct_ref": ("economic.gdp", "economic.gdp"),
        "population": ("national_economy", "national economy"),
        "time_start": ("2024-01-01", "2024-01-01"),
        "time_end": ("2024-12-31", "2024-12-31"),
        "granularity": ("annual", "annual"),
        "period_basis": ("calendar_year", "calendar year"),
        "measurement_unit": ("USD/person", "USD/person"),
        "entity_scope": ("country", "country"),
    }
    if coordinate_overrides:
        coordinates.update(coordinate_overrides)
    intent_payload: dict[str, Any] = {
        "need_id": "gdp_measurement",
        "construct_ref": {
            "value": coordinates["construct_ref"][0],
            "source_excerpt": coordinates["construct_ref"][1],
        },
        "geography": {"value": geography_value, "source_excerpt": geography_excerpt},
        "population": {
            "value": coordinates["population"][0],
            "source_excerpt": coordinates["population"][1],
        },
        "time_start": {
            "value": coordinates["time_start"][0],
            "source_excerpt": coordinates["time_start"][1],
        },
        "time_end": {
            "value": coordinates["time_end"][0],
            "source_excerpt": coordinates["time_end"][1],
        },
        "time_role": {"value": "observation_time", "source_excerpt": "observation time"},
        "granularity": {
            "value": coordinates["granularity"][0],
            "source_excerpt": coordinates["granularity"][1],
        },
        "period_basis": {
            "value": coordinates["period_basis"][0],
            "source_excerpt": coordinates["period_basis"][1],
        },
        "measurement_unit": {
            "value": coordinates["measurement_unit"][0],
            "source_excerpt": coordinates["measurement_unit"][1],
        },
        "entity_scope": {
            "value": coordinates["entity_scope"][0],
            "source_excerpt": coordinates["entity_scope"][1],
        },
    }
    return CandidateAcquisitionIntentV1.model_validate(intent_payload)


_CANDIDATE_SCOPE_REQUEST = (
    "Measure economic.gdp for national economy in Ukraine as annual observation time "
    "from 2024-01-01 through 2024-12-31 on a calendar year basis in USD/person at country level."
)


@pytest.mark.parametrize(
    ("geography_value", "geography_excerpt", "request_phrase", "error"),
    [
        ("UA", "in Ukraine", "in Ukraine", None),
        ("UA", "in Ukraine.", "in Ukraine.", None),
        ("UKR", "in Ukrayina", "in Ukrayina", None),
        (
            "USA",
            "in the United States of America",
            "in the United States of America",
            None,
        ),
        (
            "Atlantis",
            "in Atlantis",
            "in Atlantis",
            "candidate_acquisition_geography_value_not_supported",
        ),
        (
            "UA",
            "in Poland",
            "in Poland",
            "candidate_acquisition_geography_excerpt_mismatch",
        ),
    ],
)
def test_candidate_acquisition_geography_uses_registered_country_mentions(
    geography_value: str,
    geography_excerpt: str,
    request_phrase: str,
    error: str | None,
) -> None:
    intent = _candidate_acquisition_intent_for_text_checks(
        geography_value=geography_value,
        geography_excerpt=geography_excerpt,
    )
    request = _CANDIDATE_SCOPE_REQUEST.replace("in Ukraine", request_phrase)
    if error is None:
        intent.validate_request_support(request)
    else:
        with pytest.raises(ValueError, match=error):
            intent.validate_request_support(request)


@pytest.mark.parametrize(
    ("field_name", "value", "excerpt", "error"),
    [
        (
            "construct_ref",
            "economic.gdp",
            "economic.gdp_growth",
            "candidate_acquisition_value_not_in_excerpt:construct_ref",
        ),
        (
            "population",
            "national_economy",
            "local economy",
            "candidate_acquisition_value_not_in_excerpt:population",
        ),
        (
            "time_start",
            "2024",
            "20240",
            "candidate_acquisition_value_not_in_excerpt:time_start",
        ),
        (
            "time_start",
            "2024",
            "FY2024-01-01",
            "candidate_acquisition_value_not_in_excerpt:time_start",
        ),
        (
            "time_end",
            "2024-12-31",
            "2024-12-310",
            "candidate_acquisition_value_not_in_excerpt:time_end",
        ),
        (
            "granularity",
            "annual",
            "biannual",
            "candidate_acquisition_value_not_in_excerpt:granularity",
        ),
        (
            "period_basis",
            "calendar_year",
            "fiscal year",
            "candidate_acquisition_value_not_in_excerpt:period_basis",
        ),
        (
            "measurement_unit",
            "USD/person",
            "USD/personality",
            "candidate_acquisition_value_not_in_excerpt:measurement_unit",
        ),
        (
            "entity_scope",
            "country",
            "counterpart",
            "candidate_acquisition_value_not_in_excerpt:entity_scope",
        ),
        (
            "time_role",
            "observation_time",
            "publication time",
            "candidate_acquisition_value_not_in_excerpt:time_role",
        ),
    ],
)
def test_candidate_acquisition_coordinates_require_exact_excerpt_values(
    field_name: str,
    value: str,
    excerpt: str,
    error: str,
) -> None:
    request = f"{_CANDIDATE_SCOPE_REQUEST} The request also says ({excerpt})."
    if field_name == "time_role":
        intent = _candidate_acquisition_intent_for_text_checks()
        intent = intent.model_copy(
            update={
                "time_role": CandidateAcquisitionTimeRoleV1(
                    value=value,
                    source_excerpt=excerpt,
                )
            }
        )
    else:
        intent = _candidate_acquisition_intent_for_text_checks(
            coordinate_overrides={field_name: (value, excerpt)}
        )
    with pytest.raises(ValueError, match=error):
        intent.validate_request_support(request)


@pytest.mark.parametrize("time_excerpt", ["2024", "2024-01-01"])
def test_candidate_acquisition_year_matches_standalone_year_or_iso_date(
    time_excerpt: str,
) -> None:
    intent = _candidate_acquisition_intent_for_text_checks(
        coordinate_overrides={"time_start": ("2024", time_excerpt)}
    )
    intent.validate_request_support(f"{_CANDIDATE_SCOPE_REQUEST} The year is {time_excerpt}.")


@pytest.mark.parametrize(
    ("unit", "excerpt", "phrase", "error"),
    [
        ("%", "5%", "5%", None),
        ("kg", "10kg", "10kg", None),
        ("kg", "kg", "0.5kg", None),
        ("kg", "AB10kg", "AB10kg", "candidate_acquisition_value_not_in_excerpt"),
        ("kg", "10kg/m²", "10kg/m²", "candidate_acquisition_value_not_in_excerpt"),
    ],
)
def test_candidate_acquisition_unit_can_follow_a_number(
    unit: str, excerpt: str, phrase: str, error: str | None
) -> None:
    intent = _candidate_acquisition_intent_for_text_checks(
        coordinate_overrides={"measurement_unit": (unit, excerpt)}
    )
    request = f"{_CANDIDATE_SCOPE_REQUEST} The measurement note gives {phrase}."
    if error is None:
        intent.validate_request_support(request)
    else:
        with pytest.raises(ValueError, match=f"{error}:measurement_unit"):
            intent.validate_request_support(request)


def test_candidate_acquisition_metric_excerpt_accepts_sentence_punctuation() -> None:
    intent = _candidate_acquisition_intent_for_text_checks(
        coordinate_overrides={"construct_ref": ("economic.gdp", "economic.gdp.")}
    )
    intent.validate_request_support(f"{_CANDIDATE_SCOPE_REQUEST} economic.gdp.")


def test_candidate_acquisition_construct_ref_preserves_literal_user_wording() -> None:
    request = _CANDIDATE_SCOPE_REQUEST.replace("economic.gdp", "economic growth")
    normalized_id = _candidate_acquisition_intent_for_text_checks(
        coordinate_overrides={
            "construct_ref": ("economic_growth", "economic growth"),
        }
    )
    with pytest.raises(
        ValueError,
        match="candidate_acquisition_value_not_in_excerpt:construct_ref",
    ):
        normalized_id.validate_request_support(request)

    literal_term = _candidate_acquisition_intent_for_text_checks(
        coordinate_overrides={
            "construct_ref": ("economic growth", "economic growth"),
        }
    )
    literal_term.validate_request_support(request)
