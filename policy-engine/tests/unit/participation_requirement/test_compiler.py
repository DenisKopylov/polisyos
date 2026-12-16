from __future__ import annotations

# ruff: noqa: S101
import json
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel

from polisyos.participation_requirement import (
    ParticipationProvenanceCompiler,
    ParticipationProvenanceRecord,
    ParticipationProvenanceRequirementSpec,
    ParticipationSourceKind,
    compile_participation_requirements,
    evaluate_participation_requirement,
    participation_requirement_bundle_audit_surface,
    write_participation_requirement_bundle,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_compiler_emits_production_prevalence_spec_from_preference_claim() -> None:
    bundle = compile_participation_requirements(
        {
            "run_id": "run-w7e",
            "claims": [
                {
                    "claim_id": "claim-preference",
                    "claim_family": "preference",
                    "claim_use": "decision_support",
                    "text": "Affected MSMEs prefer the guarantee design.",
                    "authority_level": "production",
                    "population_scope": "affected_population",
                    "obligation_refs": ["obl-participation"],
                    "facet_refs": ["facet-msme"],
                }
            ],
        }
    )

    assert bundle.schema_version == "policyos.participation_requirement.bundle.v1"
    assert bundle.metadata["capability_reality_label"] == "implemented"
    assert len(bundle.requirements) == 1

    requirement = bundle.requirements[0]
    assert requirement.claim_id == "claim-preference"
    assert requirement.claim_use_requested == "prevalence"
    assert requirement.required_modes == ("survey",)
    assert requirement.minimum_provenance_class == "A_representative_population"
    assert requirement.required_sampling_frame == "scope_matched_sampling_frame"
    assert requirement.representativeness_config.methodology_owner == "team-methodology"
    assert requirement.representativeness_config.governance_owner == "team-governance"
    assert "show_participation_gaps" in requirement.public_projection_obligations
    assert "raw_transcripts_must_be_redacted" in requirement.privacy_constraints
    assert "participation_evidence_authority" in requirement.authority_boundary.may_not_use_for


def test_thin_consultation_downgrades_prevalence_without_blocking_case() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-w7e",
                "claims": [
                    {
                        "claim_id": "claim-preference",
                        "claim_family": "preference",
                        "authority_level": "production",
                        "population_scope": "affected_population",
                        "text": "Affected population preference claim.",
                    }
                ],
            }
        )
        .requirements[0]
    )
    consultation = ParticipationProvenanceRecord(
        participation_ref="participation:thin-consultation",
        claim_refs=("claim-preference",),
        source_kind=ParticipationSourceKind.CONSULTATION,
        consultation_mode="consult",
        provenance_class="C_attributable_nonrepresentative",
        representativeness_class="nonrepresentative",
        sampling_or_recruitment_frame=None,
        affected_group_map={"groups": ["self_selected_msmes"]},
        consent_redaction_state="public_summary_only",
        dissent_state="recorded",
        sponsor_disclosure="agency_sponsor_disclosed",
        limitations=("self-selected consultation; no scope-matched frame",),
        evidence_ref="sha256:" + "1" * 64,
    )

    evaluation = evaluate_participation_requirement(requirement, [consultation])

    assert evaluation.status == "downgraded"
    assert evaluation.claim_use_requested == "prevalence"
    assert evaluation.claim_use_allowed == "qualitative"
    assert evaluation.case_closeout_effect == "limited_closeout"
    assert evaluation.blocker_code is None
    assert evaluation.downgrade_reason == "nonrepresentative_for_claim_scope"
    assert evaluation.public_projection_rows[0].public_projection_effect == "show_limitation"
    assert evaluation.deficit_records[0].disposition == "publish_with_limitation"


