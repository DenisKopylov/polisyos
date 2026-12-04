#!/usr/bin/env python3
"""GY workflow-mode truth audit check.

Re-derives the node-set algebra from the LIVE workflow specs and confirms the
committed audit artifact matches reality. FAILS (exit 1) on any of:

  * the audit's node_counts / shared-spine / unique-set claims diverging from the
    live specs (audit drifted from code);
  * the shared-spine node_id-identity claim being false;
  * a stale top-level digest;
  * missing required sections.

This makes the artifact a recomputed claim, not prose.

Usage:
    python3 -m tools.quality.validation.check_layer3_gy_workflow_mode_truth_audit [--json]
    python3 -m tools.quality.validation.check_layer3_gy_workflow_mode_truth_audit --write-current <new-path>
    python3 -m tools.quality.validation.check_layer3_gy_workflow_mode_truth_audit --check-current <path>

The current modes emit a JSON receipt for a separate versioned projection of
the live declarative workflow graphs. --artifact selects the historical input
whose bytes are linked; the current modes leave the historical census intact.
"""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import hashlib
import inspect
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.lib.fs import measure_file_reads, measured_read_bytes, write_json_exclusive
from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint

if TYPE_CHECKING:
    from polisyos.scientist.orchestration.engine.workflow_spec import WorkflowSpec

ROOT = Path(__file__).resolve().parents[3]
ART = (
    ROOT
    / "architecture"
    / "policy_design_case"
    / "layer3_gy_task0_audit"
    / "layer3_gy_workflow_mode_truth_audit.json"
)

REQUIRED_SECTIONS = (
    "selection_truth",
    "workflow_specs",
    "execution_census_real_panel",
    "shared_spine_governance_tail_blocker",
    "consolidation_map",
    "recommended_target_for_future_work",
)

CURRENT_SCHEMA = "policyos.policy_design_case.layer3_gy_workflow_mode_current.v1"
CURRENT_UNRESOLVED = {
    "runtime_dispatch_and_execution": "Routing, node resolution and execution outcomes.",
    "historical_execution_census": "Historical panel findings and their currency.",
    "transitive_import_provenance": "Identity of loaded Python bytes and wider dependency closure.",
    "publication_authority": "Institutional approval and downstream publication eligibility.",
}


def _live_builders() -> dict[str, Callable[[], WorkflowSpec]]:
    sys.path.insert(0, str(ROOT / "src"))
    try:
        from loguru import logger as _l  # type: ignore
    except ModuleNotFoundError as exc:
        if exc.name != "loguru":
            raise
    else:
        _l.remove()
    from polisyos.scientist.orchestration.workflows.causal_full import causal_full_workflow_spec
    from polisyos.scientist.orchestration.workflows.policy_design import (
        policy_design_workflow_spec,
    )
    from polisyos.scientist.orchestration.workflows.policy_verified import (
        policy_verified_workflow_spec,
    )

    return {
        "policy_design": policy_design_workflow_spec,
        "causal_full": causal_full_workflow_spec,
        "policy_verified": policy_verified_workflow_spec,
    }


def _live_specs() -> dict[str, dict[str, str]]:
    return {
        name: {node.alias: str(node.node_id) for node in build().nodes}
        for name, build in _live_builders().items()
    }


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _json_digest(value: Any) -> str:
    return _sha256(json.dumps(value, sort_keys=True).encode("utf-8"))


def _current_projection(historical_path: Path) -> dict[str, Any]:
    historical_sha256 = _sha256(measured_read_bytes(historical_path))
    specs = {}
    sources = {}
    for name, build in sorted(_live_builders().items()):
        source = inspect.getsourcefile(build)
        if source is None:
            raise ValueError(f"Workflow builder source unavailable: {name}")
        sources[name] = {
            "module": build.__module__,
            "function": build.__name__,
            "source_sha256": _sha256(measured_read_bytes(Path(source).resolve())),
        }
        specs[name] = build().model_dump(mode="json")

    body = {
        "schema_version": CURRENT_SCHEMA,
        "historical_audit_sha256": historical_sha256,
        "checker_source_sha256": _sha256(measured_read_bytes(Path(__file__).resolve())),
        "workflow_sources": sources,
        "workflow_specs": specs,
        "unresolved_by_construction": CURRENT_UNRESOLVED,
    }
    return {**body, "digest": _json_digest(body)}


def _check_current(path: Path, expected: dict[str, Any]) -> list[dict[str, str]]:
    observed = json.loads(measured_read_bytes(path))
    if not isinstance(observed, dict):
        return [{"code": "invalid_current_projection", "detail": "Expected a JSON object."}]
    declared_digest = observed.pop("digest", None)
    violations = []
    if declared_digest != _json_digest(observed):
        violations.append({"code": "digest_mismatch", "detail": "Current projection digest."})
    for key in sorted((observed.keys() | expected.keys()) - {"digest"}):
        if (
            key not in observed
            or key not in expected
            or _json_digest(observed[key]) != _json_digest(expected[key])
        ):
            violations.append({"code": "current_workflow_projection_drift", "detail": key})
    return violations


