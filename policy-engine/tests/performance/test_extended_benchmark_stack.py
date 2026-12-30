from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _env() -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = f"{REPO_ROOT / 'src'}:{REPO_ROOT}"
    if env.get("PYTHONPATH"):
        pythonpath = f"{pythonpath}:{env['PYTHONPATH']}"
    env["PYTHONPATH"] = pythonpath
    env["BENCH_TEST_FAST"] = "1"
    return env


def _run(
    args: list[str], *, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = _env()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        args,
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def _build_release_summary(json_dir: Path, out: Path) -> dict[str, object]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools/research/benchmarks/build_release_summary.py"),
            "--json-dir",
            str(json_dir),
            "--out",
            str(out),
        ],
        cwd=json_dir,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(out.read_text(encoding="utf-8"))


def test_proof_closure_prod_smoke_emits_extended_fields(tmp_path: Path) -> None:
    out = tmp_path / "proof_closure_prod.json"
    result = _run(
        [
            "python3",
            "benchmarks/proof_closure/proof_closure_prod.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "proof_closure_prod"
    assert payload["validation_contour"] == "production"
    assert payload["visibility"] == "public"
    assert payload["release_gate_results"]["passes_all"] is True


def test_hidden_release_suite_auto_skips_without_manifest_in_acceptance(tmp_path: Path) -> None:
    out = tmp_path / "proof_closure_hidden.json"
    result = _run(
        [
            "python3",
            "benchmarks/proof_closure/proof_closure_hidden_release.py",
            "--mode",
            "acceptance",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["overall_status"] == "skipped"
    assert payload["n_skipped"] == 1
    assert "hidden manifest unavailable" in payload["failure_reason"]


def test_strategic_hidden_release_auto_skips_without_manifest_in_acceptance(tmp_path: Path) -> None:
    out = tmp_path / "strategic_hidden.json"
    result = _run(
        [
            "python3",
            "benchmarks/strategic/strategic_solver_hidden_release.py",
            "--mode",
            "acceptance",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["overall_status"] == "skipped"
    assert payload["n_skipped"] == 1
    assert "hidden manifest unavailable" in payload["failure_reason"]


def test_release_summary_merges_new_contours(tmp_path: Path) -> None:
    proof_out = tmp_path / "proof.json"
    academic_out = tmp_path / "academic.json"
    hidden_out = tmp_path / "hidden.json"
    for script, out, mode in (
        ("benchmarks/proof_closure/proof_closure_prod.py", proof_out, "smoke"),
        ("benchmarks/distributional/distributional_public.py", academic_out, "smoke"),
        (
            "benchmarks/proof_closure/proof_closure_hidden_release.py",
            hidden_out,
            "acceptance",
        ),
    ):
        result = _run(["python3", script, "--mode", mode, "--quiet", "--json", str(out)])
        assert result.returncode == 0, result.stdout + result.stderr

    summary_path = tmp_path / "release_summary.json"
    payload = _build_release_summary(tmp_path, summary_path)
    assert payload["production_contour"]["n_suites"] == 1
    assert payload["production_contour"]["n_passing"] == 1
    assert payload["production_contour"]["execution_status_counts"] == {"passed": 1}
    assert payload["academic_contour"]["n_suites"] == 2
    assert payload["academic_contour"]["visibilities"] == {
        "hidden_release": 1,
        "public": 1,
    }
    assert (
        "proof_closure_hidden_release"
        in payload["release_gate_results"]["academic"]["proof_closure"]["suite_results"]
    )
    assert "leaderboard_tables" in payload
    assert "production" in payload["leaderboard_tables"]
    assert "replay_determinism" in payload["leaderboard_tables"]["production"]
    assert "release_gate_results" in payload
    assert "proof_closure" in payload["release_gate_results"]["production"]

    public_result = json.loads(academic_out.read_text(encoding="utf-8"))
    public_result["public_claim_eligible"] = True
    public_result.pop("release_gate_results", None)
    unadjudicated = tmp_path / "public_unadjudicated"
    unadjudicated.mkdir()
    (unadjudicated / "academic.json").write_text(json.dumps(public_result), encoding="utf-8")
    unadjudicated_summary = _build_release_summary(unadjudicated, unadjudicated / "summary.json")
    assert unadjudicated_summary["public_claim_tables"] == {}
    if public_result.get("leaderboard_tables"):
        assert unadjudicated_summary["leaderboard_tables"]["academic"]


def test_release_summary_requires_an_unambiguous_explicit_boolean_gate(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source_path = source_dir / "proof.json"
    result = _run(
        [
            "python3",
            "benchmarks/proof_closure/proof_closure_prod.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(source_path),
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    source_payload = json.loads(source_path.read_text(encoding="utf-8"))
    assert source_payload["release_gate_results"]["passes_all"] is True

    positive = tmp_path / "positive"
    positive.mkdir()
    shutil.copyfile(source_path, positive / "proof.json")
    positive_summary = _build_release_summary(positive, positive / "summary.json")
    positive_contour = positive_summary["production_contour"]
    assert positive_contour["n_suites"] == 1
    assert positive_contour["n_passing"] == 1
    assert positive_contour["execution_status_counts"] == {"passed": 1}

    cases: list[tuple[str, dict[str, object], str, str]] = []

    missing_gate = json.loads(json.dumps(source_payload))
    missing_gate.pop("release_gate_results")
    missing_gate["aggregate_metrics"]["release_gate_results"] = {"passes_all": True}
    cases.append(("missing_gate", missing_gate, "missing", "passed"))

    missing_verdict = json.loads(json.dumps(source_payload))
    missing_verdict["release_gate_results"] = {"checks": {"proof": True}}
    cases.append(("missing_verdict", missing_verdict, "missing", "passed"))

    missing_over_budget = json.loads(json.dumps(source_payload))
    missing_over_budget.pop("release_gate_results")
    missing_over_budget["overall_status"] = "over_budget"
    cases.append(("missing_over_budget", missing_over_budget, "missing", "over_budget"))

    malformed = json.loads(json.dumps(source_payload))
    malformed["release_gate_results"]["passes_all"] = "false"
    malformed["visibility"] = "prod_shadow"
    cases.append(("malformed", malformed, "malformed", "passed"))

    contradictory = json.loads(json.dumps(source_payload))
    contradictory["overall_status"] = "failed"
    cases.append(("contradictory", contradictory, "contradictory_execution", "failed"))

    for name, result_payload, expected_status, expected_execution_status in cases:
        case_dir = tmp_path / name
        case_dir.mkdir()
        (case_dir / "proof.json").write_text(json.dumps(result_payload), encoding="utf-8")
        summary = _build_release_summary(case_dir, case_dir / "summary.json")
        contour = summary["production_contour"]
        suite = contour["suite_results"]["proof_closure_prod"]
        assert contour["n_suites"] == 1
        assert contour["n_passing"] == 0
        assert contour["n_unadjudicated"] == 1
        assert contour["execution_status_counts"] == {expected_execution_status: 1}
        assert suite["passes_all"] is None
        assert suite["release_gate_input_status"] == expected_status
        if name == "malformed":
            shadow_suite = summary["shadow_evidence_status"]["suites"]["proof_closure_prod"]
            assert shadow_suite["passes_all"] is None
            assert shadow_suite["release_gate_input_status"] == "malformed"

    unregistered = json.loads(json.dumps(source_payload))
    unregistered["suite_id"] = "invented_release_suite"
    unregistered_dir = tmp_path / "unregistered"
    unregistered_dir.mkdir()
    (unregistered_dir / "invented.json").write_text(json.dumps(unregistered), encoding="utf-8")
    unregistered_summary = _build_release_summary(
        unregistered_dir, unregistered_dir / "summary.json"
    )
    unregistered_contour = unregistered_summary["production_contour"]
    unregistered_suite = unregistered_contour["suite_results"]["invented_release_suite"]
    assert unregistered_contour["n_passing"] == 0
    assert unregistered_contour["n_unadjudicated"] == 1
    assert unregistered_suite["reported_passes_all"] is True
    assert unregistered_suite["passes_all"] is None
    assert unregistered_suite["release_gate_input_status"] == "unregistered_suite"

    distinct_lanes = tmp_path / "distinct_lanes"
    distinct_lanes.mkdir()
    public_copy = distinct_lanes / "public.json"
    shadow_copy = distinct_lanes / "shadow.json"
    public_result = _run(
        [
            "python3",
            "benchmarks/proof_closure/proof_closure_public.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(public_copy),
        ],
        env_overrides={
            "BENCH_VISIBILITY": "public",
            "BENCH_RUN_ID": "release-summary-lane-control",
        },
    )
    assert public_result.returncode == 0, public_result.stdout + public_result.stderr
    shadow_result = _run(
        [
            "python3",
            "benchmarks/proof_closure/proof_closure_public.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(shadow_copy),
        ],
        env_overrides={
            "BENCH_VISIBILITY": "prod_shadow",
            "BENCH_RUN_ID": "release-summary-lane-control",
        },
    )
    assert shadow_result.returncode == 0, shadow_result.stdout + shadow_result.stderr
    public_payload = json.loads(public_copy.read_text(encoding="utf-8"))
    shadow_payload = json.loads(shadow_copy.read_text(encoding="utf-8"))
    assert public_payload["suite_id"] == shadow_payload["suite_id"] == "proof_closure_public"
    assert public_payload["release_gate_results"]["passes_all"] is True
    assert shadow_payload["release_gate_results"]["passes_all"] is True
    assert public_payload["public_claim_eligible"] is True
    assert public_payload["visibility"] == "public"
    assert shadow_payload["visibility"] == "prod_shadow"
    distinct_summary = _build_release_summary(distinct_lanes, distinct_lanes / "summary.json")
    distinct_contour = distinct_summary["academic_contour"]
    assert distinct_contour["n_suites"] == 2
    assert distinct_contour["n_passing"] == 2
    assert distinct_contour["n_duplicate_inputs"] == 0
    assert distinct_contour["n_same_lane_conflicts"] == 0
    assert len(distinct_contour["suite_results"]) == 2
    assert {suite["visibility"] for suite in distinct_contour["suite_results"].values()} == {
        "public",
        "prod_shadow",
    }
    shadow_status = distinct_summary["shadow_evidence_status"]
    assert shadow_status["n_shadow_suites"] == 1
    assert next(iter(shadow_status["suites"].values()))["passes_all"] is True
    assert distinct_summary["public_claim_tables"]

    same_lane = tmp_path / "same_lane_conflict"
    same_lane.mkdir()
    (same_lane / "public-passed.json").write_text(json.dumps(public_payload), encoding="utf-8")
    public_failed = json.loads(json.dumps(public_payload))
    public_failed["overall_status"] = "failed"
    (same_lane / "public-failed.json").write_text(json.dumps(public_failed), encoding="utf-8")
    same_lane_summary = _build_release_summary(same_lane, same_lane / "summary.json")
    same_lane_contour = same_lane_summary["academic_contour"]
    assert same_lane_contour["n_suites"] == 2
    assert same_lane_contour["n_passing"] == 0
    assert same_lane_contour["n_unadjudicated"] == 2
    assert same_lane_contour["n_same_lane_conflicts"] == 2
    same_lane_results = list(same_lane_contour["suite_results"].values())
    assert len({suite["payload_digest_sha256"] for suite in same_lane_results}) == 2
    assert all(
        suite["release_gate_input_status"] == "same_lane_conflict" for suite in same_lane_results
    )
    assert same_lane_summary["public_claim_tables"] == {}

    duplicate = tmp_path / "duplicate"
    duplicate.mkdir()
    shutil.copyfile(source_path, duplicate / "proof.json")
    duplicate_child = duplicate / "nested"
    duplicate_child.mkdir()
    shutil.copyfile(source_path, duplicate_child / "duplicate.json")
    duplicate_summary = _build_release_summary(duplicate, duplicate / "summary.json")
    duplicate_contour = duplicate_summary["production_contour"]
    assert duplicate_contour["n_suites"] == 2
    assert duplicate_contour["execution_status_counts"] == {"passed": 2}
    assert duplicate_contour["n_passing"] == 0
    assert duplicate_contour["n_unadjudicated"] == 2
    assert duplicate_contour["n_duplicate_inputs"] == 2
    assert duplicate_contour["n_same_lane_conflicts"] == 0
    duplicate_suite = next(iter(duplicate_contour["suite_results"].values()))
    assert duplicate_suite["passes_all"] is None
    assert duplicate_suite["release_gate_input_status"] == "duplicate_input"