def test_llm_speculation_cannot_satisfy_legitimacy_requirement() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-w7e",
                "claims": [
                    {
                        "claim_id": "claim-legitimacy",
                        "claim_family": "legitimacy",
                        "claim_use": "participation_legitimacy",
                        "authority_level": "governed",
                        "population_scope": "affected_population",
                        "text": "The process is legitimate for affected groups.",
                    }
                ],
            }
        )
        .requirements[0]
    )
    llm_summary = ParticipationProvenanceRecord(
        participation_ref="hypothesis-candidate:participation-summary",
        claim_refs=("claim-legitimacy",),
        source_kind=ParticipationSourceKind.LLM_SPECULATION,
        provenance_class="D_unverifiable_or_speculative",
        representativeness_class="unknown",
        affected_group_map={},
        consent_redaction_state="not_applicable_context_only",
        dissent_state="not_recorded",
        sponsor_disclosure=None,
        limitations=("LLM-generated summary without real participation provenance.",),
    )

    evaluation = evaluate_participation_requirement(requirement, [llm_summary])

    assert evaluation.status == "blocked"
    assert evaluation.claim_use_allowed == "context-only"
    assert evaluation.blocker_code == "llm_speculation_not_participation"
    assert evaluation.case_closeout_effect == "affected_claim_blocked"
    assert "participation_authority" in evaluation.authority_boundary.may_not_use_for


def test_participation_requirement_bundle_is_persisted_for_projection_replay(
    tmp_path: Path,
) -> None:
    bundle = compile_participation_requirements(
        {
            "run_id": "run-w7e",
            "claims": [
                {
                    "claim_id": "claim-preference",
                    "claim_family": "preference",
                    "claim_use": "decision_support",
                    "text": "Affected MSMEs prefer the guarantee design.",
                    "authority_level": "production",
                    "population_scope": "affected_population",
                }
            ],
        }
    )

    path = write_participation_requirement_bundle(bundle, tmp_path)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    surface = participation_requirement_bundle_audit_surface(bundle)

    assert path.name == "run-w7e-participation-requirements.json"
    assert persisted["schema_version"] == "policyos.participation_requirement.bundle.v1"
    assert persisted["runtime_event_ref"] == "event://participation-requirement/run-w7e"
    assert surface["surface"] == "participation_requirement.audit_surface"
    assert surface["summary"]["requirement_count"] == 1
    assert surface["authority_boundary"]["authoritative_for"] == [
        "participation_provenance_requirements",
        "participation_projection_preconditions",
        "participation_claim_use_downgrades",
    ]


def test_participation_consumes_capability_graph_consent_envelope_and_source_limits() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-w7e-phase5",
                "claims": [
                    {
                        "claim_id": "claim-legitimacy",
                        "claim_family": "legitimacy",
                        "claim_use": "participation_legitimacy",
                        "authority_level": "governed",
                        "population_scope": "affected_population",
                        "text": "The wartime MSME credit process is legitimate for affected groups.",
                    }
                ],
            }
        )
        .requirements[0]
    )

    evaluation = evaluate_participation_requirement(
        requirement,
        records=[],
        capability_bindings=[
            {
                "requirement_id": requirement.requirement_id,
                "status": "selected_exact",
                "authority_envelope_result": "admissible",
                "satisfies_claim_evidence": True,
                "selected_capability_ref": "capability:participation_legitimacy_signal",
                "construct_ref": "construct:civic_legitimacy_signal",
                "capability_index_ref": "capability-index:phase5",
                "construct_registry_ref": "construct-registry:v1",
                "authority_composition_rule_ref": "capability-authority-v1.0",
                "modality": ["participation_provenance", "civic_legitimacy_signal"],
                "evidence_mode": "participation_attestation",
                "metadata": {
                    "participation_ref": "participation:consultation-2022",
                    "source_kind": "consultation",
                    "provenance_class": "B_structured_deliberative_or_process",
                    "representativeness_class": "structured_subgroup_or_role",
                    "affected_group_map": {"groups": ["registered_msmes"]},
                    "consent_envelope": {
                        "consent_redaction_state": "process_safe_public_summary",
                        "source_limitations": ["self_selected_process"],
                    },
                    "sponsor_disclosure": "agency_sponsor_disclosed",
                    "dissent_state": "recorded",
                    "evidence_ref": "participation-evidence:consultation-2022",
                },
            }
        ],
    )

    row = evaluation.public_projection_rows[0]

    assert evaluation.status == "satisfied"
    assert evaluation.capability_ref == "capability:participation_legitimacy_signal"
    assert evaluation.construct_ref == "construct:civic_legitimacy_signal"
    assert evaluation.capability_index_ref == "capability-index:phase5"
    assert evaluation.construct_registry_ref == "construct-registry:v1"
    assert evaluation.authority_composition_rule_ref == "capability-authority-v1.0"
    assert evaluation.consent_envelope["consent_redaction_state"] == ("process_safe_public_summary")
    assert "self_selected_process" in evaluation.source_limitations
    assert row.evidence_ref == "participation-evidence:consultation-2022"


