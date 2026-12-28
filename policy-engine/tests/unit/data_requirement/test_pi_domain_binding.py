"""PI domain candidates retain their source-bound uncertainty through data compilation."""

from __future__ import annotations

from copy import deepcopy

import pytest

from polisyos.data_requirement import DataRequirementCompiler, ScenarioDomainInputError


def _resolution(
    *,
    status: str = "unknown",
    source: str = "unresolved",
    reason_code: str = "llm_domain_not_supplied",
    user_hint: str | None = None,
    llm_candidate: str | None = None,
) -> dict[str, object]:
    return {
        "status": status,
        "source": source,
        "reason_code": reason_code,
        "user_hint": user_hint,
        "llm_candidate": llm_candidate,
        "authoritative_for": [],
        "may_not_use_for": ["domain_semantic_support", "source_authority"],
    }


def _scenario() -> dict[str, object]:
    return {
        "scenario_id": "pi-domain",
        "domain": "custom",
        "text": "Design a national credit programme for MSMEs in 2026.",
        "context": {"pi_source_sha256": "sha256:" + "a" * 64},
        "expected_evidence_contract": {
            "admissible_data_source_families": ["credit_program_registry"]
        },
    }


@pytest.mark.parametrize(
    ("resolution", "frame_status", "identity"),
    [
        (_resolution(), "candidate_unverified", None),
        (
            _resolution(status="candidate", source="user_hint", user_hint="climate"),
            "candidate_unverified",
            "climate",
        ),
        (
            _resolution(
                status="contested",
                source="user_hint",
                reason_code="domain_candidates_disagree",
                user_hint="health",
                llm_candidate="education",
            ),
            "candidate_unverified",
            "health",
        ),
        (_resolution(reason_code="llm_frame_unparseable"), "unparsed", None),
    ],
)
def test_pi_status_survives_report_and_each_spec(
    resolution: dict[str, object], frame_status: str, identity: str | None
) -> None:
    scenario = _scenario()
    if identity is not None:
        scenario["domain_identity"] = {"name": identity}
    original = deepcopy(scenario)
    report = DataRequirementCompiler().compile_for_pi_scenario(
        scenario, pi_domain_resolution=resolution, pi_frame_status=frame_status
    )
    domain = report.metadata["scenario_domain_resolution"]
    assert domain["status"] == resolution["status"]
    assert domain["routing_status"] == "resolved"
    assert domain["canonical_domain"] == "custom"
    assert domain["pi_frame_status"] == frame_status
    assert domain["pi_source_sha256"] == "sha256:" + "a" * 64
    assert domain["source_provenance"] == "consumer_asserted"
    assert domain["authoritative_for"] == []
    assert domain["pi_domain_resolution"] == resolution
    assert "policyos.data_requirement.pi_domain_resolution.v1" in report.rule_version_refs
    assert report.specs
    assert all(spec.metadata["scenario_domain_resolution"] == domain for spec in report.specs)
    assert scenario == original


def test_pi_source_reference_changes_bound_input_hash() -> None:
    first = _scenario()
    second = deepcopy(first)
    second["context"]["pi_source_sha256"] = "sha256:" + "b" * 64
    compiler = DataRequirementCompiler()
    result_a = compiler.compile_for_pi_scenario(
        first, pi_domain_resolution=_resolution(), pi_frame_status="candidate_unverified"
    )
    result_b = compiler.compile_for_pi_scenario(
        second, pi_domain_resolution=_resolution(), pi_frame_status="candidate_unverified"
    )
    assert result_a.input_content_hash != result_b.input_content_hash


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_digest",
        "invalid_digest",
        "unknown_noncustom",
        "unknown_identity",
        "candidate_without_identity",
        "candidate_wrong_identity",
        "candidate_forged_scope",
        "candidate_wrong_reason",
        "wrong_source",
        "unknown_status",
        "forged_authority",
        "missing_prohibition",
        "unexpected_field",
        "unparsed_wrong_reason",
        "candidate_unparsed_reason",
        "context_resolution_removed",
        "context_resolution_mismatch",
    ],
)
def test_pi_binding_rejects_missing_or_inconsistent_source_fields(mutation: str) -> None:
    scenario = _scenario()
    resolution = _resolution()
    frame_status = "candidate_unverified"
    context = scenario["context"]
    if mutation == "missing_digest":
        context.pop("pi_source_sha256")
    elif mutation == "invalid_digest":
        context["pi_source_sha256"] = "sha256:missing"
    elif mutation == "unknown_noncustom":
        scenario["domain"] = "fiscal"
    elif mutation == "unknown_identity":
        scenario["domain_identity"] = {"name": "invented"}
    elif mutation in {
        "candidate_without_identity",
        "candidate_wrong_identity",
        "candidate_forged_scope",
    }:
        resolution.update(status="candidate", source="user_hint", user_hint="health")
        if mutation == "candidate_wrong_identity":
            scenario["domain_identity"] = {"name": "education"}
        elif mutation == "candidate_forged_scope":
            scenario["domain_identity"] = {"name": "health", "namespace": "forged", "revision": "1"}
    elif mutation == "candidate_wrong_reason":
        resolution.update(
            status="candidate",
            source="llm_candidate",
            llm_candidate="health",
            reason_code="llm_domain_invalid",
        )
        scenario["domain_identity"] = {"name": "health"}
    elif mutation == "wrong_source":
        resolution["source"] = "user_hint"
    elif mutation == "unknown_status":
        resolution["status"] = "resolved"
    elif mutation == "forged_authority":
        resolution["authoritative_for"] = ["source_authority"]
    elif mutation == "missing_prohibition":
        resolution["may_not_use_for"] = []
    elif mutation == "unexpected_field":
        resolution["extra"] = True
    elif mutation == "unparsed_wrong_reason":
        frame_status = "unparsed"
    elif mutation == "candidate_unparsed_reason":
        resolution["reason_code"] = "llm_frame_unparseable"
    elif mutation == "context_resolution_removed":
        context["pi_domain_resolution"] = None
    else:
        context["pi_domain_resolution"] = _resolution(reason_code="llm_domain_invalid")
    with pytest.raises(ScenarioDomainInputError):
        DataRequirementCompiler().compile_for_pi_scenario(
            scenario, pi_domain_resolution=resolution, pi_frame_status=frame_status
        )


def test_pi_method_requires_explicit_domain_status() -> None:
    with pytest.raises(TypeError):
        DataRequirementCompiler().compile_for_pi_scenario(_scenario(), pi_frame_status="unparsed")
