"""Model variant adjudication keeps the execution denominator and selection binding."""

from __future__ import annotations

from polisyos.scientist.orchestration.llm.adjudication import (
    build_model_variant_adjudication,
)


def _variant(variant_id: str, *, status: str = "completed", action: str = "keep_policy") -> dict:
    return {
        "model_variant_id": variant_id,
        "model": variant_id,
        "provider": "offline-fixture",
        "status": status,
        "verdict": "APPROVE" if status == "completed" else None,
        "claims": [
            {
                "claim_id": f"claim-{variant_id}",
                "claim_family": "recommendation",
                "major": True,
                "text": f"Recommendation from {variant_id}",
                "policy_action": action,
                "source_refs": [f"evidence://{variant_id}"],
            }
        ],
    }


def test_skipped_model_variant_keeps_successful_selection_partial() -> None:
    selected = _variant("model-alpha")
    skipped = _variant("model-beta", status="skipped_budget_guard")

    report = build_model_variant_adjudication(
        variants=[selected, skipped],
        selected_variant=selected,
    )

    assert report["status"] == "partial"
    assert report["composition_status"] == "partial"
    assert report["variant_completion_status"] == "partial"
    assert report["selection_binding_status"] == "reconciled"
    assert report["incomplete_variant_ids"] == ["model-beta"]
    assert report["variant_claims"][1]["status"] == "skipped_budget_guard"
    assert report["variant_claims"][1]["completion_status"] == "incomplete"
    assert report["variant_claims"][0]["selected_for_workflow"] is True
    assert report["variant_claims"][1]["selected_for_workflow"] is False
    assert report["decision"]["decision"] == "select_variant"
    assert (
        "Complete or account for every rostered model variant" in report["decision"]["next_action"]
    )


def test_complete_disagreement_is_contested_and_keeps_both_variant_refs() -> None:
    selected = _variant("model-alpha", action="targeted_credit")
    other = _variant("model-beta", action="universal_grant")

    report = build_model_variant_adjudication(
        variants=[selected, other],
        selected_variant=selected,
    )

    assert report["status"] == "contested"
    assert report["composition_status"] == "contested"
    assert report["variant_completion_status"] == "complete"
    assert report["decision"]["status"] == "adjudicated"
    assert report["disagreements"][0]["variant_signatures"] == {
        "model-alpha": ["targeted_credit"],
        "model-beta": ["universal_grant"],
    }
    assert {row["model_variant_id"] for row in report["disagreements"][0]["variant_refs"]} == {
        "model-alpha",
        "model-beta",
    }


def test_partial_variant_claims_are_retained_without_becoming_final_disagreement_evidence() -> None:
    selected = _variant("model-alpha", action="targeted_credit")
    completed = _variant("model-beta", action="universal_grant")
    partial = _variant("model-gamma", status="failed", action="universal_tax")

    report = build_model_variant_adjudication(
        variants=[selected, completed, partial],
        selected_variant=selected,
    )

    assert report["status"] == "partial"
    assert report["composition_status"] == "contested"
    assert report["variant_completion_status"] == "partial"
    assert report["incomplete_variant_ids"] == ["model-gamma"]
    assert report["variant_claims"][2]["major_recommendations"][0]["policy_action"] == (
        "universal_tax"
    )
    assert {row["model_variant_id"] for row in report["disagreements"][0]["variant_refs"]} == {
        "model-alpha",
        "model-beta",
    }


def test_selected_variant_missing_from_roster_withholds_selection() -> None:
    selected = _variant("model-alpha")
    roster = _variant("model-beta")

    report = build_model_variant_adjudication(
        variants=[roster],
        selected_variant=selected,
    )

    assert report["status"] == "not_established"
    assert report["composition_status"] == "partial"
    assert report["selection_binding_status"] == "not_established"
    assert report["decision"]["decision"] == "withhold_selection"
    assert report["decision"]["status"] == "not_established"
    assert report["summary"]["selected_variant_match_count"] == 0
    assert not any(row["selected_for_workflow"] for row in report["variant_claims"])