def test_participation_consumes_all_phase5_provenance_capability_classes() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-w7e-phase5-all-classes",
                "claims": [
                    {
                        "claim_id": "claim-legitimacy",
                        "claim_family": "legitimacy",
                        "claim_use": "participation_legitimacy",
                        "authority_level": "governed",
                        "population_scope": "affected_population",
                        "text": "The process has affected-person legitimacy.",
                    }
                ],
            }
        )
        .requirements[0]
    )
    capability_classes = {
        "participation_provenance": "capability:affected_person_process_record",
        "civic_legitimacy_signal": "capability:civic_legitimacy_signal",
        "value_choice_provenance": "capability:value_choice_record",
    }

    for construct, capability_ref in capability_classes.items():
        evaluation = evaluate_participation_requirement(
            requirement,
            records=[],
            capability_bindings=[
                {
                    "requirement_id": requirement.requirement_id,
                    "status": "selected_exact",
                    "authority_envelope_result": "admissible",
                    "satisfies_claim_evidence": True,
                    "selected_capability_ref": capability_ref,
                    "construct_ref": f"construct:{construct}",
                    "capability_index_ref": "capability-index:phase5",
                    "construct_registry_ref": "construct-registry:v1",
                    "authority_composition_rule_ref": "capability-authority-v1.0",
                    "modality": [construct],
                    "evidence_mode": "participation_attestation",
                    "metadata": {
                        "participation_ref": "participation:consultation-2022",
                        "source_kind": "consultation",
                        "provenance_class": "B_structured_deliberative_or_process",
                        "representativeness_class": "structured_subgroup_or_role",
                        "affected_group_map": {"groups": ["registered_msmes"]},
                        "consent_envelope": {
                            "consent_redaction_state": "process_safe_public_summary",
                            "source_limitations": [f"{construct}_source_limit"],
                        },
                        "sponsor_disclosure": "agency_sponsor_disclosed",
                        "dissent_state": "recorded",
                        "evidence_ref": f"participation-evidence:{construct}",
                    },
                }
            ],
        )

        assert evaluation.status == "satisfied"
        assert evaluation.capability_ref == capability_ref
        assert evaluation.construct_ref == f"construct:{construct}"
        assert evaluation.consent_envelope["consent_redaction_state"] == (
            "process_safe_public_summary"
        )
        assert f"{construct}_source_limit" in evaluation.source_limitations


def test_absent_participation_capability_emits_typed_limitation_not_silent_pass() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-w7e-phase5-missing",
                "claims": [
                    {
                        "claim_id": "claim-legitimacy",
                        "claim_family": "legitimacy",
                        "claim_use": "participation_legitimacy",
                        "authority_level": "governed",
                        "population_scope": "affected_population",
                        "text": "The process is legitimate.",
                    }
                ],
            }
        )
        .requirements[0]
    )

    evaluation = evaluate_participation_requirement(requirement, records=[])

    assert evaluation.status == "missing"
    assert evaluation.blocker_code == "participation_provenance_missing"
    assert evaluation.metadata["typed_limitation"] == "participation_evidence_absent"


