#!/usr/bin/env python3
"""GY repo-wide capability coverage matrix check.

Recomputes the summary from the rows (so the headline counts cannot drift from the
grid) and checks the capability set against the registered historical Task 0
source. FAILS (exit 1) on any of:

  * a row missing a chain stage, or using a status outside the vocabulary;
  * a row with no `audits` citation, bad `gap_class`, or verb inconsistent with gap;
  * a declared summary that disagrees with the recomputed one;
  * a stale top-level digest;
  * unavailable source custody or a missing or unexpected capability ID.

Usage:
    python3 tools/quality/validation/check_layer3_gy_capability_coverage_matrix.py
        [--artifact PATH] [--json]

An alternate artifact is a copy under inspection for the same registered scope.
This is a documentary census, with no current runtime or GYD-16 authority.
"""

from __future__ import annotations

# The existing timing contract includes the initial import cost.
# ruff: noqa: E402
from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import hashlib
import json
import sys
import tomllib
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tools.lib.fs import (
    AdmittedPathError,
    FileReadMeasurement,
    admitted_read_bytes,
    measure_file_reads,
    measured_read_bytes,
)
from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint

ROOT = Path(__file__).resolve().parents[3]
SOURCE = (
    "architecture/policy_design_case/layer3_gy_task0_audit/"
    "layer3_gy_capability_coverage_matrix.json"
)
ART = ROOT / SOURCE
REGISTRY = ROOT / "architecture/generated_artifacts.toml"
FAMILY = "policy-design-case-layer3-gy-task0-audit-artifacts"

STAGES = [
    "contract",
    "producer",
    "artifact_or_event",
    "bridge",
    "consumer",
    "surface",
    "semantic_test",
]
STATUS = {
    "proven",
    "partial",
    "bridge_missing",
    "surface_missing",
    "absent",
    "not_audited",
    "out_of_route",
    "n/a",
}
VERB_GAP = {
    "wired_and_works": {"govern", "none"},
    "wired_but_ungoverned": {"govern", "repair", "build"},
    "wired_but_rotten": {"repair"},
    "built_not_wired": {"wire"},
    "contract_without_producer": {"build"},
    "producer_without_consumer": {"wire"},
    "partial": {"extend", "wire", "repair", "demote", "none"},
    "missing": {"build"},
    "blocked_upstream": {"none", "wire"},
}


def _read_owner_bytes(path: Path, measurement: FileReadMeasurement) -> bytes:
    try:
        return admitted_read_bytes(path, ROOT)
    except AdmittedPathError:
        measurement.record(
            path, "read_bytes", status="unreadable", error="outside_admitted_root"
        )
        raise


def _load_matrix(raw: bytes) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("matrix must be a JSON object")
    return value


def _capability_ids(rows: list[Any]) -> set[str]:
    return {
        row["capability"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("capability"), str)
        and row["capability"].strip()
    }


def _read_registered_source(
    measurement: FileReadMeasurement,
) -> tuple[dict[str, Any], set[str], str]:
    registry = tomllib.loads(_read_owner_bytes(REGISTRY, measurement).decode("utf-8"))
    families = registry.get("family")
    if not isinstance(families, list) or not all(
        isinstance(family, dict) for family in families
    ):
        raise ValueError("invalid generated-artifact family registry")
    named = [family for family in families if family.get("id") == FAMILY]
    claiming = [
        family
        for family in families
        if isinstance(family.get("outputs"), list) and SOURCE in family["outputs"]
    ]
    if (
        len(named) != 1
        or named != claiming
        or named[0].get("lifecycle") != "source_committed"
    ):
        raise ValueError(
            "Task 0 source must have one source_committed family registration"
        )
    integrity = named[0].get("source_integrity_sha256")
    expected = integrity.get(SOURCE) if isinstance(integrity, dict) else None
    if not isinstance(expected, str) or not expected.startswith("sha256:"):
        raise ValueError("Task 0 source has no registered byte digest")

    raw = _read_owner_bytes(ART, measurement)
    observed = "sha256:" + hashlib.sha256(raw).hexdigest()
    if observed != expected:
        raise ValueError(
            f"Task 0 source digest differs: expected={expected} actual={observed}"
        )
    baseline = _load_matrix(raw)
    rows = baseline.get("rows")
    if not isinstance(baseline.get("schema_version"), str):
        raise ValueError("registered Task 0 source has no schema version")
    if not isinstance(rows, list) or not rows:
        raise ValueError("registered Task 0 source has no row set")
    ids = _capability_ids(rows)
    if len(ids) != len(rows):
        raise ValueError(
            "registered Task 0 source has missing or duplicate capability IDs"
        )
    return baseline, ids, observed


