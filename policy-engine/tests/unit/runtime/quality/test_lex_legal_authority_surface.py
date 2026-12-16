from __future__ import annotations

# ruff: noqa: S101
from copy import deepcopy
from types import ModuleType

import pytest

from polisyos import evidence as evidence_reader
from polisyos.data_forge.read_api.legal import (
    current_legal_source_relation_disposition,
)
from polisyos.lex.normpack.applicability_report import build_normative_applicability_report
from polisyos.runtime.quality import claim_registry as runtime_reader
from polisyos.runtime.quality.claim_registry import build_runtime_claim_registry
from polisyos.runtime.quality.nl_replay_orchestration import (
    build_nl_replay_orchestration_continuity,
)
from polisyos.runtime.quality.semantic_binding import (
    SemanticBindingLedger,
    build_semantic_binding_ledger,
    evaluate_semantic_binding_ledger,
)
from tests._helpers.hds_quality import complete_quality_evidence


def _claim(**overrides: object) -> dict[str, object]:
    claim: dict[str, object] = {
        "claim_id": "rec_1",
        "major": True,
        "text": "Authorize a wartime credit guarantee for eligible MSMEs.",
        "legal_authority_required": True,
        "jurisdiction": "UA",
        "required_authority_types": ["implementing", "funding"],
        "policy_instrument": "credit_guarantee",
        "competent_actor_ref": "ministry_of_economy",
        "implementation_authority_ref": "ministry_program_office",
        "fiscal_authority_required": True,
        "fiscal_authority_ref": "ministry_of_finance",
        "implementation_period": {"start": "2026-01-01", "end": "2026-12-31"},
    }
    claim.update(overrides)
    return claim


def _norm() -> dict[str, object]:
    return {
        "norm_id": "norm.ua.credit_eligibility",
        "norm_version_ref": "norm.ua.credit_eligibility@2026-01-01",
        "source_provenance_ref": "lex-corpus:ua-credit-eligibility",
        "jurisdiction": "UA",
        "policy_domain": "wartime_msme_support",
        "effective_from": "2025-01-01",
        "source_authority": "Verkhovna Rada",
        "authority_level": "statute",
        "authority_basis": "statutory_program_authorization",
        "authority_types": ["implementing", "funding"],
        "competent_actor_ref": "ministry_of_economy",
        "instrument_types": ["credit_guarantee"],
        "implementation_authority_ref": "ministry_program_office",
        "fiscal_authority_ref": "ministry_of_finance",
        "hierarchy_position": "national",
        "legal_as_of": "2026-05-22",
        "legal_effective_window": {"start": "2025-01-01", "end": None},
        "rule_version_ref": "lex-legal-authority:v1",
        "provenance_kind": "deterministic_producer",
    }


def _legal_report() -> dict[str, object]:
    return build_normative_applicability_report(
        target_context={
            "jurisdiction": "UA",
            "policy_domain": "wartime_msme_support",
            "as_of": "2026-05-22",
            "authority_profile": "production",
        },
        candidate_norms=[_norm()],
        recommendation_claims=[_claim(norm_refs=["norm.ua.credit_eligibility"])],
    )


def test_runtime_claim_registry_blocks_unverified_lex_norm_selection() -> None:
    report = _legal_report()
    anchor = report["claim_legal_anchors"][0]
    refusal = current_legal_source_relation_disposition().refusal
    norm_ref = "norm.ua.credit_eligibility"

    assert report["status"] == "fail"
    assert report["legal_relation_refusal"] == refusal.to_payload()
    assert anchor["candidate_norm_refs"] == [norm_ref]
    assert anchor["selected_norm_refs"] == []
    assert refusal.code == "legal_source_relation_verification_not_established"
    assert report["legal_relation_refusal"]["status"] == "verification_missing"
    assert refusal.code in report["issue_codes"]
    assert anchor["admissibility_grade"] == "blocked_no_authority"

    registry = build_runtime_claim_registry(
        run_id="run-w3b",
        normative_evidence=report,
        claims=[
            {
                "claim_id": "rec_1",
                "scenario_requirement_refs": ["scenario.req.credit_guarantee"],
                "data_refs": ["source.msme_panel"],
                # Exercise the consumer against an attempted promotion of the
                # producer's candidate-only norm.
                "selected_norm_refs": [norm_ref],
                "candidate_norm_refs": anchor["candidate_norm_refs"],
                "rejected_norm_refs": anchor["rejected_norm_refs"],
                "legal_authority_record_refs": anchor["legal_authority_record_refs"],
                "legal_authority_blocker_refs": anchor["legal_authority_blocker_refs"],
                "method_output_refs": ["method.did.msme_survival"],
                "portfolio_refs": ["portfolio.rec_1"],
                "argument_refs": ["argument.rec_1"],
                "warrant_refs": ["warrant.rec_1"],
                "rebuttal_refs": ["rebuttal.rec_1"],
                "counter_evidence_refs": ["counter.rec_1"],
                "limitation_refs": ["limit.legal_scope"],
                "accepted_deficit_refs": ["deficit.legal_scope"],
            }
        ],
    )

    row = registry["claims"][0]
    issue_codes = {issue["code"] for issue in registry["issues"]}

    assert registry["status"] == "fail"
    assert row["selected_norm_refs"] == []
    assert row["candidate_norm_refs"] == [norm_ref]
    assert row["legal_authority_record_refs"] == []
    assert refusal.code in row["legal_authority_blocker_refs"]
    assert not {"lex", "lex_legal_authority"}.intersection(row["selected_producer_refs"])
    assert row["selected_producer_refs"]["fabric"] == ["source.msme_panel"]
    assert refusal.code in issue_codes