def _claim_requirement(claim_id: str) -> ParticipationProvenanceRequirementSpec:
    return (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-claim-selection",
                "claims": [
                    {
                        "claim_id": claim_id,
                        "claim_family": "legitimacy",
                        "claim_use": "participation_legitimacy",
                        "authority_level": "governed",
                        "population_scope": "affected_population",
                        "text": "The process is legitimate for affected groups.",
                    }
                ],
            }
        )
        .requirements[0]
    )


def _record_for_claim(claim_id: str, suffix: str) -> ParticipationProvenanceRecord:
    return ParticipationProvenanceRecord(
        participation_ref=f"participation:{suffix}",
        claim_refs=(claim_id,),
        source_kind=ParticipationSourceKind.CONSULTATION,
        provenance_class="B_structured_deliberative_or_process",
        representativeness_class="structured_subgroup_or_role",
        affected_group_map={"groups": ["affected_people"]},
        consent_redaction_state="process_safe_public_summary",
        dissent_state="recorded",
        evidence_ref=f"participation-evidence:{suffix}",
        source_limitations=("source_limited",),
    )


def test_unrelated_claim_record_is_missing_and_cannot_supply_public_evidence() -> None:
    requirement = _claim_requirement("claim-a")
    foreign_record = _record_for_claim("claim-b", "claim-b")

    evaluation = evaluate_participation_requirement(requirement, [foreign_record])

    assert evaluation.status == "missing"
    assert evaluation.blocker_code == "participation_provenance_missing"
    assert evaluation.case_closeout_effect == "affected_claim_blocked"
    assert evaluation.participation_ref is None
    row = evaluation.public_projection_rows[0]
    assert row.public_projection_effect == "show_participation_gap"
    assert row.source_kind == "missing"
    assert row.evidence_ref == f"participation_requirement:{requirement.requirement_id}"
    assert "participation-evidence:claim-b" not in str(evaluation.model_dump(mode="json"))


def test_unrelated_record_order_does_not_change_unique_claim_bound_selection() -> None:
    requirement = _claim_requirement("claim-a")
    unrelated = _record_for_claim("claim-b", "claim-b")
    matching = _record_for_claim("claim-a", "claim-a")

    with_unrelated_first = evaluate_participation_requirement(requirement, [unrelated, matching])
    with_matching_first = evaluate_participation_requirement(requirement, [matching, unrelated])

    assert with_unrelated_first.status == "satisfied"
    assert with_unrelated_first.model_dump(mode="json") == with_matching_first.model_dump(
        mode="json"
    )
    assert with_unrelated_first.participation_ref == "participation:claim-a"
    assert with_unrelated_first.public_projection_rows[0].evidence_ref == (
        "participation-evidence:claim-a"
    )


def test_multiple_claim_bound_records_fail_closed_independent_of_order() -> None:
    requirement = _claim_requirement("claim-a")
    first = _record_for_claim("claim-a", "first")
    second = _record_for_claim("claim-a", "second")

    forward = evaluate_participation_requirement(requirement, [first, second])
    reverse = evaluate_participation_requirement(requirement, [second, first])

    assert forward.status == "missing"
    assert forward.blocker_code == "participation_provenance_ambiguous"
    assert forward.case_closeout_effect == "affected_claim_blocked"
    assert forward.claim_use_allowed == "context-only"
    assert forward.participation_ref is None
    assert forward.public_projection_rows[0].public_projection_effect == "show_participation_gap"
    assert forward.model_dump(mode="json") == reverse.model_dump(mode="json")
    assert forward.metadata["candidate_carrier"]["candidate_refs"] == [
        "evidence_ref:participation-evidence:first",
        "evidence_ref:participation-evidence:second",
        "participation_ref:participation:first",
        "participation_ref:participation:second",
    ]


