from __future__ import annotations

# ruff: noqa: S101
import json
from pathlib import Path

from tools.quality.validation import check_domain_coverage_breadth as breadth

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_domain_coverage_breadth_reports_candidate_and_verified_metrics_separately(
    tmp_path: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    _write_case(
        corpus_dir / "health.json",
        _case_payload(
            case_id="health-outreach",
            domain="public_health_intervention",
            candidate_families=("data", "legal", "method"),
            production_state="limited",
        ),
    )
    _write_case(
        corpus_dir / "housing.json",
        _case_payload(
            case_id="housing-voucher",
            domain="housing_subsidy",
            candidate_families=("data",),
            production_state="blocked",
        ),
    )

    report = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
        min_candidates_per_family_layer=1,
        min_family_layers=2,
    )
    validation = breadth.validate_domain_coverage_breadth_report(report)

    assert validation["status"] == "pass", validation["issues"]
    assert report["schema_version"] == breadth.SCHEMA_VERSION
    assert report["summary"]["committed_domain_count"] == 2
    assert report["summary"]["domain_coverage_breadth"] == 0
    assert report["summary"]["candidate_domain_coverage_breadth"] == 1
    assert report["summary"]["non_trivial_domain_ids"] == []
    assert report["summary"]["candidate_non_trivial_domain_ids"] == ["public_health_intervention"]
    assert report["summary"]["coverage_status"] == "candidate_only"
    assert report["summary"]["coverage_denominator"] == {
        "case_count": 2,
        "domain_count": 2,
        "selected_case_file_count": 2,
        "input_read_complete": True,
        "verified_case_count": 0,
        "candidate_only_case_count": 2,
        "blocked_case_count": 0,
        "verified_domain_count": 0,
        "candidate_domain_count": 1,
        "unpassed_domain_count": 2,
    }
    assert report["domains"]["public_health_intervention"]["non_trivial_graph"] is False
    assert report["domains"]["public_health_intervention"]["verified_non_trivial_graph"] is False
    assert report["domains"]["public_health_intervention"]["candidate_non_trivial_graph"] is True
    assert report["domains"]["housing_subsidy"]["non_trivial_graph"] is False
    assert report["cases"][0]["graph_status"] == "candidate_only"
    assert report["cases"][0]["source_basis_status"] == "not_established"
    assert report["cases"][0]["family_layer_count"] == 0
    assert report["cases"][0]["candidate_family_layer_count"] == 3
    assert report["cases"][0]["non_trivial_graph"] is False
    assert report["cases"][0]["candidate_non_trivial_graph"] is True
    assert report["cases"][1]["family_layer_count"] == 0
    assert report["cases"][1]["candidate_family_layer_count"] == 1

    authority_rates = report["summary"]["per_authority_expert_useful_design_ceiling"]
    assert authority_rates["research"]["expert_useful_design_ceiling"] == 1.0
    assert authority_rates["governed"]["expert_useful_design_ceiling"] == 0.5
    assert authority_rates["production"]["expert_useful_design_ceiling"] == 0.5
    assert authority_rates["production"]["expert_useful_design_ceiling_count"] == 1
    assert authority_rates["production"]["case_count"] == 2
    assert authority_rates["production"]["blocked_or_non_useful_count"] == 1


def test_domain_coverage_breadth_does_not_launder_expected_fixture_slice_as_w6c_graph(
    tmp_path: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    payload = _case_payload(
        case_id="expected-only",
        domain="education_access",
        candidate_families=("data", "legal", "method"),
        production_state="limited",
    )
    payload.pop("concept_spine_refs")
    payload.pop("compilation_inputs")
    payload["expected_obligation_graph"] = {
        "frontier": [
            {"obligation_id": "expected-data", "family": "data"},
            {"obligation_id": "expected-legal", "family": "legal"},
            {"obligation_id": "expected-method", "family": "method"},
        ]
    }
    _write_case(corpus_dir / "expected-only.json", payload)

    report = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
        min_candidates_per_family_layer=1,
        min_family_layers=2,
    )

    assert report["summary"]["domain_coverage_breadth"] == 0
    assert report["domains"]["education_access"]["non_trivial_graph"] is False
    assert report["cases"][0]["graph_status"] == "blocked"
    assert "w6c_obligation_graph_unavailable" in {
        issue["code"] for issue in report["cases"][0]["issues"]
    }
    assert report["cases"][0]["frontier_candidate_count"] == 0
    assert report["cases"][0]["candidate_family_layer_count"] == 0
    assert report["summary"]["coverage_status"] == "not_measured"
    assert report["input_receipt"]["selection"]["selected_files"] == ["expected-only.json"]


