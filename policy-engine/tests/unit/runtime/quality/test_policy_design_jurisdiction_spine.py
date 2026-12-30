from __future__ import annotations

# ruff: noqa: S101
import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from polisyos.runtime.quality import assurance_case as ac
from polisyos.runtime.quality.assurance_case import PolicyDesignCaseAuthorityError
from polisyos.runtime.quality.policy_design_jurisdiction_spine import (
    build_policy_design_jurisdiction_spine_boundary_record,
)
from tests._helpers.hds_quality import (
    blocking_codes,
    complete_quality_evidence,
    scorecard_for,
    sha,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


def test_jurisdiction_spine_projects_lex_ir_and_cross_graph_surfaces() -> None:
    assert hasattr(ac, "build_policy_design_jurisdiction_spine")

    spine = ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-R_multi",
        jurisdiction_spine_ref=sha("6"),
        run_id="R_multi",
        job_id="job-multi",
        tenant_id="tenant-1",
        policy_intent_ref=sha("0"),
        lex_normative_report=_multi_jurisdiction_lex_report(),
        normative_arbitration_result={
            "provenance": {"legal_report_ref": sha("a")},
            "rights_audit": [
                {
                    "right_id": "right.equal_access",
                    "status": "satisfied",
                    "binding_ref": "norm.eu.state_aid",
                    "notes": ["EU state-aid rule checked before national rollout."],
                }
            ],
            "hard_constraint_audit": [
                {
                    "constraint_id": "constraint.local_budget",
                    "status": "satisfied",
                    "notes": ["Local implementation budget authority is bounded."],
                }
            ],
        },
        cross_graph_conflicts=[
            {
                "conflict_id": "conflict.local.delivery.overlap",
                "dimension": "legal_vs_dataset",
                "severity": "medium",
                "description": "Local delivery area differs from dataset region.",
                "blocking": False,
                "resolved_status": "resolved",
            }
        ],
        runtime_authority=_runtime_authority(),
    )

    assert spine["schema_version"] == ac.POLICY_DESIGN_JURISDICTION_SPINE_SCHEMA_VERSION
    assert spine["authority_level_taxonomy"] == [
        "supranational",
        "national",
        "regional",
        "local",
    ]
    by_level = {row["authority_level"]: row for row in spine["jurisdictions"]}
    assert by_level["supranational"]["jurisdiction_id"] == "EU"
    assert by_level["national"]["jurisdiction_id"] == "UA"
    assert by_level["regional"]["hierarchy"]["parent_jurisdiction_ids"] == ["UA"]
    assert by_level["local"]["delegation"]["delegated_from"] == ["UA-30"]
    assert by_level["supranational"]["pre_emption"]["preempts"] == ["UA"]
    assert spine["projection_sources"] == {
        "lex": ["policyos.lex.normative_applicability_report.v1"],
        "ir_normative_arbitration": ["ir.normative_arbitration_result"],
        "cross_graph_conflict": ["conflict.local.delivery.overlap"],
    }
    assert {surface["surface"] for surface in spine["conflict_surfaces"]} == {
        "ir.normative_arbitration",
        "scientist.cross_graph.conflict",
    }
    assert spine["status"] == "blocked"
    assert {blocker["code"] for blocker in spine["blockers"]} == {
        "policy_design_jurisdiction_hierarchy_not_established",
        "policy_design_jurisdiction_unresolved_competence_blocker",
    }


def test_jurisdiction_spine_unresolved_competence_blocks_serious_scorecard() -> None:
    assert hasattr(ac, "build_policy_design_jurisdiction_spine")

    lex_report = _multi_jurisdiction_lex_report()
    broken_norm = deepcopy(lex_report["applied_norms"][1])
    broken_norm.pop("competence")
    broken_norm.pop("competent_authority")
    broken_norm.pop("source_authority")
    lex_report["applied_norms"] = [broken_norm]

    spine = ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-R_blocked",
        jurisdiction_spine_ref=sha("7"),
        run_id="R_hds_red_control",
        job_id="job-hds-red-control",
        tenant_id="tenant-1",
        policy_intent_ref=sha("0"),
        lex_normative_report=lex_report,
        runtime_authority=_runtime_authority(ref_char="7"),
    )
    evidence = complete_quality_evidence()
    evidence["policy_design_case"]["jurisdiction_spine"] = spine

    scorecard = scorecard_for(quality_evidence=evidence)

    assert "policy_design_jurisdiction_unresolved_competence_blocker" in blocking_codes(scorecard)


