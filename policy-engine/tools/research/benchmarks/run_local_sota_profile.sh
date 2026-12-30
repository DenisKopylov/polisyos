#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
PYTHON="${PYTHON:-python3}"
export PYTHONPATH="${REPO_ROOT}/src:${REPO_ROOT}:${PYTHONPATH:-}"

PROFILE="air-m2"
MODE="smoke"
PREPARE=1
QUIET_FLAG="--quiet"
COOLDOWN_S="${BENCH_COOLDOWN_S:-1}"
DATA_ROOT="${REPO_ROOT}/data/raw/benchmarks/local_real"
JSON_DIR="${SCRIPT_DIR}/_reports/local_sota_${PROFILE}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)
      PROFILE="$2"
      JSON_DIR="${SCRIPT_DIR}/_reports/local_sota_${PROFILE}"
      shift 2
      ;;
    --mode)
      MODE="$2"
      shift 2
      ;;
    --json-dir)
      JSON_DIR="$2"
      shift 2
      ;;
    --data-root)
      DATA_ROOT="$2"
      shift 2
      ;;
    --skip-prepare)
      PREPARE=0
      shift
      ;;
    --verbose)
      QUIET_FLAG=""
      shift
      ;;
    --cooldown-s)
      COOLDOWN_S="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

export OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}"
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}"
export VECLIB_MAXIMUM_THREADS="${VECLIB_MAXIMUM_THREADS:-1}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-1}"
export NUMEXPR_NUM_THREADS="${NUMEXPR_NUM_THREADS:-1}"
RUN_ID="${BENCH_RUN_ID:-local-sota-${PROFILE}-$(date -u +%Y%m%dT%H%M%SZ)}"
ESTIMATOR_PROFILE="${BENCH_ESTIMATOR_PROFILE:-flagship_competitive}"
ESTIMATION_METHOD_PROFILE="${BENCH_ESTIMATION_METHOD_PROFILE:-}"
if [[ -z "${ESTIMATION_METHOD_PROFILE}" ]]; then
  if [[ "${MODE}" == "smoke" ]]; then
    ESTIMATION_METHOD_PROFILE="production_estimation"
  else
    ESTIMATION_METHOD_PROFILE="full_matrix_estimation"
  fi
fi
export BENCH_RUN_ID="${RUN_ID}"
export BENCH_ESTIMATOR_PROFILE="${ESTIMATOR_PROFILE}"
export BENCH_ESTIMATION_METHOD_PROFILE="${ESTIMATION_METHOD_PROFILE}"
export BENCH_PROFILE="${PROFILE}"

export BENCH_LOCAL_REQUESTED_JSON_DIR="${JSON_DIR}"
JSON_DIR="$("${PYTHON}" - << 'PY'
import os
import sys
from pathlib import Path

requested = Path(os.environ["BENCH_LOCAL_REQUESTED_JSON_DIR"]).expanduser()
output_dir = Path(os.path.abspath(requested))
for candidate in (output_dir, *output_dir.parents):
    if candidate.is_symlink():
        print(f"Refusing benchmark output path through symlink: {candidate}", file=sys.stderr)
        raise SystemExit(1)

if output_dir.exists():
    if not output_dir.is_dir():
        print(f"Benchmark output path is not a directory: {output_dir}", file=sys.stderr)
        raise SystemExit(1)
    if next(output_dir.iterdir(), None) is not None:
        print(
            f"Benchmark output directory is not empty: {output_dir}. "
            "Choose a fresh --json-dir to preserve existing reports.",
            file=sys.stderr,
        )
        raise SystemExit(1)
else:
    output_dir.mkdir(parents=True, exist_ok=True)

print(output_dir)
PY
)"
CLAIM_GATE_FILE="${JSON_DIR}/claim_gate.json"
PUBLICATION_CARD_FILE="${JSON_DIR}/publication_benchmark_card.json"

if [[ "${PREPARE}" == "1" ]]; then
  "${PYTHON}" "${SCRIPT_DIR}/prepare_real_benchmark_data.py" \
    --profile "${PROFILE}" \
    --data-root "${DATA_ROOT}"