@pytest.mark.parametrize(
    ("reader", "expected"), [(runtime_reader, "fail"), (evidence_reader, "blocked")]
)
@pytest.mark.parametrize("remove_blocker", [False, True])
def test_registry_refusal_survives_projection_and_reread(
    reader: ModuleType, expected: str, remove_blocker: bool
) -> None:
    refusal = current_legal_source_relation_disposition().refusal
    norm = "norm.ua.credit_eligibility"
    record = "legal-authority-record:rec_1:implementing:unverified"
    producers = {"lex": [norm], "lex_legal_authority": [record], "fabric": ["source.clean"]}
    stale = {
        "claim_id": "rec_1",
        "legal_refs": [norm],
        "candidate_norm_refs": [record],
        "applied_norms": [{"norm_id": norm, "edition": "candidate-only"}],
        "runtime_claim_registry_entry": {
            "claim_id": "rec_1",
            "selected_norms": [{"norm_id": norm}],
            "candidate_norm_refs": [record, norm],
            "selected_producer_refs": producers,
        },
        "legal_authority_refs": [record],
        "selected_producer_refs": producers,
        "evidence_graph": {
            "normative_refs": [norm],
            "applied_norm_refs": [norm],
            "legal_competence_record_refs": [record],
            "selected_producer_refs": producers,
        },
    }
    original = deepcopy(stale)
    payload = {
        "claims": [
            {**stale, "selected_norm_refs": [], "legal_authority_blocker_refs": [refusal.code]}
        ]
    }
    if remove_blocker:
        payload["claims"][0].pop("legal_authority_blocker_refs")
    registry = reader.normalize_runtime_claim_registry(payload)
    assert registry["status"] == expected
    assert refusal.code in {issue["code"] for issue in registry["issues"]}
    entry = reader.claim_registry_rows_by_id(registry)["rec_1"]
    merged = reader.apply_runtime_claim_registry_to_claim(stale, entry)
    reread = runtime_reader.normalize_runtime_claim_registry({"claims": [merged]})
    assert refusal.code in {issue["code"] for issue in reread["issues"]}
    for item in (registry["claims"][0], entry, merged, reread["claims"][0]):
        assert item["candidate_norm_refs"] == [norm]
        assert refusal.code in item["legal_authority_blocker_refs"]
        assert not item["runtime_claim_registry_entry"].get("selected_norms")
        assert record not in item["runtime_claim_registry_entry"].get("candidate_norm_refs", [])
        assert (
            not item["runtime_claim_registry_entry"]
            .get("selected_producer_refs", {})
            .get("lex_legal_authority")
        )
        for surface in (item, item["evidence_graph"]):
            assert not surface.get("applied_norms")
            assert not surface.get("applied_norm_refs")
            assert not surface.get("selected_norm_refs")
            assert not surface.get("legal_refs")
            assert not surface.get("normative_refs")
            assert not surface.get("legal_authority_refs")
            assert not surface.get("legal_authority_record_refs")
            assert not surface.get("legal_competence_record_refs")
            assert surface["selected_producer_refs"] == {"fabric": ["source.clean"]}
    assert stale == original
    replay = build_nl_replay_orchestration_continuity(
        quality_evidence={"runtime_claim_registry": reread}
    )
    assert replay["producer_binding_refs"] == ["source.clean"]


@pytest.mark.parametrize(("source", "projected"), [("fail", "blocked"), ("warn", "warn")])
def test_missing_registry_issue_does_not_promote_a_recorded_status(
    source: str, projected: str
) -> None:
    registry = evidence_reader.normalize_runtime_claim_registry(
        {"status": source, "issues": [], "claims": [{"claim_id": "rec_1"}]}
    )
    reread = evidence_reader.normalize_runtime_claim_registry(registry)
    assert reread["status"] == projected
    assert reread["issues"] == registry["issues"]
    assert [i["code"] for i in reread["issues"]] == ["runtime_claim_registry_unresolved_status"]


def test_claim_warning_survives_registry_read_without_becoming_a_blocker() -> None:
    issue = {"claim_id": "rec_1", "code": "source_recency", "severity": "warn"}
    registry = {"status": "warn", "issues": [issue], "claims": [{"claim_id": "rec_1"}]}
    first = evidence_reader.normalize_runtime_claim_registry(registry)
    second = evidence_reader.normalize_runtime_claim_registry(first)
    assert second["status"] == "warn"
    assert second["issues"] == [issue]


