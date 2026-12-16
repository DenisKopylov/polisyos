from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pathlib import Path

# ruff: noqa: S101
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import from_canonical_bytes
from polisyos.runtime.quality.rule_evolution import (
    build_rule_evolution_registry,
    logic_hash_for_rule,
)
from polisyos.runtime.quality.rule_replay_engine import (
    C33_RULE_CHANGE_CLASS_TABLE,
    RULE_REPLAY_COMPARISON_SCHEMA_VERSION,
    RULE_REPLAY_EXECUTION_SCHEMA_VERSION,
    build_rule_replay_comparison_report,
    persist_rule_replay_comparison_report,
    replay_under_new_rules,
    replay_under_original_rules,
)
from polisyos.scientist.methods.research_dag.builder import ResearchDAGBuilder
from polisyos.scientist.methods.research_dag.models import (
    ResearchDAGArtifact,
    ResearchNodeType,
)


def _sha(char: str) -> str:
    return "sha256:" + char * 64


def _registry(
    *,
    version: str,
    threshold: float,
    requirement_id: str = "req.credit_support",
    previous_registry: dict[str, Any] | None = None,
    change_class: str | None = None,
) -> dict[str, Any]:
    return build_rule_evolution_registry(
        registry_id=f"rule-registry-{version}",
        version=version,
        effective_at=f"{version}-01T00:00:00+00:00".replace(".", "-"),
        previous_registry=previous_registry,
        rule_refs=[
            {
                "requirement_id": requirement_id,
                "logic": {
                    "predicate": "liquidity_gap_ratio",
                    "field": "liquidity_gap_ratio",
                    "operator": ">=",
                    "threshold": threshold,
                },
                "taxonomy_refs": ["taxonomy.policy_obligation.v1"],
                "authority_purpose": "admissibility",
                "rule_version": version,
                "public_revalidation_effect": change_class,
                "provenance_ref": _sha("a"),
            }
        ],
        taxonomy_refs=[
            {
                "taxonomy_id": "taxonomy.policy_obligation",
                "version": version,
                "ref": _sha("b"),
            }
        ],
        alias_remaps=(
            [
                {
                    "from_requirement_id": "req.credit_support",
                    "to_requirement_id": requirement_id,
                    "reason": "Tightened admissibility threshold.",
                }
            ]
            if previous_registry and requirement_id != "req.credit_support"
            else []
        ),
        evidence_ref=_sha("c" if previous_registry is None else "d"),
        runtime_event_ref=f"event://rule-evolution/{version}",
    )


def _research_dag() -> ResearchDAGArtifact:
    builder = ResearchDAGBuilder(
        run_id="run-rule-replay-1",
        workflow_id="policy_design_case_replay",
    )
    builder.add_node(
        node_type=ResearchNodeType.QUESTION,
        producer="test",
        summary="Closed PDC replay question.",
    )
    builder.add_node(
        node_type=ResearchNodeType.SYNTHESIS,
        producer="runtime-quality",
        summary="Claim closed under admissibility rule.",
        claim_ids=["claim_credit_gap"],
    )
    return builder.artifact()


def _closed_case() -> dict[str, Any]:
    registry = _registry(version="2026.05", threshold=0.2)
    logic_hash = registry["rule_refs"][0]["logic_hash"]
    return {
        "case_id": "pdc-closed-credit-001",
        "case_status": "closed",
        "closed_at": "2026-05-24T10:00:00+00:00",
        "rule_evolution_registry": registry,
        "research_dag": _research_dag(),
        "claims": [
            {
                "claim_id": "claim_credit_gap",
                "scenario_requirement_refs": ["req.credit_support"],
                "facts": {"liquidity_gap_ratio": 0.25},
            }
        ],
        "closed_semantic_outputs": [
            {
                "claim_id": "claim_credit_gap",
                "requirement_id": "req.credit_support",
                "current_requirement_id": "req.credit_support",
                "rule_id": "req.credit_support",
                "logic_hash": logic_hash,
                "taxonomy_refs": ["taxonomy.policy_obligation.v1"],
                "authority_purpose": "admissibility",
                "evaluation_status": "admissible",
                "passed": True,
                "observed_value": 0.25,
                "operator": ">=",
                "threshold": 0.2,
                "reason": "observed_value_satisfies_threshold",
            }
        ],
    }


