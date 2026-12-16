from __future__ import annotations

# ruff: noqa: S101
from polisyos.participation_requirement import (
    ParticipationProvenanceCompiler,
    ParticipationProvenanceRecord,
    ParticipationSourceKind,
)
from polisyos.runtime.quality.producer_pipeline import run_requirement_spec_producer_pipeline


def test_foreign_claim_participation_record_blocks_the_real_requirement_pipeline() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-participation-pipeline",
                "claims": [
                    {
                        "claim_id": "claim-a",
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
    foreign_record = ParticipationProvenanceRecord(
        participation_ref="participation:claim-b",
        claim_refs=("claim-b",),
        source_kind=ParticipationSourceKind.CONSULTATION,
        provenance_class="B_structured_deliberative_or_process",
        representativeness_class="structured_subgroup_or_role",
        affected_group_map={"groups": ["affected_people"]},
        consent_redaction_state="process_safe_public_summary",
        dissent_state="recorded",
        evidence_ref="participation-evidence:claim-b",
    )

    report = run_requirement_spec_producer_pipeline(
        run_id=requirement.run_id,
        job_id="job-participation-pipeline",
        tenant_id="tenant-participation",
        request_ref="request:participation-pipeline",
        authority_profile="research",
        spine_context={"canonical_concept_refs": ["concept:participation-legitimacy"]},
        claims=[{"claim_id": requirement.claim_id, "claim_family": "legitimacy"}],
        participation_provenance_requirement_specs=[requirement],
        participation_records=[foreign_record],
    )

    participation = report["compiled_requirement_interfaces"]["participation"]
    assert participation["status"] == "blocked"
    assert participation["summary"] == {"satisfied": 0, "downgraded": 0, "blocked": 1}
    assert participation["evaluations"][0]["status"] == "missing"
    assert participation["evaluations"][0]["blocker_code"] == ("participation_provenance_missing")


def test_ineligible_selected_capability_cannot_satisfy_pipeline_participation() -> None:
    requirement = (
        ParticipationProvenanceCompiler()
        .compile(
            {
                "run_id": "run-participation-blocked-binding",
                "claims": [
                    {
                        "claim_id": "claim-a",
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
    blocked_binding = {
        "requirement_id": requirement.requirement_id,
        "status": "blocked_authority_boundary",
        "authority_envelope_result": "blocked",
        "satisfies_claim_evidence": False,
        "selected_capability_ref": "capability:participation_legitimacy_signal",
        "modality": ["participation_provenance"],
        "evidence_mode": "participation_attestation",
        "metadata": {
            "participation_ref": "participation:claim-a",
            "evidence_ref": "participation-evidence:claim-a",
            "source_kind": "consultation",
            "provenance_class": "B_structured_deliberative_or_process",
            "representativeness_class": "structured_subgroup_or_role",
            "consent_envelope": {"consent_redaction_state": "process_safe_public_summary"},
            "dissent_state": "recorded",
        },
    }

    report = run_requirement_spec_producer_pipeline(
        run_id=requirement.run_id,
        job_id="job-participation-blocked-binding",
        tenant_id="tenant-participation",
        request_ref="request:participation-blocked-binding",
        authority_profile="research",
        spine_context={"canonical_concept_refs": ["concept:participation-legitimacy"]},
        claims=[{"claim_id": requirement.claim_id, "claim_family": "legitimacy"}],
        participation_provenance_requirement_specs=[requirement],
        capability_bindings=[blocked_binding],
    )

    participation = report["compiled_requirement_interfaces"]["participation"]
    evaluation = participation["evaluations"][0]
    assert participation["status"] == "blocked"
    assert evaluation["status"] == "missing"
    assert evaluation["participation_ref"] is None
    assert evaluation["blocker_code"] == "participation_provenance_incomplete"
