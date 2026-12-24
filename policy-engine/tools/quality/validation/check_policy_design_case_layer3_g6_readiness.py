#!/usr/bin/env python3
"""Validate and optionally persist the Layer 3 G6 bounded-agent bundle."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pydantic import BaseModel, ValidationError

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.runtime.quality.proving_ground import bounded_request_agent as g6
from polisyos.scientist.agent.tools.registry import (
    ToolExecutionArtifact,
    load_tool_execution_artifact,
)
from tools.lib.fs import (
    SecureOutputRoot,
    active_secure_output_root,
    atomic_write_text,
    bind_secure_output_root,
    external_output_directory,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
POLICY_DESIGN_CASE_DIR = Path("architecture/policy_design_case")
DOCS_REFERENCE_DIR = Path("docs/reference")
G6_SCHEMA_VERSION = g6.G6_SCHEMA_VERSION
G6_RULE_VERSION = g6.G6_RULE_VERSION

DEPENDENCY_READINESS_SNAPSHOT_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_dependency_readiness_snapshot.json"
)
REQUEST_ENVELOPE_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_request_envelope.json"
REQUEST_CLASSIFICATION_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_request_classification.json"
POLICY_GRAMMAR_PROJECTION_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_policy_grammar_projection.json"
GRAMMAR_EXPANSION_CANDIDATES_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_grammar_expansion_candidates.json"
)
GROUNDING_DEMAND_RECORD_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_grounding_demand_record.json"
TOOL_CONTRACT_SUMMARY_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_tool_contract_summary.json"
PROMPT_TOOL_LEDGER_PROJECTION_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_prompt_tool_ledger_projection.json"
)
HYPOTHESIS_LEDGER_PROJECTION_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_hypothesis_ledger_projection.json"
)
SEARCH_LEDGER_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_search_ledger.json"
ORCHESTRATION_CHOICE_AUDIT_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_orchestration_choice_audit.json"
)
COUNTEREXAMPLE_REFINEMENT_RECORD_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_counterexample_refinement_record.json"
)
DESIGN_RECORD_CANDIDATE_HANDOFF_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_design_record_candidate_handoff.json"
)
CANDIDATE_AUTHORITY_FIREWALL_REPORT_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_candidate_authority_firewall_report.json"
)
G5_INVOCATION_PLAN_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_g5_invocation_plan.json"
G5_CONSUMER_GATE_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_g5_consumer_gate.json"
ORCHESTRATION_CONTINUITY_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_orchestration_continuity.json"
REPLAY_MANIFEST_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_replay_manifest.json"
AGENT_RUN_RECORDS_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_agent_run_records.json"
GROUNDED_RESULT_OR_ABSTENTION_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_grounded_result_or_abstention.json"
)
DEMAND_PULL_VS_ABSTENTION_DELTA_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_demand_pull_vs_abstention_delta.json"
)
AGENT_AUDIT_SURFACE_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_agent_audit_surface.json"
PUBLIC_EXPORT_PROJECTION_REFS_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_public_export_projection_refs.json"
)
CONFORMANCE_REPORT_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_conformance_report.json"
HEALTH_METRIC_DELTA_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_health_metric_delta.toml"
AGENT_ROUTE_CONTRACT_REGISTRY_PATH = (
    POLICY_DESIGN_CASE_DIR / "layer3_g6_agent_route_contract_registry.toml"
)
REGISTRY_RATCHET_DELTA_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_registry_ratchet_delta.json"
READINESS_MANIFEST_PATH = POLICY_DESIGN_CASE_DIR / "layer3_g6_readiness_manifest.json"

GENERATED_ARTIFACTS_TOML_PATH = Path("architecture/generated_artifacts.toml")
GENERATED_ARTIFACTS_DOC_PATH = DOCS_REFERENCE_DIR / "generated-artifacts.md"
INVENTORY_PATH = POLICY_DESIGN_CASE_DIR / "inventory.json"
DOCS_SURFACE_PATH = DOCS_REFERENCE_DIR / "policy-design-case-layer3-bounded-agent.md"
DOCUMENTATION_INVENTORY_PATH = DOCS_REFERENCE_DIR / "documentation-inventory.md"
REFERENCE_INDEX_PATH = DOCS_REFERENCE_DIR / "index.md"
PUBLIC_SURFACE_DOC_PATH = DOCS_REFERENCE_DIR / "public-surface.md"

EXPECTED_ARTIFACT_PATHS: tuple[Path, ...] = (
    DEPENDENCY_READINESS_SNAPSHOT_PATH,
    REQUEST_ENVELOPE_PATH,
    REQUEST_CLASSIFICATION_PATH,
    POLICY_GRAMMAR_PROJECTION_PATH,
    GRAMMAR_EXPANSION_CANDIDATES_PATH,
    GROUNDING_DEMAND_RECORD_PATH,
    TOOL_CONTRACT_SUMMARY_PATH,
    PROMPT_TOOL_LEDGER_PROJECTION_PATH,
    HYPOTHESIS_LEDGER_PROJECTION_PATH,
    SEARCH_LEDGER_PATH,
    ORCHESTRATION_CHOICE_AUDIT_PATH,
    COUNTEREXAMPLE_REFINEMENT_RECORD_PATH,
    DESIGN_RECORD_CANDIDATE_HANDOFF_PATH,
    CANDIDATE_AUTHORITY_FIREWALL_REPORT_PATH,
    G5_INVOCATION_PLAN_PATH,
    G5_CONSUMER_GATE_PATH,
    ORCHESTRATION_CONTINUITY_PATH,
    REPLAY_MANIFEST_PATH,
    AGENT_RUN_RECORDS_PATH,
    GROUNDED_RESULT_OR_ABSTENTION_PATH,
    DEMAND_PULL_VS_ABSTENTION_DELTA_PATH,
    AGENT_AUDIT_SURFACE_PATH,
    PUBLIC_EXPORT_PROJECTION_REFS_PATH,
    CONFORMANCE_REPORT_PATH,
    HEALTH_METRIC_DELTA_PATH,
    AGENT_ROUTE_CONTRACT_REGISTRY_PATH,
    REGISTRY_RATCHET_DELTA_PATH,
    READINESS_MANIFEST_PATH,
)
EXPECTED_MANIFEST_DRIFT_KEYS: tuple[str, ...] = (
    "g6_engineering_readiness_status",
    "g6_grounded_value_closure_status",
    "g6_policy_grammar_status",
    "g6_agent_loop_trace_status",
    "g6_llm_client_status",
    "g6_search_ledger_status",
    "g6_search_ledger_authority_boundary_status",
    "g6_design_record_candidate_handoff_status",
    "g6_g4_source_design_record_boundary_status",
    "g6_g5_bridge_status",
    "g6_g5_may_not_use_for_boundary_status",
    "g6_orchestration_choice_audit_status",
    "g6_compression_loss_receipt_status",
    "g6_authority_delta_completeness_status",
    "g6_summary_authority_preservation_status",
    "g6_authority_preserving_public_export_status",
    "g6_orchestration_continuity_status",
    "g6_replay_manifest_status",
    "g6_replay_drift_status",
    "g6_runtime_import_boundary_status",
    "g6_public_projection_contract_status",
    "g6_outside_envelope_abstention_quality_status",
    "g6_demand_pull_vs_abstention_status",
)
ALL_ISSUE_CODES: tuple[str, ...] = tuple(dict.fromkeys(g6.ALL_ISSUE_CODES))


def _build_policy_grammar_projection_for_g6(
    raw_request: str,
    *,
    request_id: str,
    concept_spine_refs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a request into the G6 policy-grammar projection payload."""

    from polisyos.ir.governance.policy_composition import PolicyLayerLevel
    from polisyos.policy_grammar import (
        PolicyGrammarCompiler,
        PolicyGrammarConceptSpineRefs,
        PolicyGrammarConsumerError,
        PolicyGrammarIntent,
        UniversalAuthorityProfile,
        require_compiled_universal_policy_design_case,
    )

    if not concept_spine_refs:
        return _blocked_policy_grammar_projection(
            request_id=request_id,
            issue_codes=("layer3_g6_policy_grammar_concept_refs_missing",),
            compiled_case_status="blocked",
        )

    refs_payload = dict(concept_spine_refs)
    if not refs_payload.get("concept_spine_ref") or not refs_payload.get("jurisdiction_spine_ref"):
        return _blocked_policy_grammar_projection(
            request_id=request_id,
            issue_codes=("layer3_g6_policy_grammar_concept_refs_missing",),
            compiled_case_status="blocked",
        )
    if not refs_payload.get("canonical_concept_refs") and not refs_payload.get(
        "facet_concept_refs"
    ):
        refs_payload["canonical_concept_refs"] = (f"concept:layer3-g6:{request_id}:canonical",)

    compiler = PolicyGrammarCompiler()
    intent = PolicyGrammarIntent(intent_id=f"layer3-g6:{request_id}", text=raw_request)
    authority_profile = UniversalAuthorityProfile(
        profile_id=f"layer3-g6-policy-grammar:{request_id}",
        authority_type=PolicyLayerLevel.FEDERAL,
        source_classification="deterministic_producer",
        authoritative_for=("compilation_facets",),
        may_not_use_for=(
            "legal_authority",
            "data_authority",
            "method_authority",
            "closeout_authority",
            "publication_authority",
        ),
    )
    refs = PolicyGrammarConceptSpineRefs.model_validate(refs_payload)
    compiled = compiler.compile(
        intent=intent,
        authority_profile=authority_profile,
        concept_spine_refs=refs,
    )
    try:
        consumer_ready = require_compiled_universal_policy_design_case(compiled)
    except PolicyGrammarConsumerError:
        blocker_codes = tuple(blocker.code for blocker in compiled.blockers)
        issue_codes = ["layer3_g6_policy_grammar_compile_blocked"]
        if "policy_grammar_concept_refs_missing" in blocker_codes:
            issue_codes.append("layer3_g6_policy_grammar_concept_refs_missing")
        return _blocked_policy_grammar_projection(
            request_id=request_id,
            issue_codes=tuple(issue_codes),
            compiled_case_status=str(compiled.status),
            concept_spine_refs=refs.model_dump(mode="json"),
        )

    facets = consumer_ready.facets
    if facets is None:
        return _blocked_policy_grammar_projection(
            request_id=request_id,
            issue_codes=("layer3_g6_policy_grammar_compile_blocked",),
            compiled_case_status=str(consumer_ready.status),
            concept_spine_refs=refs.model_dump(mode="json"),
        )
    payload = {
        "projection_id": f"layer3-g6-policy-grammar:{request_id}",
        "request_id": request_id,
        "intent_ref": f"policy-grammar-intent://layer3-g6/{request_id}",
        "compiled_case_ref": consumer_ready.case_id,
        "compiled_case_status": str(consumer_ready.status),
        "status": "pass",
        "authority_state": "compilation_facets_only",
        "facet_summary": {
            "jurisdiction": _facet_value(facets.geography_predicate),
            "policy_family": ":".join(
                (
                    _facet_value(facets.authority_type),
                    _facet_value(facets.instrument_type),
                    _facet_value(facets.population_predicate),
                )
            ),
            "instrument": _facet_value(facets.instrument_type),
            "subject": _facet_value(facets.population_predicate),
            "time_context": _facet_value(facets.time_predicate),
        },
        "concept_spine_refs": refs.model_dump(mode="json"),
        "issue_codes": (),
        "authoritative_for": g6.G6_POLICY_GRAMMAR_AUTHORITATIVE_FOR,
        "may_not_use_for": (
            "legal_authority",
            "claim_authority",
            "closeout_authority",
        ),
    }
    return g6.validate_g6_policy_grammar_projection(payload).model_dump(mode="json")


