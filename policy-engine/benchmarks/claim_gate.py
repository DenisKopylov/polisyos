"""Evaluate benchmark bundles against claim-oriented proof profiles."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_BENCH_ROOT = Path(__file__).resolve().parent
for _p in (str(_BENCH_ROOT.parent), str(_BENCH_ROOT.parent / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from benchmarks.reporting import (  # noqa: E402
    summarize_suite_execution_status,
    validate_publication_payload,
)
from benchmarks.suite_registry import (  # noqa: E402
    SuiteSpec,
    suites_for_claim_profile,
    suites_for_profile,
)

CLAIM_PROFILES: dict[str, dict[str, Any]] = {
    "frontier_frontier_claim": {
        "label": "Pearl-Bareinboim frontier completeness claim",
        "headline": False,
    },
    "full_stack_publication_claim": {
        "label": "Publication-grade full-stack SOTA claim",
        "headline": True,
    },
}

DEFAULT_CLAIM_PROFILE = "frontier_frontier_claim"
HEADLINE_CLAIM_PROFILE = "full_stack_publication_claim"

EXACT_PASS_SUITES = {
    "missing_mgraph",
    "transport_core",
    "reproducibility_deterministic",
    "reproducibility_regression",
    "reproducibility_audit",
}

ESTIMATION_SUITES = {
    "estimation_acic",
    "estimation_lbidd",
    "estimation_realcause",
}
INTERVAL_REPORT_SUITES = ESTIMATION_SUITES | {"hte_interpretable"}

TEMPORAL_GOLD_SUITES = {
    "temporal_gold",
}

TEMPORAL_HIDDEN_SUITES = {
    "temporal_hidden",
}

CAPABILITY_CLAIM_LIMIT = (
    "capability promotion requires independently verified workflow and comparator evidence"
)

MULTI_SOURCE_CLAIM_LIMIT = (
    "multi-source promotion requires verified complementary laws from multiple sources"
)

SUPPLEMENTARY_DISCOVERY_SUITES = {
    "discovery_sachs",
    "discovery_tuebingen",
    "discovery_causeme",
    "discovery_causalbench",
}


def evaluate_claim_gate(
    json_dir: Path,
    *,
    profile: str = "air-m2",
    claim_profile: str | None = None,
) -> dict[str, Any]:
    evaluated_profiles = [claim_profile] if claim_profile else list(CLAIM_PROFILES.keys())
    claim_profile_results: dict[str, Any] = {}
    evaluated_suites: dict[str, Any] = {}

    for profile_name in evaluated_profiles:
        expected_specs = suites_for_claim_profile(profile_name, profile=profile)
        suite_status: dict[str, Any] = {}
        findings: list[dict[str, Any]] = []

        for spec in expected_specs:
            if spec.suite_id not in evaluated_suites:
                evaluated_suites[spec.suite_id] = _evaluate_suite_report(spec, json_dir=json_dir)
            suite_result = evaluated_suites[spec.suite_id]
            suite_status[spec.suite_id] = suite_result
            if not suite_result["claim_ready"]:
                findings.append(
                    {
                        "suite_id": spec.suite_id,
                        "status": suite_result["status"],
                        "reason": suite_result["reason"],
                    }
                )

        discovery_guard = _evaluate_discovery_regression(json_dir=json_dir, profile=profile)
        if discovery_guard is not None:
            suite_status["_supplementary_discovery"] = discovery_guard
            if not discovery_guard["claim_ready"]:
                findings.append(
                    {
                        "suite_id": "_supplementary_discovery",
                        "status": discovery_guard["status"],
                        "reason": discovery_guard["reason"],
                    }
                )

        claim_profile_results[profile_name] = {
            "label": CLAIM_PROFILES[profile_name]["label"],
            "expected_suites": [spec.suite_id for spec in expected_specs],
            "suite_status": suite_status,
            "claim_ready": not findings,
            "findings": findings,
        }

    default_claim_profile = claim_profile or DEFAULT_CLAIM_PROFILE
    headline_claim_ready = claim_profile_results.get(HEADLINE_CLAIM_PROFILE, {}).get(
        "claim_ready", False
    )
    result = {
        "profile": profile,
        "json_dir": str(json_dir),
        "default_claim_profile": default_claim_profile,
        "headline_claim_profile": HEADLINE_CLAIM_PROFILE,
        "claim_profiles": claim_profile_results,
        "claim_ready": claim_profile_results.get(default_claim_profile, {}).get(
            "claim_ready", False
        ),
        "headline_claim_ready": headline_claim_ready,
        "all_claims_ready": all(item["claim_ready"] for item in claim_profile_results.values()),
        "findings": claim_profile_results.get(default_claim_profile, {}).get("findings", []),
    }
    return result


def _same_report_fields(left: object, right: object) -> bool:
    """Compare JSON evidence without conflating booleans, numbers or absent fields."""
    try:
        return json.dumps(left, allow_nan=False, sort_keys=True) == json.dumps(
            right, allow_nan=False, sort_keys=True
        )
    except (ValueError, TypeError):
        return False


def build_publication_benchmark_card(
    json_dir: Path,
    *,
    claim_result: dict[str, Any],
) -> dict[str, Any]:
    run_summary_path = json_dir / "run_summary.json"
    parent_run_summary = (
        json.loads(run_summary_path.read_text(encoding="utf-8"))
        if run_summary_path.exists()
        else None
    )
    # A digest binds the bytes. Reproduce the decision before publishing it.
    supplied = claim_result["claim_profiles"]
    recomputed = (
        evaluate_claim_gate(json_dir, profile=claim_result["profile"])["claim_profiles"]
        if supplied
        else {}
    )
    verified = {
        name: result
        for name, result in recomputed.items()
        if name in supplied and _same_report_fields(result, supplied[name])
    }
    suite_cards: dict[str, Any] = {}
    suite_sources: dict[str, Any] = {}
    overlay_run_ids: set[str] = set()

    for spec in suites_for_profile(claim_result["profile"]):
        report_path = json_dir / f"{spec.suite_id}.json"
        decisions = [
            value["suite_status"][spec.suite_id]
            for value in supplied.values()
            if spec.suite_id in value["suite_status"]
        ]
        if not report_path.exists():
            if any("report_sha256" in decision for decision in decisions):
                raise ValueError(f"{spec.suite_id} changed after evaluation")
            continue
        report_bytes = report_path.read_bytes()
        digest = hashlib.sha256(report_bytes).hexdigest()
        if any(decision.get("report_sha256") != digest for decision in decisions):
            raise ValueError(f"{spec.suite_id} changed after evaluation")
        payload = json.loads(report_bytes)
        if spec.suite_id in INTERVAL_REPORT_SUITES:
            payload = _publication_interval_projection(spec.suite_id, payload)
        run_id = payload.get("run_id")
        if run_id:
            overlay_run_ids.add(str(run_id))
        public_claim_eligible = (
            payload.get("public_claim_eligible") is True
            and any(spec.suite_id in result["suite_status"] for result in verified.values())
            and bool(decisions)
            and all(decision["claim_ready"] is True for decision in decisions)
        )
        counts_available = (
            spec.suite_id not in INTERVAL_REPORT_SUITES
            or payload.get("interval_evidence_status") == "complete"
        )
        if spec.suite_id == "transport_core":
            counts_available, reason = _transport_core_report_reconciliation(payload)
        public_claim_eligible = public_claim_eligible and counts_available
        suite_cards[spec.suite_id] = {
            "label": spec.label,
            "proof_class": payload.get("proof_class", spec.proof_class),
            "headline": spec.headline,
            "claim_profile_targets": payload.get(
                "claim_profile_targets", list(spec.claim_profiles)
            ),
            "benchmark_family": payload.get("benchmark_family"),
            "public_claim_eligible": public_claim_eligible,
            "pass_rate": payload.get("pass_rate") if counts_available else None,
            "n_total": payload.get("n_total") if counts_available else None,
            "n_passed": payload.get("n_passed") if counts_available else None,
            "baseline_snapshot_ref": payload.get("baseline_snapshot_ref"),
            "literature_anchor": payload.get("literature_anchor"),
            "flagship_scorecard": payload.get("aggregate_metrics", {}).get("flagship_scorecard"),
            "acceptance_bar": payload.get("aggregate_metrics", {}).get("acceptance_bar"),
            "method_manifest": payload.get("method_manifest", payload.get("method_groups", {})),
            "gate_method_set": payload.get("gate_method_set", []),
            "flagship_presence": payload.get("flagship_presence", {}),
            "exploratory_methods": payload.get("exploratory_methods", []),
            "selection_manifest": payload.get("selection_manifest", {}),
            "overlap_diagnostics": payload.get("overlap_diagnostics", {}),
            "calibration_metrics": payload.get("calibration_metrics", {}),
            "prioritization_metrics": payload.get("prioritization_metrics", {}),
            "dataset_group_summaries": payload.get("dataset_group_summaries", {}),
            "competitor_gap": payload.get("competitor_gap", {}),
        }
        if spec.suite_id in INTERVAL_REPORT_SUITES:
            suite_cards[spec.suite_id]["interval_evidence_status"] = payload[
                "interval_evidence_status"
            ]
        if spec.suite_id == "transport_core" and not counts_available:
            suite_cards[spec.suite_id]["withheld_reason"] = reason
        suite_sources[spec.suite_id] = {
            "report_sha256": digest,
            "report_path": str(report_path),
            "run_id": run_id,
            "json_dir": str(json_dir),
        }

    overlay_run_id = next(iter(overlay_run_ids)) if len(overlay_run_ids) == 1 else None
    overlay_parent_run_id = None
    if parent_run_summary and overlay_run_id and parent_run_summary.get("run_id") != overlay_run_id:
        overlay_parent_run_id = parent_run_summary.get("run_id")

    # Keep the original summary as provenance only. Even a matching run ID
    # cannot make its totals more authoritative than the read-back cases.
    effective_run_summary = None
    if overlay_run_id:
        effective_run_summary = {
            "run_id": overlay_run_id,
            "profile": claim_result["profile"],
            "json_dir": str(json_dir),
            "suites": [
                {
                    "suite_id": suite_id,
                    "report_path": source["report_path"],
                    "run_id": source["run_id"],
                    "n_total": suite_cards[suite_id].get("n_total"),
                    "n_passed": suite_cards[suite_id].get("n_passed"),
                    "pass_rate": suite_cards[suite_id].get("pass_rate"),
                }
                for suite_id, source in suite_sources.items()
            ],
        }

    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "profile": claim_result["profile"],
        "json_dir": str(json_dir),
        "run_summary_path": (
            str(run_summary_path)
            if run_summary_path.exists()
            and parent_run_summary is not None
            and parent_run_summary.get("run_id") == overlay_run_id
            and parent_run_summary.get("json_dir") == str(json_dir)
            else None
        ),
        "run_summary": effective_run_summary,
        "overlay_parent_run_id": overlay_parent_run_id,
        "overlay_run_id": overlay_run_id,
        "effective_suite_sources": suite_sources,
        "default_claim_profile": claim_result["default_claim_profile"],
        "headline_claim_profile": HEADLINE_CLAIM_PROFILE,
        "headline_claim_ready": (
            claim_result.get("headline_claim_ready") is True
            and claim_result.get("headline_claim_profile") == HEADLINE_CLAIM_PROFILE
            and verified.get(HEADLINE_CLAIM_PROFILE, {}).get("claim_ready") is True
        ),
        "claim_profiles": verified,
        "unverified_claim_profiles": sorted(supplied.keys() - verified.keys()),
        "suite_cards": suite_cards,
    }


def _publication_interval_projection(suite_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from benchmarks.replay_scorecards import replay_suite_payload
    from benchmarks.replication_evidence import withhold_interval_metrics

    if payload.get("suite_id") == suite_id:
        with suppress(AttributeError, ImportError, KeyError, OverflowError, TypeError, ValueError):
            return replay_suite_payload(payload)
    withhold_interval_metrics(payload)
    payload["interval_evidence_status"] = "unestablished"
    return payload


def _evaluate_suite_report(spec: SuiteSpec, *, json_dir: Path) -> dict[str, Any]:
    report_path = json_dir / f"{spec.suite_id}.json"
    if not report_path.exists():
        return {
            "status": "missing_report",
            "claim_ready": False,
            "reason": "suite report missing from bundle",
            "validation_errors": [],
        }

    report_bytes = report_path.read_bytes()
    return {
        **_adjudicate_report(spec, json.loads(report_bytes)),
        "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
    }


def _adjudicate_report(spec: SuiteSpec, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("suite_id") != spec.suite_id:
        return {
            "status": "schema_validation_failed",
            "claim_ready": False,
            "reason": "suite identity does not match the registry",
            "validation_errors": ["suite_id mismatch"],
        }
    if spec.proof_class == "capability_gap":
        return {
            "status": "failed",
            "claim_ready": False,
            "reason": (
                MULTI_SOURCE_CLAIM_LIMIT
                if spec.suite_id == "capability_multi_source"
                else CAPABILITY_CLAIM_LIMIT
            ),
            "validation_errors": [],
        }
    validation_errors = validate_publication_payload(payload)
    if validation_errors:
        return {
            "status": "schema_validation_failed",
            "claim_ready": False,
            "reason": "; ".join(validation_errors),
            "validation_errors": validation_errors,
        }

    replay_details: dict[str, Any] = {}
    if spec.suite_id == "symbolic":
        try:
            from benchmarks.symbolic.run_symbolic_benchmark import check_symbolic_claim_report
        except ImportError as exc:
            reason = f"symbolic replay dependencies unavailable ({exc})"
        else:
            replay_details, reason = check_symbolic_claim_report(payload)
        claim_ready = reason is None
    else:
        claim_ready, reason = _evaluate_suite_payload(spec, payload)
    return {
        "status": "passed" if claim_ready else "failed",
        "claim_ready": claim_ready,
        "reason": reason,
        "validation_errors": validation_errors,
        **replay_details,
    }


def _evaluate_suite_payload(spec: SuiteSpec, payload: dict[str, Any]) -> tuple[bool, str | None]:
    suite_id = spec.suite_id
    n_total = int(payload.get("n_total", 0) or 0)
    n_passed = int(payload.get("n_passed", 0) or 0)
    aggregate = payload.get("aggregate_metrics", {})

    if suite_id in {"estimation_lbidd", "estimation_realcause", "hte_interpretable"}:
        from benchmarks.replication_evidence import sibling_publication_limitations

        limits = sibling_publication_limitations(suite_id, payload)
        if limits:
            return False, ", ".join(limits)

    if suite_id == "transport_core":
        reconciled, reason = _transport_core_report_reconciliation(payload)
        if not reconciled:
            return False, reason

    if suite_id in EXACT_PASS_SUITES:
        ok = n_total > 0 and n_total == n_passed
        return ok, None if ok else "requires 100% pass rate"

    if suite_id == "estimation_acic":
        if (
            n_total == 0
            or n_total != n_passed
            or payload.get("overall_status") != "passed"
            or payload.get("n_over_budget") != 0
        ):
            return False, "ACIC requires a completed research-acceptance run"
        from benchmarks.replay_scorecards import replay_suite_payload

        cases = payload.get("cases")
        if not isinstance(cases, list) or len(cases) != n_total:
            return False, "ACIC case records do not reconcile with the run"
        try:
            replayed = replay_suite_payload(payload.copy())
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False, "ACIC replication records are malformed"
        if replayed["research_profile_passed"] and any(
            replayed.get(key) != payload.get(key)
            for key in (
                "aggregate_metrics",
                "calibration_metrics",
                "overlap_diagnostics",
                "selection_manifest",
            )
        ):
            return False, "ACIC reported metrics disagree with the recorded replications"
        return False, ", ".join(replayed["publication_limitations"])

    if suite_id in ESTIMATION_SUITES:
        scorecard = aggregate.get("flagship_scorecard", {})
        ok = bool(scorecard.get("passes_all"))
        if suite_id == "estimation_realcause":
            group_summaries = payload.get("dataset_group_summaries", {})
            required_groups = ("twins", "lalonde_cps", "lalonde_psid")
            missing_groups = [group for group in required_groups if group not in group_summaries]
            if missing_groups:
                return (
                    False,
                    "RealCause dataset_group_summaries missing required groups: "
                    + ", ".join(missing_groups),
                )
            group_failures = [
                group
                for group in required_groups
                if not bool((group_summaries.get(group) or {}).get("passes_all"))
            ]
            ok = ok and not group_failures
            return ok, None if ok else (
                "flagship scorecard does not meet suite thresholds"
                if not group_failures
                else f"RealCause grouped scorecards not green: {', '.join(group_failures)}"
            )
        return ok, None if ok else "flagship scorecard does not meet suite thresholds"

    if suite_id == "hte_interpretable":
        acceptance_bar = aggregate.get("acceptance_bar", {})
        ok = bool(acceptance_bar.get("passes_all"))
        return ok, None if ok else "HTE acceptance bar is not fully green"

    if suite_id in TEMPORAL_GOLD_SUITES:
        scorecard = aggregate.get("temporal_scorecard", {})
        ok = (
            n_total > 0
            and n_total == n_passed
            and bool(scorecard.get("passes_all"))
            and float(scorecard.get("engine_route_coverage_rate", 0.0)) == 1.0
            and float(scorecard.get("bundle_presence_rate", 0.0)) == 1.0
            and float(scorecard.get("artifact_loadability_rate", 0.0)) == 1.0
            and float(scorecard.get("policy_lineage_rate", 0.0)) == 1.0
            and float(scorecard.get("diagnostics_artifact_presence_rate", 0.0)) == 1.0
            and float(scorecard.get("truthful_fallback_disclosure_rate", 0.0)) == 1.0
            and payload.get("baseline_snapshot_ref") == "temporal_gold@synthetic-v1"
            and bool(payload.get("regression_guard"))
        )
        return ok, None if ok else "temporal gold scorecard is not fully green"

    if suite_id in TEMPORAL_HIDDEN_SUITES:
        summary = aggregate.get("hidden_temporal_summary", {})
        ok = (
            n_total > 0
            and n_total == n_passed
            and float(summary.get("safe_rejection_rate", 0.0)) == 1.0
            and float(summary.get("diagnostics_presence_rate", 0.0)) == 1.0
            and float(summary.get("fallback_success_rate", 0.0)) == 1.0
            and float(summary.get("artifact_reload_failure_rate", 1.0)) == 0.0
        )
        return ok, None if ok else "temporal hidden stress suite requires all hidden checks green"

    if suite_id in {"policy_natural_experiments", "policy_did_interference"}:
        scorecard = aggregate.get("flagship_scorecard", {})
        ok = (
            n_total > 0
            and n_total == n_passed
            and bool(scorecard.get("passes_all"))
            and bool(payload.get("baseline_snapshot_ref"))
            and bool(payload.get("regression_guard"))
        )
        return (
            ok,
            None
            if ok
            else "policy benchmark suite lacks publication-grade scorecard or baseline guard",
        )

    if suite_id == "adversarial_symbolic_stress":
        accuracy = aggregate.get("accuracy", {})
        false_positive_rate = accuracy.get("false_positive_rate", 1.0)
        if false_positive_rate is None:
            false_positive_rate = 1.0
        ok = n_total > 0 and n_total == n_passed and float(false_positive_rate) == 0.0
        return ok, None if ok else "adversarial symbolic stress requires zero false positives"

    return False, "unhandled suite in claim gate"


def _transport_core_report_reconciliation(payload: dict[str, Any]) -> tuple[bool, str]:
    """Recompute transport cases and reconcile every reported claim-bearing field."""
    try:
        from benchmarks.reporting import build_preflight
        from benchmarks.transport.transport_benchmark import (
            _report_to_dict,
            build_transport_harness,
        )

        harness = build_transport_harness()
    except Exception as exc:
        return False, f"transport producer registration failed ({type(exc).__name__})"
    registered_ids = tuple(case.name for case in harness._cases)
    observed = payload.get("cases")
    if not isinstance(observed, list) or len(observed) != len(registered_ids):
        return False, "transport case records do not match the registered denominator"
    if any(not isinstance(case, dict) for case in observed):
        return False, "transport case record is malformed"
    observed_ids = tuple(case.get("case_id") for case in observed)
    if (
        any(type(case_id) is not str for case_id in observed_ids)
        or observed_ids != registered_ids
        or len(set(observed_ids)) != len(registered_ids)
    ):
        return False, "transport cases are missing, duplicated, reordered, or substituted"

    expected_counts = {
        "n_total": len(observed),
        "n_passed": sum(str(case.get("verdict", "")).lower() == "pass" for case in observed),
        "n_failed": sum(str(case.get("verdict", "")).lower() == "fail" for case in observed),
        "n_errors": sum(
            str(case.get("verdict", "")).lower() in {"error", "timeout"} for case in observed
        ),
        "n_skipped": sum(str(case.get("verdict", "")).lower() == "skip" for case in observed),
        "n_over_budget": sum(case.get("runtime_budget_exceeded") is True for case in observed),
    }
    for field_name, expected_count in expected_counts.items():
        if type(payload.get(field_name)) is not int or payload[field_name] != expected_count:
            return False, "transport aggregate counts do not reconcile with case outcomes"
    pass_rate = payload.get("pass_rate")
    expected_pass_rate = expected_counts["n_passed"] / expected_counts["n_total"]
    if (
        type(pass_rate) not in {int, float}
        or not 0.0 <= pass_rate <= 1.0
        or abs(float(pass_rate) - expected_pass_rate) > 1e-12
    ):
        return False, "transport pass rate does not reconcile with case outcomes"
    if payload.get("overall_status") != summarize_suite_execution_status(expected_counts):
        return False, "transport overall status does not reconcile with case outcomes"

    try:
        report = harness.run()
        canonical = _report_to_dict(
            report,
            mode="smoke",
            preflight=build_preflight(mode="smoke", data_source="claim_gate_replay"),
        )
    except Exception as exc:
        return False, f"transport producer replay failed ({type(exc).__name__})"
    if tuple(case["case_id"] for case in canonical["cases"]) != registered_ids:
        return False, "transport producer replay changed its registered case identities"

    evidence_fields = (
        "is_identifiable_gt",
        "is_identifiable_pred",
        "formula_correct",
        "runtime_budget_s",
        "producer_status",
        "algorithm_version",
        "estimand_present",
        "hedge_certificate_present",
        "required_distribution_count",
        "required_distribution_domains",
        "required_distribution_bindings",
        "limitation_reason",
        "trace",
        "target_law_binding",
        "selection_targets",
        "evidence_scope",
        "measured_data_status",
        "source_only_transport",
    )
    for expected, actual in zip(canonical["cases"], observed, strict=True):
        if actual.get("name") != expected.get("name"):
            return False, "transport case name does not match its registered identity"
        if actual.get("verdict") != expected.get("verdict"):
            return False, f"transport verdict does not reconcile for {expected['case_id']}"
        status = actual.get("status")
        budget_exceeded = actual.get("runtime_budget_exceeded")
        if type(budget_exceeded) is not bool:
            return False, f"transport budget evidence is malformed for {expected['case_id']}"
        if budget_exceeded is not expected.get("runtime_budget_exceeded"):
            return False, f"transport runtime budget does not reconcile for {expected['case_id']}"
        if status != expected.get("status"):
            return False, f"transport status does not reconcile for {expected['case_id']}"
        if not _same_report_fields(
            {key: expected[key] for key in evidence_fields if key in expected},
            {key: actual[key] for key in evidence_fields if key in actual},
        ):
            return (
                False,
                f"transport estimate evidence does not reconcile for {expected['case_id']}",
            )

    if not _same_report_fields(payload.get("root_blockers"), canonical.get("root_blockers")):
        return False, "transport root blockers do not reconcile with producer outcomes"
    if payload.get("blockers") != canonical.get("blockers"):
        return False, "transport blocker identities do not reconcile with producer outcomes"
    return True, ""


def _evaluate_discovery_regression(*, json_dir: Path, profile: str) -> dict[str, Any] | None:
    available_specs = {spec.suite_id: spec for spec in suites_for_profile(profile)}
    relevant = sorted(SUPPLEMENTARY_DISCOVERY_SUITES.intersection(available_specs))
    if not relevant:
        return None

    findings: list[str] = []
    evaluated: dict[str, Any] = {}
    for suite_id in relevant:
        report_path = json_dir / f"{suite_id}.json"
        if not report_path.exists():
            findings.append(f"{suite_id}: missing discovery report")
            evaluated[suite_id] = {"status": "missing_report"}
            continue
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        errors = validate_publication_payload(payload)
        if errors:
            findings.append(f"{suite_id}: {'; '.join(errors)}")
            evaluated[suite_id] = {"status": "schema_validation_failed", "errors": errors}
            continue
        n_total = int(payload.get("n_total", 0) or 0)
        n_passed = int(payload.get("n_passed", 0) or 0)
        if n_total <= 0 or n_total != n_passed:
            findings.append(f"{suite_id}: discovery suite regressed from all-pass baseline")
            evaluated[suite_id] = {"status": "failed"}
        else:
            evaluated[suite_id] = {"status": "passed"}

    return {
        "status": "passed" if not findings else "failed",
        "claim_ready": not findings,
        "reason": None if not findings else "; ".join(findings),
        "evaluated": evaluated,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate benchmark claim readiness.")
    parser.add_argument("--json-dir", required=True)
    parser.add_argument("--profile", default="air-m2", choices=("air-m2", "extended"))
    parser.add_argument("--claim-profile", choices=tuple(CLAIM_PROFILES.keys()))
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    json_dir = Path(args.json_dir)
    result = evaluate_claim_gate(
        json_dir,
        profile=args.profile,
        claim_profile=args.claim_profile,
    )
    rendered = json.dumps(result, indent=2)
    if args.output:
        output_path = Path(args.output)
        output_path.write_text(rendered + "\n", encoding="utf-8")
        card = build_publication_benchmark_card(json_dir, claim_result=result)
        card_path = output_path.with_name("publication_benchmark_card.json")
        card_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(f"{rendered}\n")
    return 0 if result["claim_ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