def test_jurisdiction_spine_arbitration_violation_emits_typed_blocker() -> None:
    spine = ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-R_arbitration_blocked",
        jurisdiction_spine_ref=sha("8"),
        run_id="R_arbitration_blocked",
        job_id="job-arbitration-blocked",
        tenant_id="tenant-1",
        policy_intent_ref=sha("0"),
        lex_normative_report=_multi_jurisdiction_lex_report(),
        normative_arbitration_result={
            "rights_audit": [
                {
                    "right_id": "right.equal_access",
                    "status": "violated",
                    "notes": ["Equal access check failed."],
                }
            ]
        },
        runtime_authority=_runtime_authority(ref_char="8"),
    )

    assert spine["status"] == "blocked"
    assert spine["unresolved_conflicts"][0]["code"] == (
        "policy_design_jurisdiction_unresolved_conflict_blocker"
    )
    assert {blocker["code"] for blocker in spine["blockers"]} == {
        "policy_design_jurisdiction_unresolved_conflict_blocker",
        "policy_design_jurisdiction_hierarchy_not_established",
        "policy_design_jurisdiction_unresolved_competence_blocker",
    }
    boundary = build_policy_design_jurisdiction_spine_boundary_record(spine)
    assert boundary["status"] == "blocked"
    assert boundary["producer_owner"] == "team-lex"
    assert boundary["reader_owner"] == "team-runtime-quality"
    assert boundary["record_family"] == "concept_and_jurisdiction_spine.v1"
    assert boundary["runtime_authority_envelope"]["provenance_kind"] == "runtime_blocker"
    assert {blocker["code"] for blocker in boundary["blockers"]} == {
        "policy_design_jurisdiction_unresolved_conflict_blocker",
        "policy_design_jurisdiction_hierarchy_not_established",
        "policy_design_jurisdiction_unresolved_competence_blocker",
    }

    hidden_blocker = deepcopy(spine)
    hidden_blocker["status"] = "pass"
    hidden_blocker["blockers"] = []
    hidden_boundary = build_policy_design_jurisdiction_spine_boundary_record(hidden_blocker)
    assert hidden_boundary["status"] == "failed"
    assert {issue["code"] for issue in hidden_boundary["issues"]} == {
        "policy_design_jurisdiction_spine_blocker_missing"
    }


def test_jurisdiction_spine_rejects_static_inventory_as_authority() -> None:
    assert hasattr(ac, "validate_policy_design_jurisdiction_spine")

    spine = _valid_spine()
    spine["runtime_authority_envelope"] = {
        **spine["runtime_authority_envelope"],
        "authority_role": "not_authoritative",
        "provenance_kind": "static_inventory",
        "cas_ref": None,
        "static_inventory_ref": "repo://architecture/name_registry.toml#jurisdiction",
    }

    with pytest.raises(
        PolicyDesignCaseAuthorityError,
        match="policy_design_jurisdiction_spine_static_inventory_not_authority",
    ):
        ac.validate_policy_design_jurisdiction_spine(spine)


def test_jurisdiction_spine_cannot_promote_source_declared_competence() -> None:
    spine = _valid_spine()
    spine["blockers"] = []
    spine["unresolved_conflicts"] = []
    spine["jurisdictions"][0]["competence"]["status"] = "resolved"

    validated = ac.validate_policy_design_jurisdiction_spine(spine)

    assert validated["status"] == "blocked"
    assert validated["jurisdictions"][0]["competence"]["status"] == "unresolved"
    assert validated["jurisdictions"][0]["competence"]["source_declared_status"] == "resolved"
    assert "policy_design_jurisdiction_unresolved_competence_blocker" in {
        blocker["code"] for blocker in validated["blockers"]
    }


def test_jurisdiction_level_and_parent_are_not_inferred_from_identifier() -> None:
    missing_level = ac._policy_design_jurisdiction_row_from_norm(
        {"jurisdiction": "EU-REGION-LOCAL", "hierarchy_parent_jurisdiction_ids": []},
        default_jurisdiction=None,
    )
    missing_parent = ac._policy_design_jurisdiction_row_from_norm(
        {"jurisdiction": "EU-REGION-LOCAL", "authority_level": "local"},
        default_jurisdiction=None,
    )

    assert missing_level["authority_level"] is None
    assert missing_level["hierarchy"]["status"] == "unresolved"
    assert missing_level["hierarchy"]["parent_jurisdiction_ids"] == []
    assert missing_parent["authority_level"] == "local"
    assert missing_parent["hierarchy"]["status"] == "unresolved"
    assert missing_parent["hierarchy"]["parent_jurisdiction_ids"] == []


