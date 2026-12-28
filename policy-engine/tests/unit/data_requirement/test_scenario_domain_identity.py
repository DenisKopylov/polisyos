"""Ensure candidate domains remain distinct through requirement compilation."""

from __future__ import annotations

import pytest

from polisyos.data_requirement.compiler import DataRequirementCompiler, ScenarioDomainInputError
from polisyos.ir.governance.problem_frame import PolicyDomainIdentity


def _scenario(namespace: str) -> dict[str, object]:
    return {
        "scenario_id": "same-case",
        "text": "Improve access to service for the affected population.",
        "domain": "new service",
        "domain_identity": {"namespace": namespace, "name": "service", "revision": "v1"},
        "expected_evidence_contract": {"admissible_data_source_families": ["datasets"]},
    }


def test_equal_short_names_have_distinct_scoped_requirements_and_report() -> None:
    compiler = DataRequirementCompiler()
    health = compiler.compile_for_scenario(_scenario("health"))
    transport = compiler.compile_for_scenario(_scenario("transport"))
    assert health.scenario_id == transport.scenario_id == "same-case"
    first = health.metadata["scenario_domain_resolution"]
    second = transport.metadata["scenario_domain_resolution"]
    assert first["candidate_identity"]["name"] == second["candidate_identity"]["name"]
    assert first["candidate_identity_ref"] != second["candidate_identity_ref"]
    assert first["candidate_identity_status"] == "candidate_only"
    assert first["status"] == "unresolved"
    assert first["rule_version_ref"] == "policyos.data_requirement.scenario_domain.v2"
    assert first["rule_version_ref"] in health.rule_version_refs
    assert health.run_id != transport.run_id
    assert health.input_content_hash != transport.input_content_hash
    assert health.specs and transport.specs
    assert {item.requirement_id for item in health.specs}.isdisjoint(
        {item.requirement_id for item in transport.specs}
    )
    assert all(
        item.metadata["scenario_domain_resolution"]["candidate_identity_ref"]
        == first["candidate_identity_ref"]
        for item in health.specs
    )
    assert health.requirement_basis.basis_grade == "consumer_asserted"

    historic = compiler.compile_for_scenario(
        {key: value for key, value in _scenario("health").items() if key != "domain_identity"}
    )
    historic_rule = historic.metadata["scenario_domain_resolution"]["rule_version_ref"]
    assert historic_rule == "policyos.data_requirement.scenario_domain.v1"
    assert historic_rule in historic.rule_version_refs


def test_translated_label_does_not_change_identity_or_make_it_authoritative() -> None:
    left = PolicyDomainIdentity(namespace="health", name="service", revision="v1")
    translated = PolicyDomainIdentity(
        namespace="health", name="service", revision="v1", labels={"ru": "услуга"}
    )
    assert left.candidate_ref() == translated.candidate_ref()
    assert (
        left.candidate_ref()
        != PolicyDomainIdentity(namespace="health", name="service", revision="v2").candidate_ref()
    )


@pytest.mark.parametrize("identity", [None, "service", {}, {"name": "service", "namespace": "x"}])
def test_invalid_identity_refuses_before_compilation(identity: object) -> None:
    with pytest.raises(ScenarioDomainInputError):
        DataRequirementCompiler().compile_for_scenario(
            {"scenario_id": "s", "text": "Question", "domain_identity": identity}
        )