def test_duplicate_variant_identity_cannot_establish_selection_or_complete_comparison() -> None:
    selected = _variant("model-alpha")
    duplicate = _variant("model-alpha", action="other_policy")
    duplicate["claims"][0]["source_refs"] = []

    report = build_model_variant_adjudication(
        variants=[selected, duplicate],
        selected_variant=selected,
    )

    assert report["status"] == "not_established"
    assert report["composition_status"] == "contested"
    assert report["variant_completion_status"] == "complete"
    assert report["selection_binding_status"] == "not_established"
    assert report["duplicate_variant_ids"] == ["model-alpha"]
    assert report["incomplete_variant_ids"] == []
    assert report["decision"]["decision"] == "withhold_selection"
    assert report["decision"]["unsupported_selected_claim_ids"] == []
    assert report["summary"]["selected_variant_match_count"] == 2
    assert not any(row["selected_for_workflow"] for row in report["variant_claims"])
    disagreement = report["disagreements"][0]
    assert disagreement["variant_signatures"] == {
        "variant_row_1:model-alpha": ["keep_policy"],
        "variant_row_2:model-alpha": ["other_policy"],
    }
    assert [ref["comparison_key"] for ref in disagreement["variant_refs"]] == [
        "variant_row_1:model-alpha",
        "variant_row_2:model-alpha",
    ]
    assert [ref["duplicate_occurrence"] for ref in disagreement["variant_refs"]] == ["1", "2"]


def test_selected_claim_block_does_not_erase_a_separate_contested_result() -> None:
    selected = _variant("model-alpha", action="targeted_credit")
    selected["claims"][0]["source_refs"] = []
    other = _variant("model-beta", action="universal_grant")

    report = build_model_variant_adjudication(
        variants=[selected, other],
        selected_variant=selected,
    )

    assert report["status"] == "fail"
    assert report["composition_status"] == "contested"
    assert report["variant_completion_status"] == "complete"
    assert report["decision"]["support_status"] == "unsupported_claims_present"
    assert report["decision"]["disagreement_codes"] == ["multi_model_policy_disagreement"]


def test_unbound_selected_claims_do_not_override_missing_selection_status() -> None:
    selected = _variant("model-alpha")
    selected["claims"][0]["source_refs"] = []

    report = build_model_variant_adjudication(variants=[], selected_variant=selected)

    assert report["status"] == "not_established"
    assert report["variant_completion_status"] == "partial"
    assert report["selection_binding_status"] == "not_established"
    assert report["decision"]["decision"] == "withhold_selection"
    assert report["decision"]["unsupported_selected_claim_ids"] == []
    assert report["decision"]["support_status"] == "not_established"


def test_roster_and_selection_must_match_before_claim_evaluation() -> None:
    selected = _variant("alpha")
    other = _variant("beta")
    for rows, choice in [
        ([selected, other, other], selected),
        ([selected], {**selected, "trinity_bundle_ref": "other"}),
        ([selected], {**selected, "claims": []}),
        ([{**selected, "claims": []}], selected),
        ([{**selected, "model_variant_id": None}], {**selected, "model_variant_id": None}),
        ([{**selected, "status": "failed"}], {**selected, "status": "failed"}),
    ]:
        result = build_model_variant_adjudication(variants=rows, selected_variant=choice)
        assert result["status"] == "not_established"
        if len(rows) == 1:
            assert result["decision"]["decision"] == "withhold_selection"
            assert not result["selected_variant_evidence_refs"]
            assert result["support_status"] == "not_established"
        else:
            assert result["roster_binding_status"] == "not_established"
            assert result["composition_status"] == "partial"


def test_claim_references_are_unverified_and_never_replace_evaluation() -> None:
    selected = _variant("alpha")
    selected["claims"][0]["source_refs"] = ["evidence://unresolved"]
    for verdict, expected in [
        ("APPROVE", "pass"),
        ("REJECT", "fail"),
        ("NEEDS_REVISION", "fail"),
        ("STOP_BUDGET", "fail"),
        (None, "not_established"),
    ]:
        row = {**selected, "verdict": verdict}
        report = build_model_variant_adjudication(variants=[row], selected_variant=row)
        assert report["status"] == expected
        assert report["support_status"] == "references_present"
        assert report["authority_effect"] == "none"
        assert report["decision"]["selected_evaluator_outcome"] == verdict
    selected["claims"][0].update(source_refs=[False, {}], no_grounding_rationale="trust me")
    report = build_model_variant_adjudication(variants=[selected], selected_variant=selected)
    assert report["status"] == "fail"
    assert report["support_status"] == "unsupported_claims_present"
    selected["claims"].clear()
    report = build_model_variant_adjudication(variants=[selected], selected_variant=selected)
    assert report["status"] == report["support_status"] == "not_established"