def _stricter_change_record(old_registry: dict[str, Any]) -> dict[str, Any]:
    new_registry = _registry(
        version="2026.07",
        threshold=0.35,
        requirement_id="req.credit_support.v2",
        previous_registry=old_registry,
        change_class="stricter_admissibility",
    )
    return {
        "change_id": "rule-change-2026-07-credit-support",
        "change_class": "stricter_admissibility",
        "changed_at": "2026-07-01T00:00:00+00:00",
        "from_rule_registry": old_registry,
        "to_rule_registry": new_registry,
        "affected_requirement_ids": [
            "req.credit_support",
            "req.credit_support.v2",
        ],
        "public_rationale": "Production threshold tightened after evidence review.",
    }


def test_replay_under_original_rules_reproduces_closed_semantic_outputs() -> None:
    closed_case = _closed_case()
    change_record = _stricter_change_record(closed_case["rule_evolution_registry"])

    replay = replay_under_original_rules(
        closed_case,
        change_record,
        replay_time="2026-07-02T00:00:00+00:00",
    )

    assert replay["schema_version"] == RULE_REPLAY_EXECUTION_SCHEMA_VERSION
    assert replay["replay_mode"] == "original_rules"
    assert replay["semantic_replay_status"] == "match"
    assert replay["reproduces_closed_outputs"] is True
    assert replay["semantic_outputs"] == closed_case["closed_semantic_outputs"]
    assert replay["research_replay"]["steps"][-1]["claim_ids"] == ["claim_credit_gap"]
    assert replay["rule_evolution_replay_context"]["replay_mode"] == "original_logic"


def test_original_replay_fails_closed_when_closed_outputs_do_not_match() -> None:
    closed_case = _closed_case()
    closed_case["closed_semantic_outputs"] = deepcopy(closed_case["closed_semantic_outputs"])
    closed_case["closed_semantic_outputs"][0]["evaluation_status"] = "blocked"
    change_record = _stricter_change_record(closed_case["rule_evolution_registry"])

    replay = replay_under_original_rules(
        closed_case,
        change_record,
        replay_time="2026-07-02T00:00:00+00:00",
    )

    assert replay["semantic_replay_status"] == "mismatch"
    assert replay["reproduces_closed_outputs"] is False
    assert {issue["code"] for issue in replay["issues"]} == {"closed_rule_replay_output_mismatch"}


@pytest.mark.parametrize(
    "registry_field", ["to_rule_registry", "current_rule_registry", "rule_evolution_registry"]
)
def test_replay_under_new_rules_exposes_changed_admissibility(registry_field: str) -> None:
    closed_case = _closed_case()
    change_record = _stricter_change_record(closed_case["rule_evolution_registry"])
    change_record[registry_field] = change_record.pop("to_rule_registry")

    replay = replay_under_new_rules(
        closed_case,
        change_record,
        replay_time="2026-07-02T00:00:00+00:00",
    )

    assert replay["schema_version"] == RULE_REPLAY_EXECUTION_SCHEMA_VERSION
    assert replay["replay_mode"] == "new_rules"
    assert replay["semantic_replay_status"] == "changed_from_closed_outputs"
    assert replay["semantic_outputs"][0]["requirement_id"] == "req.credit_support"
    assert replay["semantic_outputs"][0]["current_requirement_id"] == ("req.credit_support.v2")
    assert replay["semantic_outputs"][0]["evaluation_status"] == "blocked"
    assert replay["semantic_outputs"][0]["threshold"] == 0.35


