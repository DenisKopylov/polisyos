#!/usr/bin/env python3
"""Validate the Layer 3 GY L6 intervention-substrate lift contract."""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint

OUTPUT_PATH = "architecture/policy_design_case/layer3_gy_intervention_substrate_contract.json"
SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy.intervention_substrate_contract.v4"
EXPECTED_REMOVE_PROPERTY_SIGNALS = {
    "unknown_op_admits": "knob_operator_unresolved",
    "out_of_domain_clamps": "knob_parameter_out_of_domain",
    "dangling_map_binds_anyway": "lex_map_knob_unresolved",
    "dead_route_succeeds": "method_route_unresolved",
    "owner_slot_reference_binds_without_owner_validation": "world_slot_unresolved",
    "law_provision_reference_binds_without_l3_validation": "law_threshold_unresolved",
    "world_slot_owner_derivation_disabled_drops_coverage": (
        "world_slot_owner_derivation_coverage_collapsed"
    ),
    "world_slot_hardcoded_bypass_rejected": "knob_owner_mechanism_manifest_missing",
    "unknown_family_defaults": "family_route_unresolved",
}
EXPECTED_REMOVE_PROPERTY_MUTATIONS = set(EXPECTED_REMOVE_PROPERTY_SIGNALS)
LEGAL_PROVISION_MUTATION_ID = "law_provision_reference_binds_without_l3_validation"
LEGAL_SOURCE_RELATION_REFUSAL_CODE = "legal_source_relation_verification_not_established"