def _complete_capability_binding(
    requirement: ParticipationProvenanceRequirementSpec,
) -> dict[str, Any]:
    return {
        "requirement_id": requirement.requirement_id,
        "status": "selected_exact",
        "authority_envelope_result": "admissible",
        "satisfies_claim_evidence": True,
        "selected_capability_ref": "capability:participation_legitimacy_signal",
        "construct_ref": "construct:civic_legitimacy_signal",
        "capability_index_ref": "capability-index:phase5",
        "construct_registry_ref": "construct-registry:v1",
        "authority_composition_rule_ref": "capability-authority-v1.0",
        "modality": ["participation_provenance", "civic_legitimacy_signal"],
        "evidence_mode": "participation_attestation",
        "limitations": ["binding_candidate_limit"],
        "metadata": {
            "participation_ref": "participation:consultation-2022",
            "source_kind": "consultation",
            "provenance_class": "B_structured_deliberative_or_process",
            "representativeness_class": "structured_subgroup_or_role",
            "affected_group_map": {"groups": ["registered_msmes"]},
            "source_limitations": ["source_limit"],
            "consent_envelope": {
                "consent_redaction_state": "process_safe_public_summary",
                "source_limitations": ["consent_limit"],
            },
            "sponsor_disclosure": "agency_sponsor_disclosed",
            "dissent_state": "recorded",
            "evidence_ref": "participation-evidence:consultation-2022",
        },
    }


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("participation_ref", ("metadata", "participation_ref")),
        ("evidence_ref", ("metadata", "evidence_ref")),
        ("source_kind", ("metadata", "source_kind")),
        ("provenance_class", ("metadata", "provenance_class")),
        ("representativeness_class", ("metadata", "representativeness_class")),
        ("consent_redaction_state", ("metadata", "consent_envelope", "consent_redaction_state")),
        ("dissent_state", ("metadata", "dissent_state")),
    ],
)
def test_incomplete_capability_provenance_is_carried_as_a_limitation(
    field: str, path: tuple[str, ...]
) -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    cursor = binding
    for key in path[:-1]:
        cursor = cursor[key]
    del cursor[path[-1]]

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )

    assert evaluation.status == "missing"
    assert evaluation.blocker_code == "participation_provenance_incomplete"
    assert evaluation.case_closeout_effect == "affected_claim_blocked"
    assert evaluation.participation_ref is None
    assert evaluation.capability_ref is None
    assert "participation_requirement:" + requirement.requirement_id == (
        evaluation.public_projection_rows[0].evidence_ref
    )
    assert field in evaluation.metadata["candidate_carrier"]["candidates"][0]["missing_fields"]
    assert f"participation_provenance_not_established:{field}" in (
        evaluation.public_projection_rows[0].limitations
    )
    assert (
        "capability_ref:capability:participation_legitimacy_signal"
        in (evaluation.metadata["candidate_carrier"]["candidate_refs"])
    )
    candidate = evaluation.metadata["candidate_carrier"]["candidates"][0]
    candidate_refs = evaluation.metadata["candidate_carrier"]["candidate_refs"]
    if field == "evidence_ref":
        assert "evidence_ref" in candidate["missing_fields"]
        assert candidate["reported_fields"]["evidence_ref"] is None
        assert "evidence_ref:participation-evidence:consultation-2022" not in candidate_refs
    else:
        assert "evidence_ref:participation-evidence:consultation-2022" in candidate_refs
    assert "source_limit" in evaluation.source_limitations
    assert "consent_limit" in evaluation.source_limitations
    assert "source_limit" in evaluation.public_projection_rows[0].limitations
    assert "consent_limit" in evaluation.public_projection_rows[0].limitations
    assert "binding_candidate_limit" in evaluation.public_projection_rows[0].limitations
    assert "process_safe_public_summary" not in str(evaluation.consent_envelope)