def test_jurisdiction_projection_uses_explicit_level_and_parent_relations() -> None:
    first = ac._policy_design_jurisdiction_row_from_norm(
        {
            "jurisdiction": "DE-REGION-LOCAL",
            "authority_level": "local",
            "hierarchy_parent_jurisdiction_ids": ["DE-REGION"],
            "source_authority": "Shared Office A",
            "competent_authority": "Shared Office A",
            "competence": "eligibility intake",
            "delegated_from": ["DE-REGION"],
            "delegation_refs": ["delegation-v1"],
            "as_of": "2026-01-01",
        },
        default_jurisdiction=None,
    )
    changed_identifier_and_organ = ac._policy_design_jurisdiction_row_from_norm(
        {
            "jurisdiction": "district:west:office",
            "authority_level": "local",
            "hierarchy_parent_jurisdiction_ids": ["DE-REGION"],
            "source_authority": "Shared Office B",
            "competent_authority": "Shared Office B",
            "competence": "eligibility intake",
            "delegated_from": ["DE-REGION"],
            "delegation_refs": ["delegation-v1"],
            "as_of": "2026-01-01",
        },
        default_jurisdiction=None,
    )

    assert first["authority_level"] == changed_identifier_and_organ["authority_level"] == "local"
    assert first["hierarchy"] == changed_identifier_and_organ["hierarchy"]
    assert first["delegation"] == changed_identifier_and_organ["delegation"]
    assert first["competence"]["status"] == "unresolved"
    assert changed_identifier_and_organ["competence"]["status"] == "unresolved"
    assert first["temporal_validity"] == {"valid_from": None, "valid_to": None}
    assert changed_identifier_and_organ["temporal_validity"] == {
        "valid_from": None,
        "valid_to": None,
    }


def test_external_competence_verifier_can_close_only_its_exact_test_scope() -> None:
    class _TestLocalCompetenceVerifier:
        def verify_competence(self, **request):
            return ac.JurisdictionCompetenceReview(
                status="verified",
                action_id="test.local.issue_permit",
                jurisdiction_id="TEST-LOCAL-01",
                as_of="2026-05-17",
                authority_level="local",
                competence_scope="issue_test_permit",
                valid_from="2026-01-01",
                valid_to="2026-12-31",
                hierarchy_parent_jurisdiction_ids=(),
                hierarchy_verified=True,
                source_norm_refs=("norm.test.local.permit",),
                independent_verifier_ref="test-verifier://local-competence-1",
                evidence_refs=("test-evidence://local-permit-appointment-1",),
            )

    verifier = _TestLocalCompetenceVerifier()
    report = {
        "schema_version": "policyos.lex.normative_applicability_report.v1",
        "target_context": {
            "jurisdiction": "TEST-LOCAL-01",
            "protected_action_id": "test.local.issue_permit",
            "as_of": "2026-05-17",
        },
        "applied_norms": [
            {
                "norm_id": "norm.test.local.permit",
                "jurisdiction": "TEST-LOCAL-01",
                "authority_level": "local",
                "source_authority": "Test Local Permit Office",
                "competent_authority": "Test Local Permit Office",
                "competence": "issue_test_permit",
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
                "hierarchy_parent_jurisdiction_ids": [],
            }
        ],
    }

    spine = ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-test-local-positive",
        jurisdiction_spine_ref=sha("c"),
        run_id="R_test_local_positive",
        job_id="job-test-local-positive",
        tenant_id="tenant-test-local",
        policy_intent_ref=sha("0"),
        lex_normative_report=report,
        runtime_authority=_runtime_authority(ref_char="c"),
        competence_verifier=verifier,
    )

    assert spine["status"] == "pass"
    row = spine["jurisdictions"][0]
    assert row["competence"]["status"] == "resolved"
    assert row["hierarchy"]["status"] == "resolved"
    assert row["competence_verification"]["action_id"] == "test.local.issue_permit"
    assert row["competence_verification"]["jurisdiction_id"] == "TEST-LOCAL-01"
    assert row["competence_verification"]["as_of"] == "2026-05-17"
    validator = Draft202012Validator(
        ac.policy_design_jurisdiction_spine_json_schema(),
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )
    validator.validate(spine)
    for key in ("protected_action_id", "as_of"):
        missing = dict(spine)
        del missing[key]
        assert not validator.is_valid(missing)
        assert not validator.is_valid({**spine, key: None})
        blocked = ac.validate_policy_design_jurisdiction_spine(
            missing, competence_verifier=verifier
        )
        assert blocked["status"] == "blocked"
        validator.validate(blocked)
    assert not validator.is_valid({**spine, "as_of": "2026-02-30"})
    assert not validator.is_valid({**spine, "protected_action_id": " "})
    # The serialized review is not authority. A later consumer must obtain a
    # fresh result from the verifier owner for the same exact scope.
    assert ac.validate_policy_design_jurisdiction_spine(spine)["status"] == "blocked"


