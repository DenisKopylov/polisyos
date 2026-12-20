from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from polisyos.data_forge.domains.academic.knowledge.skg_query import SKGQuery
from tools.quality.validation import check_layer3_gy_knowledge_substrate_contract as checker

POLICY_ENGINE_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def historical_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the negative controls tied to the withheld snapshots after a source rollover."""
    l2 = (
        POLICY_ENGINE_ROOT
        / "production_data/policyos_academic_runtime_slim_20260411T112032Z"
        / "academic/graph/scholar_knowledge.duckdb"
    )
    l3 = (
        POLICY_ENGINE_ROOT
        / "production_data/lex/lex-amendment-only-optimized-20260501-v3"
        / "finalize/lex_knowledge_graph.duckdb"
    )
    monkeypatch.setattr(checker, "_l2_db_path", lambda root: l2)
    monkeypatch.setattr(checker, "_l3_db_path", lambda root: l3)


@pytest.mark.usefixtures("historical_snapshots")
def test_validate_reports_owner_refusals_and_independent_probe_outcomes() -> None:
    report = checker.validate(POLICY_ENGINE_ROOT)

    assert report["status"] == "fail"
    assert report["behavior_status"] == "fail"
    transport = next(
        issue
        for issue in report["issues"]
        if issue.get("case_id") == "l2_transport_score_widens_value_outer_set"
    )
    assert transport["actual"] == "confidence_forwarding_withheld_by_registered_vintage"
    vintage = transport["detail"]["confidence_layer_vintage"]
    assert vintage["schema_version"] == "academic.confidence_layer_vintage.v1"
    assert vintage["consumer_action"] == "withhold_confidence_forwarding"
    assert vintage["binding_status"] == "recomputed"
    assert transport["detail"]["source_snapshot_sha256"] == vintage["snapshot_sha256"]
    assert transport["detail"]["source_path"].endswith("academic/graph/scholar_knowledge.duckdb")

    unresolved = report["unresolved_by_construction"]
    assert len(unresolved) == 6
    assert unresolved[0]["snapshot_sha256"] == vintage["snapshot_sha256"]
    assert [entry["case_ids"][0] for entry in unresolved[:4]] == [
        "l2_transport_score_widens_value_outer_set",
        "l2_missing_transport_is_search_only_not_promotable",
        "l2_contested_edge_spans_structural_ambiguity",
        "l2_skg_grounding_resolve_content_bind_validate_fail_closed",
    ]
    assert unresolved[4]["class"] == "legal_source_relation_verification_missing"
    assert unresolved[5]["class"] == "legal_source_relation_verification_missing"
    l3_threshold = next(
        issue
        for issue in report["issues"]
        if issue.get("case_id") == "l3_rule_threshold_operator_unit_missing_bound_gate"
    )
    assert l3_threshold["actual"] == "blocked_by_legal_source_relation_verification_missing"
    assert l3_threshold["detail"]["attempted_probe"] == "threshold_admit"
    assert {
        "threshold_ratio",
        "threshold_block",
        "threshold_missing",
        "threshold_outside",
        "year_admit",
        "year_block",
        "day_admit",
        "day_block",
        "month_admit",
        "currency_admit",
        "incompatible",
        "operator_range",
        "operator_membership",
    } == set(l3_threshold["detail"]["unresolved_probes"])
    outcomes = {case["case_id"]: case for case in report["behavior_case_outcomes"]}
    assert outcomes["l2_missing_transport_is_search_only_not_promotable"]["actual"] == (
        "confidence_forwarding_withheld_by_registered_vintage"
    )
    assert outcomes["l2_estimate_ci_lowers_to_value_outer_set"]["actual"] == (
        "interval_nonpoint_with_numeric_trust_gradient"
    )
    assert outcomes["l2_contested_edge_spans_structural_ambiguity"]["actual"] == (
        "confidence_forwarding_withheld_by_registered_vintage"
    )
    assert outcomes["l2_skg_grounding_resolve_content_bind_validate_fail_closed"]["actual"] == (
        "confidence_forwarding_withheld_by_registered_vintage"
    )
    grounding = next(
        issue
        for issue in report["issues"]
        if issue.get("case_id") == "l2_skg_grounding_resolve_content_bind_validate_fail_closed"
    )
    probe_outcomes = grounding["detail"]["probe_outcomes"]
    assert set(probe_outcomes) == {"matched", "unrelated", "wrong_scope", "alias_match"}
    assert all(
        probe["confidence_layer_vintage"]["snapshot_sha256"] == vintage["snapshot_sha256"]
        for probe in probe_outcomes.values()
    )
    assert outcomes["l3_amendment_effective_from_temporal_gate"]["actual"] == (
        "blocked_by_legal_source_relation_verification_missing"
    )
    temporal_detail = outcomes["l3_amendment_effective_from_temporal_gate"]["detail"]
    assert temporal_detail["authority_evidence"] == "not_established"
    assert temporal_detail["interpretation"] == "candidate_structural_temporal_mechanics_only"
    assert temporal_detail["before"]["status"] == "not_yet_in_force"
    assert "lineage_mid_threshold" in temporal_detail["unresolved_probes"]
    assert "lineage_mid_status" in temporal_detail["unresolved_probes"]
    assert outcomes["s0_registers_l2_l3_real_knowledge_substrates"]["actual"] == (
        "l2_l3_registered_with_live_counts"
    )
    assert report["missing_capability_labels"] == ["verification_missing"]
    assert report["patterns_closed"] == []
    assert "s0_registers_l2_l3_real_knowledge_substrates" in report["behavior_case_ids"]


def test_unrelated_transport_value_error_still_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_transport(self, value, *, edge_id, target_context_id):
        del self, value, edge_id, target_context_id
        raise ValueError("transport implementation defect")

    monkeypatch.setattr(SKGQuery, "transport_value_outer_set", broken_transport)

    with pytest.raises(ValueError, match="transport implementation defect"):
        checker.knowledge_substrate_behavior_report(POLICY_ENGINE_ROOT)


@pytest.mark.usefixtures("historical_snapshots")
def test_registered_refusal_cannot_be_reused_for_another_selected_source() -> None:
    l2_path = checker._l2_db_path(POLICY_ENGINE_ROOT)
    l3_path = checker._l3_db_path(POLICY_ENGINE_ROOT)
    with (
        closing(SKGQuery.prepare_read(db_path=l2_path, index_dir=l2_path.parent)) as l2_read,
        closing(SKGQuery.prepare_read(db_path=l3_path, index_dir=l3_path.parent)) as l3_read,
    ):
        assert l2_read.confidence_vintage is not None
        assert l3_read.confidence_vintage is None
        l2_refusal = ValueError(
            json.dumps(
                {"confidence_layer_vintage": l2_read.confidence_vintage.to_payload()},
                sort_keys=True,
            )
        )

        assert (
            checker._known_confidence_vintage_refusal(
                l2_refusal,
                expected_confidence_vintage=l3_read.confidence_vintage,
            )
            is None
        )

        selected = l2_read.confidence_vintage.to_payload()
        assert (
            checker._known_confidence_vintage_refusal(
                l2_refusal,
                expected_confidence_vintage=selected,
            )
            is not None
        )
        other = {**selected, "snapshot_sha256": "0" * 64}
        assert other["snapshot_sha256"] != selected["snapshot_sha256"]
        assert (
            checker._known_confidence_vintage_refusal(
                l2_refusal,
                expected_confidence_vintage=other,
            )
            is None
        )


def test_failed_write_retains_artifact_bytes_and_cli_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    destination = tmp_path / checker.OUTPUT_PATH
    destination.parent.mkdir(parents=True)
    retained_bytes = b'{"previous":"retained"}\n'
    destination.write_bytes(retained_bytes)
    detail = {
        "source_path": "production_data/academic/selected.duckdb",
        "confidence_layer_vintage": {
            "schema_version": "academic.confidence_layer_vintage.v1",
            "consumer_action": "withhold_confidence_forwarding",
            "snapshot_sha256": "a" * 64,
        },
    }
    case = {
        "case_id": "l2_transport_score_widens_value_outer_set",
        "expected": "transported_limited_wider_than_source",
        "actual": "confidence_forwarding_withheld_by_registered_vintage",
        "detail": detail,
    }
    live_payload = {
        "behavior_report": {
            "status": "fail",
            "cases": [case],
            "issues": [{"code": "knowledge_substrate_behavior_failed", **case}],
            "unresolved_by_construction": [
                {
                    "class": "confidence_forwarding_withheld_by_registered_snapshot_vintage",
                    "source_path": detail["source_path"],
                    "case_ids": [case["case_id"]],
                }
            ],
        },
        "missing_capability_labels": ["verification_missing"],
        "patterns_closed": [],
    }
    monkeypatch.setattr(checker, "build_live_payload", lambda repo_root: live_payload)

    report = checker.write(tmp_path)

    assert report["status"] == "fail"
    assert report["write_status"] == "not_written_behavior_failed"
    assert destination.read_bytes() == retained_bytes

    exit_code = checker.main(["--repo-root", str(tmp_path), "--write", "--output-format", "text"])

    assert exit_code == 1
    output = capsys.readouterr().out
    assert "confidence refusal:" in output
    assert detail["source_path"] in output
    assert destination.read_bytes() == retained_bytes