fi

export ACIC_DATA_DIR="${DATA_ROOT}/acic"
export LBIDD_DATA_DIR="${DATA_ROOT}/lbidd"
export REALCAUSE_DATA_DIR="${DATA_ROOT}/realcause"

SUITES=()
while IFS= read -r line; do
  SUITES+=("${line}")
done < <(
  BENCH_PROFILE="${PROFILE}" "${PYTHON}" - << 'PY'
import os
from benchmarks.suite_registry import suites_for_profile

for spec in suites_for_profile(os.environ["BENCH_PROFILE"]):
    print(spec.suite_id)
PY
)

FAILURES=0
PASSED=0
STATUS_ROWS_FILE="$(mktemp)"
trap 'rm -f "${STATUS_ROWS_FILE}"' EXIT

for suite in "${SUITES[@]}"; do
  echo "==> ${suite}"
  if BENCH_RUN_ID="${RUN_ID}" BENCH_ESTIMATOR_PROFILE="${ESTIMATOR_PROFILE}" BENCH_PROFILE="${PROFILE}" \
    bash "${SCRIPT_DIR}/run_all_benchmarks.sh" --mode "${MODE}" --profile "${PROFILE}" --circuit "${suite}" --json-dir "${JSON_DIR}" ${QUIET_FLAG}; then
    PASSED=$((PASSED + 1))
  else
    FAILURES=$((FAILURES + 1))
  fi

  export BENCH_LOCAL_SUITE="${suite}"
  export BENCH_LOCAL_JSON_DIR="${JSON_DIR}"
  export BENCH_LOCAL_RUN_SUMMARY="${JSON_DIR}/run_summary.json"
  export BENCH_LOCAL_STATUS_ROWS_FILE="${STATUS_ROWS_FILE}"
  "${PYTHON}" - << 'PY'
import json
import os
from pathlib import Path

suite = os.environ["BENCH_LOCAL_SUITE"]
json_dir = Path(os.environ["BENCH_LOCAL_JSON_DIR"])
summary_path = Path(os.environ["BENCH_LOCAL_RUN_SUMMARY"])
default_report_path = json_dir / f"{suite}.json"
row = {
    "suite_id": suite,
    "status": "suite_crashed_before_report",
    "failure_reason": "suite_crashed_before_report",
    "report_path": str(default_report_path),
    "n_total": None,
    "n_passed": None,
    "pass_rate": None,
    "blockers": [],
    "preflight": {},
}
if summary_path.exists():
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    suite_row = next(
        (item for item in summary.get("suite_results", []) if item.get("suite_id") == suite),
        None,
    )
    if suite_row is None:
        row["status"] = "suite_not_registered"
        row["failure_reason"] = "suite_not_registered"
    else:
        row["status"] = suite_row.get("status", row["status"])
        row["failure_reason"] = suite_row.get("failure_reason")
        row["exit_code"] = suite_row.get("exit_code")
        row["report_path"] = suite_row.get("report_path", row["report_path"])
        report_path = Path(row["report_path"])
        if report_path.exists():
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            row["n_total"] = payload.get("n_total")
            row["n_passed"] = payload.get("n_passed")
            row["pass_rate"] = payload.get("pass_rate")
            row["blockers"] = payload.get("blockers", [])
            row["preflight"] = payload.get("preflight", {})
            row["run_id"] = payload.get("run_id") or payload.get("preflight", {}).get("run_id")
            row["benchmark_tier"] = payload.get("benchmark_tier")
            row["estimator_profile"] = payload.get("estimator_profile")