def _run_current(historical_path: Path, current_path: Path, *, write: bool) -> int:
    with measure_file_reads(ROOT) as reads:
        try:
            projection = _current_projection(historical_path)
            if write:
                write_json_exclusive(current_path, projection)
                violations = []
            else:
                violations = _check_current(current_path, projection)
        except Exception as exc:
            violations = [
                {"code": "current_projection_unrun", "detail": f"{type(exc).__name__}: {exc}"}
            ]
            status, exit_code = "UNRUN", 2
        else:
            status, exit_code = ("fail", 1) if violations else ("pass", 0)

    report = {
        "artifact": str(current_path),
        "historical_input": str(historical_path),
        "mode": "write-current" if write else "check-current",
        "status": status,
        "violation_count": len(violations),
        "violations": violations,
        "selector": "Three native declarative WorkflowSpec builders and the selected historical input.",
        "unresolved_by_construction": CURRENT_UNRESOLVED,
        "read_measurement": reads.snapshot(complete_verdict=exit_code != 2),
    }
    print(json.dumps(report, indent=2))
    return exit_code


def validate(art: dict) -> list[dict]:
    v: list[dict] = []
    for s in REQUIRED_SECTIONS:
        if s not in art:
            v.append({"code": "missing_section", "detail": s})

    # digest
    body = {k: art[k] for k in art if k != "digest"}
    expected = _json_digest(body)
    if art.get("digest") != expected:
        v.append(
            {
                "code": "digest_mismatch",
                "detail": f"declared={art.get('digest')} expected={expected}",
            }
        )

    # recompute node-set algebra from live specs
    try:
        live = _live_specs()
    except Exception as exc:  # pragma: no cover
        v.append({"code": "live_spec_load_failed", "detail": str(exc)[:160]})
        return v

    sets = {k: set(live[k]) for k in live}
    common = sets["policy_design"] & sets["causal_full"] & sets["policy_verified"]
    ws = art.get("workflow_specs", {})

    claimed_counts = ws.get("node_counts", {})
    live_counts = {k: len(live[k]) for k in live}
    if claimed_counts != live_counts:
        v.append(
            {"code": "node_count_drift", "detail": f"claimed={claimed_counts} live={live_counts}"}
        )

    if sorted(ws.get("shared_spine_common_to_all_3", [])) != sorted(common):
        v.append(
            {
                "code": "shared_spine_drift",
                "detail": f"claimed {len(ws.get('shared_spine_common_to_all_3', []))} vs live {len(common)}",
            }
        )

    # node_id identity across the common spine
    nonident = [a for a in common if len({live[k][a] for k in live}) != 1]
    if nonident:
        v.append({"code": "shared_spine_node_id_not_identical", "detail": str(sorted(nonident))})

    # pv subset claim
    claim_subset = ws.get("policy_verified_is_subset_of_policy_design_nodes")
    live_subset = sets["policy_verified"] <= sets["policy_design"]
    if claim_subset != live_subset:
        v.append(
            {
                "code": "pv_subset_claim_drift",
                "detail": f"claimed={claim_subset} live={live_subset}",
            }
        )

    # only_* sets
    checks = {
        "only_policy_design": sets["policy_design"] - sets["causal_full"] - sets["policy_verified"],
        "only_causal_full": sets["causal_full"] - sets["policy_design"] - sets["policy_verified"],
        "only_policy_verified": sets["policy_verified"]
        - sets["policy_design"]
        - sets["causal_full"],
    }
    for key, live_set in checks.items():
        if sorted(ws.get(key, [])) != sorted(live_set):
            v.append(
                {
                    "code": f"{key}_drift",
                    "detail": f"claimed={sorted(ws.get(key, []))} live={sorted(live_set)}",
                }
            )

    return v


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--artifact", type=Path, default=ART)
    ap.add_argument("--json", action="store_true")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write-current", type=Path)
    mode.add_argument("--check-current", type=Path)
    args = parse_args_for_timing(
        ap,
        argv,
        mode_options=("--write-current", "--check-current"),
    )
    if args.write_current is not None:
        return _run_current(args.artifact, args.write_current, write=True)
    if args.check_current is not None:
        return _run_current(args.artifact, args.check_current, write=False)
    if not args.artifact.exists():
        print(f"FAIL: artifact not found: {args.artifact}", file=sys.stderr)
        return 2
    art = json.loads(args.artifact.read_text())
    violations = validate(art)
    report = {
        "artifact": str(args.artifact),
        "status": "pass" if not violations else "fail",
        "violation_count": len(violations),
        "violations": violations,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"GY workflow-mode truth audit: {report['status'].upper()} (violations={len(violations)})"
        )
        for x in violations:
            print(f"  [{x['code']}] {x['detail']}")
    return 0 if not violations else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