def _blocked_policy_grammar_projection(
    *,
    request_id: str,
    issue_codes: tuple[str, ...],
    compiled_case_status: str,
    concept_spine_refs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    refs = dict(
        concept_spine_refs
        or {
            "concept_spine_ref": f"blocked://layer3-g6/{request_id}/concept-spine",
            "jurisdiction_spine_ref": f"blocked://layer3-g6/{request_id}/jurisdiction-spine",
        }
    )
    payload = {
        "projection_id": f"layer3-g6-policy-grammar:{request_id}",
        "request_id": request_id,
        "intent_ref": f"policy-grammar-intent://layer3-g6/{request_id}",
        "compiled_case_ref": None,
        "compiled_case_status": compiled_case_status,
        "status": "fail",
        "authority_state": "blocked",
        "facet_summary": {
            "jurisdiction": "ambiguous",
            "policy_family": "ambiguous",
            "instrument": "ambiguous",
        },
        "concept_spine_refs": refs,
        "issue_codes": issue_codes,
        "authoritative_for": g6.G6_POLICY_GRAMMAR_AUTHORITATIVE_FOR,
        "may_not_use_for": (
            "legal_authority",
            "claim_authority",
            "closeout_authority",
        ),
    }
    return g6.validate_g6_policy_grammar_projection(payload).model_dump(mode="json")


def _facet_value(facet: object) -> str:
    value = getattr(facet, "value", facet)
    enum_value = getattr(value, "value", value)
    return str(enum_value)


def _admit_output_directory(path: Path, *, source_root: Path) -> Path:
    """Admit an empty output directory outside both source and running checkouts."""
    output_root = external_output_directory(path, source_root=source_root)
    return external_output_directory(output_root, source_root=REPO_ROOT)


def validate_layer3_g6_readiness(
    repo_root: Path,
    *,
    write: bool = False,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a Layer 3 G6 readiness report from runtime and persisted artifacts.

    Only a passing source and runtime check may write artifacts, in an empty
    directory outside both the source tree and the running checkout.
    """

    root = Path(repo_root).resolve()
    active_output = active_secure_output_root()
    if not write:
        if output_dir is not None:
            raise ValueError("output_dir is available only when write=True")
        output_scope = nullcontext(None)
        admitted_output = None
    else:
        if output_dir is None:
            if active_output is None:
                raise ValueError("write=True requires an external output_dir")
            requested_output = active_output.root
        else:
            requested_output = output_dir
        admitted_output = _admit_output_directory(requested_output, source_root=root)
        if active_output is not None:
            if active_output.root != admitted_output:
                raise ValueError("output_dir differs from the active pinned output root")
            output_scope = nullcontext(active_output)
        else:
            output_scope = SecureOutputRoot(admitted_output)

    with output_scope as output_root:
        if output_root is None:
            return _build_readiness_report(root, write=False, output_root=None)
        with bind_secure_output_root(output_root):
            return _build_readiness_report(
                root,
                write=True,
                output_root=admitted_output,
            )


def _build_readiness_report(
    root: Path,
    *,
    write: bool,
    output_root: Path | None,
) -> dict[str, Any]:
    """Build the readiness report, keeping source checks on their input tree."""
    temporary_parent = output_root if write else None
    with TemporaryDirectory(
        prefix=".layer3-g6-tool-results-" if write else "policyos-layer3-g6-readiness-",
        dir=temporary_parent,
    ) as temporary_root:
        tool_result_store_root = Path(temporary_root) / "store"
        tool_result_store = FileSystemCAS(tool_result_store_root)
        store_scope = "external_output_directory" if write else "temporary_validation"
        store_ref = "g6-tool-results" if write else None
        bundle = _build_runtime_bundle(
            root,
            tool_result_store=tool_result_store,
            tool_result_store_scope=store_scope,
            tool_result_store_ref=store_ref,
        )
        written_artifact_paths: list[str] = []
        drift_keys = _manifest_runtime_drift_keys(root, bundle)
        registration_statuses = _registration_statuses(root)
        issues: list[dict[str, str]] = []
        issues.extend(_validate_persisted_artifacts(root))
        issues.extend(_manifest_runtime_drift_issues(drift_keys))
        issues.extend(_validate_registration_and_docs(registration_statuses))
        issues.extend(_validate_runtime_surfaces(bundle))
        # A passing call trace can outlive the bytes it names. Reopen them in
        # this output station before letting the manifest or the store escape.
        observed = _dependency_readiness_snapshot(
            record=bundle["agent_run_records"][0],
            agent_loop=bundle["agent_loop_result"],
            continuity=bundle["orchestration_continuity"],
            replay_manifest=bundle["replay_manifest"],
            replay_drift=bundle["replay_drift"],
            tool_result_store=tool_result_store,
            tool_result_store_scope=store_scope,
            tool_result_store_ref=store_ref,
        )
        if observed["status"] != "pass" or observed != bundle.get("dependency_readiness_snapshot"):
            issues.append(
                _issue(
                    "layer3_g6_persisted_artifact_missing",
                    DEPENDENCY_READINESS_SNAPSHOT_PATH.as_posix(),
                    "The G6 dependency snapshot must match the current tool and bridge readbacks.",
                )
            )
        # A failed source check must leave the separate output station untouched.
        if write and not issues:
            if output_root is None:
                raise ValueError("write=True requires an admitted output directory")
            final_store_root = output_root / store_ref if store_ref is not None else None
            if final_store_root is None or final_store_root.exists():
                raise ValueError("G6 tool result store output path is not available")
            os.replace(tool_result_store_root, final_store_root)
            written_artifact_paths = _write_artifacts(output_root, bundle)
            issues.extend(_validate_written_artifact_set(written_artifact_paths))
        normalized_issues = _deduplicate_issues(issues)
        summary = _summary(root, bundle, drift_keys, registration_statuses)
        if normalized_issues:
            summary["status"] = "fail"
            summary["issue_codes"] = sorted({issue["code"] for issue in normalized_issues})
        return {
            "schema_version": G6_SCHEMA_VERSION,
            "status": "fail" if normalized_issues else "pass",
            "issues": normalized_issues,
            "summary": summary,
            "artifacts": {
                "expected_artifact_paths": [path.as_posix() for path in EXPECTED_ARTIFACT_PATHS],
                "written_artifact_paths": written_artifact_paths,
                "tool_result_store_directory": store_ref if written_artifact_paths else None,
                "missing_persisted_artifact_paths": [
                    path.as_posix()
                    for path in EXPECTED_ARTIFACT_PATHS
                    if not _resolve_repo_path(root, path).exists()
                ],
            },
            "write": write,
            "issue_code_dictionary": list(ALL_ISSUE_CODES),
        }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Layer 3 G6 readiness check CLI."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--artifact-output-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--output-format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)

    source_root = Path(args.repo_root).resolve()
    artifact_output_root: Path | None = None
    report_output_root: Path | None = None
    output_path: Path | None = None
    if args.write:
        if args.artifact_output_dir is not None:
            artifact_output_root = _admit_output_directory(
                args.artifact_output_dir,
                source_root=source_root,
            )
        elif args.output is not None:
            requested_report = _resolve_repo_path(source_root, args.output)
            artifact_output_root = _admit_output_directory(
                requested_report.parent,
                source_root=source_root,
            )
        else:
            parser.error("--write requires --artifact-output-dir or an external --output path")
        report_output_root = artifact_output_root
        if args.output is not None:
            requested_report = (
                _resolve_repo_path(source_root, args.output)
                if args.artifact_output_dir is None or args.output.is_absolute()
                else artifact_output_root / args.output
            )
            lexical_report = Path(os.path.abspath(requested_report))
            try:
                relative_report = lexical_report.relative_to(artifact_output_root)
            except ValueError as error:
                raise ValueError("--output must stay beneath --artifact-output-dir") from error
            if not relative_report.parts or any(
                part in {".", ".."} for part in relative_report.parts
            ):
                raise ValueError("--output must name a file beneath --artifact-output-dir")
            if relative_report in EXPECTED_ARTIFACT_PATHS:
                raise ValueError("--output must not replace a generated G6 artifact")
            output_path = artifact_output_root / relative_report
    else:
        if args.artifact_output_dir is not None:
            parser.error("--artifact-output-dir requires --write")
        if args.output is not None:
            requested_report = _resolve_repo_path(source_root, args.output)
            report_output_root = _admit_output_directory(
                requested_report.parent,
                source_root=source_root,
            )
            output_path = report_output_root / requested_report.name

    active_root = artifact_output_root if args.write else report_output_root
    if active_root is None:
        report = validate_layer3_g6_readiness(source_root, write=False)
        rendered = (
            _json_dumps(report) if args.output_format == "json" else _render_text_report(report)
        )
    else:
        with SecureOutputRoot(active_root) as output_scope, bind_secure_output_root(output_scope):
            report = validate_layer3_g6_readiness(source_root, write=args.write)
            rendered = (
                _json_dumps(report) if args.output_format == "json" else _render_text_report(report)
            )
            if output_path is not None:
                atomic_write_text(output_path, rendered)

    sys.stdout.write(rendered)
    return 0 if report["status"] == "pass" else 1


def _build_runtime_bundle(
    repo_root: Path,
    *,
    tool_result_store: FileSystemCAS,
    tool_result_store_scope: str,
    tool_result_store_ref: str | None,
) -> dict[str, Any]:
    request_id = "req-layer3-g6-readiness"
    raw_request = "Can Ukraine improve affordable loans for wartime MSMEs?"
    projection = _default_policy_grammar_projection(request_id)
    agent_loop = asyncio.run(
        g6.run_layer3_g6_bounded_agent_loop(
            repo_root=repo_root,
            raw_request=raw_request,
            request_id=request_id,
            policy_grammar_projection=projection,
            client=g6.FakeG6ToolCallingClient(("layer3_g6_build_g5_bundle",)),
            result_store=tool_result_store,
        )
    )
    record = g6.build_layer3_g6_agent_run_record(
        repo_root=repo_root,
        raw_request=raw_request,
        request_id=request_id,
        policy_grammar_projection=projection,
    )
    continuity = g6.build_g6_orchestration_continuity(record)
    replay_manifest = g6.build_g6_replay_manifest(record, continuity=continuity)
    replay_drift = g6.explain_g6_replay_drift(
        baseline_manifest=replay_manifest.manifest,
        replay_manifest=replay_manifest.manifest,
    )
    handoff = g6.build_g6_design_record_candidate_handoff(
        request_id=request_id,
        candidate_problem_frame={"policy_family": "ua_msme_support"},
        composed_loop_consumer_ref="layer3-g6://consumer/g5-invocation",
        counterexample_refinement_refs=(
            f"candidate://g6/{request_id}/counterexample/legal-authority",
        ),
    )
    g4_boundary = g6.validate_g6_design_record_candidate_not_g4_source(
        repo_root=repo_root,
        handoff=handoff,
    )
    health_delta = g6.build_g6_demand_pull_vs_abstention_delta(
        request_count=2,
        g5_routed_count=1,
        g5_grounded_result_count=0,
        g5_grounded_abstention_count=0,
        g5_unchanged_blocker_count=1,
        out_of_envelope_abstention_count=1,
        demand_source_refs=("s12-demand://layer3-g6/outside-envelope",),
        accountable_principal_refs=("principal://runtime-quality-reviewer",),
    )
    audit_surface = g6.build_g6_agent_audit_surface(record)
    public_export_bundle = g6.build_g6_authority_preserving_public_export(record)
    conformance = g6.build_g6_conformance_report(repo_root=repo_root)
    bundle: dict[str, Any] = {
        "dependency_readiness_snapshot": _dependency_readiness_snapshot(
            record=record,
            agent_loop=agent_loop,
            continuity=continuity,
            replay_manifest=replay_manifest,
            replay_drift=replay_drift,
            tool_result_store=tool_result_store,
            tool_result_store_scope=tool_result_store_scope,
            tool_result_store_ref=tool_result_store_ref,
        ),
        "policy_grammar_projection": record.policy_grammar_projection,
        "request_envelope": record.request_envelope,
        "request_classification": _request_classification(record),
        "grammar_expansion_candidates": (record.grammar_expansion_candidate,),
        "grounding_demand_record": record.grounding_demand_record,
        "tool_contract_summary": record.tool_contract_summary,
        "prompt_tool_ledger_projection": record.prompt_tool_ledger_projection,
        "hypothesis_ledger_projection": record.hypothesis_ledger,
        "search_ledger": record.search_ledger,
        "orchestration_choice_audit": record.orchestration_choice_audit,
        "counterexample_refinement_record": _counterexample_refinement_record(record),
        "design_record_candidate_handoff": handoff,
        "candidate_authority_firewall_report": conformance.candidate_firewall_check,
        "g5_invocation_plan": record.g5_invocation_plan,
        "g5_consumer_gate": _g5_consumer_gate_projection(record),
        "orchestration_continuity": continuity,
        "replay_manifest": replay_manifest,
        "agent_run_records": (record,),
        "grounded_result_or_abstention": record.result_projection,
        "demand_pull_vs_abstention_delta": health_delta,
        "agent_audit_surface": audit_surface,
        "public_export_projection_refs": _public_export_projection_refs(
            audit_surface,
            public_export_bundle=public_export_bundle,
        ),
        "public_export_bundle": public_export_bundle,
        "conformance_report": conformance,
        "health_metric_delta": _health_metric_delta(health_delta),
        "agent_route_contract_registry": _agent_route_contract_registry(record),
        "registry_ratchet_delta": _registry_ratchet_delta(conformance),
        "agent_loop_result": agent_loop,
        "replay_drift": replay_drift,
        "g4_source_boundary": g4_boundary,
    }
    bundle["readiness_manifest"] = _readiness_manifest(
        repo_root,
        bundle,
        drift_keys=(),
        registration_statuses=_registration_statuses(repo_root),
    )
    return bundle


def _write_artifacts(output_dir: Path, bundle: Mapping[str, Any]) -> list[str]:
    """Materialize the artifact bundle into one admitted external directory."""
    active_output = active_secure_output_root()
    if active_output is not None:
        output_root = Path(output_dir).resolve()
        if active_output.root != output_root:
            raise ValueError("output_dir differs from the active pinned output root")
        return _write_artifacts_in_scope(output_root, bundle)
    output_root = _admit_output_directory(output_dir, source_root=REPO_ROOT)
    with SecureOutputRoot(output_root) as output_scope, bind_secure_output_root(output_scope):
        return _write_artifacts_in_scope(output_root, bundle)


def _write_artifacts_in_scope(
    output_root: Path,
    bundle: Mapping[str, Any],
) -> list[str]:
    """Write artifact leaves using the already-admitted pinned output root."""
    payloads: dict[Path, Any] = {
        DEPENDENCY_READINESS_SNAPSHOT_PATH: bundle["dependency_readiness_snapshot"],
        REQUEST_ENVELOPE_PATH: bundle["request_envelope"],
        REQUEST_CLASSIFICATION_PATH: bundle["request_classification"],
        POLICY_GRAMMAR_PROJECTION_PATH: bundle["policy_grammar_projection"],
        GRAMMAR_EXPANSION_CANDIDATES_PATH: {
            "schema_version": G6_SCHEMA_VERSION,
            "rule_version": G6_RULE_VERSION,
            "grammar_expansion_candidates": bundle["grammar_expansion_candidates"],
        },
        GROUNDING_DEMAND_RECORD_PATH: bundle["grounding_demand_record"],
        TOOL_CONTRACT_SUMMARY_PATH: bundle["tool_contract_summary"],
        PROMPT_TOOL_LEDGER_PROJECTION_PATH: bundle["prompt_tool_ledger_projection"],
        HYPOTHESIS_LEDGER_PROJECTION_PATH: bundle["hypothesis_ledger_projection"],
        SEARCH_LEDGER_PATH: bundle["search_ledger"],
        ORCHESTRATION_CHOICE_AUDIT_PATH: bundle["orchestration_choice_audit"],
        COUNTEREXAMPLE_REFINEMENT_RECORD_PATH: bundle["counterexample_refinement_record"],
        DESIGN_RECORD_CANDIDATE_HANDOFF_PATH: bundle["design_record_candidate_handoff"],
        CANDIDATE_AUTHORITY_FIREWALL_REPORT_PATH: bundle["candidate_authority_firewall_report"],
        G5_INVOCATION_PLAN_PATH: bundle["g5_invocation_plan"],
        G5_CONSUMER_GATE_PATH: bundle["g5_consumer_gate"],
        ORCHESTRATION_CONTINUITY_PATH: bundle["orchestration_continuity"],
        REPLAY_MANIFEST_PATH: bundle["replay_manifest"],
        AGENT_RUN_RECORDS_PATH: {
            "schema_version": G6_SCHEMA_VERSION,
            "rule_version": G6_RULE_VERSION,
            "agent_run_records": bundle["agent_run_records"],
        },
        GROUNDED_RESULT_OR_ABSTENTION_PATH: bundle["grounded_result_or_abstention"],
        DEMAND_PULL_VS_ABSTENTION_DELTA_PATH: bundle["demand_pull_vs_abstention_delta"],
        AGENT_AUDIT_SURFACE_PATH: bundle["agent_audit_surface"],
        PUBLIC_EXPORT_PROJECTION_REFS_PATH: bundle["public_export_projection_refs"],
        CONFORMANCE_REPORT_PATH: bundle["conformance_report"],
        REGISTRY_RATCHET_DELTA_PATH: bundle["registry_ratchet_delta"],
        READINESS_MANIFEST_PATH: bundle["readiness_manifest"],
    }
    written: list[str] = []
    for path in EXPECTED_ARTIFACT_PATHS:
        resolved = _resolve_repo_path(output_root, path)
        if path == HEALTH_METRIC_DELTA_PATH:
            _write_health_metric_delta(resolved, _mapping(bundle["health_metric_delta"]))
        elif path == AGENT_ROUTE_CONTRACT_REGISTRY_PATH:
            _write_agent_route_contract_registry(
                resolved,
                _mapping(bundle["agent_route_contract_registry"]),
            )
        else:
            _write_json(resolved, payloads[path])
        written.append(path.as_posix())
    return written


def _validate_persisted_artifacts(repo_root: Path) -> list[dict[str, str]]:
    issues = [
        _issue(
            "layer3_g6_persisted_artifact_missing",
            path.as_posix(),
            "Layer 3 G6 readiness requires persisted runtime artifacts.",
        )
        for path in EXPECTED_ARTIFACT_PATHS
        if not _resolve_repo_path(repo_root, path).exists()
    ]
    persisted_authority_paths = (
        AGENT_RUN_RECORDS_PATH,
        PROMPT_TOOL_LEDGER_PROJECTION_PATH,
        ORCHESTRATION_CHOICE_AUDIT_PATH,
        PUBLIC_EXPORT_PROJECTION_REFS_PATH,
    )
    if any(not _resolve_repo_path(repo_root, path).exists() for path in persisted_authority_paths):
        return issues
    try:
        records_payload = _read_json(_resolve_repo_path(repo_root, AGENT_RUN_RECORDS_PATH))
        record_rows = _sequence(records_payload.get("agent_run_records"))
        if len(record_rows) != 1:
            raise ValueError("expected one persisted G6 run record")
        record = g6.Layer3G6AgentRunRecord.model_validate(record_rows[0])
        prompt_projection = g6.Layer3G6PromptToolLedgerProjection.model_validate(
            _read_json(_resolve_repo_path(repo_root, PROMPT_TOOL_LEDGER_PROJECTION_PATH))
        )
        audit = g6.Layer3G6OrchestrationChoiceAudit.model_validate(
            _read_json(_resolve_repo_path(repo_root, ORCHESTRATION_CHOICE_AUDIT_PATH))
        )
        public_projection_refs = _read_json(
            _resolve_repo_path(repo_root, PUBLIC_EXPORT_PROJECTION_REFS_PATH)
        )
    except (
        OSError,
        json.JSONDecodeError,
        ValidationError,
        TypeError,
        ValueError,
    ):
        issues.append(
            _issue(
                "layer3_g6_compression_loss_receipt_blocked",
                AGENT_RUN_RECORDS_PATH.as_posix(),
                "Persisted G6 summary-authority artifacts are unreadable or invalid.",
            )
        )
        return issues
    verification = g6.verify_g6_summary_authority_preservation(record)
    if (
        verification.status != "pass"
        or prompt_projection.model_dump(mode="json")
        != record.prompt_tool_ledger_projection.model_dump(mode="json")
        or audit.model_dump(mode="json")
        != record.orchestration_choice_audit.model_dump(mode="json")
    ):
        issues.append(
            _issue(
                "layer3_g6_compression_loss_receipt_blocked",
                AGENT_RUN_RECORDS_PATH.as_posix(),
                (
                    "Persisted G6 compression and authority-delta artifacts must "
                    "recompute and agree across the existing G6 family."
                ),
            )
        )
    try:
        expected_surface = g6.build_g6_agent_audit_surface(record)
        expected_public_export = g6.build_g6_authority_preserving_public_export(record)
        expected_public_projection_refs = _dump(
            _public_export_projection_refs(
                expected_surface,
                public_export_bundle=expected_public_export,
            )
        )
    except g6.PromptToolLedgerError:
        expected_public_projection_refs = None
    if (
        expected_public_projection_refs is None
        or public_projection_refs != expected_public_projection_refs
    ):
        issues.append(
            _issue(
                "layer3_g6_public_projection_contract_failed",
                PUBLIC_EXPORT_PROJECTION_REFS_PATH.as_posix(),
                (
                    "Persisted G6 public export must exactly match the "
                    "owner-recomputed summary or governed refusal."
                ),
            )
        )
    return issues


def _validate_written_artifact_set(written_paths: Sequence[str]) -> list[dict[str, str]]:
    expected = {path.as_posix() for path in EXPECTED_ARTIFACT_PATHS}
    written = {str(path) for path in written_paths}
    missing = sorted(expected - written)
    unexpected = sorted(written - expected)
    return [
        *[
            _issue(
                "layer3_g6_persisted_artifact_missing",
                path,
                "G6 --write must emit every expected persisted artifact path.",
            )
            for path in missing
        ],
        *[
            _issue(
                "layer3_g6_persisted_artifact_missing",
                path,
                "G6 --write emitted a path outside the expected artifact set.",
            )
            for path in unexpected
        ],
    ]


def _manifest_runtime_drift_keys(
    repo_root: Path,
    bundle: Mapping[str, Any],
) -> list[str]:
    path = _resolve_repo_path(repo_root, READINESS_MANIFEST_PATH)
    if not path.exists():
        return []
    try:
        persisted = _read_json(path)
    except (OSError, json.JSONDecodeError):
        return ["readiness_manifest_unreadable"]
    runtime_summary = _summary(repo_root, bundle, (), _registration_statuses(repo_root))
    persisted_summary = _mapping(persisted.get("summary"))
    return [
        key
        for key in EXPECTED_MANIFEST_DRIFT_KEYS
        if not (key in persisted_summary or key in persisted)
        or (key in persisted_summary and persisted_summary[key] != runtime_summary.get(key))
        or (key in persisted and persisted[key] != runtime_summary.get(key))
    ]


def _manifest_runtime_drift_issues(drift_keys: Sequence[str]) -> list[dict[str, str]]:
    if not drift_keys:
        return []
    return [
        _issue(
            "layer3_g6_replay_drift_unexplained",
            READINESS_MANIFEST_PATH.as_posix(),
            f"Persisted G6 readiness manifest drifted from runtime: {sorted(drift_keys)}",
        )
    ]


def _registration_statuses(repo_root: Path) -> dict[str, str]:
    generated_text = _read_text_or_empty(repo_root, GENERATED_ARTIFACTS_TOML_PATH)
    inventory_text = _read_text_or_empty(repo_root, INVENTORY_PATH)
    try:
        inventory_rows = _sequence(
            _read_json(_resolve_repo_path(repo_root, INVENTORY_PATH)).get("artifacts")
        )
    except (OSError, json.JSONDecodeError):
        inventory_rows = []
    public_export_registration = next(
        (
            row
            for row in inventory_rows
            if isinstance(row, Mapping)
            and row.get("id") == "layer3_g6_public_export_projection_refs"
        ),
        {},
    )
    docs_checks = (
        (GENERATED_ARTIFACTS_DOC_PATH, "layer3_g6_readiness_manifest.json"),
        (DOCS_SURFACE_PATH, g6.G6_SURFACE_ID),
        (DOCS_SURFACE_PATH, "PUBLIC/REVIEWER/EXPERT/MACHINE"),
        (DOCS_SURFACE_PATH, "authority_preserving_public_export"),
        (DOCS_SURFACE_PATH, "polisyos.policy_grammar"),
        (DOCS_SURFACE_PATH, "authoritative_for = ()"),
        (DOCS_SURFACE_PATH, "g7_region_widening"),
        (DOCUMENTATION_INVENTORY_PATH, "policy-design-case-layer3-bounded-agent.md"),
        (REFERENCE_INDEX_PATH, "policy-design-case-layer3-bounded-agent.md"),
        (PUBLIC_SURFACE_DOC_PATH, g6.G6_SURFACE_ID),
        (
            PUBLIC_SURFACE_DOC_PATH,
            "owner-recomputed safe summary or governed refusal",
        ),
    )
    return {
        "generated_artifacts": (
            "pass"
            if g6.G6_GENERATED_ARTIFACT_FAMILY_ID in generated_text
            and all(path.as_posix() in generated_text for path in EXPECTED_ARTIFACT_PATHS)
            and 'stale_output_behavior = "fail"' in generated_text
            and 'drift_gate = "automated"' in generated_text
            else "fail"
        ),
        "inventory": (
            "pass"
            if g6.G6_SURFACE_ID in inventory_text
            and public_export_registration.get("projection_mode") == "projection_only"
            and public_export_registration.get("public_export_hook_status")
            == "authority_preserving_public_export"
            and public_export_registration.get("public_export_bundle_route_registered") is True
            and "public_export_bundle"
            not in _sequence(public_export_registration.get("may_not_use_for"))
            else "fail"
        ),
        "docs": (
            "pass"
            if all(needle in _read_text_or_empty(repo_root, path) for path, needle in docs_checks)
            else "fail"
        ),
    }


def _validate_registration_and_docs(
    statuses: Mapping[str, str],
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if statuses.get("generated_artifacts") != "pass":
        issues.append(
            _issue(
                "layer3_g6_generated_artifacts_family_missing",
                GENERATED_ARTIFACTS_TOML_PATH.as_posix(),
                "architecture/generated_artifacts.toml must register the G6 family.",
            )
        )
    if statuses.get("inventory") != "pass":
        issues.append(
            _issue(
                "layer3_g6_inventory_surface_missing",
                INVENTORY_PATH.as_posix(),
                "Policy Design Case inventory must register the G6 bounded-agent surface.",
            )
        )
    if statuses.get("docs") != "pass":
        issues.append(
            _issue(
                "layer3_g6_reference_index_missing",
                DOCS_SURFACE_PATH.as_posix(),
                "G6 reference docs/index/public-surface markers must be registered.",
            )
        )
    return issues


def _validate_runtime_surfaces(bundle: Mapping[str, Any]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    record = _sequence(bundle["agent_run_records"])[0]
    search_ledger = bundle["search_ledger"]
    prompt_tool = bundle["prompt_tool_ledger_projection"]
    hypothesis_ledger = bundle["hypothesis_ledger_projection"]
    continuity = bundle["orchestration_continuity"]
    replay_manifest = bundle["replay_manifest"]
    audit_surface = bundle["agent_audit_surface"]
    conformance = bundle["conformance_report"]
    authority_statuses = _g6_summary_authority_statuses(bundle)
    checks = (
        (
            bundle["policy_grammar_projection"].status == "pass",
            "layer3_g6_policy_grammar_compile_blocked",
            "G6 policy grammar projection must be compiled before routing.",
        ),
        (
            bundle["tool_contract_summary"].status == "pass",
            "layer3_g6_tool_contract_not_ready",
            "G6 tool-contract summary must pass structured readiness checks.",
        ),
        (
            prompt_tool.status == "pass" and prompt_tool.prompt_tool_ledger_ref,
            "layer3_g6_prompt_tool_ledger_missing",
            "G6 prompt/tool ledger projection must be replayable.",
        ),
        (
            bool(hypothesis_ledger.hypothesis_ledger_ref),
            "layer3_g6_candidate_without_hypothesis_ledger",
            "G6 candidate refs must be backed by the hypothesis ledger.",
        ),
        (
            search_ledger.status == "pass" and not search_ledger.authoritative_for,
            "layer3_g6_search_ledger_authority_boundary_leak",
            "G6 search ledger cannot fill authority slots.",
        ),
        (
            bundle["orchestration_choice_audit"].status == "pass",
            "layer3_g6_orchestration_choice_audit_missing",
            "G6 orchestration-choice audit must be present and replayable.",
        ),
        (
            authority_statuses["g6_compression_loss_receipt_status"] == "pass",
            "layer3_g6_compression_loss_receipt_blocked",
            "G6 compression receipts must recompute before summary emission.",
        ),
        (
            authority_statuses["g6_authority_delta_completeness_status"] == "pass",
            "layer3_g6_authority_delta_completeness_failed",
            "G6 authority deltas must cover the owner population exactly.",
        ),
        (
            authority_statuses["g6_summary_authority_preservation_status"] == "pass",
            "layer3_g6_authority_delta_owner_validation_failed",
            "G6 summary consumers must recompute owner-bound deltas and receipts.",
        ),
        (
            _g6_authority_preserving_public_export_status(bundle) == "pass",
            "layer3_g6_public_projection_contract_failed",
            "G6 must package the recomputed compression result through public export.",
        ),
        (
            continuity.status == "pass",
            "layer3_g6_orchestration_continuity_refs_missing",
            "G6 orchestration continuity must pass required ref checks.",
        ),
        (
            replay_manifest.status == "pass",
            "layer3_g6_replay_manifest_missing",
            "G6 replay manifest must be present and continuity-bound.",
        ),
        (
            conformance.runtime_import_boundary_check.get("status") == "pass",
            "layer3_g6_runtime_imports_policy_grammar",
            "runtime.quality G6 must not import policy_grammar directly.",
        ),
        (
            audit_surface.public_projection_contract_verification.get("status") == "pass",
            "layer3_g6_public_projection_contract_failed",
            "G6 PUBLIC projection must pass projection-only authority checks.",
        ),
        (
            bundle["demand_pull_vs_abstention_delta"].status == "pass",
            "layer3_g6_cheap_refusal_without_demand_signal",
            "G6 demand-pull vs abstention health delta must carry demand refs.",
        ),
        (
            bundle["agent_loop_result"].agent_loop_trace.status == "pass",
            "layer3_g6_agent_loop_trace_missing",
            "G6 agent loop trace must pass in deterministic simulation mode.",
        ),
        (
            record.engineering_readiness_status == "pass",
            "layer3_g6_persisted_artifact_missing",
            "G6 engineering readiness must pass before artifact readiness closes.",
        ),
    )
    issues.extend(
        _issue(code, "$.readiness_manifest", message)
        for passed, code, message in checks
        if not passed
    )
    return issues


def _summary(
    repo_root: Path,
    bundle: Mapping[str, Any],
    drift_keys: Sequence[str],
    registration_statuses: Mapping[str, str],
) -> dict[str, Any]:
    record = _sequence(bundle["agent_run_records"])[0]
    conformance = bundle["conformance_report"]
    agent_loop = bundle["agent_loop_result"]
    audit_surface = bundle["agent_audit_surface"]
    authority_statuses = _g6_summary_authority_statuses(bundle)
    return {
        "status": "pass",
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "surface_id": audit_surface.surface_id,
        "surface_audiences": list(audit_surface.surface_audiences),
        "may_not_use_for": list(audit_surface.may_not_use_for),
        "g6_engineering_readiness_status": record.engineering_readiness_status,
        "g6_grounded_value_closure_status": record.grounded_value_closure_status,
        "g6_policy_grammar_status": record.policy_grammar_projection.status,
        "g6_agent_loop_trace_status": agent_loop.agent_loop_trace.status,
        "g6_llm_client_status": (
            "blocked_with_typed_issue"
            if "layer3_g6_llm_client_unavailable" in agent_loop.agent_loop_trace.issue_codes
            else "pass"
        ),
        "g6_search_ledger_status": record.search_ledger.status,
        "g6_search_ledger_authority_boundary_status": (
            "pass" if not record.search_ledger.authoritative_for else "fail"
        ),
        "g6_design_record_candidate_handoff_status": (
            "pass"
            if bundle["design_record_candidate_handoff"].status == "candidate_only"
            else "fail"
        ),
        "g6_g4_source_design_record_boundary_status": (
            "pass"
            if "layer3_g6_g4_source_resolution_bypass_attempt"
            in bundle["g4_source_boundary"].issue_codes
            else "fail"
        ),
        "g6_g5_bridge_status": record.g5_invocation_plan.status,
        "g6_g5_may_not_use_for_boundary_status": (
            "pass" if conformance.g5_bridge_check.get("status") == "pass" else "fail"
        ),
        "g6_orchestration_choice_audit_status": (record.orchestration_choice_audit.status),
        **authority_statuses,
        "g6_authority_preserving_public_export_status": (
            _g6_authority_preserving_public_export_status(bundle)
        ),
        "g6_orchestration_continuity_status": bundle["orchestration_continuity"].status,
        "g6_replay_manifest_status": bundle["replay_manifest"].status,
        "g6_replay_drift_status": bundle["replay_drift"].status,
        "g6_runtime_import_boundary_status": (
            conformance.runtime_import_boundary_check.get("status", "fail")
        ),
        "g6_public_projection_contract_status": (
            audit_surface.public_projection_contract_verification.get("status", "fail")
        ),
        "g6_outside_envelope_abstention_quality_status": (
            "pass" if conformance.g5_bridge_check.get("status") == "pass" else "fail"
        ),
        "g6_demand_pull_vs_abstention_status": (bundle["demand_pull_vs_abstention_delta"].status),
        "g6_conformance_status": conformance.status,
        "g6_generated_artifacts_registration_status": registration_statuses.get(
            "generated_artifacts",
            "pending_task11",
        ),
        "g6_inventory_surface_status": registration_statuses.get(
            "inventory",
            "pending_task11",
        ),
        "g6_reference_docs_status": registration_statuses.get("docs", "pending_task11"),
        "g6_manifest_runtime_drift_key_count": len(drift_keys),
        "expected_artifact_count": len(EXPECTED_ARTIFACT_PATHS),
        "persisted_g6_artifact_count": sum(
            1 for path in EXPECTED_ARTIFACT_PATHS if _resolve_repo_path(repo_root, path).exists()
        ),
        "issue_codes": [],
    }


def _g6_summary_authority_statuses(bundle: Mapping[str, Any]) -> dict[str, str]:
    record = _sequence(bundle["agent_run_records"])[0]
    agent_loop = bundle["agent_loop_result"]
    run_verification = g6.verify_g6_summary_authority_preservation(record)
    loop_verification = g6.verify_g6_loop_summary_authority_preservation(agent_loop)
    verification_pass = run_verification.status == "pass" and loop_verification.status == "pass"
    projections = (
        record.prompt_tool_ledger_projection,
        agent_loop.prompt_tool_ledger_projection,
    )
    receipt_pass = verification_pass
    completeness_pass = verification_pass
    for projection in projections:
        ledger = projection.prompt_tool_ledger
        receipt_pass = receipt_pass and (
            len(ledger.compression_loss_receipts) == 1
            and ledger.compression_loss_receipts[0].status == "pass"
            and ledger.compression_loss_receipts[0].emitted_summary is not None
            and not ledger.compression_loss_receipts[0].authoritative_for
        )
        completeness_pass = completeness_pass and (
            len(ledger.authority_delta_completeness_receipts) == 1
            and ledger.authority_delta_completeness_receipts[0].status == "pass"
            and ledger.authority_delta_completeness_receipts[0].owner_policy_count
            == ledger.authority_delta_completeness_receipts[0].observed_choice_count
            == ledger.authority_delta_completeness_receipts[0].emitted_delta_count
            == len(ledger.orchestration_authority_deltas)
        )
    return {
        "g6_compression_loss_receipt_status": "pass" if receipt_pass else "fail",
        "g6_authority_delta_completeness_status": ("pass" if completeness_pass else "fail"),
        "g6_summary_authority_preservation_status": ("pass" if verification_pass else "fail"),
    }


def _g6_authority_preserving_public_export_status(
    bundle: Mapping[str, Any],
) -> str:
    public_export_bundle = bundle.get("public_export_bundle")
    artifacts = (
        public_export_bundle.get("artifacts") if isinstance(public_export_bundle, Mapping) else None
    )
    exported = (
        artifacts.get("g6_summary_authority_preservation")
        if isinstance(artifacts, Mapping)
        else None
    )
    compression_result = (
        exported.get("compression_result") if isinstance(exported, Mapping) else None
    )
    return (
        "pass"
        if (
            isinstance(compression_result, Mapping)
            and compression_result.get("status") == "pass"
            and isinstance(compression_result.get("summary"), Mapping)
        )
        else "fail"
    )


def _write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, _json_dumps(_dump(payload)))


def _write_health_metric_delta(path: Path, payload: Mapping[str, Any]) -> None:
    lines = [
        f"schema_version = {_toml_value(payload.get('schema_version', G6_SCHEMA_VERSION))}",
        f"rule_version = {_toml_value(payload.get('rule_version', G6_RULE_VERSION))}",
        f"status = {_toml_value(payload.get('status', 'fail'))}",
        "",
        "[readings]",
    ]
    for key, value in sorted(_mapping(payload.get("readings")).items()):
        lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")


def _write_agent_route_contract_registry(
    path: Path,
    payload: Mapping[str, Any],
) -> None:
    lines = [
        f"schema_version = {_toml_value(payload.get('schema_version', G6_SCHEMA_VERSION))}",
        f"rule_version = {_toml_value(payload.get('rule_version', G6_RULE_VERSION))}",
        f"status = {_toml_value(payload.get('status', 'fail'))}",
        f"route_count = {_toml_value(payload.get('route_count', 0))}",
    ]
    for record in _sequence(payload.get("agent_route_records")):
        if not isinstance(record, Mapping):
            continue
        lines.append("")
        lines.append("[[agent_route_records]]")
        for key in sorted(record):
            lines.append(f"{_toml_key(str(key))} = {_toml_value(record[key])}")
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")


def _readiness_manifest(
    repo_root: Path,
    bundle: Mapping[str, Any],
    *,
    drift_keys: Sequence[str],
    registration_statuses: Mapping[str, str],
) -> dict[str, Any]:
    summary = _summary(repo_root, bundle, drift_keys, registration_statuses)
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "status": "pass",
        "surface_id": g6.G6_SURFACE_ID,
        "summary": summary,
        **{key: summary[key] for key in EXPECTED_MANIFEST_DRIFT_KEYS},
        "issue_codes": [],
    }


def _default_policy_grammar_projection(request_id: str) -> dict[str, Any]:
    return {
        "projection_id": f"layer3-g6-policy-grammar:{request_id}",
        "request_id": request_id,
        "intent_ref": f"policy-grammar-intent://layer3-g6/{request_id}",
        "compiled_case_ref": f"universal-policy-design-case:layer3-g6:{request_id}",
        "compiled_case_status": "compiled",
        "status": "pass",
        "authority_state": "compilation_facets_only",
        "facet_summary": {
            "jurisdiction": "UA",
            "policy_family": "ua_msme_support",
            "instrument": "concessional_credit",
            "subject": "wartime_msmes",
            "time_context": "wartime",
        },
        "concept_spine_refs": {
            "concept_spine_ref": f"cas://concept-spine/layer3-g6/{request_id}",
            "jurisdiction_spine_ref": f"cas://jurisdiction-spine/layer3-g6/{request_id}",
        },
        "issue_codes": (),
        "authoritative_for": g6.G6_POLICY_GRAMMAR_AUTHORITATIVE_FOR,
        "may_not_use_for": (
            "legal_authority",
            "claim_authority",
            "closeout_authority",
        ),
    }


def _dependency_readiness_snapshot(
    *,
    record: g6.Layer3G6AgentRunRecord,
    agent_loop: g6.Layer3G6BoundedAgentLoopResult,
    continuity: g6.Layer3G6OrchestrationContinuity,
    replay_manifest: g6.Layer3G6ReplayManifest,
    replay_drift: g6.Layer3G6ReplayDriftReport,
    tool_result_store: FileSystemCAS,
    tool_result_store_scope: str,
    tool_result_store_ref: str | None,
) -> dict[str, Any]:
    """Derive bounded dependency wiring from the emitted G6 producer records.

    A passing dependency status means that the named producer output is linked
    to its G6 consumer. It does not establish that fixture inputs are grounded,
    that G5 accepted upstream evidence, or that an independent replay occurred.
    """

    projection = record.policy_grammar_projection
    envelope = record.request_envelope
    projection_bound = bool(
        projection.status == "pass"
        and projection.request_id == record.request_id
        and agent_loop.request_id == record.request_id
        and agent_loop.policy_grammar_projection == projection
        and envelope.request_id == record.request_id
        and envelope.raw_request_fingerprint == record.raw_request_fingerprint
        and envelope.raw_request_ref == record.raw_request_ref
        # Independent capture times may differ. Request content, audience,
        # projection and selected case must all describe the same request.
        and agent_loop.request_envelope.model_dump(exclude={"request_received_at"})
        == envelope.model_dump(exclude={"request_received_at"})
        and envelope.policy_grammar_projection_ref == projection.projection_id
        and envelope.compiled_policy_case_ref == projection.compiled_case_ref
        and projection.compiled_case_ref
    )

    tool_summary = record.tool_contract_summary
    agent_loop_summary_matches = agent_loop.tool_contract_summary.model_dump(
        mode="json"
    ) == tool_summary.model_dump(mode="json")
    tool_contracts_ready = bool(
        tool_summary.status == "pass"
        and tool_summary.tool_contract_summary.default_enable_ready
        and not tool_summary.blocker_codes
        and set(tool_summary.observed_tool_names).issubset(set(tool_summary.allowed_tool_names))
        and agent_loop_summary_matches
    )
    tool_result_readback = _g6_tool_execution_artifact_readback(
        agent_loop=agent_loop,
        tool_result_store=tool_result_store,
    )

    g5_plan = record.g5_invocation_plan
    g5_bridge_ready = bool(
        g5_plan.status == "pass"
        and g5_plan.envelope_match_status == "same_class_as_g5_pinned_case"
        and g5_plan.requested_case_id
        and g5_plan.g5_case_id == g5_plan.requested_case_id
        and g5_plan.g5_bundle_ref
        and g5_plan.g5_conversion_record_ref
        and g5_plan.g5_w12d_consumer_gate_ref
        == "repo://architecture/policy_design_case/layer3_g5_w12d_consumer_gate.json"
        and g5_plan.g5_w12d_consumer_gate_status == "pass"
        and not g5_plan.g5_bypass_detected
        and not g5_plan.issue_codes
    )
    if not g5_bridge_ready:
        g5_evidence_status = "not_established"
    elif (
        g5_plan.g5_conversion_outcome == "unchanged_blocker"
        and g5_plan.g5_grounding_disposition == "ungrounded_blocked"
    ):
        g5_evidence_status = "blocked_unchanged_blocker"
    elif (
        g5_plan.g5_conversion_outcome == "typed_blocker -> grounded_limited"
        and g5_plan.g5_grounding_disposition == "grounded_limited"
    ):
        g5_evidence_status = "accepted_grounded_limited"
    elif (
        g5_plan.g5_conversion_outcome == "typed_blocker -> grounded_abstention"
        and g5_plan.g5_grounding_disposition == "grounded_abstention"
    ):
        g5_evidence_status = "accepted_grounded_abstention"
    else:
        g5_evidence_status = "not_established"

    continuity_embedded = bool(
        continuity.status == "pass"
        and continuity.request_id == record.request_id
        and replay_manifest.status == "pass"
        and replay_manifest.request_id == record.request_id
        and replay_drift.status == "pass"
        and replay_manifest.manifest.get("orchestration_continuity") == continuity.record
        and replay_manifest.manifest.get("source_refs", {}).get("g5_invocation_plan_ref")
        == g5_plan.invocation_plan_id
        and replay_manifest.manifest.get("registry_refs", {}).get("tool_contract_summary_ref")
        == tool_summary.summary_id
    )

    dependency_statuses = {
        "policy_grammar_projection": "pass" if projection_bound else "fail",
        "scientist_tool_contracts": "pass" if tool_contracts_ready else "fail",
        "tool_execution_artifact_readback": tool_result_readback["status"],
        "layer3_g5_bridge": "pass" if g5_bridge_ready else "fail",
        "replay_orchestration": "pass" if continuity_embedded else "fail",
    }
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "status": "pass"
        if all(value == "pass" for value in dependency_statuses.values())
        else "fail",
        "readiness_scope": "bounded_g6_producer_consumer_wiring",
        "dependency_statuses": dependency_statuses,
        "dependency_evidence": {
            "policy_grammar_projection": {
                "projection_ref": projection.projection_id,
                "envelope_ref": envelope.policy_grammar_projection_ref,
                "consumer_binding_status": dependency_statuses["policy_grammar_projection"],
                "source_status": "not_established_fixture",
            },
            "scientist_tool_contracts": {
                "summary_ref": tool_summary.summary_id,
                "producer_consumer_match": agent_loop_summary_matches,
                "default_enable_ready": tool_summary.tool_contract_summary.default_enable_ready,
                "consumer_binding_status": dependency_statuses["scientist_tool_contracts"],
            },
            "tool_execution_artifact_readback": {
                "status": tool_result_readback["status"],
                "verified_artifact_count": tool_result_readback["verified_artifact_count"],
                "verified_result_sha256": tool_result_readback["verified_result_sha256"],
                "verified_call_refs": tool_result_readback["verified_call_refs"],
                "verified_output_refs": tool_result_readback["verified_output_refs"],
                "store_scope": tool_result_store_scope,
                "store_ref": tool_result_store_ref,
                "authority_effect": "audit_only",
            },
            "layer3_g5_bridge": {
                "invocation_plan_ref": g5_plan.invocation_plan_id,
                "conversion_record_ref": g5_plan.g5_conversion_record_ref,
                "consumer_gate_ref": g5_plan.g5_w12d_consumer_gate_ref,
                "consumer_gate_status": g5_plan.g5_w12d_consumer_gate_status,
                "conversion_outcome": g5_plan.g5_conversion_outcome,
                "grounding_disposition": g5_plan.g5_grounding_disposition,
                "bridge_status": dependency_statuses["layer3_g5_bridge"],
                "upstream_evidence_status": g5_evidence_status,
            },
            "replay_orchestration": {
                "continuity_ref": continuity.continuity_id,
                "replay_manifest_ref": replay_manifest.manifest_id,
                "continuity_embedded": continuity_embedded,
                "consumer_binding_status": dependency_statuses["replay_orchestration"],
                "replay_drift_status": replay_drift.status,
                "comparison_scope": "same_manifest_self_comparison",
                "independent_replay_status": "not_established",
            },
        },
    }


def _g6_tool_execution_artifact_readback(
    *,
    agent_loop: g6.Layer3G6BoundedAgentLoopResult,
    tool_result_store: FileSystemCAS,
) -> dict[str, Any]:
    """Read back each exact G6 tool call and output artifact from its local CAS."""

    projection = agent_loop.prompt_tool_ledger_projection
    ledger_records = tuple(
        call_record
        for step in projection.prompt_tool_ledger.steps
        for call_record in step.tool_call_refs
    )
    projected_call_refs = tuple(projection.tool_call_refs)
    ledger_call_refs = tuple(call_record.call_ref for call_record in ledger_records)
    trace_tool_names = tuple(
        str(call.get("tool_name", "")) for call in agent_loop.agent_loop_trace.tool_calls_made
    )
    issue_codes: list[str] = []
    if (
        projection.status != "pass"
        or agent_loop.agent_loop_trace.status != "pass"
        or not ledger_records
        or projected_call_refs != ledger_call_refs
        or len(ledger_records) != len(trace_tool_names)
        or tuple(call_record.tool_name for call_record in ledger_records) != trace_tool_names
    ):
        issue_codes.append("layer3_g6_tool_execution_readback_binding_missing")

    verified_result_sha256: list[str] = []
    verified_call_refs: list[str] = []
    verified_output_refs: list[str] = []
    expected_run_id = projection.prompt_tool_ledger.run_id
    for call_record in ledger_records:
        if call_record.status != "pass" or call_record.output_ref is None:
            issue_codes.append("layer3_g6_tool_execution_readback_binding_missing")
            continue
        try:
            call_ref = ArtifactRef.model_validate_json(call_record.call_ref)
            output_ref = ArtifactRef.model_validate_json(call_record.output_ref)
            execution = load_tool_execution_artifact(tool_result_store, call_ref)
            output_payload = load_core_json_artifact(tool_result_store, output_ref)
            output_artifact = ToolExecutionArtifact.model_validate(output_payload)
        except (OSError, RuntimeError, TypeError, ValueError, ValidationError):
            issue_codes.append("layer3_g6_tool_execution_readback_failed")
            continue
        if (
            execution.run_id != expected_run_id
            or execution.tool_name != call_record.tool_name
            or execution.status != "completed"
            or output_artifact != execution
            or execution.result_sha256 is None
        ):
            issue_codes.append("layer3_g6_tool_execution_readback_failed")
            continue
        verified_result_sha256.append(execution.result_sha256)
        verified_call_refs.append(call_record.call_ref)
        verified_output_refs.append(call_record.output_ref)

    return {
        "status": "pass" if not issue_codes else "fail",
        "verified_artifact_count": len(verified_result_sha256),
        "verified_result_sha256": verified_result_sha256,
        "verified_call_refs": verified_call_refs,
        "verified_output_refs": verified_output_refs,
        "issue_codes": list(dict.fromkeys(issue_codes)),
    }


def _request_classification(record: g6.Layer3G6AgentRunRecord) -> dict[str, Any]:
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "request_id": record.request_id,
        "request_class": record.request_class,
        "envelope_match_status": record.envelope_match_status,
        "facet_match_record": record.request_envelope.facet_match_record,
        "authoritative_for": list(g6.G6_AUTHORITATIVE_FOR),
        "may_not_use_for": list(g6.G6_MAY_NOT_USE_FOR),
    }


def _counterexample_refinement_record(record: g6.Layer3G6AgentRunRecord) -> dict[str, Any]:
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "record_id": f"layer3-g6://counterexample-refinement/{record.request_id}",
        "status": "pass",
        "rejected_branch_refs": list(record.search_ledger.rejected_candidate_refs),
        "counterexample_probe_refs": list(
            record.orchestration_choice_audit.counterexample_probe_refs
        ),
        "issue_codes": [],
    }


def _g5_consumer_gate_projection(record: g6.Layer3G6AgentRunRecord) -> dict[str, Any]:
    plan = record.g5_invocation_plan
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "status": plan.g5_w12d_consumer_gate_status,
        "g5_w12d_consumer_gate_ref": plan.g5_w12d_consumer_gate_ref,
        "g5_case_id": plan.g5_case_id,
        "g5_conversion_outcome": plan.g5_conversion_outcome,
        "issue_codes": list(plan.issue_codes),
        "authoritative_for": list(g6.G6_AUTHORITATIVE_FOR),
        "may_not_use_for": list(g6.G6_MAY_NOT_USE_FOR),
    }


def _public_export_projection_refs(
    surface: g6.Layer3G6AgentAuditSurface,
    *,
    public_export_bundle: Mapping[str, object],
) -> dict[str, Any]:
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "surface_id": g6.G6_SURFACE_ID,
        "projection_mode": "projection_only",
        "public_export_hook_status": "authority_preserving_public_export",
        "public_export_bundle_route_registered": True,
        "public_export_bundle": public_export_bundle,
        "PUBLIC": surface.PUBLIC,
        "REVIEWER": surface.REVIEWER,
        "EXPERT": surface.EXPERT,
        "MACHINE": surface.MACHINE,
        "may_not_use_for": list(surface.may_not_use_for),
        "issue_codes": [],
    }


def _health_metric_delta(
    delta: g6.Layer3G6DemandPullVsAbstentionDelta,
) -> dict[str, Any]:
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "status": delta.status,
        "readings": delta.readings,
        "demand_source_refs": list(delta.demand_source_refs),
        "accountable_principal_refs": list(delta.accountable_principal_refs),
    }


def _agent_route_contract_registry(record: g6.Layer3G6AgentRunRecord) -> dict[str, Any]:
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "status": "pass",
        "route_count": 1,
        "agent_route_records": [
            {
                "route_id": "layer3.g6.agent_route.g5_pinned_bridge",
                "request_class": record.request_class,
                "envelope_match_status": record.envelope_match_status,
                "g5_invocation_plan_ref": record.g5_invocation_plan.invocation_plan_id,
                "authoritative_for": list(g6.G6_AUTHORITATIVE_FOR),
                "may_not_use_for": list(g6.G6_MAY_NOT_USE_FOR),
            }
        ],
    }


def _registry_ratchet_delta(
    conformance: g6.Layer3G6ConformanceReport,
) -> dict[str, Any]:
    return {
        "schema_version": G6_SCHEMA_VERSION,
        "rule_version": G6_RULE_VERSION,
        "status": "pass" if conformance.status == "pass" else "fail",
        "admission_maturity": "implemented_but_not_orchestrated",
        "conformance_report_ref": conformance.report_id,
        "negative_count": len(conformance.negative_results),
        "issue_codes": list(conformance.issue_codes),
    }


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, default=str) + "\n"


def _toml_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, Mapping):
        pairs = [f"{_toml_key(str(key))} = {_toml_value(value[key])}" for key in sorted(value)]
        return "{ " + ", ".join(pairs) + " }"
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if value is None:
        return '""'
    return json.dumps(str(value), ensure_ascii=False)


def _toml_key(value: str) -> str:
    return value if value.replace("_", "").replace("-", "").isalnum() else json.dumps(value)


def _dump(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _dump(inner) for key, inner in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_dump(item) for item in value]
    return value


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {"_root": payload}


def _read_text_or_empty(repo_root: Path, path: Path) -> str:
    resolved = _resolve_repo_path(repo_root, path)
    try:
        return resolved.read_text(encoding="utf-8")
    except OSError:
        return ""


def _mapping(value: object) -> Mapping[str, Any]:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        return (value,)
    return tuple(value)


def _deduplicate_issues(issues: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str, str]] = set()
    normalized: list[dict[str, str]] = []
    for issue in issues:
        code = str(issue.get("code", ""))
        path = str(issue.get("path", ""))
        message = str(issue.get("message", ""))
        key = (code, path, message)
        if key in seen:
            continue
        seen.add(key)
        normalized.append({"code": code, "path": path, "message": message})
    return normalized


def _issue(code: str, path: str, message: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message}


def _render_text_report(report: Mapping[str, Any]) -> str:
    summary = report.get("summary", {})
    lines = [f"layer3_g6_readiness_status={report.get('status', '')}"]
    if isinstance(summary, Mapping):
        for key in sorted(summary):
            lines.append(f"{key}={_display_value(summary[key])}")
    issues = report.get("issues", [])
    if isinstance(issues, Sequence) and issues:
        lines.append("issues:")
        for issue in issues:
            if isinstance(issue, Mapping):
                lines.append(
                    f"- {issue.get('code', '')} {issue.get('path', '')}: {issue.get('message', '')}"
                )
    return "\n".join(lines).rstrip() + "\n"


def _display_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _resolve_repo_path(repo_root: Path, path: Path) -> Path:
    return path if path.is_absolute() else repo_root / path


if __name__ == "__main__":
    raise SystemExit(main())
