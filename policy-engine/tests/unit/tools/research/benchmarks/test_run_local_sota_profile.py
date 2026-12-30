from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

RUNNER = (
    Path(__file__).resolve().parents[5]
    / "tools"
    / "research"
    / "benchmarks"
    / "run_local_sota_profile.sh"
)


def _fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    repo_root = tmp_path / "repo"
    script_dir = repo_root / "tools" / "research" / "benchmarks"
    benchmark_dir = repo_root / "benchmarks"
    script_dir.mkdir(parents=True)
    benchmark_dir.mkdir()
    (benchmark_dir / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(RUNNER, script_dir / RUNNER.name)

    (benchmark_dir / "suite_registry.py").write_text(
        "from types import SimpleNamespace\n"
        "\n"
        "def suites_for_profile(profile):\n"
        "    return [SimpleNamespace(suite_id='fixture_suite')]\n",
        encoding="utf-8",
    )
    (script_dir / "run_all_benchmarks.sh").write_text(
        """#!/usr/bin/env bash
set -euo pipefail
json_dir=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--json-dir" ]]; then
    json_dir="$2"
    shift 2
  else
    shift
  fi
done
if [[ "${FIXTURE_SUITE_MODE}" == "pass" ]]; then
  python3 - "$json_dir" "$BENCH_RUN_ID" <<'PY'
import json
import sys
from pathlib import Path

json_dir = Path(sys.argv[1])
run_id = sys.argv[2]
report = {
    "suite_id": "fixture_suite",
    "run_id": run_id,
    "n_total": 1,
    "n_passed": 1,
    "pass_rate": 1.0,
    "blockers": [],
    "preflight": {},
}
(json_dir / "fixture_suite.json").write_text(json.dumps(report), encoding="utf-8")
summary = {
    "suite_results": [{"suite_id": "fixture_suite", "status": "passed", "exit_code": 0}]
}
(json_dir / "run_summary.json").write_text(json.dumps(summary), encoding="utf-8")
PY
  exit 0
fi
python3 - "$json_dir" <<'PY'
import json
import sys
from pathlib import Path

(Path(sys.argv[1]) / "run_summary.json").write_text(
    json.dumps({"suite_results": [{"suite_id": "fixture_suite", "status": "failed", "exit_code": 9}]}),
    encoding="utf-8",
)
PY
exit 9
""",
        encoding="utf-8",
    )
    (script_dir / "run_all_benchmarks.sh").chmod(0o755)
    (benchmark_dir / "claim_gate.py").write_text(
        """import argparse
import json
import os
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--json-dir", required=True)
parser.add_argument("--profile", required=True)
parser.add_argument("--output", required=True)
args = parser.parse_args()
mode = os.environ["FIXTURE_GATE_MODE"]
if mode == "process_error":
    raise SystemExit(7)
if mode == "malformed":
    Path(args.output).write_text("{", encoding="utf-8")
    raise SystemExit(0)
if mode == "report_presence":
    ready = (Path(args.json_dir) / "fixture_suite.json").is_file()
elif mode == "headline_withheld":
    ready = True
else:
    ready = mode == "pass"
headline_ready = ready and mode != "headline_withheld"
claim_profiles = {
    "frontier_frontier_claim": {"claim_ready": ready, "findings": []},
    "full_stack_publication_claim": {"claim_ready": headline_ready, "findings": []},
}
payload = {
    "profile": args.profile,
    "json_dir": args.json_dir,
    "default_claim_profile": "frontier_frontier_claim",
    "headline_claim_profile": "full_stack_publication_claim",
    "claim_profiles": claim_profiles,
    "claim_ready": ready,
    "headline_claim_ready": headline_ready,
    "all_claims_ready": ready and headline_ready,
    "findings": [],
}
Path(args.output).write_text(json.dumps(payload), encoding="utf-8")
Path(args.output).with_name("publication_benchmark_card.json").write_text("{}", encoding="utf-8")
print(json.dumps(payload))
raise SystemExit(0 if ready else 2)
""",
        encoding="utf-8",
    )

    output_dir = tmp_path / "reports"
    home = tmp_path / "home"
    output_dir.mkdir()
    home.mkdir()
    return repo_root, script_dir / RUNNER.name, output_dir, home


def _run(
    script: Path,
    output_dir: Path,
    home: Path,
    *,
    mode: str = "smoke",
    suite_mode: str = "pass",
    gate_mode: str = "pass",
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "PYTHON": sys.executable,
            "BENCH_RUN_ID": "fixture-run",
            "BENCH_COOLDOWN_S": "0",
            "FIXTURE_SUITE_MODE": suite_mode,
            "FIXTURE_GATE_MODE": gate_mode,
        }
    )
    return subprocess.run(
        ["bash", str(script), "--skip-prepare", "--mode", mode, "--json-dir", str(output_dir)],
        cwd=script.parents[3],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def _summary(output_dir: Path, filename: str = "run_summary.json") -> dict[str, object]:
    return json.loads((output_dir / filename).read_text(encoding="utf-8"))


def test_smoke_keeps_execution_pass_separate_from_withheld_claim(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)

    completed = _run(script, output_dir, home, gate_mode="withheld")

    summary = _summary(output_dir)
    assert completed.returncode == 0
    assert summary["execution_status"] == "passed"
    assert summary["claim_gate_status"] == "withheld"
    assert summary["release_status"] == "withheld"
    assert summary["claim_gate"]["claim_ready"] is False  # type: ignore[index]
    assert "execution_status" in completed.stdout
    assert '"claim_gate_status": "withheld"' in completed.stdout
    assert _summary(output_dir, "local_sota_summary.json")["claim_gate_status"] == "withheld"


def test_acceptance_requires_every_claim_profile_to_pass(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)

    completed = _run(script, output_dir, home, mode="acceptance", gate_mode="headline_withheld")

    summary = _summary(output_dir)
    assert completed.returncode == 4
    assert summary["execution_status"] == "passed"
    assert summary["claim_gate_status"] == "withheld"
    assert summary["claim_gate"]["claim_ready"] is True  # type: ignore[index]
    assert summary["claim_gate"]["headline_claim_ready"] is False  # type: ignore[index]
    assert summary["claim_gate"]["all_claims_ready"] is False  # type: ignore[index]
    assert (
        summary["claim_gate"]["claim_profiles"]["full_stack_publication_claim"]["claim_ready"]
        is False
    )  # type: ignore[index]


def test_acceptance_passes_when_execution_and_all_claims_pass(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)

    completed = _run(script, output_dir, home, mode="acceptance")

    summary = _summary(output_dir)
    assert completed.returncode == 0
    assert summary["execution_status"] == "passed"
    assert summary["claim_gate_status"] == "passed"
    assert summary["release_status"] == "passed"
    assert summary["claim_gate"]["all_claims_ready"] is True  # type: ignore[index]


def test_gate_process_error_is_not_a_withheld_claim(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)

    completed = _run(script, output_dir, home, gate_mode="process_error")

    summary = _summary(output_dir)
    assert completed.returncode == 3
    assert summary["claim_gate_status"] == "error"
    assert summary["claim_gate"]["error"] == "claim gate did not write claim_gate.json"  # type: ignore[index]
    assert not (output_dir / "claim_gate.json").exists()
    assert not (output_dir / "publication_benchmark_card.json").exists()


def test_malformed_gate_is_not_treated_as_a_withheld_claim(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)

    completed = _run(script, output_dir, home, gate_mode="malformed")

    summary = _summary(output_dir)
    assert completed.returncode == 3
    assert summary["claim_gate_status"] == "error"
    assert "Expecting property name" in summary["claim_gate"]["error"]  # type: ignore[index]


def test_failed_suite_is_separate_from_claim_withholding(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)

    completed = _run(
        script,
        output_dir,
        home,
        suite_mode="fail",
        gate_mode="report_presence",
    )

    summary = _summary(output_dir)
    assert completed.returncode == 2
    assert summary["execution_status"] == "failed"
    assert summary["claim_gate_status"] == "withheld"
    assert not (output_dir / "fixture_suite.json").exists()


def test_populated_output_directory_is_rejected_without_mutation(tmp_path: Path) -> None:
    _repo, script, output_dir, home = _fixture(tmp_path)
    prior_gate = output_dir / "claim_gate.json"
    prior_report = output_dir / "fixture_suite.json"
    prior_gate_bytes = json.dumps({"claim_ready": True, "all_claims_ready": True}).encode()
    prior_report_bytes = json.dumps({"suite_id": "fixture_suite", "run_id": "old-pass"}).encode()
    prior_gate.write_bytes(prior_gate_bytes)
    prior_report.write_bytes(prior_report_bytes)

    completed = _run(script, output_dir, home)

    assert completed.returncode == 1
    assert "Choose a fresh --json-dir" in completed.stderr
    assert prior_gate.read_bytes() == prior_gate_bytes
    assert prior_report.read_bytes() == prior_report_bytes
    assert not (output_dir / "run_summary.json").exists()


def test_symlink_output_path_is_rejected(tmp_path: Path) -> None:
    _repo, script, _output_dir, home = _fixture(tmp_path)
    target = tmp_path / "output-target"
    target.mkdir()
    symlink = tmp_path / "output-link"
    symlink.symlink_to(target, target_is_directory=True)

    completed = _run(script, symlink, home)

    assert completed.returncode == 1
    assert "Refusing benchmark output path through symlink" in completed.stderr
    assert list(target.iterdir()) == []