@pytest.mark.parametrize(
    ("field", "path", "value"),
    [
        ("source_kind", ("metadata", "source_kind"), "unknown_source"),
        ("provenance_class", ("metadata", "provenance_class"), "unknown_class"),
        ("representativeness_class", ("metadata", "representativeness_class"), "unknown_class"),
        (
            "consent_redaction_state",
            ("metadata", "consent_envelope", "consent_redaction_state"),
            "unknown",
        ),
    ],
)
def test_invalid_capability_provenance_is_not_coerced_to_a_default(
    field: str, path: tuple[str, ...], value: str
) -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    cursor = binding
    for key in path[:-1]:
        cursor = cursor[key]
    cursor[path[-1]] = value

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )

    assert evaluation.status == "missing"
    assert evaluation.blocker_code == "participation_provenance_incomplete"
    assert field in evaluation.metadata["candidate_carrier"]["candidates"][0]["invalid_fields"]
    assert f"participation_provenance_invalid:{field}" in (
        evaluation.public_projection_rows[0].limitations
    )


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("participation_ref", ("metadata", "participation_ref")),
        ("evidence_ref", ("metadata", "evidence_ref")),
        ("source_kind", ("metadata", "source_kind")),
        ("provenance_class", ("metadata", "provenance_class")),
        ("representativeness_class", ("metadata", "representativeness_class")),
        ("consent_redaction_state", ("metadata", "consent_envelope", "consent_redaction_state")),
        ("dissent_state", ("metadata", "dissent_state")),
    ],
)
def test_explicit_null_provenance_is_invalid_not_omitted(field: str, path: tuple[str, ...]) -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    cursor = binding
    for key in path[:-1]:
        cursor = cursor[key]
    cursor[path[-1]] = None
    if field == "consent_redaction_state":
        binding["metadata"]["consent_redaction_state"] = "process_safe_public_summary"

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    candidate = evaluation.metadata["candidate_carrier"]["candidates"][0]
    assert evaluation.status == "missing"
    assert field in candidate["invalid_fields"]
    assert field not in candidate["missing_fields"]


def test_explicit_null_survives_capability_model_serialization() -> None:
    class ConsentEnvelope(BaseModel):
        consent_redaction_state: str | None = None
        source_limitations: tuple[str, ...] = ()

    class BindingMetadata(BaseModel):
        participation_ref: str | None = None
        evidence_ref: str | None = None
        source_kind: str | None = None
        provenance_class: str | None = None
        representativeness_class: str | None = None
        dissent_state: str | None = None
        consent_envelope: ConsentEnvelope

    class BindingPayload(BaseModel):
        requirement_id: str
        status: str
        authority_envelope_result: str
        satisfies_claim_evidence: bool
        selected_capability_ref: str
        modality: list[str]
        evidence_mode: str
        metadata: BindingMetadata

    requirement = _claim_requirement("claim-a")
    binding_data = _complete_capability_binding(requirement)
    binding_data["metadata"]["consent_envelope"]["consent_redaction_state"] = None
    binding = BindingPayload.model_validate(binding_data)

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    candidate = evaluation.metadata["candidate_carrier"]["candidates"][0]
    assert "consent_redaction_state" in candidate["invalid_fields"]
    assert "consent_redaction_state" not in candidate["missing_fields"]


@pytest.mark.parametrize("consent_state", [False, {}])
def test_malformed_consent_value_is_invalid_not_truthy(consent_state: object) -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    binding["metadata"]["consent_envelope"]["consent_redaction_state"] = consent_state

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    candidate = evaluation.metadata["candidate_carrier"]["candidates"][0]
    assert evaluation.status == "missing"
    assert "consent_redaction_state" in candidate["invalid_fields"]
    assert candidate["reported_fields"]["consent_redaction_state"] is None


