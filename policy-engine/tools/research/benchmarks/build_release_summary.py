"""Merge benchmark JSON artifacts into a contour-aware release summary."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

_POLICY_ENGINE_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(_POLICY_ENGINE_ROOT / "src"), str(_POLICY_ENGINE_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from benchmarks.suite_registry import spec_by_suite_id  # noqa: E402


def _load_suite_payloads(json_dir: Path) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for path in sorted(json_dir.rglob("*.json")):
        if path.name in {
            "summary.json",
            "run_summary.json",
            "last_suite_summary.json",
            "release_summary.json",
        }:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot verify the release inputs in {path}") from exc
        if isinstance(payload, dict) and payload.get("suite_id"):
            payloads.append(payload)
    return payloads


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _merge_leaderboards(target: dict[str, Any], tables: dict[str, Any], *, suite_id: str) -> None:
    for table_name, rows in (tables or {}).items():
        table_entry = target.setdefault(table_name, {})
        for row_name, metrics in (rows or {}).items():
            row_entry = table_entry.setdefault(row_name, {"sources": []})
            if suite_id not in row_entry["sources"]:
                row_entry["sources"].append(suite_id)
            for metric_name, value in (metrics or {}).items():
                metric_entry = row_entry.setdefault(metric_name, [])
                if _is_number(value):
                    metric_entry.append(float(value))


def _finalize_leaderboards(raw: dict[str, Any]) -> dict[str, Any]:
    finalized: dict[str, Any] = {}
    for table_name, rows in raw.items():
        finalized[table_name] = {}
        for row_name, payload in rows.items():
            row = {"sources": list(payload.get("sources", []))}
            for metric_name, values in payload.items():
                if metric_name == "sources":
                    continue
                row[metric_name] = float(sum(values) / len(values)) if values else 0.0
            finalized[table_name][row_name] = row
    return finalized


def _execution_status(payload: dict[str, Any]) -> str:
    status = payload.get("overall_status")
    if not isinstance(status, str):
        return "unknown"
    normalized = status.strip().lower()
    return (
        normalized
        if normalized in {"passed", "over_budget", "skipped", "failed", "error"}
        else "unknown"
    )


def _payload_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _suite_result_key(
    payload: dict[str, Any], *, fingerprint: str, suite_id_counts: Counter[str]
) -> str:
    suite_id = str(payload.get("suite_id") or "")
    return suite_id if suite_id_counts[suite_id] == 1 else f"{suite_id}@{fingerprint}"


def _payload_lane_identity(payload: dict[str, Any]) -> tuple[str, str, str, str, str]:
    suite_id = payload.get("suite_id")
    spec = spec_by_suite_id(suite_id) if isinstance(suite_id, str) else None
    canonical_suite_id = spec.suite_id if spec is not None else str(suite_id or "")
    return (
        canonical_suite_id,
        str(payload.get("validation_contour") or "legacy"),
        str(payload.get("visibility") or "public"),
        str(payload.get("mode") or ""),
        str(payload.get("benchmark_tier") or ""),
    )


def _release_gate_input(
    payload: dict[str, Any], *, duplicate_input: bool = False, same_lane_conflict: bool = False
) -> dict[str, Any]:
    gate_payload = payload.get("release_gate_results")
    reported_passes_all = (
        gate_payload.get("passes_all")
        if isinstance(gate_payload, dict) and type(gate_payload.get("passes_all")) is bool
        else None
    )
    if same_lane_conflict:
        return {
            "passes_all": None,
            "reported_passes_all": reported_passes_all,
            "status": "same_lane_conflict",
        }
    if duplicate_input:
        return {
            "passes_all": None,
            "reported_passes_all": reported_passes_all,
            "status": "duplicate_input",
        }
    suite_id = payload.get("suite_id")
    spec = spec_by_suite_id(suite_id) if isinstance(suite_id, str) else None
    if spec is None:
        return {
            "passes_all": None,
            "reported_passes_all": reported_passes_all,
            "status": "unregistered_suite",
        }
    if "release_gate_results" not in payload:
        return {"passes_all": None, "reported_passes_all": None, "status": "missing"}
    if not isinstance(gate_payload, dict):
        return {"passes_all": None, "reported_passes_all": None, "status": "malformed"}
    if "passes_all" not in gate_payload:
        return {"passes_all": None, "reported_passes_all": None, "status": "missing"}
    if type(gate_payload["passes_all"]) is not bool:
        return {"passes_all": None, "reported_passes_all": None, "status": "malformed"}

    passes_all = gate_payload["passes_all"]
    execution_status = _execution_status(payload)
    control_suite = spec is not None and (
        spec.proof_class == "capability_gap" or spec.suite_id == "symbolic"
    )
    if control_suite and passes_all:
        # These controls establish scoped outcomes. A saved report flag cannot
        # supply an independent claim adjudication to this projection.
        return {
            "passes_all": None,
            "reported_passes_all": True,
            "status": "verification_missing",
        }
    if passes_all and execution_status not in {"passed", "over_budget"}:
        return {
            "passes_all": None,
            "reported_passes_all": passes_all,
            "status": "contradictory_execution",
        }
    if (
        not passes_all
        and not control_suite
        and execution_status == "passed"
        and not (payload.get("suite_id") == "temporal_hidden" and payload.get("mode") == "smoke")
    ):
        return {
            "passes_all": False,
            "reported_passes_all": passes_all,
            "status": "contradictory_execution",
        }
    return {
        "passes_all": passes_all,
        "reported_passes_all": passes_all,
        "status": "explicit_pass" if passes_all else "explicit_fail",
    }


def _new_gate_summary_bucket() -> dict[str, Any]:
    return {
        "n_suites": 0,
        "n_passing": 0,
        "n_failing": 0,
        "n_unadjudicated": 0,
        "n_duplicate_inputs": 0,
        "n_same_lane_conflicts": 0,
        "n_contradictory_inputs": 0,
        "execution_status_counts": {},
        "suite_results": {},
    }


def _record_gate_summary(
    target: dict[str, Any],
    payload: dict[str, Any],
    *,
    duplicate_input: bool = False,
    same_lane_conflict: bool = False,
) -> dict[str, Any]:
    decision = _release_gate_input(
        payload,
        duplicate_input=duplicate_input,
        same_lane_conflict=same_lane_conflict,
    )
    execution_status = _execution_status(payload)
    target["n_suites"] += 1
    status_counts = target["execution_status_counts"]
    status_counts[execution_status] = status_counts.get(execution_status, 0) + 1
    if decision["passes_all"] is True:
        target["n_passing"] += 1
    elif decision["passes_all"] is False:
        target["n_failing"] += 1
    else:
        target["n_unadjudicated"] += 1
    if decision["status"] == "duplicate_input":
        target["n_duplicate_inputs"] += 1
    if decision["status"] == "same_lane_conflict":
        target["n_same_lane_conflicts"] += 1
    if decision["status"] == "contradictory_execution":
        target["n_contradictory_inputs"] += 1
    return decision


def _merge_gate_results(
    target: dict[str, Any],
    payload: dict[str, Any],
    *,
    duplicate_input: bool = False,
    same_lane_conflict: bool = False,
    suite_result_key: str | None = None,
) -> None:
    contour = str(payload.get("validation_contour") or "legacy")
    family = str(payload.get("benchmark_family") or payload.get("suite_id") or "unknown")
    suite_id = str(payload.get("suite_id") or "")
    family_entry = target.setdefault(contour, {}).setdefault(
        family,
        _new_gate_summary_bucket(),
    )
    decision = _record_gate_summary(
        family_entry,
        payload,
        duplicate_input=duplicate_input,
        same_lane_conflict=same_lane_conflict,
    )
    overall_status = str(payload.get("overall_status") or "")
    gate_payload = payload.get("release_gate_results")
    checks = gate_payload.get("checks", {}) if isinstance(gate_payload, dict) else {}
    family_entry["suite_results"][suite_result_key or suite_id] = {
        "passes_all": decision["passes_all"],
        "reported_passes_all": decision["reported_passes_all"],
        "release_gate_input_status": decision["status"],
        "payload_digest_sha256": _payload_fingerprint(payload),
        "overall_status": overall_status,
        "checks": checks if isinstance(checks, dict) else {},
        "visibility": payload.get("visibility"),
    }


def _merge_comparator_execution(
    target: dict[str, Any], payload: dict[str, Any], *, suite_result_key: str | None = None
) -> None:
    contour = str(payload.get("validation_contour") or "legacy")
    suite_id = suite_result_key or str(payload.get("suite_id") or "")
    for label, run_payload in (payload.get("comparator_runs") or {}).items():
        entry = target.setdefault(contour, {}).setdefault(
            label,
            {
                "n_suites": 0,
                "n_available": 0,
                "n_executed": 0,
                "n_cases": 0,
                "n_supported": 0,
                "suite_ids": [],
                "failure_reasons": [],
            },
        )
        entry["n_suites"] += 1
        entry["n_available"] += 1 if run_payload.get("available") else 0
        entry["n_executed"] += 1 if run_payload.get("executed") else 0
        entry["n_cases"] += int(run_payload.get("n_cases") or 0)
        entry["n_supported"] += int(run_payload.get("n_supported") or 0)
        if suite_id not in entry["suite_ids"]:
            entry["suite_ids"].append(suite_id)
        for reason in run_payload.get("failure_reasons", []):
            text = str(reason)
            if text and text not in entry["failure_reasons"]:
                entry["failure_reasons"].append(text)


def _build_shadow_evidence_status(
    payloads: list[dict[str, Any]],
    *,
    duplicate_fingerprints: set[str],
    same_lane_conflicts: set[tuple[str, str, str, str, str]],
    suite_id_counts: Counter[str],
) -> dict[str, Any]:
    status: dict[str, Any] = {"n_shadow_suites": 0, "suites": {}}
    for payload in payloads:
        if str(payload.get("visibility") or "") != "prod_shadow":
            continue
        fingerprint = _payload_fingerprint(payload)
        result_key = _suite_result_key(
            payload, fingerprint=fingerprint, suite_id_counts=suite_id_counts
        )
        selection_manifest = dict(payload.get("selection_manifest") or {})
        same_lane_conflict = _payload_lane_identity(payload) in same_lane_conflicts
        decision = _release_gate_input(
            payload,
            duplicate_input=fingerprint in duplicate_fingerprints,
            same_lane_conflict=same_lane_conflict,
        )
        status["n_shadow_suites"] += 1
        status["suites"][result_key] = {
            "benchmark_family": payload.get("benchmark_family"),
            "validation_contour": payload.get("validation_contour"),
            "passes_all": decision["passes_all"],
            "reported_passes_all": decision["reported_passes_all"],
            "release_gate_input_status": decision["status"],
            "payload_digest_sha256": fingerprint,
            "manifest_source": selection_manifest.get("source"),
            "manifest_revision": selection_manifest.get("revision"),
            "manifest_placeholder": selection_manifest.get("placeholder"),
        }
    return status


def build_release_summary(json_dir: Path) -> dict[str, Any]:
    payloads = _load_suite_payloads(json_dir)
    suite_id_counts = Counter(str(payload.get("suite_id") or "") for payload in payloads)
    payload_fingerprints = [_payload_fingerprint(payload) for payload in payloads]
    fingerprint_counts = Counter(payload_fingerprints)
    duplicate_fingerprints = {
        fingerprint for fingerprint, count in fingerprint_counts.items() if count > 1
    }
    lane_identities = [_payload_lane_identity(payload) for payload in payloads]
    lane_fingerprints: dict[tuple[str, str, str, str, str], set[str]] = {}
    for lane_identity, fingerprint in zip(lane_identities, payload_fingerprints, strict=True):
        lane_fingerprints.setdefault(lane_identity, set()).add(fingerprint)
    same_lane_conflicts = {
        lane_identity
        for lane_identity, fingerprints in lane_fingerprints.items()
        if len(fingerprints) > 1
    }
    contour_matrix: dict[str, dict[str, Any]] = {}
    comparator_completeness: dict[str, dict[str, str]] = {}
    ablation_status: dict[str, dict[str, Any]] = {}
    contour_leaderboards_raw: dict[str, Any] = {}
    academic_public_raw: dict[str, Any] = {}
    academic_hidden_raw: dict[str, Any] = {}
    shadow_raw: dict[str, Any] = {}
    release_gate_results: dict[str, Any] = {}
    comparator_execution_summary: dict[str, Any] = {}

    for payload, fingerprint, lane_identity in zip(
        payloads, payload_fingerprints, lane_identities, strict=True
    ):
        contour = str(payload.get("validation_contour") or "legacy")
        visibility = str(payload.get("visibility") or "public")
        result_key = _suite_result_key(
            payload, fingerprint=fingerprint, suite_id_counts=suite_id_counts
        )
        duplicate_input = fingerprint in duplicate_fingerprints
        same_lane_conflict = lane_identity in same_lane_conflicts
        contour_entry = contour_matrix.setdefault(
            contour,
            {
                "n_suites": 0,
                "n_passing": 0,
                "n_failing": 0,
                "n_unadjudicated": 0,
                "n_duplicate_inputs": 0,
                "n_same_lane_conflicts": 0,
                "n_contradictory_inputs": 0,
                "execution_status_counts": {},
                "visibilities": {},
                "suite_results": {},
            },
        )
        decision = _record_gate_summary(
            contour_entry,
            payload,
            duplicate_input=duplicate_input,
            same_lane_conflict=same_lane_conflict,
        )
        overall_status = str(payload.get("overall_status") or "")
        contour_entry["visibilities"].setdefault(visibility, 0)
        contour_entry["visibilities"][visibility] += 1
        gate_payload = payload.get("release_gate_results")
        checks = gate_payload.get("checks", {}) if isinstance(gate_payload, dict) else {}
        contour_entry["suite_results"][result_key] = {
            "passes_all": decision["passes_all"],
            "reported_passes_all": decision["reported_passes_all"],
            "release_gate_input_status": decision["status"],
            "payload_digest_sha256": fingerprint,
            "overall_status": overall_status,
            "execution_status": _execution_status(payload),
            "visibility": visibility,
            "pass_rate": payload.get("pass_rate"),
            "benchmark_family": payload.get("benchmark_family"),
            "gate_results": checks if isinstance(checks, dict) else {},
        }
        comparator_completeness[result_key] = dict(payload.get("comparator_status") or {})
        ablation_status[result_key] = dict(payload.get("ablation_matrix") or {})
        _merge_leaderboards(
            contour_leaderboards_raw.setdefault(contour, {}),
            dict(payload.get("leaderboard_tables") or {}),
            suite_id=result_key,
        )
        if (
            contour == "academic"
            and visibility == "public"
            and decision["passes_all"] is True
            and payload.get("public_claim_eligible") is True
        ):
            _merge_leaderboards(
                academic_public_raw,
                dict(payload.get("leaderboard_tables") or {}),
                suite_id=result_key,
            )
        if contour == "academic" and visibility == "hidden_release":
            _merge_leaderboards(
                academic_hidden_raw,
                dict(payload.get("leaderboard_tables") or {}),
                suite_id=result_key,
            )
        if visibility == "prod_shadow":
            _merge_leaderboards(
                shadow_raw,
                dict(payload.get("leaderboard_tables") or {}),
                suite_id=result_key,
            )
        _merge_gate_results(
            release_gate_results,
            payload,
            duplicate_input=duplicate_input,
            same_lane_conflict=same_lane_conflict,
            suite_result_key=result_key,
        )
        _merge_comparator_execution(
            comparator_execution_summary, payload, suite_result_key=result_key
        )

    return {
        "json_dir": str(json_dir),
        "n_payloads": len(payloads),
        "legacy_floor": contour_matrix.get("legacy", {}),
        "production_contour": contour_matrix.get("production", {}),
        "academic_contour": contour_matrix.get("academic", {}),
        "contour_matrix": contour_matrix,
        "comparator_completeness": comparator_completeness,
        "ablation_status": ablation_status,
        "leaderboard_tables": {
            contour: _finalize_leaderboards(raw)
            for contour, raw in contour_leaderboards_raw.items()
        },
        "public_claim_tables": _finalize_leaderboards(academic_public_raw),
        "hidden_holdout_tables": _finalize_leaderboards(academic_hidden_raw),
        "shadow_monitoring_tables": _finalize_leaderboards(shadow_raw),
        "release_gate_results": release_gate_results,
        "comparator_execution_summary": comparator_execution_summary,
        "shadow_evidence_status": _build_shadow_evidence_status(
            payloads,
            duplicate_fingerprints=duplicate_fingerprints,
            same_lane_conflicts=same_lane_conflicts,
            suite_id_counts=suite_id_counts,
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a contour-aware benchmark release summary")
    parser.add_argument("--json-dir", required=True)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    json_dir = Path(args.json_dir).resolve()
    summary = build_release_summary(json_dir)
    output = json.dumps(summary, indent=2, sort_keys=True)
    out_path = Path(args.out).resolve() if args.out else json_dir / "release_summary.json"
    out_path.write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