def declared_outputs() -> list[str]:
    """Return generated artifacts owned by this validator."""

    return [OUTPUT_PATH]


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def build_live_payload(repo_root: Path | None = None) -> dict[str, Any]:
    """Recompute the L6 intervention substrate contract from live code/data."""

    from polisyos.runtime.quality.intervention_substrate import (
        INTERVENTION_SUBSTRATE_ARTIFACT_KIND,
        INTERVENTION_SUBSTRATE_SCHEMA_VERSION,
        LAW_LEVER_RESOLUTION_SCHEMA_VERSION,
        InterventionLeverResolution,
        InterventionSubstrateBundle,
        LawLeverResolution,
        ObservationMethodRoute,
        intervention_substrate_behavior_report,
    )

    repo_root = (repo_root or _default_repo_root()).resolve()
    behavior = intervention_substrate_behavior_report(repo_root)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "synthetic": True,
        "gy_lifecycle_marker": SCHEMA_VERSION,
        "contract_id": "policyos.runtime.intervention_substrate_lift",
        "intervention_substrate_schema_version": INTERVENTION_SUBSTRATE_SCHEMA_VERSION,
        "law_lever_resolution_schema_version": LAW_LEVER_RESOLUTION_SCHEMA_VERSION,
        "artifact_kind": INTERVENTION_SUBSTRATE_ARTIFACT_KIND,
        "owner": "polisyos.runtime.quality.intervention_substrate over existing N2/Lex/Foundry/S0 owners",
        "source_modules": [
            "src/polisyos/runtime/quality/intervention_substrate.py",
            "src/polisyos/runtime/quality/intervention_atom_binding.py",
            "src/polisyos/runtime/quality/world_model_record.py",
            "src/polisyos/runtime/quality/substrate_registry.py",
            "src/polisyos/runtime/quality/generation_cycle.py",
            "src/polisyos/runtime/quality/design_generation.py",
            "src/polisyos/runtime/quality/credal_reference.py",
            "src/polisyos/ir/kernel/mechanisms.py",
            "src/polisyos/lex/intervention_artifacts.py",
            "src/polisyos/lex/knowledge/store.py",
            "src/polisyos/foundry/methods/selection/registry.py",
            "src/polisyos/foundry/methods/selection/advisor.py",
            "src/polisyos/foundry/validation/legal_correspondence.py",
        ],
        "real_l6_substrates": {
            "intervention_knob_dictionary": (
                "production_data/ukraine_agent_simulation_baseline_20260410/"
                "production_bundle/bundles/intervention_bundle_v1/"
                "intervention_knob_dictionary.json"
            ),
            "lex_intervention_map": (
                "production_data/ukraine_agent_simulation_baseline_20260410/"
                "production_bundle/bundles/intervention_bundle_v1/"
                "lex_intervention_map.json"
            ),
            "observation_to_contract_manifest": (
                "production_data/ukraine_agent_simulation_baseline_20260410/"
                "production_bundle/bundles/method_contract_bundle_v1/"
                "observation_to_contract_manifest.json"
            ),
            "policy_scenario_templates": (
                "production_data/ukraine_agent_simulation_baseline_20260410/"
                "production_bundle/bundles/intervention_bundle_v1/"
                "policy_scenario_templates.json"
            ),
            "owner_authority_bindings": (
                "architecture/policy_design_case/layer3_gy_l6_owner_authority_bindings.json"
            ),
        },
        "reuse_existing_owners": [
            "InterventionAtomBinding/Trinity linker target_world_slots",
            "WorldModelRecord.policy_slot_map",
            "LegalKnowledgeStore.evaluate_rule_threshold",
            "LegalKnowledgeStore.resolve_threshold_temporal_competence",
            "foundry.methods.selection.registry.get_registry().list_all()",
            "SubstrateRegistry L6 entries",
            "Foundry actual input-contract relation and native-value selection owner",
            "CredalReference L6 projection and existing CG0 law-edge dependency scope",
            "Foundry source-relative legal recognition and Core CAS proof persistence",
        ],
        "truthful_data_limitations": behavior["authority_limitations"],
        "task_acceptance": {
            "status": "not_established",
            "unmet_conjuncts": [
                "independently_verified_law_to_knob_correspondence",
                "authorized_law_free_growth",
            ],
            "mechanism_validation_is_task_completion": False,
        },
        "coverage_gate": {
            "world_slot": "bound must equal total over the real L6 knob dictionary",
            "law_trace": "traced must equal total over every real (law, knob) association; independent owner-binding identities must agree",
            "method_route": (
                "unresolved must be zero over the real observation manifest; "
                "available + python314_unavailable must equal total"
            ),
            "free_grow": (
                "a novel knob with a novel owner mechanism must resolve to a real WMR slot "
                "with zero code registration"
            ),
            "no_hardcode_mutation": (
                "removing owner mechanism derivation or supplying raw target_world_slots "
                "must turn the contract red"
            ),
            "owner_validation_mutations": (
                "a non-existent owner slot and a non-existent L3 provision must fail "
                "closed instead of binding from the tracked artifact alone"
            ),
        },
        "measured_coverage": behavior["coverage"],
        "capability_reality": {
            "typed_contract_artifact": (
                "InterventionSubstrateBundle + InterventionLeverResolution + "
                "LawLeverResolution + ObservationMethodRoute"
            ),
            "producer": (
                "load_l6_intervention_substrate + resolve_intervention_lever + "
                "resolve_law_bound_lever + route_observation_family_method + "
                "produce_intervention_legal_subject_spine / Foundry persisted source recognition"
            ),
            "persisted_artifact_event": OUTPUT_PATH,
            "orchestration_bridge": "N2 atom resolution; candidate law trace; N8/N4 owner routes; L6 credal status handoff",
            "consumer": "GY-N2/GY-N8/GY-N4 and existing CG0 law-edge dependency projection via existing owner APIs",
            "verification": "intervention_substrate_behavior_report",
            "surface": "GY-S0 substrate registry + generated contract artifact",
            "semantic_test": "real-data behavior cases + remove-property mutation witnesses",
        },
        "mechanism_patterns_addressed": [
            "P01",
            "P02",
            "P03",
            "P04",
            "P05",
            "P07",
            "P08",
            "P10",
            "P12",
            "P15",
            "P27",
            "P29",
            "P31",
            "P32",
            "P33",
            "P34",
        ],
        "missing_capability_labels": [
            "producer_missing: independently authoritative real legal-subject identity (CORR-B1)"
        ],
        "json_schemas": {
            "intervention_substrate_bundle": InterventionSubstrateBundle.model_json_schema(),
            "intervention_lever_resolution": InterventionLeverResolution.model_json_schema(),
            "law_lever_resolution": LawLeverResolution.model_json_schema(),
            "observation_method_route": ObservationMethodRoute.model_json_schema(),
        },
        "behavior_report": behavior,
    }
    return json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _report_is_synthetic(payload: dict[str, Any]) -> bool:
    # This report executes constructed controls regardless of their outcomes.
    return payload.get("synthetic") is True