with open(os.environ["BENCH_LOCAL_STATUS_ROWS_FILE"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(row) + "\n")
PY

  if [[ "${COOLDOWN_S}" != "0" ]]; then
    sleep "${COOLDOWN_S}"
  fi
done

export BENCH_LOCAL_JSON_DIR="${JSON_DIR}"
export BENCH_LOCAL_PROFILE="${PROFILE}"
export BENCH_LOCAL_MODE="${MODE}"
BENCH_LOCAL_SUITES="$(
  IFS=,
  echo "${SUITES[*]}"
)"
export BENCH_LOCAL_SUITES
export BENCH_LOCAL_RUN_ID="${RUN_ID}"
export BENCH_LOCAL_ESTIMATOR_PROFILE="${ESTIMATOR_PROFILE}"
export BENCH_LOCAL_STATUS_ROWS_FILE="${STATUS_ROWS_FILE}"
export BENCH_LOCAL_EXECUTION_STATUS="$([[ "${FAILURES}" -eq 0 ]] && echo passed || echo failed)"
"${PYTHON}" - << 'PY'
import json
import os
from pathlib import Path

json_dir = Path(os.environ["BENCH_LOCAL_JSON_DIR"])
rows_path = Path(os.environ["BENCH_LOCAL_STATUS_ROWS_FILE"])
rows = []
if rows_path.exists():
    for raw_line in rows_path.read_text(encoding="utf-8").splitlines():
        if raw_line.strip():
            rows.append(json.loads(raw_line))

summary = {
    "run_id": os.environ["BENCH_LOCAL_RUN_ID"],
    "profile": os.environ["BENCH_LOCAL_PROFILE"],
    "mode": os.environ["BENCH_LOCAL_MODE"],
    "benchmark_tier": "local_evidence" if os.environ["BENCH_LOCAL_MODE"] == "smoke" else "research_acceptance",
    "execution_status": os.environ["BENCH_LOCAL_EXECUTION_STATUS"],
    "estimator_profile": os.environ["BENCH_LOCAL_ESTIMATOR_PROFILE"],
    "json_dir": str(json_dir),
    "suites": rows,
}
summary["n_suites"] = len(summary["suites"])
summary["n_passed_suites"] = sum(1 for suite in summary["suites"] if suite.get("status") == "passed")
summary["n_failed_suites"] = summary["n_suites"] - summary["n_passed_suites"]
summary["status_counts"] = {}
for suite in summary["suites"]:
    key = suite.get("status", "unknown")
    summary["status_counts"][key] = summary["status_counts"].get(key, 0) + 1

for filename in ("run_summary.json", "local_sota_summary.json"):
    path = json_dir / filename
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
PY

GATE_EXIT=0
set +e
"${PYTHON}" "${REPO_ROOT}/benchmarks/claim_gate.py" \
  --json-dir "${JSON_DIR}" \
  --profile "${PROFILE}" \
  --output "${CLAIM_GATE_FILE}" > /dev/null
GATE_EXIT=$?
set -e

export BENCH_LOCAL_GATE_EXIT="${GATE_EXIT}"
export BENCH_LOCAL_GATE_FILE="${CLAIM_GATE_FILE}"
export BENCH_LOCAL_CARD_FILE="${PUBLICATION_CARD_FILE}"
export BENCH_LOCAL_PROFILE="${PROFILE}"
export BENCH_LOCAL_JSON_DIR="${JSON_DIR}"
export BENCH_LOCAL_MODE="${MODE}"
export BENCH_LOCAL_FAILURES="${FAILURES}"
"${PYTHON}" - << 'PY'
import json
import os
from pathlib import Path

json_dir = Path(os.environ["BENCH_LOCAL_JSON_DIR"])
gate_path = Path(os.environ["BENCH_LOCAL_GATE_FILE"])
card_path = Path(os.environ["BENCH_LOCAL_CARD_FILE"])
gate_exit = int(os.environ["BENCH_LOCAL_GATE_EXIT"])
expected_profile = os.environ["BENCH_LOCAL_PROFILE"]
gate_payload = None
gate_error = None