@pytest.mark.parametrize(
    "consent_state",
    [
        "withdrawn",
        "denied",
        "new_unmapped_state",
        "public_summary_only",
        "redacted_microdata",
        "not_applicable_context_only",
    ],
)
def test_unmapped_or_refused_consent_is_retained_only_as_a_candidate(
    consent_state: str,
) -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    binding["metadata"]["consent_envelope"]["consent_redaction_state"] = consent_state

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    candidate = evaluation.metadata["candidate_carrier"]["candidates"][0]
    assert evaluation.status == "missing"
    assert "consent_redaction_state" in candidate["invalid_fields"]
    assert candidate["reported_fields"]["consent_redaction_state"] == consent_state
    assert "participation_consent_state_not_supported_for_requirement" in (
        evaluation.public_projection_rows[0].limitations
    )
    assert "participation_capability_binding_not_claim_admissible" not in (candidate["limitations"])


@pytest.mark.parametrize(
    ("status", "authority", "satisfies"),
    [
        ("selected_proxy_with_limitation", "limited", False),
        ("selected_exact", "limited", True),
        ("missing", "blocked", False),
        ("blocked_authority_boundary", "blocked", False),
        ("selected_exact", "admissible", False),
        ("unrecognized_status", "admissible", True),
    ],
)
def test_ineligible_capability_binding_cannot_admit_populated_provenance(
    status: str, authority: str, satisfies: bool
) -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    binding["status"] = status
    binding["authority_envelope_result"] = authority
    binding["satisfies_claim_evidence"] = satisfies
    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )

    assert evaluation.status == "missing"
    assert evaluation.participation_ref is None
    assert evaluation.blocker_code == "participation_provenance_incomplete"
    assert "participation_capability_binding_not_claim_admissible" in (
        evaluation.public_projection_rows[0].limitations
    )


def test_nonempty_binding_blocked_reasons_refuse_claim_evidence_use() -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    binding["blocked_reasons"] = ["rights_boundary"]

    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )

    assert evaluation.status == "missing"
    assert (
        "blocked_reasons"
        in (evaluation.metadata["candidate_carrier"]["candidates"][0]["invalid_fields"])
    )
    assert evaluation.participation_ref is None


def test_capability_binding_requires_coherent_claim_scope_not_generic_construct() -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    binding.pop("requirement_id")
    binding["construct_ref"] = "construct:civic_legitimacy_signal"

    unscoped = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    assert unscoped.status == "missing"
    assert unscoped.blocker_code == "participation_provenance_missing"

    binding["target_claim_ids"] = ["claim-b"]
    wrong_claim = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    assert wrong_claim.status == "missing"
    assert wrong_claim.blocker_code == "participation_provenance_missing"

    binding["target_claim_ids"] = [requirement.claim_id]
    for scope in ({}, {"run_id": "other-run"}, {"run_id": None}):
        unbound = evaluate_participation_requirement(
            requirement, records=[], capability_bindings=[{**binding, **scope}]
        )
        assert unbound.status == "missing"
        assert unbound.participation_ref is None
    binding["run_id"] = requirement.run_id
    matching_claim = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    assert matching_claim.status == "satisfied"
    assert matching_claim.claim_id == requirement.claim_id


def test_binding_marker_cannot_replace_missing_evidence_admission() -> None:
    requirement = _claim_requirement("claim-a")
    binding = _complete_capability_binding(requirement)
    del binding["satisfies_claim_evidence"]
    evaluation = evaluate_participation_requirement(
        requirement, records=[], capability_bindings=[binding]
    )
    assert evaluation.status == "missing"
    assert evaluation.participation_ref is None
    (candidate,) = evaluation.metadata["candidate_carrier"]["candidates"]
    assert "satisfies_claim_evidence" in candidate["missing_fields"]

    binding["satisfies_claim_evidence"] = True
    binding["claim_id"] = "other-claim"
    assert (
        evaluate_participation_requirement(
            requirement, records=[], capability_bindings=[binding]
        ).status
        == "missing"
    )