def _live_l6_release_limitations(repo_root: Path) -> dict[str, Any]:
    """Project selected L6 release-byte conflicts onto the live audit result.

    This diagnostic is deliberately outside the pinned behavior artifact. It
    describes actual selected source members and does not grant admission or
    alter candidate resolution semantics.
    """

    from polisyos.runtime.quality.intervention_substrate import (
        DEFAULT_L6_BUNDLE_ROOT,
        load_l6_intervention_substrate,
    )

    bundle = load_l6_intervention_substrate(repo_root)
    if not bundle.release_limitations:
        return {}
    member_limitations: dict[str, Any] = {}
    for name, limitation in sorted(bundle.release_limitations.items()):
        source_ref = bundle.source_refs.get(name)
        if source_ref is None:
            raise ValueError(f"l6_release_limitation_source_ref_missing:{name}")
        member_limitations[name] = {
            "limitation": limitation,
            "source_ref": source_ref,
        }
    return {
        "l6_intervention_substrate": {
            "bundle_root": DEFAULT_L6_BUNDLE_ROOT.as_posix(),
            "member_limitations": member_limitations,
            "authority_effect": (
                "diagnostic_only; does not establish admission or change candidate semantics"
            ),
        }
    }


def _law_review_refusal_threshold_ids(behavior_report: Mapping[str, Any]) -> list[str] | None:
    """Find threshold IDs in one coherent, typed owner refusal."""
    if behavior_report.get("status") != "fail":
        return None
    raw_issues = behavior_report.get("issues")
    if not isinstance(raw_issues, list):
        return None
    reviews = [
        row
        for row in raw_issues
        if isinstance(row, Mapping)
        and row.get("code") == "intervention_substrate_law_review_not_established"
    ]
    thresholds = reviews[0].get("thresholds") if len(reviews) == 1 else None
    if not isinstance(thresholds, list) or not thresholds:
        return None
    pairs = []
    for row in thresholds:
        if not isinstance(row, Mapping):
            return None
        threshold_id, as_of = row.get("threshold_id"), row.get("as_of")
        if (
            type(threshold_id) is not str
            or not threshold_id.strip()
            or type(as_of) is not str
            or not as_of.strip()
            or row.get("reason") != LEGAL_SOURCE_RELATION_REFUSAL_CODE
        ):
            return None
        pairs.append((threshold_id, as_of))
    return sorted({item[0] for item in pairs}) if len(set(pairs)) == len(pairs) else None