def test_comparison_report_triggers_mandatory_revalidation_and_claim_lifecycle(
    tmp_path: Path,
) -> None:
    closed_case = _closed_case()
    change_record = _stricter_change_record(closed_case["rule_evolution_registry"])

    report = build_rule_replay_comparison_report(
        closed_case,
        change_record,
        replay_time="2026-07-02T00:00:00+00:00",
    )

    assert report["schema_version"] == RULE_REPLAY_COMPARISON_SCHEMA_VERSION
    assert report["status"] == "mandatory_revalidation_required"
    assert report["comparison"]["changed_claim_ids"] == ["claim_credit_gap"]
    assert report["comparison"]["changed_requirement_ids"] == ["req.credit_support"]
    assert report["revalidation_trigger"]["change_class"] == "stricter_admissibility"
    assert report["revalidation_trigger"]["mandatory_revalidation"] is True
    assert report["revalidation_trigger"]["public_effect"] == "mandatory_revalidation"
    assert report["public_comparison_report"]["silent_upgrade_allowed"] is False
    assert report["public_comparison_report"]["closed_case_historical_meaning"] == ("preserved")

    lifecycle_report = report["lifecycle_reissue_report"]
    assert lifecycle_report["public_revision_state"]["affected_claim_ids"] == ["claim_credit_gap"]
    assert lifecycle_report["public_revision_state"]["unaffected_claim_ids"] == []
    assert lifecycle_report["claim_revision_states"][0]["lifecycle_action"] == ("partial_reissue")
    assert lifecycle_report["claim_revision_states"][0]["public_revision_status"] == (
        "revalidation_required"
    )

    cas_root = tmp_path / "cas"
    ref = persist_rule_replay_comparison_report(report, store=FileSystemCAS(cas_root))
    assert from_canonical_bytes(FileSystemCAS(cas_root).get_bytes(ref.artifact_id)) == report