def test_domain_coverage_breadth_rejects_forged_verified_marker_without_source_path(
    tmp_path: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    payload = _case_payload(
        case_id="candidate-only",
        domain="education_access",
        candidate_families=("data", "legal"),
        production_state="limited",
    )
    _write_case(corpus_dir / "candidate.json", payload)
    report = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
        min_candidates_per_family_layer=1,
        min_family_layers=2,
    )
    forged = json.loads(json.dumps(report))
    forged["cases"][0].update(
        graph_status="verified",
        graph_compilation_status="compiled",
        source_basis_status="recomputed",
        non_trivial_graph=True,
        verified_frontier_item_count=2,
    )

    validation = breadth.validate_domain_coverage_breadth_report(forged)

    assert validation["status"] == "fail"
    assert "w11f_verified_source_not_available" in {issue["code"] for issue in validation["issues"]}

    forged_summary = json.loads(json.dumps(report))
    forged_summary["summary"].update(
        status="pass",
        coverage_status="verified",
        domain_coverage_breadth=1,
        non_trivial_domain_ids=["education_access"],
        verified_case_count=1,
    )
    forged_summary["summary"]["coverage_denominator"].update(
        verified_case_count=1,
        verified_domain_count=1,
    )
    summary_validation = breadth.validate_domain_coverage_breadth_report(forged_summary)

    assert summary_validation["status"] == "fail"
    assert "w11f_verified_coverage_without_source_verifier" in {
        issue["code"] for issue in summary_validation["issues"]
    }


def test_domain_coverage_breadth_receipt_names_excluded_files_and_changed_content(
    tmp_path: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    stubs_dir = corpus_dir / "producer_stubs"
    stubs_dir.mkdir(parents=True)
    case_path = corpus_dir / "accepted.json"
    _write_case(
        case_path,
        _case_payload(
            case_id="selected-case",
            domain="housing",
            candidate_families=("data", "legal"),
            production_state="limited",
        ),
    )
    _write_case(
        stubs_dir / "ignored.producer_stubs.json",
        _case_payload(
            case_id="outside-selector",
            domain="other",
            candidate_families=("data", "legal"),
            production_state="limited",
        ),
    )

    first = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT, corpus_path=corpus_dir
    )
    first_reads = first["input_receipt"]["explicit_file_reads"]["inputs"]
    _write_case(
        case_path,
        _case_payload(
            case_id="selected-case",
            domain="renamed-housing",
            candidate_families=("data", "legal"),
            production_state="limited",
        ),
    )
    second = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
    )
    second_reads = second["input_receipt"]["explicit_file_reads"]["inputs"]

    assert first["summary"]["case_count"] == 1
    assert first["input_receipt"]["selection"]["selected_files"] == ["accepted.json"]
    assert first["input_receipt"]["selection"]["excluded_files"] == [
        "producer_stubs/ignored.producer_stubs.json"
    ]
    first_content = next(
        row["text_sha256"] for row in first_reads if row.get("operation") == "read_text"
    )
    second_content = next(
        row["text_sha256"] for row in second_reads if row.get("operation") == "read_text"
    )
    assert first_content != second_content
    assert second["cases"][0]["domain"] == "renamed-housing"


def test_domain_coverage_breadth_does_not_admit_evidence_only_outside_selector(
    tmp_path: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    stubs_dir = corpus_dir / "producer_stubs"
    stubs_dir.mkdir(parents=True)
    _write_case(
        stubs_dir / "only-outside.producer_stubs.json",
        _case_payload(
            case_id="outside-only",
            domain="housing",
            candidate_families=("data", "legal"),
            production_state="limited",
        ),
    )

    report = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
    )

    assert report["summary"]["case_count"] == 0
    assert report["summary"]["domain_coverage_breadth"] == 0
    assert report["summary"]["candidate_domain_coverage_breadth"] == 0
    assert report["summary"]["coverage_status"] == "not_measured"
    assert report["input_receipt"]["selection"]["selected_files"] == []
    assert report["input_receipt"]["selection"]["excluded_files"] == [
        "producer_stubs/only-outside.producer_stubs.json"
    ]