@pytest.mark.parametrize(
    ("action_id", "jurisdiction", "as_of"),
    [
        ("test.local.issue_permit", "TEST-LOCAL-02", "2026-05-17"),
        ("test.local.issue_another_permit", "TEST-LOCAL-01", "2026-05-17"),
        ("test.local.issue_permit", "TEST-LOCAL-01", "2027-05-17"),
    ],
    ids=["wrong-jurisdiction", "wrong-action", "wrong-time"],
)
def test_external_competence_review_does_not_transfer_across_scope(
    action_id: str,
    jurisdiction: str,
    as_of: str,
) -> None:
    class _FixedTestVerifier:
        def verify_competence(self, **request):
            return ac.JurisdictionCompetenceReview(
                status="verified",
                action_id="test.local.issue_permit",
                jurisdiction_id="TEST-LOCAL-01",
                as_of="2026-05-17",
                authority_level="local",
                competence_scope="issue_test_permit",
                valid_from="2026-01-01",
                valid_to="2026-12-31",
                hierarchy_parent_jurisdiction_ids=(),
                hierarchy_verified=True,
                source_norm_refs=("norm.test.local.permit",),
                independent_verifier_ref="test-verifier://local-competence-1",
                evidence_refs=("test-evidence://local-permit-appointment-1",),
            )

    report = {
        "schema_version": "policyos.lex.normative_applicability_report.v1",
        "target_context": {
            "jurisdiction": jurisdiction,
            "protected_action_id": action_id,
            "as_of": as_of,
        },
        "applied_norms": [
            {
                "norm_id": "norm.test.local.permit",
                "jurisdiction": jurisdiction,
                "authority_level": "local",
                "source_authority": "Test Local Permit Office",
                "competent_authority": "Test Local Permit Office",
                "competence": "issue_test_permit",
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
                "hierarchy_parent_jurisdiction_ids": [],
            }
        ],
    }

    spine = ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-test-local-scope-red",
        jurisdiction_spine_ref=sha("d"),
        run_id="R_test_local_scope_red",
        job_id="job-test-local-scope-red",
        tenant_id="tenant-test-local",
        policy_intent_ref=sha("0"),
        lex_normative_report=report,
        runtime_authority=_runtime_authority(ref_char="d"),
        competence_verifier=_FixedTestVerifier(),
    )

    assert spine["status"] == "blocked"
    assert spine["jurisdictions"][0]["competence"]["status"] == "unresolved"
    assert "policy_design_jurisdiction_unresolved_competence_blocker" in {
        blocker["code"] for blocker in spine["blockers"]
    }


def test_unresolved_authority_level_and_hierarchy_emit_typed_blockers() -> None:
    spine = ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-R_unresolved_structure",
        jurisdiction_spine_ref=sha("9"),
        run_id="R_unresolved_structure",
        job_id="job-unresolved-structure",
        tenant_id="tenant-1",
        policy_intent_ref=sha("0"),
        lex_normative_report={
            "schema_version": "policyos.lex.normative_applicability_report.v1",
            "target_context": {
                "jurisdiction": "TEST-LOCAL-01",
                "as_of": "2026-05-17",
            },
            "applied_norms": [{"norm_id": "norm.opaque", "jurisdiction": "opaque:identifier"}],
        },
        runtime_authority=_runtime_authority(ref_char="9"),
    )

    assert spine["status"] == "blocked"
    assert spine["jurisdictions"][0]["authority_level"] is None
    assert spine["jurisdictions"][0]["hierarchy"]["status"] == "unresolved"
    assert spine["jurisdictions"][0]["temporal_validity"] == {
        "valid_from": None,
        "valid_to": None,
    }
    assert {blocker["code"] for blocker in spine["blockers"]} >= {
        "policy_design_jurisdiction_authority_level_not_established",
        "policy_design_jurisdiction_effective_start_not_established",
        "policy_design_jurisdiction_hierarchy_not_established",
        "policy_design_jurisdiction_unresolved_competence_blocker",
    }