def validate(
    art: Mapping[str, Any], *, expected_capabilities: set[str] | None = None
) -> list[dict[str, Any]]:
    """Check row integrity and reconcile capability IDs when a bound source is supplied."""
    v: list[dict[str, Any]] = []
    rows = art.get("rows")
    if not isinstance(rows, list) or not rows:
        return [{"code": "no_rows", "detail": "matrix has no rows"}]

    if expected_capabilities is not None:
        observed = _capability_ids(rows)
        if observed != expected_capabilities:
            v.append(
                {
                    "code": "capability_set_drift",
                    "detail": "capability IDs differ from the registered Task 0 source",
                    "missing": sorted(expected_capabilities - observed),
                    "unexpected": sorted(observed - expected_capabilities),
                }
            )

    # digest
    body = {k: art[k] for k in art if k != "digest"}
    exp = (
        "sha256:"
        + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    )
    if art.get("digest") != exp:
        v.append(
            {
                "code": "digest_mismatch",
                "detail": f"declared={art.get('digest')} expected={exp}",
            }
        )

    seen: set[str] = set()
    counters: dict[str, Counter[str]] = {stage: Counter() for stage in STAGES}
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            v.append({"code": "invalid_row", "detail": f"row {i}: expected an object"})
            continue
        cid = r.get("capability")
        if not isinstance(cid, str) or not cid.strip():
            v.append({"code": "invalid_capability", "detail": f"row {i}: {cid!r}"})
            cid = f"<row {i}>"
        if cid in seen:
            v.append({"code": "duplicate_capability", "detail": cid})
        seen.add(cid)
        chain = r.get("chain")
        for s in STAGES:
            c = chain.get(s) if isinstance(chain, dict) else None
            if not isinstance(c, dict) or "status" not in c:
                v.append({"code": "missing_stage", "detail": f"{cid}: {s}"})
                continue
            status = c["status"]
            if isinstance(status, str):
                counters[s][status] += 1
            if not isinstance(status, str) or status not in STATUS:
                v.append({"code": "bad_status", "detail": f"{cid}.{s}={status!r}"})
        if not r.get("audits"):
            v.append({"code": "uncited_row", "detail": cid})
        gap = r.get("gap_class")
        if not isinstance(gap, str) or gap not in VERB_GAP:
            v.append({"code": "bad_gap_class", "detail": f"{cid}: {gap!r}"})
        elif not isinstance(r.get("verb"), str) or r["verb"] not in VERB_GAP[gap]:
            v.append(
                {
                    "code": "verb_gap_mismatch",
                    "detail": f"{cid}: gap={gap} verb={r.get('verb')!r}",
                }
            )

    # recompute summary
    summary = art.get("summary")
    if not isinstance(summary, dict):
        summary = {}
    declared = summary.get("stage_status_counts")
    if not isinstance(declared, dict):
        declared = {}
    for s in STAGES:
        recomputed = dict(counters[s])
        if declared.get(s) != recomputed:
            v.append(
                {
                    "code": "summary_drift",
                    "detail": f"stage {s}: declared={declared.get(s)} recomputed={recomputed}",
                }
            )
    declared_rc = summary.get("row_count")
    if declared_rc != len(rows):
        v.append(
            {
                "code": "row_count_drift",
                "detail": f"declared={declared_rc} actual={len(rows)}",
            }
        )
    return v


def main(argv: list[str] | None = None) -> int:
    """Run the documentary check against the independently registered source."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--artifact", type=Path, default=ART)
    ap.add_argument("--json", action="store_true")
    args = parse_args_for_timing(
        ap,
        argv,
        mode_options=(),
    )
    selected = args.artifact.absolute()
    baseline = None
    expected = None
    digest = None
    art: dict[str, Any] = {}
    row_count = 0
    artifact_error = False
    violations: list[dict[str, Any]] = []
    with measure_file_reads(ROOT) as measurement:
        try:
            baseline, expected, digest = _read_registered_source(measurement)
        except (OSError, ValueError) as error:
            violations.append(
                {"code": "registered_source_unavailable", "detail": str(error)}
            )
        try:
            if selected == ART:
                art = (
                    baseline
                    if baseline is not None
                    else _load_matrix(_read_owner_bytes(ART, measurement))
                )
            else:
                art = _load_matrix(measured_read_bytes(selected))
        except (OSError, ValueError) as error:
            artifact_error = True
            violations.append({"code": "artifact_unavailable", "detail": str(error)})
        else:
            rows = art.get("rows")
            row_count = len(rows) if isinstance(rows, list) else 0
            if (
                baseline is not None
                and art.get("schema_version") != baseline["schema_version"]
            ):
                violations.append(
                    {
                        "code": "artifact_scope_mismatch",
                        "detail": "artifact schema differs from the registered Task 0 source",
                    }
                )
            violations.extend(validate(art, expected_capabilities=expected))
    reads = measurement.snapshot(
        complete_verdict=expected is not None and not artifact_error
    )
    reads["unresolved_by_construction"].append(
        "This check reconciles the capability IDs of the registered historical Task 0 source. "
        "Current runtime chains and the GYD-16 moved-row mapping are outside this check."
    )
    report = {
        "artifact": str(args.artifact),
        "status": "pass" if not violations else "fail",
        "row_count": row_count,
        "violation_count": len(violations),
        "violations": violations,
        "registered_source": {
            "registry": REGISTRY.relative_to(ROOT).as_posix(),
            "family": FAMILY,
            "source_path": SOURCE,
            "status": "bound" if expected is not None else "not_established",
            "sha256": digest,
            "capability_count": None if expected is None else len(expected),
        },
        "measurement": reads,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"GY capability coverage matrix: {report['status'].upper()} "
            f"(rows={row_count}, violations={len(violations)})"
        )
        for x in violations:
            fields = {k: val for k, val in x.items() if k not in ("code", "detail")}
            suffix = f" {json.dumps(fields)}" if fields else ""
            print(f"  [{x['code']}] {x['detail']}{suffix}")
        print(
            f"Registered Task 0 capability denominator: "
            f"{'not established' if expected is None else len(expected)}"
        )
        print(f"Measurement: {json.dumps(reads, ensure_ascii=False)}")
    if artifact_error:
        return 2
    return 0 if not violations else 1


if __name__ == "__main__":
    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