@pytest.mark.parametrize(
    ("missing", "change_class"),
    [
        pytest.param("registry", "stricter_admissibility", id="selected-current-withdrawn"),
        pytest.param("registry_type", "editorial", id="malformed-current-under-editorial"),
        pytest.param("rule_refs", "stricter_admissibility", id="registry-body-missing"),
    ],
)
def test_current_registry_nonreceipt_does_not_erase_original_replay(
    tmp_path: Path, missing: str, change_class: str
) -> None:
    closed_case = _closed_case()
    original_registry = closed_case["rule_evolution_registry"]
    change = _stricter_change_record(original_registry)
    change["change_class"] = change_class
    if missing == "registry":
        del change["to_rule_registry"]
    elif missing == "registry_type":
        change["to_rule_registry"] = "not a registry"
    else:
        del change["to_rule_registry"]["rule_refs"]

    report = build_rule_replay_comparison_report(
        closed_case, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    original = report["original_replay"]
    assert original["semantic_replay_status"] == "match"
    assert original["semantic_outputs"] == closed_case["closed_semantic_outputs"]
    assert original["rule_registry_ref"] == original_registry["rule_registry_ref"]
    context = original["rule_evolution_replay_context"]
    assert context["replay_mode"] == "original_logic"
    assert context["original_rule_registry_ref"] == original_registry["rule_registry_ref"]
    assert context["current_rule_registry_ref"] is None
    assert context["semantic_change_detected"] is None
    assert context["time_roles"]["current_registry_effective_at"] is None
    assert context["public_annotation"] == {}

    new = report["new_replay"]
    assert new["semantic_replay_status"] == "not_established"
    assert new["semantic_outputs"] is None
    assert new["rule_registry_ref"] is None
    assert new["rule_registry_version"] is None
    assert {issue["code"] for issue in new["issues"]} == {
        "rule_replay_current_registry_not_established",
    }
    assert report["comparison"]["status"] == "not_established"
    assert report["comparison"]["diffs"] == []
    assert report["comparison"]["summary"]["difference_count"] is None

    public = report["public_comparison_report"]
    assert public["public_diff_required"] is None
    assert public["closed_case_historical_meaning"] == "preserved"
    assert public["silent_upgrade_allowed"] is False
    if change_class == "stricter_admissibility":
        assert report["status"] == "mandatory_revalidation_required"
        assert report["revalidation_trigger"]["mandatory_revalidation"] is True
        assert report["revalidation_trigger"]["triggered"] is True
        assert public["current_guidance_publishability"] == "revalidation_required"
        lifecycle = report["lifecycle_reissue_report"]["public_revision_state"]
        assert lifecycle["affected_claim_ids"] == ["claim_credit_gap"]
        assert lifecycle["rule_evolution_public_annotation"] == {}
    else:
        assert report["status"] == "not_established"
        assert report["revalidation_trigger"]["triggered"] is False
        assert public["current_guidance_publishability"] == "not_established"
        assert report["lifecycle_reissue_report"] is None

    cas_root = tmp_path / "cas"
    ref = persist_rule_replay_comparison_report(report, store=FileSystemCAS(cas_root))
    assert from_canonical_bytes(FileSystemCAS(cas_root).get_bytes(ref.artifact_id)) == report


@pytest.mark.parametrize(
    ("missing", "issue_code"),
    [("logic", "rule_replay_logic_unexecutable"), ("rule", "rule_replay_rule_missing")],
)
def test_selected_current_registry_without_executable_rule_cannot_establish_comparison(
    missing: str, issue_code: str
) -> None:
    closed_case = _closed_case()
    change = _stricter_change_record(closed_case["rule_evolution_registry"])
    change["change_class"] = "editorial"
    current_registry = change["to_rule_registry"]
    if missing == "logic":
        del current_registry["rule_refs"][0]["logic"]
    else:
        current_registry["rule_refs"].clear()

    report = build_rule_replay_comparison_report(
        closed_case, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert report["original_replay"]["semantic_outputs"] == closed_case["closed_semantic_outputs"]
    new = report["new_replay"]
    assert new["rule_registry_ref"] == current_registry["rule_registry_ref"]
    assert new["semantic_replay_status"] == "not_established"
    assert new["semantic_outputs"] is None
    assert {issue["code"] for issue in new["issues"]} == {issue_code}
    assert report["comparison"]["status"] == "not_established"
    assert report["comparison"]["summary"]["difference_count"] is None
    assert (
        report["public_comparison_report"]["current_guidance_publishability"] == "not_established"
    )
    assert report["public_comparison_report"]["public_diff_required"] is None
    assert report["lifecycle_reissue_report"] is None


def test_replay_clock_moves_audit_time_without_changing_the_semantic_diff(tmp_path: Path) -> None:
    closed = _closed_case()
    change = _stricter_change_record(closed["rule_evolution_registry"])
    at = "2026-07-01T00:00:00+00:00"
    report = build_rule_replay_comparison_report(closed, change, replay_time=at)
    repeat = build_rule_replay_comparison_report(closed, change, replay_time=at)
    later = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert report == repeat
    assert report["generated_at"] != later["generated_at"]
    assert report["comparison"] == later["comparison"]
    assert report["revalidation_trigger"] == later["revalidation_trigger"]
    (diff,) = report["comparison"]["diffs"]
    assert diff["original_fingerprint"] != diff["new_fingerprint"]
    assert (diff["original_status"], diff["new_status"]) == ("admissible", "blocked")
    assert (
        report["original_replay"]["closed_semantic_outputs_ref"]
        == later["original_replay"]["closed_semantic_outputs_ref"]
    )
    store = FileSystemCAS(tmp_path / "cas")
    ref = persist_rule_replay_comparison_report(report, store=store)
    assert persist_rule_replay_comparison_report(repeat, store=store) == ref
    reopened = FileSystemCAS(tmp_path / "cas")
    retained = from_canonical_bytes(reopened.get_bytes(ref))
    assert retained == report
    assert reopened.verify(ref).ok


@pytest.mark.parametrize("side", ["original_replay", "new_replay"])
def test_rule_body_substitution_at_fixed_registry_identity_blocks_comparison(side: str) -> None:
    closed = _closed_case()
    change = _stricter_change_record(closed["rule_evolution_registry"])
    change["change_class"] = "editorial"
    registry = change["from_rule_registry" if side == "original_replay" else "to_rule_registry"]
    registry["rule_refs"][0]["logic"]["threshold"] = 0.01
    report = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    rejected = report[side]
    assert rejected["rule_registry_ref"] == registry["rule_registry_ref"]
    assert rejected["semantic_outputs"] is None
    assert rejected["semantic_replay_status"] == "not_established"
    assert {issue["code"] for issue in rejected["issues"]} == {"rule_replay_logic_hash_mismatch"}
    if side == "new_replay":
        assert report["original_replay"]["reproduces_closed_outputs"] is True
        assert report["original_replay"]["rule_evolution_replay_context"]["public_annotation"] == {}
    assert report["comparison"]["status"] == "not_established"
    assert (
        report["public_comparison_report"]["current_guidance_publishability"] == "not_established"
    )


def test_replay_requires_the_selected_rule_to_be_effective_in_its_own_time_role() -> None:
    closed = _closed_case()
    change = _stricter_change_record(closed["rule_evolution_registry"])
    early = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-01T01:59:59+02:00"
    )
    assert early["original_replay"]["reproduces_closed_outputs"] is True
    assert early["new_replay"]["semantic_outputs"] is None
    assert early["comparison"]["status"] == "not_established"
    at = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-01T02:00:00+02:00"
    )
    assert at["comparison"]["status"] == "changed"
    closed["closed_at"] = "2026-04-30T23:59:59+00:00"
    invalid = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert invalid["original_replay"]["semantic_outputs"] is None
    assert invalid["comparison"]["status"] == "not_established"
    del closed["closed_at"]
    with pytest.raises(ValueError, match="closure time"):
        build_rule_replay_comparison_report(closed, change, replay_time="2026-07-02T00:00:00+00:00")