def test_producer_only_attempt_cannot_supply_bindings_or_override_data() -> None:
    norm = "norm.ua.credit_eligibility"
    registry = build_runtime_claim_registry(
        claims=[
            {
                "claim_id": "rec_1",
                "data_refs": ["source.original"],
                "selected_producer_refs": {
                    "lex_legal_authority": ["legal-authority-record:unverified"],
                    "fabric": ["source.forged"],
                },
                "evidence_graph": {"claim_registry_selected_refs": {"lex": [{"norm_id": norm}]}},
            }
        ]
    )
    row = registry["claims"][0]
    assert row["candidate_norm_refs"] == [norm]
    assert row["selected_producer_refs"]["fabric"] == ["source.original"]
    assert not {"lex", "lex_legal_authority"}.intersection(row["selected_producer_refs"])
    assert (
        current_legal_source_relation_disposition().refusal.code
        in row["legal_authority_blocker_refs"]
    )


def test_semantic_binding_keeps_unverified_lex_norm_candidate_only() -> None:
    evidence = complete_quality_evidence()
    report = _legal_report()
    refusal = current_legal_source_relation_disposition().refusal
    norm_ref = "norm.ua.credit_eligibility"

    ledger_payload = build_semantic_binding_ledger(
        runtime_refs={"policy_intent_ref": "sha256:" + "a" * 64},
        normative_evidence=report,
        fabric_retrieval_trace=evidence["fabric_retrieval_trace"],  # type: ignore[index]
        foundry_method_report=evidence["foundry_method_report"],  # type: ignore[index]
        policy_grounding_matrix=evidence["policy_grounding_matrix"],  # type: ignore[index]
        decision_artifact_contract={
            "statements": [{"statement_scope": "recommendations", "evidence_refs": ["rec_1"]}]
        },
    )
    ledger = SemanticBindingLedger.model_validate(ledger_payload)
    binding = ledger.lex[0]
    evaluation = evaluate_semantic_binding_ledger(ledger)

    assert report["candidate_norm_refs"] == [norm_ref]
    assert report["selected_norm_refs"] == []
    assert binding.legal_admissibility_grades == ()
    assert binding.jurisdiction_fallback_policy_refs == ()
    assert binding.legal_window_segment_refs == tuple(
        report["claim_legal_anchors"][0]["blocked_segment_refs"]
    )
    assert binding.legal_authority_required
    assert binding.legal_authority_record_refs == ()
    assert binding.selected_norm_refs == ()
    assert binding.candidate_norm_refs == (norm_ref,)
    assert refusal.code in binding.no_norm_blocker_refs
    assert evaluation.status == "fail"
    assert refusal.code in evaluation.blocker_refs
    assert norm_ref not in evaluation.selected_evidence_refs


def test_semantic_binding_rejects_forged_norm_selection_after_record_removal() -> None:
    evidence = complete_quality_evidence()
    report = deepcopy(_legal_report())
    assert isinstance(report, dict)
    refusal = current_legal_source_relation_disposition().refusal
    norm_ref = "norm.ua.credit_eligibility"

    # Model a downstream input whose upstream authority record and refusal
    # markers were removed while a selected-norm marker was left in place.
    report["legal_authority_records"] = []
    report["selected_norm_refs"] = [norm_ref]
    report["applied_norm_refs"] = [norm_ref]
    report.pop("legal_relation_refusal", None)
    report["authority_blockers"] = []
    report["blockers"] = []
    report["issues"] = [issue for issue in report["issues"] if issue.get("code") != refusal.code]
    report["issue_codes"] = [code for code in report["issue_codes"] if code != refusal.code]
    anchor = report["claim_legal_anchors"][0]
    anchor["selected_norm_refs"] = [norm_ref]
    anchor["candidate_norm_refs"] = []
    anchor["legal_authority_record_refs"] = []
    anchor["legal_authority_blocker_refs"] = []
    anchor.pop("legal_relation_refusal", None)
    for candidate in report["candidate_norms"]:
        candidate.pop("legal_relation_refusal", None)

    ledger_payload = build_semantic_binding_ledger(
        runtime_refs={"policy_intent_ref": "sha256:" + "a" * 64},
        normative_evidence=report,
        fabric_retrieval_trace=evidence["fabric_retrieval_trace"],  # type: ignore[index]
        foundry_method_report=evidence["foundry_method_report"],  # type: ignore[index]
        policy_grounding_matrix=evidence["policy_grounding_matrix"],  # type: ignore[index]
        decision_artifact_contract={
            "statements": [{"statement_scope": "recommendations", "evidence_refs": ["rec_1"]}]
        },
    )
    ledger = SemanticBindingLedger.model_validate(ledger_payload)
    binding = ledger.lex[0]
    evaluation = evaluate_semantic_binding_ledger(ledger)

    assert binding.legal_authority_record_refs == ()
    assert binding.selected_norm_refs == ()
    assert binding.candidate_norm_refs == (norm_ref,)
    assert refusal.code in binding.no_norm_blocker_refs
    assert evaluation.status == "fail"
    assert refusal.code in evaluation.blocker_refs
    assert norm_ref not in evaluation.selected_evidence_refs