try:
    if not gate_path.is_file():
        raise ValueError("claim gate did not write claim_gate.json")
    gate_payload = json.loads(gate_path.read_text(encoding="utf-8"))
    if not isinstance(gate_payload, dict):
        raise ValueError("claim gate output must be a JSON object")
    if gate_payload.get("profile") != expected_profile:
        raise ValueError("claim gate profile does not match this run")
    if gate_payload.get("json_dir") != str(json_dir):
        raise ValueError("claim gate output directory does not match this run")
    claim_profiles = gate_payload.get("claim_profiles")
    default_profile = gate_payload.get("default_claim_profile")
    headline_profile = gate_payload.get("headline_claim_profile")
    if (
        not isinstance(claim_profiles, dict)
        or not isinstance(default_profile, str)
        or not isinstance(headline_profile, str)
    ):
        raise ValueError("claim gate output is missing claim profile results")
    profile_statuses = [
        item.get("claim_ready") for item in claim_profiles.values() if isinstance(item, dict)
    ]
    default_result = claim_profiles.get(default_profile)
    headline_result = claim_profiles.get(headline_profile)
    if (
        not isinstance(default_result, dict)
        or type(default_result.get("claim_ready")) is not bool
        or not isinstance(headline_result, dict)
        or type(headline_result.get("claim_ready")) is not bool
        or type(gate_payload.get("claim_ready")) is not bool
        or type(gate_payload.get("all_claims_ready")) is not bool
        or type(gate_payload.get("headline_claim_ready")) is not bool
        or len(profile_statuses) != len(claim_profiles)
        or any(type(status) is not bool for status in profile_statuses)
    ):
        raise ValueError("claim gate output has malformed readiness fields")
    if gate_payload["claim_ready"] != default_result["claim_ready"]:
        raise ValueError("claim gate default status contradicts its profile result")
    if gate_payload["headline_claim_ready"] != headline_result["claim_ready"]:
        raise ValueError("claim gate headline status contradicts its profile result")
    if gate_payload["all_claims_ready"] != all(profile_statuses):
        raise ValueError("claim gate aggregate status contradicts its profile results")
    expected_exit = 0 if gate_payload["claim_ready"] else 2
    if gate_exit != expected_exit:
        raise ValueError(f"claim gate exited {gate_exit}, expected {expected_exit} for its verdict")
    if not card_path.is_file():
        raise ValueError("claim gate did not write publication_benchmark_card.json")
except (OSError, ValueError, json.JSONDecodeError) as exc:
    gate_error = str(exc)

if gate_error is not None:
    gate_status = "error"
elif gate_payload["all_claims_ready"]:
    gate_status = "passed"
else:
    gate_status = "withheld"

execution_status = "failed" if int(os.environ["BENCH_LOCAL_FAILURES"]) else "passed"
if execution_status == "failed":
    release_status = "failed"
elif gate_status == "error":
    release_status = "error"
else:
    release_status = gate_status

gate_summary = {
    "status": gate_status,
    "exit_code": gate_exit,
    "path": str(gate_path),
}
if gate_error is not None:
    gate_summary["error"] = gate_error
else:
    gate_summary.update(
        {
            "default_claim_profile": gate_payload["default_claim_profile"],
            "claim_ready": gate_payload["claim_ready"],
            "headline_claim_ready": gate_payload["headline_claim_ready"],
            "all_claims_ready": gate_payload["all_claims_ready"],
            "claim_profiles": {
                name: {
                    "claim_ready": result["claim_ready"],
                    "findings": result.get("findings", []),
                }
                for name, result in claim_profiles.items()
            },
            "findings": gate_payload.get("findings", []),
        }
    )

for filename in ("run_summary.json", "local_sota_summary.json"):
    path = json_dir / filename
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["execution_status"] = execution_status
    summary["claim_gate_status"] = gate_status
    summary["claim_gate"] = gate_summary
    summary["release_status"] = release_status
    path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if filename == "run_summary.json":
        printed_summary = summary

print(json.dumps(printed_summary, indent=2))
PY

GATE_STATUS="$("${PYTHON}" -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["claim_gate_status"])' "${JSON_DIR}/run_summary.json")"
if [[ "${FAILURES}" -eq 0 ]]; then
  if [[ "${GATE_STATUS}" == "error" ]]; then
    exit 3
  fi
  if [[ "${MODE}" != "smoke" ]] && [[ "${GATE_STATUS}" != "passed" ]]; then
    exit 4
  fi
  exit 0
fi
exit 2