@pytest.mark.parametrize("variant", ["rehash", "duplicate_first", "duplicate_last"])
def test_one_registry_ref_cannot_select_another_well_hashed_definition(variant: str) -> None:
    closed = _closed_case()
    change = _stricter_change_record(closed["rule_evolution_registry"])
    change["change_class"] = "editorial"
    current = change["to_rule_registry"]
    selected = current["rule_registry_ref"]
    rows = current["rule_refs"]
    other = deepcopy(rows[0])
    other["logic"]["threshold"] = 0.01
    other["logic_hash"] = logic_hash_for_rule(other["logic"])
    if variant == "rehash":
        rows[0] = other
    else:
        rows.insert(0 if variant == "duplicate_first" else 1, other)
    report = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    replay = report["new_replay"]
    assert replay["rule_registry_ref"] == selected
    assert replay["semantic_outputs"] is None
    assert replay["issues"][0]["code"] == (
        "rule_replay_registry_content_mismatch"
        if variant == "rehash"
        else "rule_replay_ambiguous_requirement"
    )
    assert (
        report["public_comparison_report"]["current_guidance_publishability"] == "not_established"
    )


def test_editorial_label_cannot_silently_upgrade_a_blocked_claim() -> None:
    closed = _closed_case()
    closed["claims"][0]["facts"]["liquidity_gap_ratio"] = 0.15
    closed["closed_semantic_outputs"][0].update(
        evaluation_status="blocked",
        passed=False,
        observed_value=0.15,
        reason="observed_value_fails_threshold",
    )
    previous = closed["rule_evolution_registry"]
    change = _stricter_change_record(previous)
    change["change_class"] = "editorial"
    change["to_rule_registry"] = _registry(
        version="2026.07", threshold=0.1, previous_registry=previous, change_class="editorial"
    )
    report = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    (diff,) = report["comparison"]["diffs"]
    assert (diff["original_status"], diff["new_status"]) == ("blocked", "admissible")
    assert report["revalidation_trigger"]["triggered"] is True
    assert (
        report["public_comparison_report"]["current_guidance_publishability"] == "review_required"
    )
    assert report["lifecycle_reissue_report"]["public_revision_state"]["affected_claim_ids"] == [
        "claim_credit_gap"
    ]


