from __future__ import annotations

# ruff: noqa: S101
import json
from pathlib import Path

from tools.quality.validation import check_compilation_truthfulness as w11e
from tools.quality.validation import run_compilation_truthfulness_audit as w12b

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = (
    REPO_ROOT
    / "architecture/policy_design_case/wave12b_compilation_truthfulness_audit_manifest.json"
)


def test_w12b_manifest_is_deterministic_and_runs_w11e_corpus_audit() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    assert manifest == w12b.build_w12b_manifest()
    assert manifest["schema_version"] == w12b.MANIFEST_SCHEMA_VERSION
    assert manifest["phase_id"] == "W12.B"
    assert manifest["w11e_tool_ref"] == (
        "repo://tools/quality/validation/check_compilation_truthfulness.py"
    )
    assert manifest["floor_policy"]["governed-pilot"]["minimum_case_score"] == 50.0
    assert manifest["floor_policy"]["production-capable"]["minimum_case_score"] == 70.0
    assert "--corpus tests/fixtures/universal-corpus" in manifest["command_contract"]["command"]
    assert manifest["metric_policy"]["typed_blockers_count_as_useful_design"] is False
    assert manifest["metric_policy"]["typed_blockers_are_closeout_honesty_failures"] is False


def test_existing_governed_pilot_numeric_floors_are_unchanged() -> None:
    cases = [
        w12b._case_with_floor(
            _score_fixture("housing-pass", "housing", "production", 80.0),
            rollout_posture="governed-pilot",
        ),
        w12b._case_with_floor(
            _score_fixture("tax-low", "tax", "production", 40.0),
            rollout_posture="governed-pilot",
        ),
    ]
    summary = {
        "aggregate_compilation_truthfulness_rate": 60.0,
        "by_domain": {
            "housing": {
                "case_count": 1,
                "measured_case_count": 1,
                "aggregate_compilation_truthfulness_rate": 80.0,
            },
            "tax": {
                "case_count": 1,
                "measured_case_count": 1,
                "aggregate_compilation_truthfulness_rate": 40.0,
            },
        },
    }

    floor = w12b._evaluate_floors(
        cases=cases,
        summary=summary,
        rollout_posture="governed-pilot",
    )
    blockers = w12b._typed_compilation_blockers(
        cases=cases,
        floor_evaluation=floor,
        rollout_posture="governed-pilot",
    )

    assert floor["status"] == "not_met"
    assert floor["minimum_case_score"] == 50.0
    assert floor["minimum_aggregate_rate"] == 60.0
    assert floor["minimum_domain_rate"] == 50.0
    assert floor["below_floor_case_ids"] == ["tax-low"]
    assert (
        next(
            blocker
            for blocker in blockers
            if blocker["code"] == "compilation_truthfulness_case_below_floor"
        )["actual_score"]
        == 40.0
    )


def test_research_only_numeric_floor_remains_not_required() -> None:
    case = w12b._case_with_floor(
        _score_fixture("research-low", "housing", "research", 0.0),
        rollout_posture="research-only",
    )
    floor = w12b._evaluate_floors(
        cases=(case,),
        summary={"aggregate_compilation_truthfulness_rate": 0.0, "by_domain": {}},
        rollout_posture="research-only",
    )
    blockers = w12b._typed_compilation_blockers(
        cases=(case,),
        floor_evaluation=floor,
        rollout_posture="research-only",
    )

    assert floor["status"] == "not_required"
    assert blockers == []
    assert w12b._overall_status(validation_status="pass", w11e_status="pass", blockers=[]) == (
        "pass"
    )


def test_w12b_cli_blocks_candidate_only_report_without_scoring_it(tmp_path: Path) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    case_path = corpus_dir / "candidate-case.json"
    case_path.write_text(json.dumps(w11e._self_test_case_payload()), encoding="utf-8")
    raw_report = w11e.build_compilation_truthfulness_report(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
    )
    input_report = tmp_path / "w11e.json"
    output_report = tmp_path / "w12b.json"
    input_report.write_text(json.dumps(raw_report), encoding="utf-8")

    exit_code = w12b.main(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--input-report",
            str(input_report),
            "--rollout-posture",
            "production-capable",
            "--output",
            str(output_report),
        ]
    )

    assert exit_code == 2
    payload = json.loads(output_report.read_text(encoding="utf-8"))
    assert payload["status"] == "blocked"
    assert payload["summary"]["case_count"] == 1
    assert payload["summary"]["measured_case_count"] == 0
    assert payload["summary"]["not_measured_case_count"] == 1
    assert payload["summary"]["scored_case_denominator"] == 0
    assert payload["summary"]["aggregate_compilation_truthfulness_rate"] is None
    assert payload["floor_evaluation"]["status"] == "not_measured"
    assert payload["floor_evaluation"]["minimum_case_score"] == 70.0
    assert payload["floor_evaluation"]["minimum_aggregate_rate"] == 80.0
    assert payload["floor_evaluation"]["minimum_domain_rate"] == 70.0
    assert payload["floor_evaluation"]["not_measured_case_ids"] == ["w11e-self-test"]
    assert payload["cases"][0]["per_case_truthfulness_score"] is None
    assert payload["cases"][0]["floor_status"] == "not_measured"
    assert payload["typed_compilation_blockers"][0]["code"] == (
        "compilation_truthfulness_measurement_not_available"
    )
    assert payload["typed_compilation_blockers"][0]["actual_score"] is None
    assert payload["metric_policy"]["not_measured_cases_are_numeric_scores"] is False
    assert payload["input_receipt"]["w12b_report_reads"]["inputs"]


def test_w12b_generated_w11e_artifact_is_persisted_then_read_by_consumer(tmp_path: Path) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / "candidate-case.json").write_text(
        json.dumps(w11e._self_test_case_payload()),
        encoding="utf-8",
    )
    raw_report_path = tmp_path / "w11e-generated.json"

    report = w12b.run_w12b_compilation_truthfulness_audit(
        repo_root=REPO_ROOT,
        corpus_path=corpus_dir,
        raw_report_output=raw_report_path,
        rollout_posture="governed-pilot",
    )

    assert raw_report_path.is_file()
    assert report["status"] == "blocked"
    read_receipt = report["input_receipt"]["w12b_report_reads"]
    assert read_receipt["complete_verdict"] is True
    assert [row["operation"] for row in read_receipt["inputs"]] == ["read_text"]
    assert read_receipt["inputs"][0]["path"] == str(raw_report_path)
    assert report["input_receipt"]["w11e_input_receipt"]["complete_verdict"] is True


def _score_fixture(
    case_id: str,
    domain: str,
    authority_level: str,
    score: float,
) -> dict[str, object]:
    """Supply arithmetic-only values; this is not a W11.E measurement artifact."""
    return {
        "case_id": case_id,
        "domain": domain,
        "authority_level": authority_level,
        "measurement_status": "measured",
        "per_case_truthfulness_score": score,
    }