def _required_mutation_diagnostic_issues(
    behavior_report: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Report missing basis, a surviving mutation, and incoherent results distinctly."""
    rows: dict[str, Mapping[str, Any]] = {}
    duplicates: set[str] = set()
    raw_rows = behavior_report.get("remove_property_mutations")
    if not isinstance(raw_rows, list):
        raw_rows = []
    for row in raw_rows:
        if isinstance(row, Mapping) and type(row.get("mutation_id")) is str:
            mutation_id = row["mutation_id"]
            if mutation_id in EXPECTED_REMOVE_PROPERTY_MUTATIONS:
                if mutation_id in rows:
                    duplicates.add(mutation_id)
                else:
                    rows[mutation_id] = row

    missing = sorted(EXPECTED_REMOVE_PROPERTY_MUTATIONS.difference(rows))
    incoherent: list[dict[str, str]] = [
        {"mutation_id": mutation_id, "reason": "duplicate_result"}
        for mutation_id in sorted(duplicates)
    ]
    not_red, mismatched, unestablished = [], [], []
    for mutation_id, expected in EXPECTED_REMOVE_PROPERTY_SIGNALS.items():
        row = rows.get(mutation_id)
        if row is None or mutation_id in duplicates:
            continue
        status, actual = row.get("status"), row.get("actual_signal")
        detail = {
            "mutation_id": mutation_id,
            "status": status if type(status) is str else type(status).__name__,
            "expected_signal": expected,
            "actual_signal": actual if type(actual) is str else type(actual).__name__,
        }
        if row.get("expected_red_signal") != expected:
            incoherent.append({**detail, "reason": "expected_signal_mismatch"})
        elif status == "red" and actual != expected:
            mismatched.append(detail)
        elif status == "not_established" and mutation_id == LEGAL_PROVISION_MUTATION_ID:
            threshold_ids = (
                _law_review_refusal_threshold_ids(behavior_report)
                if actual == LEGAL_SOURCE_RELATION_REFUSAL_CODE
                else None
            )
            if threshold_ids is None:
                incoherent.append({**detail, "reason": "unestablished_without_typed_refusal"})
            else:
                unestablished.append({**detail, "threshold_ids": threshold_ids})
        elif status in {"green", "unexpected"}:
            not_red.append(detail)
        elif status != "red":
            incoherent.append({**detail, "reason": "unknown_or_inapplicable_status"})

    issues = []
    if missing:
        issues.append(
            {
                "code": "intervention_substrate_required_mutation_missing",
                "missing_mutations": missing,
            }
        )
    for rows, code in (
        (not_red, "intervention_substrate_required_mutation_not_red"),
        (mismatched, "intervention_substrate_required_mutation_signal_mismatch"),
        (incoherent, "intervention_substrate_required_mutation_status_incoherent"),
    ):
        if rows:
            issues.append(
                {
                    "code": code,
                    "mutation_ids": [row["mutation_id"] for row in rows],
                    "mutation_observations": rows,
                }
            )
    if unestablished:
        issues.append(
            {
                "code": "intervention_substrate_required_mutation_basis_not_established",
                "mutation_ids": [row["mutation_id"] for row in unestablished],
                "reason_code": LEGAL_SOURCE_RELATION_REFUSAL_CODE,
                "threshold_ids": sorted(
                    {item for row in unestablished for item in row["threshold_ids"]}
                ),
            }
        )
    return issues


def validate(repo_root: Path | None = None) -> dict[str, Any]:
    """Validate committed artifact drift and live behavior."""

    repo_root = (repo_root or _default_repo_root()).resolve()
    output_path = repo_root / OUTPUT_PATH
    live = build_live_payload(repo_root)
    issues: list[dict[str, Any]] = []
    if not _report_is_synthetic(live):
        issues.append({"code": "intervention_substrate_report_synthetic_marker_missing"})
    if live["behavior_report"]["status"] != "pass":
        issues.extend(live["behavior_report"]["issues"])
    coverage = live["behavior_report"].get("coverage", {})
    world = coverage.get("world_slot", {})
    if world.get("bound") != world.get("total"):
        issues.append({"code": "intervention_substrate_world_slot_coverage_below_gate"})
    law = coverage.get("law_trace", {})
    if law.get("traced") != law.get("total") or law.get("identity_symmetric_difference"):
        issues.append({"code": "intervention_substrate_law_trace_coverage_below_gate"})
    methods = coverage.get("method_route", {})
    if methods.get("unresolved") != 0 or (
        methods.get("available", 0) + methods.get("unavailable_python314", 0)
        != methods.get("total")
    ):
        issues.append({"code": "intervention_substrate_method_route_coverage_below_gate"})
    issues.extend(_required_mutation_diagnostic_issues(live["behavior_report"]))
    if not output_path.exists():
        issues.append({"code": "intervention_substrate_contract_missing", "path": OUTPUT_PATH})
    else:
        committed = json.loads(output_path.read_text(encoding="utf-8"))
        if committed != live:
            issues.append({"code": "intervention_substrate_contract_drift", "path": OUTPUT_PATH})
    return {
        "status": "pass" if not issues else "fail",
        "artifact": OUTPUT_PATH,
        "outputs": declared_outputs(),
        "issues": issues,
        "behavior_status": live["behavior_report"]["status"],
        "release_limitations": _live_l6_release_limitations(repo_root),
    }


def write(repo_root: Path | None = None) -> dict[str, Any]:
    """Write the recomputed artifact."""

    repo_root = (repo_root or _default_repo_root()).resolve()
    payload = build_live_payload(repo_root)
    output_path = repo_root / OUTPUT_PATH
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return validate(repo_root)


def main(argv: list[str] | None = None) -> int:
    """Run the intervention-substrate contract validator."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=_default_repo_root())
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--output-format", choices=("json", "text"), default="text")
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--check",
            "--write",
        ),
    )

    repo_root = args.repo_root.resolve()
    for item in (str(repo_root / "src"), str(repo_root)):
        if item not in sys.path:
            sys.path.insert(0, item)
    if args.write:
        report = write(repo_root)
    else:
        report = validate(repo_root)
    if args.output_format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"{report['status']}: {report['artifact']}")
        for issue in report["issues"]:
            print(f"- {issue['code']}: {issue.get('path', issue.get('case_id', ''))}")
        for substrate, diagnostic in report.get("release_limitations", {}).items():
            for member, detail in diagnostic["member_limitations"].items():
                print(
                    f"- release limitation: {substrate}.{member}="
                    f"{detail['limitation']} [{detail['source_ref']}] "
                    f"({diagnostic['authority_effect']})"
                )
    if args.check or not args.write:
        return 0 if report["status"] == "pass" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