def test_domain_coverage_breadth_fails_closed_for_unreadable_selected_member(
    tmp_path: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    unreadable_path = corpus_dir / "unreadable.json"
    unreadable_path.write_text("{}\n", encoding="utf-8")
    unreadable_path.chmod(0)
    try:
        report = breadth.build_domain_coverage_breadth_report(
            repo_root=REPO_ROOT,
            corpus_path=corpus_dir,
        )
    finally:
        unreadable_path.chmod(0o600)

    assert report["summary"]["status"] == "fail"
    assert report["summary"]["coverage_status"] == "not_measured"
    assert report["summary"]["coverage_denominator"]["input_read_complete"] is False
    assert any(
        row.get("operation") == "read_text" and row.get("status") == "unreadable"
        for row in report["input_receipt"]["explicit_file_reads"]["inputs"]
    )
    assert "w11f_case_file_unreadable" in {issue["code"] for issue in report["issues"]}


def test_domain_coverage_breadth_reports_absent_corpus_as_unmeasured(tmp_path: Path) -> None:
    report = breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=tmp_path / "absent-corpus",
    )

    assert report["summary"]["status"] == "fail"
    assert report["summary"]["coverage_status"] == "not_measured"
    assert report["summary"]["coverage_denominator"]["input_read_complete"] is False
    assert report["input_receipt"]["selection"]["path_present"] is False
    assert "w11f_corpus_path_missing" in {issue["code"] for issue in report["issues"]}


def test_domain_coverage_breadth_self_test_cli_writes_report(tmp_path: Path) -> None:
    output_path = tmp_path / "domain-coverage.json"

    exit_code = breadth.main(["--self-test", "--output", str(output_path)])

    assert exit_code == 0
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["summary"]["domain_coverage_breadth"] == 0
    assert payload["summary"]["candidate_domain_coverage_breadth"] >= 1
    assert payload["summary"]["coverage_status"] == "candidate_only"
    assert (
        payload["summary"]["per_authority_expert_useful_design_ceiling"]["production"]["case_count"]
        >= 1
    )


def _write_case(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _case_payload(
    *,
    case_id: str,
    domain: str,
    candidate_families: tuple[str, ...],
    production_state: str,
) -> dict[str, object]:
    return {
        "case_id": case_id,
        "domain": domain,
        "authority_level": "production",
        "intent": {
            "intent_id": f"intent-{case_id}",
            "text": (
                "Provide a means-tested housing voucher subsidy for low-income renters "
                "in Kyiv oblast through municipal service centres, with annual "
                "appropriations and public monitoring in 2026."
            ),
            "problem_domain": "social",
            "authority_type": "local",
        },
        "concept_spine_refs": {
            "concept_spine_ref": f"concept-spine://w11f/{case_id}",
            "jurisdiction_spine_ref": f"jurisdiction-spine://w11f/{case_id}",
            "canonical_concept_refs": [f"concept://w11f/{case_id}"],
        },
        "compilation_inputs": {
            "use_seed_rule_catalog": False,
            "complexity_budget": {"max_frontier_items": 10},
            "candidate_sources": [
                _candidate(case_id=case_id, family=family) for family in candidate_families
            ],
        },
        "expected_closeout_states": {
            "states": [
                {
                    "authority_level": "research",
                    "state": "publishable",
                    "required_surface_refs": [f"audit://{case_id}/research"],
                },
                {
                    "authority_level": "governed",
                    "state": "limited" if production_state != "blocked" else "blocked",
                    "required_surface_refs": [f"audit://{case_id}/governed"],
                },
                {
                    "authority_level": "production",
                    "state": production_state,
                    "required_surface_refs": [f"audit://{case_id}/production"],
                },
            ]
        },
        "expert_adjudication": {
            "case_label": "semantic_pass",
            "claim_labels": [
                {
                    "claim_id": "claim:test",
                    "dimension_id": "compilation_truthfulness",
                    "label": "semantic_pass",
                    "status_should_have_been": "publishable",
                }
            ],
            "reviewer_topology_ref": f"reviewer-topology://{case_id}",
        },
    }


def _candidate(*, case_id: str, family: str) -> dict[str, object]:
    return {
        "candidate_id": f"candidate-{case_id}-{family}",
        "family": family,
        "obligation_text": f"Resolve {family} obligation for {case_id}.",
        "source_class": "producer_blocker",
        "source_ref": f"fixture://{case_id}/{family}",
        "owner": "team-evaluation",
        "scope": f"{case_id}:scope",
        "authority_profile": "production",
        "temporal_window": "2026",
        "remedy_path": f"{family}_review",
        "priority_hint": "mandatory",
        "authority_allowance_passed": True,
        "admissibility_passed": True,
        "current_run_relevance_passed": True,
        "material_public_risk_passed": True,
        "marginal_assurance_value": 10.0,
        "expected_cost": 0.0,
        "degradation_risk": 0.0,
        "reviewer_burden_minutes": 0.0,
        "complexity_cost": 1.0,
        "lineage_refs": [f"fixture://lineage/{case_id}/{family}"],
        "escalation_owner": "team-evaluation",
    }