def test_unrelated_hash_only_rule_cannot_suppress_executable_claim_replay() -> None:
    closed = _closed_case()
    previous = closed["rule_evolution_registry"]
    change = _stricter_change_record(previous)
    selected = previous["rule_refs"][0]
    current = build_rule_evolution_registry(
        registry_id="mixed-scope",
        version="2026.07",
        effective_at="2026-07-01T00:00:00+00:00",
        rule_refs=[selected, {"requirement_id": "req.unrelated", "logic_hash": _sha("e")}],
        evidence_ref=_sha("d"),
    )
    change["to_rule_registry"] = current
    change["change_class"] = "editorial"
    assert current["rule_registry_ref"] != current["evidence_ref"] == _sha("d")
    report = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert report["new_replay"]["semantic_outputs"] == closed["closed_semantic_outputs"]
    assert report["comparison"]["status"] == "unchanged"


def test_editorial_change_preserves_the_actual_decision_without_a_reissue() -> None:
    closed = _closed_case()
    previous = closed["rule_evolution_registry"]
    change = _stricter_change_record(previous)
    change["change_class"] = "editorial"
    change["to_rule_registry"] = _registry(
        version="2026.07", threshold=0.2, previous_registry=previous, change_class="editorial"
    )
    change["to_rule_registry"]["display_name"] = "Updated section title"
    report = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert report["original_replay"]["rule_registry_version"] == "2026.05"
    assert report["new_replay"]["rule_registry_version"] == "2026.07"
    assert report["comparison"]["status"] == "unchanged"
    assert report["revalidation_trigger"]["triggered"] is False
    assert report["lifecycle_reissue_report"] is None
    assert report["public_comparison_report"]["current_guidance_publishability"] == "current"
    # A damaged explicitly selected revision cannot borrow the change record's copy.
    closed["rule_evolution_registry"] = {}
    with pytest.raises(ValueError, match="closed rule evolution registry"):
        replay_under_original_rules(closed, change, replay_time="2026-07-02T00:00:00+00:00")


def test_editorial_label_cannot_hide_a_newly_blocked_claim_or_a_damaged_baseline() -> None:
    closed = _closed_case()
    change = _stricter_change_record(closed["rule_evolution_registry"])
    change["change_class"] = "editorial"
    report = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert report["revalidation_trigger"]["mandatory_revalidation"] is True
    assert (
        report["public_comparison_report"]["current_guidance_publishability"]
        == "revalidation_required"
    )
    assert report["lifecycle_reissue_report"]["public_revision_state"]["affected_claim_ids"] == [
        "claim_credit_gap"
    ]
    closed["closed_semantic_outputs"][0]["passed"] = False
    damaged = build_rule_replay_comparison_report(
        closed, change, replay_time="2026-07-02T00:00:00+00:00"
    )
    assert damaged["original_replay"]["semantic_replay_status"] == "mismatch"
    assert damaged["comparison"]["status"] == "not_established"
    assert (
        damaged["public_comparison_report"]["current_guidance_publishability"] == "not_established"
    )


def test_c33_change_class_table_distinguishes_notice_from_mandatory_revalidation() -> None:
    assert C33_RULE_CHANGE_CLASS_TABLE["editorial"]["mandatory_revalidation"] is False
    assert C33_RULE_CHANGE_CLASS_TABLE["editorial"]["public_effect"] == "no_notice"
    assert C33_RULE_CHANGE_CLASS_TABLE["schema_compatible"]["public_effect"] == "internal_migration"
    assert C33_RULE_CHANGE_CLASS_TABLE["stricter_admissibility"]["mandatory_revalidation"] is True
    assert C33_RULE_CHANGE_CLASS_TABLE["new_blocker"]["public_effect"] == "mandatory_revalidation"