def test_jurisdiction_spine_fixtures_include_multijurisdiction_and_blocker_examples() -> None:
    fixture_dir = (
        REPO_ROOT / "tests" / "fixtures" / "policy_design_case" / "concept_jurisdiction_spine"
    )

    assert (
        fixture_dir / "jurisdiction_spine_multi_jurisdiction_unverified_rejected.json"
    ).is_file()
    assert (fixture_dir / "jurisdiction_spine_unresolved_competence_rejected.json").is_file()


def test_jurisdiction_spine_json_schema_lists_phase_8_2_fields() -> None:
    schema_path = (
        REPO_ROOT
        / "schemas"
        / "runtime_quality"
        / "policy_design_jurisdiction_spine_v1.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert schema == ac.policy_design_jurisdiction_spine_json_schema()
    assert {
        "authority_level_taxonomy",
        "jurisdictions",
        "conflict_surfaces",
        "unresolved_conflicts",
        "blockers",
    } <= set(schema["required"])


def _valid_spine() -> dict[str, object]:
    return ac.build_policy_design_jurisdiction_spine(
        spine_id="jurisdiction-spine-R_valid",
        jurisdiction_spine_ref=sha("6"),
        run_id="R_valid",
        job_id="job-valid",
        tenant_id="tenant-1",
        policy_intent_ref=sha("0"),
        lex_normative_report=_multi_jurisdiction_lex_report(),
        runtime_authority=_runtime_authority(),
    )


def _multi_jurisdiction_lex_report() -> dict[str, object]:
    return {
        "schema_version": "policyos.lex.normative_applicability_report.v1",
        "normative_applicability_report_ref": sha("a"),
        "target_context": {
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-17",
        },
        "applied_norms": [
            {
                "norm_id": "norm.eu.state_aid",
                "jurisdiction": "EU",
                "authority_level": "supranational",
                "source_authority": "European Commission",
                "competence": "state_aid_control",
                "competent_authority": "European Commission",
                "effective_from": "2024-01-01",
                "hierarchy_parent_jurisdiction_ids": [],
                "preempts": ["UA"],
                "preemption_rule_refs": ["norm.eu.state_aid:preemption"],
            },
            {
                "norm_id": "norm.ua.credit_eligibility",
                "jurisdiction": "UA",
                "authority_level": "national",
                "source_authority": "Verkhovna Rada",
                "competence": "national_wartime_economic_support",
                "competent_authority": "Ministry of Economy",
                "effective_from": "2024-02-01",
                "hierarchy_parent_jurisdiction_ids": [],
                "delegated_to": ["UA-30"],
            },
            {
                "norm_id": "norm.ua_30.delivery",
                "jurisdiction": "UA-30",
                "authority_level": "regional",
                "source_authority": "Kyiv Regional Military Administration",
                "competence": "regional_delivery_coordination",
                "competent_authority": "Kyiv Regional Military Administration",
                "effective_from": "2024-05-01",
                "hierarchy_parent_jurisdiction_ids": ["UA"],
                "delegated_from": ["UA"],
                "delegated_to": ["UA-30-KYIV"],
            },
            {
                "norm_id": "norm.ua_30_kyiv.office",
                "jurisdiction": "UA-30-KYIV",
                "authority_level": "local",
                "source_authority": "Kyiv City Council",
                "competence": "local_business_support_intake",
                "competent_authority": "Kyiv City Council",
                "effective_from": "2024-06-01",
                "hierarchy_parent_jurisdiction_ids": ["UA-30"],
                "delegated_from": ["UA-30"],
            },
        ],
    }


def _runtime_authority(*, ref_char: str = "6") -> dict[str, str]:
    return {
        "authority_role": "producer_authority",
        "provenance_kind": "runtime_emitted",
        "cas_ref": sha(ref_char),
        "runtime_event_ref": sha("e"),
        "same_input_closure_ref": sha("3"),
        "effective_mode_ref": sha("4"),
        "schema_compatibility_ref": sha("5"),
    }
