#!/usr/bin/env python3
"""Validate or regenerate committed Layer 3 GY Phase-2 proof artifacts."""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import contextlib
import hashlib
import json
import re
import sys
import tempfile
import tomllib
from itertools import count
from pathlib import Path
from typing import Any

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint
from tools.quality.validation.layer3_gy_phase2_foundry import (
    _phase2_bytes as _phase2_bytes,
)
from tools.quality.validation.layer3_gy_phase2_foundry import (
    _phase2_constraint_readback,
)
from tools.quality.validation.layer3_gy_phase2_foundry import (
    recompute_foundry_binding_vocabulary as recompute_foundry_binding_vocabulary,
)
from tools.quality.validation.layer3_gy_phase2_foundry import (
    validate_foundry_binding_vocabulary as validate_foundry_binding_vocabulary,
)
from tools.quality.validation.layer3_gy_phase2_projections import (
    _build_agent_projection,
    _build_spine_projection,
    _pinned_design_problem_factory,
)
from tools.quality.validation.layer3_gy_phase2_return_paths import (
    _RETURN_ENGINE as _RETURN_ENGINE,
)
from tools.quality.validation.layer3_gy_phase2_return_paths import (
    _WIRE_DESERIALIZER as _WIRE_DESERIALIZER,
)
from tools.quality.validation.layer3_gy_phase2_return_paths import (
    _phase2_return_caller_basis as _phase2_return_caller_basis,
)
from tools.quality.validation.layer3_gy_phase2_return_paths import (
    _phase2_return_fence_issues as _phase2_return_fence_issues,
)
from tools.quality.validation.layer3_gy_phase2_return_paths import (
    _Phase2ReturnStrangleSnapshot,
    _project_return_strangles,
    _recompute_return_snapshot,
    recompute_playbook_admission_strangle,
)
from tools.quality.validation.layer3_gy_phase2_return_paths import (
    recompute_phase2_return_strangles as recompute_phase2_return_strangles,
)

FAMILY_ID = "policy-design-case-layer3-gy-phase2-artifacts"
HISTORY_FAMILY_ID = "policy-design-case-layer3-gy-phase2-history-artifacts"
HISTORICAL_OUTPUTS_SHA256 = {
    "architecture/policy_design_case/layer3_gy_phase2_playbook_run_proofs.json": "sha256:fe3a082ba981ce27d2dc459219ea0081609085b5e467277bb66a9049ee7297e3",
    "architecture/policy_design_case/layer3_gy_phase2_foundry_consumption_proofs.json": "sha256:4beee967f38b77738b13ed59a86a70d1100d23ea48bc1e6f1e521a54db7929c0",
}
PLAYBOOK_PROOF_PATH = "architecture/policy_design_case/layer3_gy_phase2_playbook_run_proofs_v4.json"
SPINE_PROOF_PATH = "architecture/policy_design_case/layer3_gy_phase2_spine_repair_proofs.json"
FOUNDRY_PROOF_PATH = (
    "architecture/policy_design_case/layer3_gy_phase2_foundry_consumption_proofs_v3.json"
)
AGENT_AUDIT_PATH = "architecture/policy_design_case/layer3_gy_phase2_agent_event_audit.json"
STRANGLE_RECEIPT_PATH = (
    "architecture/policy_design_case/layer3_gy_phase2_lex_bounds_strangle_receipt.json"
)
OUTPUTS = [
    PLAYBOOK_PROOF_PATH,
    SPINE_PROOF_PATH,
    FOUNDRY_PROOF_PATH,
    AGENT_AUDIT_PATH,
    STRANGLE_RECEIPT_PATH,
]


C1_PROOF_SCHEMA = "policyos.policy_design_case.layer3_gy_phase2.playbook_run_proofs.v4"
C3_PROOF_SCHEMA = "policyos.policy_design_case.layer3_gy_phase2.foundry_consumption_proofs.v3"
PROTECTED_OUTPUTS = (SPINE_PROOF_PATH, AGENT_AUDIT_PATH, STRANGLE_RECEIPT_PATH)
PHASE2_SCENARIOS = (
    ("stable", {"verification_required": True}),
    ("synthetic_probe", {"observational_data_ref": "validator-synthetic-probe"}),
    ("deviation", {"force_counterexample": "missing_bounds"}),
)


def declared_outputs() -> list[str]:
    """Return the complete measured family, including protected compare-only members."""

    return list(OUTPUTS)


_LEX_COMPATIBILITY_ALLOWLIST = [
    "tests/unit/scientist/policy_design/test_phase_b_hierarchical_search.py"
]
_LEX_LEGACY_FLAG_PATTERNS = [
    r"^\s*require_explicit_parameter_bounds\s*=\s*False\b",
    r"^\s*allow_legacy_shadow_inferred_bounds\s*=\s*True\b",
]


def _phase2_json_nodes(value: Any, path: str = "") -> dict[str, Any]:
    """Enumerate every JSON node, preserving absence, null, type and emptiness."""
    if isinstance(value, dict):
        result = {path: {"type": "object", "keys": sorted(value)}}
        for key, item in value.items():
            pointer = key.replace("~", "~0").replace("/", "~1")
            result.update(_phase2_json_nodes(item, path + "/" + pointer))
        return result
    if isinstance(value, list):
        result = {path: {"type": "array", "length": len(value)}}
        for index, item in enumerate(value):
            result.update(_phase2_json_nodes(item, path + "/" + str(index)))
        return result
    return {path: {"type": type(value).__name__, "value": value}}


def _phase2_payload_delta(actual: Any, expected: Any) -> list[str]:
    left, right = _phase2_json_nodes(actual), _phase2_json_nodes(expected)
    absent = object()
    return sorted(
        path
        for path in left.keys() | right.keys()
        if left.get(path, absent) != right.get(path, absent)
    )


def validate(repo_root: Path, *, write: bool = False) -> dict[str, Any]:
    """Recompute all current slots; failed conjuncts stay red even in write mode."""
    src_path = repo_root / "src"
    if str(src_path) not in sys.path:
        sys.path.insert(0, str(src_path))
    issues: list[dict[str, Any]] = []
    _validate_generated_artifacts_registration(repo_root, issues)
    expected = build_live_proof_payloads(repo_root)
    if len(OUTPUTS) != len(set(OUTPUTS)) or set(expected) != set(OUTPUTS):
        issues.append(
            {
                "code": "phase2_complete_output_population_mismatch",
                "expected": sorted(OUTPUTS),
                "actual": sorted(expected),
            }
        )
    task_status = {}
    for task, path, schema in (
        ("GY-C1", PLAYBOOK_PROOF_PATH, C1_PROOF_SCHEMA),
        ("GY-C3", FOUNDRY_PROOF_PATH, C3_PROOF_SCHEMA),
    ):
        payload = expected.get(path)
        if not isinstance(payload, dict):
            issues.append({"code": "phase2_task_proof_unavailable", "path": path})
            task_status[task] = "fail"
            continue
        measurement = payload.get("measurement")
        if (
            payload.get("schema_version") != schema
            or not isinstance(measurement, dict)
            or measurement.get("status") not in {"pass", "fail"}
            or not isinstance(measurement.get("issues"), list)
        ):
            issues.append({"code": "phase2_task_measurement_invalid", "path": path})
            task_status[task] = "fail"
            continue
        task_issues = measurement["issues"]
        if any(not isinstance(item, dict) or not item.get("code") for item in task_issues):
            issues.append({"code": "phase2_task_finding_identity_invalid", "path": path})
        else:
            issues.extend(dict(item, task_id=task, artifact_path=path) for item in task_issues)
        task_status[task] = (
            "pass"
            if measurement["status"] == "pass" and not task_issues and payload.get("proofs")
            else "fail"
        )
        if task_status[task] == "fail" and not task_issues:
            issues.append({"code": "phase2_task_decisive_property_unmet", "path": path})
    playbook = expected.get(PLAYBOOK_PROOF_PATH)
    collection = playbook.get("family_collection") if isinstance(playbook, dict) else None
    if not isinstance(collection, dict):
        issues.append({"code": "phase2_family_collection_unavailable"})
    else:
        expected_scenarios = [name for name, _ in PHASE2_SCENARIOS]
        actual_scenarios = [row["scenario"] for row in collection["scenario_attempts"]]
        if (
            actual_scenarios != expected_scenarios
            or len(actual_scenarios) != len(set(actual_scenarios))
            or collection["expected_outputs"] != OUTPUTS
        ):
            issues.append({"code": "phase2_complete_attempt_population_mismatch"})
        issues.extend(collection["component_errors"])
        for row in collection["scenario_attempts"]:
            if row["status"] == "crashed":
                issues.append(row["error"])
            elif row["status"] != "returned":
                issues.append({"code": "phase2_attempt_not_measured", "scenario": row["scenario"]})
    lex = expected.get(STRANGLE_RECEIPT_PATH)
    if isinstance(lex, dict):
        _validate_lex_bounds_strangle_receipt(lex, issues)
    _validate_lex_runtime_injection_fence(repo_root, issues)
    written = []
    for relative_path in OUTPUTS:
        expected_payload = expected.get(relative_path)
        if not isinstance(expected_payload, dict):
            issues.append({"code": "phase2_output_projection_unavailable", "path": relative_path})
            continue
        path = repo_root / relative_path
        if write and relative_path not in PROTECTED_OUTPUTS:
            # A successor may record an honest failed measurement. This does
            # not turn the command green or mutate its historical predecessor.
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(expected_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            written.append(relative_path)
        else:
            committed = _read_json(path, issues)
            delta = _phase2_payload_delta(committed, expected_payload)
            if delta:
                issues.append(
                    {
                        "code": "phase2_protected_owner_drift"
                        if relative_path in PROTECTED_OUTPUTS
                        else "phase2_artifact_drift",
                        "path": relative_path,
                        "changed_json_node_identities": delta,
                    }
                )
    # Duplicated delivery of one captured failure is one finding identity. Never
    # deduplicate by total/code alone: path/scenario/error details stay bound.
    identities = {json.dumps(issue, sort_keys=True): issue for issue in issues}
    return {
        "status": "pass" if not identities else "fail",
        "family_id": FAMILY_ID,
        "checked_artifacts": list(OUTPUTS),
        "task_measurements": task_status,
        "write": write,
        "written_artifacts": written,
        "issues": [identities[key] for key in sorted(identities)],
    }


def _phase2_error(code: str, path: str, exc: Exception) -> dict[str, Any]:
    """Keep an actual failed attempt separate from an empty observation."""
    import traceback

    traceback.print_exception(exc, file=sys.stderr)
    return {"code": code, "path": path, "error_type": type(exc).__name__, "message": str(exc)}


def _attempt_phase2_scenario(loop: Any, name: str, problem: Any) -> dict[str, Any]:
    from polisyos.runtime.quality.workspace.loop import WorkspaceIntentRunResult

    request = problem.model_dump(mode="json")
    try:
        result = loop.run_intent(problem)
        # Validate a mapping, since model_validate(existing_model) does not
        # revalidate a mutated nested container. Keep the original capability:
        # serialized conformance deliberately excludes its checked execution.
        WorkspaceIntentRunResult.model_validate(result.model_dump(mode="json"))
        error = None
    except Exception as exc:
        result = None
        error = _phase2_error("phase2_scenario_crashed", name, exc)
    return {"scenario": name, "request": request, "result": result, "error": error}


def _phase2_attempt_summary(attempt: dict[str, Any]) -> dict[str, Any]:
    result = attempt["result"]
    return {
        "scenario": attempt["scenario"],
        "request": attempt["request"],
        "status": "crashed" if result is None else "returned",
        "error": attempt["error"],
        "terminal": result.terminal_state.kind.value if result is not None else None,
        "method_selection": (
            result.phase2_method_selection.model_dump(mode="json")
            if result is not None and result.phase2_method_selection is not None
            else None
        ),
        "admission_attempts": [
            {
                "step_id": item.candidate.step_id,
                "passed": item.conformance.passed,
                "smoke_attempted": item.smoke_attempted,
                "admitted": item.step is not None,
            }
            for item in result.adapter_admissions
        ]
        if result is not None
        else None,
    }


def build_foundry_consumption_proof(
    *,
    attempts: dict[str, Any],
    loop: Any,
    store: Any,
    repo_root: Path,
    return_snapshot: _Phase2ReturnStrangleSnapshot | None = None,
) -> dict[str, Any]:
    """Measure every actual scenario without laundering missing Foundry outputs."""
    if set(attempts) != {name for name, _ in PHASE2_SCENARIOS}:
        raise ValueError("phase2_scenario_population_mismatch")
    issues: list[dict[str, Any]] = []
    proofs = []
    for name, _ in PHASE2_SCENARIOS:
        attempt = attempts[name]
        result = attempt["result"]
        if result is None:
            issues.append(attempt["error"])
            proofs.append({"scenario": name, "result": None, "error": attempt["error"]})
            continue
        record, boundary = result.method_output_consumption_record, result.authority_boundary
        facts = {
            "operation_invocations_present": bool(result.operation_invocations),
            "consumption_record_present": record is not None,
            "consumption_receipt_present": result.method_output_consumption_ref is not None,
            "measurement_rooted": result.foundry_input_provenance == "measurement_rooted",
            "authority_is_measurement": boundary is not None
            and boundary.evidence_kind == "measurement",
            "measurement_roots_present": record is not None and bool(record.measurement_root_refs),
        }
        if name == "stable":
            issues.extend(
                {"code": "c3_" + key + "_unmet", "scenario": name}
                for key, passed in facts.items()
                if not passed
            )
        if name == "synthetic_probe" and (
            record is not None
            or boundary is not None
            or result.terminal_state.kind.value != "search_ceiling_repair_required"
            or not result.search_blockers
        ):
            issues.append({"code": "c3_unbound_synthetic_input_not_refused", "scenario": name})
        if (
            name == "deviation"
            and result.terminal_state.kind.value != "search_ceiling_repair_required"
        ):
            issues.append({"code": "c3_counterexample_terminal_unmet", "scenario": name})
        custody = None
        try:
            custody = _phase2_constraint_readback(
                result=result,
                loop=loop,
                store=store,
                expected_request=attempt["request"],
            )
        except Exception as exc:
            issues.append(_phase2_error("c3_constraint_consumption_readback_failed", name, exc))
        proofs.append(
            {
                "scenario": name,
                "request": attempt["request"],
                "terminal": result.terminal_state.kind.value,
                "decisive_properties": facts,
                "open_production_findings": list(result.open_production_findings),
                "constraint_and_consumption_readback": custody,
                "synthetic_legacy_predicates": {
                    "disposition": "superseded_unsafe_unbound_reference_admission",
                    "synthetic_provenance_observed": result.foundry_input_provenance
                    == "synthetic_probe",
                    "simulation_authority_observed": boundary is not None
                    and boundary.evidence_kind == "simulation",
                    "verifier_execution_not_inferred_from_unrelated_early_refusal": True,
                }
                if name == "synthetic_probe"
                else None,
            }
        )
    return {
        "schema_version": C3_PROOF_SCHEMA,
        "proof_source": "actual_loop_constraint_owner_and_consumption_cas_readback",
        "proofs": proofs,
        "measurement": {"status": "fail" if issues else "pass", "issues": issues},
        "return_strangles": _project_return_strangles(repo_root, "GY-C3", return_snapshot),
    }


def build_live_proof_payloads(repo_root: Path) -> dict[str, dict[str, Any] | None]:
    """Attempt the full fixed family, retaining typed failures without false zeros."""
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.runtime.quality.workspace.loop import WorkspaceLoop
    from polisyos.runtime.quality.workspace.workflow_playbook_projection import (
        build_workflow_playbook_registry,
        select_playbook_for_intent,
    )

    design_problem = _pinned_design_problem_factory(repo_root)

    root = repo_root / "_build" / "layer3_gy_phase2"
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="proof-", dir=root) as temporary:
        store = FileSystemCAS(Path(temporary) / "cas")
        # The run identifier is a real adapter input. Each isolated proof
        # store replays the same sequence without sharing a lease or erasing
        # that input from conformance. Production uses fresh Core identifiers.
        runs = count(1)
        loop = WorkspaceLoop(
            artifact_store=store,
            phase2_run_id_factory=lambda: f"run-phase2-proof-{next(runs)}",
        )
        attempts = {
            name: _attempt_phase2_scenario(loop, name, design_problem(**kwargs))
            for name, kwargs in PHASE2_SCENARIOS
        }
        component_errors: list[dict[str, Any]] = []

        def collect(path: str, build: Any) -> dict[str, Any] | None:
            try:
                payload = build()
                if not isinstance(payload, dict):
                    raise TypeError("phase2_component_did_not_return_payload")
                return payload
            except Exception as exc:
                component_errors.append(_phase2_error("phase2_component_crashed", path, exc))
                return None

        stable, deviation = attempts["stable"]["result"], attempts["deviation"]["result"]

        # One complete source census for this family invocation. A census
        # failure remains an ordinary collected component failure; the second
        # task neither retries an expensive failed census nor trusts a supplied
        # dictionary. Every projection still rechecks all source bytes/paths.
        return_snapshot: _Phase2ReturnStrangleSnapshot | None = None
        return_snapshot_error: Exception | None = None

        def current_return_snapshot() -> _Phase2ReturnStrangleSnapshot:
            nonlocal return_snapshot, return_snapshot_error
            if return_snapshot_error is not None:
                raise return_snapshot_error
            if return_snapshot is None:
                try:
                    return_snapshot = _recompute_return_snapshot(repo_root)
                except Exception as exc:
                    return_snapshot_error = exc
                    raise
            return return_snapshot

        def build_c1() -> dict[str, Any]:
            selected = select_playbook_for_intent(
                {
                    "policy_question": "Can Ukraine offer MSME credit guarantees?",
                    "workflow_id": "scientist_discovery",
                }
            )
            registry = build_workflow_playbook_registry()
            return build_playbook_admission_proof(
                repo_root,
                stable=stable,
                deviation=deviation,
                selected=selected,
                registry=registry,
                store=store,
                return_snapshot=current_return_snapshot(),
            )

        playbook = collect(PLAYBOOK_PROOF_PATH, build_c1)
        spine = collect(SPINE_PROOF_PATH, lambda: _build_spine_projection(stable))
        foundry = collect(
            FOUNDRY_PROOF_PATH,
            lambda: build_foundry_consumption_proof(
                attempts=attempts,
                loop=loop,
                store=store,
                repo_root=repo_root,
                return_snapshot=current_return_snapshot(),
            ),
        )
        agent = collect(AGENT_AUDIT_PATH, lambda: _build_agent_projection(store))
        strangle = collect(
            STRANGLE_RECEIPT_PATH, lambda: _build_lex_bounds_strangle_receipt(repo_root)
        )
        c1_issues = [row for row in component_errors if row["path"] == PLAYBOOK_PROOF_PATH]
        for scenario in ("stable", "deviation"):
            if attempts[scenario]["error"] is not None:
                c1_issues.append(attempts[scenario]["error"])
        if (
            deviation is None
            or deviation.terminal_state.kind.value != "search_ceiling_repair_required"
            or deviation.phase2_playbook_trace is None
            or deviation.phase2_playbook_trace.deviation_operation is None
            or deviation.phase2_playbook_trace.deviation_operation.value != "REFINE"
        ):
            c1_issues.append(
                {"code": "c1_counterexample_deviation_missing", "path": PLAYBOOK_PROOF_PATH}
            )
        if playbook is None:
            playbook = {"schema_version": C1_PROOF_SCHEMA, "proofs": None}
        playbook["measurement"] = {
            "status": "fail" if c1_issues else "pass",
            "issues": c1_issues,
            "trajectory_rule": "an actual persisted admission attempt or typed refusal; selection alone does not run",
        }
        if foundry is None:
            foundry = {
                "schema_version": C3_PROOF_SCHEMA,
                "proofs": None,
                "measurement": {
                    "status": "fail",
                    "issues": [
                        row for row in component_errors if row["path"] == FOUNDRY_PROOF_PATH
                    ],
                },
            }
        # All expected slots remain represented. Closed owners are compare-only;
        # an unavailable projection is None plus a named error, never a new proof.
        playbook["family_collection"] = {
            "schema_version": "policyos.gy.phase2.FamilyCollection.v1",
            "scenario_attempts": [
                _phase2_attempt_summary(attempts[name]) for name, _ in PHASE2_SCENARIOS
            ],
            "component_errors": component_errors,
            "expected_outputs": list(OUTPUTS),
        }
        return {
            PLAYBOOK_PROOF_PATH: playbook,
            SPINE_PROOF_PATH: spine,
            FOUNDRY_PROOF_PATH: foundry,
            AGENT_AUDIT_PATH: agent,
            STRANGLE_RECEIPT_PATH: strangle,
        }


def build_playbook_admission_proof(
    repo_root: Path,
    *,
    stable: Any,
    deviation: Any,
    selected: Any,
    registry: Any,
    store: Any,
    return_snapshot: _Phase2ReturnStrangleSnapshot | None = None,
) -> dict[str, Any]:
    """Bind proof to the persisted admissions actually consulted by the loop.

    This callable permits focused C1 verification. The full family producer
    retains independent task results and reports every unavailable conjunct.
    """
    from polisyos.core.canon import to_canonical_bytes
    from polisyos.runtime.quality.workspace.scientist_node_adapters import (
        _CANON,
        _read_binding,
    )

    candidates = {
        step.step_id: step for playbook in registry.playbooks.values() for step in playbook.steps
    }
    if len(candidates) != sum(len(item.steps) for item in registry.playbooks.values()):
        raise AssertionError("c1_duplicate_candidate_identity")
    if any(step.admission_state != "candidate_unverified" for step in candidates.values()):
        raise AssertionError("c1_registry_step_already_admitted")
    if stable is None or not stable.adapter_admissions:
        raise AssertionError("c1_default_trajectory_not_attempted")
    witnesses = []
    raw_witnesses = []
    admitted_invocations = []
    admitted_events = []
    admitted_envelopes = []
    for admission in stable.adapter_admissions:
        candidate = admission.candidate
        if candidates.get(candidate.step_id) != candidate:
            raise AssertionError("c1_admission_candidate_binding_mismatch")
        report = admission.conformance
        if admission.conformance_ref is None or admission.conformance_ref != report.conformance_ref:
            raise AssertionError("c1_conformance_receipt_missing")
        receipt_binding, raw, manifest = _read_binding(
            store,
            admission.conformance_ref,
            "conformance",
        )
        if raw != to_canonical_bytes(report.model_dump(mode="json"), _CANON):
            raise AssertionError("c1_conformance_receipt_payload_mismatch")
        if (
            manifest.producer is None
            or str(manifest.producer.component) != candidate.node_id
            or manifest.producer.version != report.rule_version
            or report.node_spec_hash != candidate.node_spec_hash
            or report.contract_hash != candidate.adapter_contract_hash
            or admission.smoke_attempted != report.smoke_attempted
        ):
            raise AssertionError("c1_conformance_provenance_binding_mismatch")
        bindings = [
            *report.input_bindings,
            *report.source_output_bindings,
            *report.output_bindings,
            *([report.applicability_binding] if report.applicability_binding else []),
        ]
        semantic_bindings = {}
        for binding in bindings:
            actual, _, bound_manifest = _read_binding(store, binding.artifact_ref, binding.path)
            if actual != binding:
                raise AssertionError(f"c1_admission_byte_binding_mismatch:{binding.path}")
            semantic_manifest = bound_manifest.model_dump(mode="json", by_alias=True)
            del semantic_manifest["created_at"]
            semantic_bindings[(binding.path, str(binding.artifact_ref.artifact_id))] = {
                **binding.model_dump(mode="json", exclude={"manifest_hash"}),
                "manifest_semantic_digest": "sha256:"
                + hashlib.sha256(
                    to_canonical_bytes(semantic_manifest, _CANON),
                ).hexdigest(),
            }
        execution = report.execution
        if admission.step is not None:
            if not report.passed or not report.smoke_attempted or execution is None:
                raise AssertionError("c1_unverified_operation_admitted")
            if set(candidate.produced_ports) != {item.path for item in report.output_bindings}:
                raise AssertionError("c1_admitted_output_population_mismatch")
            admitted_invocations.append(execution.invocation)
            admitted_events.append(execution.ledger_event)
            admitted_envelopes.extend(execution.artifact_envelopes)
        elif admission.blocker is None or report.passed:
            raise AssertionError("c1_refusal_not_typed")
        raw_witness = {
            "candidate": candidate.model_dump(mode="json"),
            "admission_state": "admitted" if admission.step is not None else "blocked",
            "conformance": report.model_dump(mode="json"),
            "conformance_ref": admission.conformance_ref.model_dump(mode="json"),
            "receipt_byte_binding": receipt_binding.model_dump(mode="json"),
            "smoke_attempted": admission.smoke_attempted,
            "operation_invocation_id": (
                execution.invocation.invocation_id if admission.step is not None else None
            ),
            "blocker": admission.blocker.model_dump(mode="json") if admission.blocker else None,
        }
        raw_witnesses.append(raw_witness)
        semantic_report = report.model_dump(mode="json")
        for field in ("input_bindings", "source_output_bindings", "output_bindings"):
            semantic_report[field] = [
                semantic_bindings[(item.path, str(item.artifact_ref.artifact_id))]
                for item in getattr(report, field)
            ]
        if report.applicability_binding is not None:
            binding = report.applicability_binding
            semantic_report["applicability_binding"] = semantic_bindings[
                (binding.path, str(binding.artifact_ref.artifact_id))
            ]
        semantic_digest = (
            "sha256:"
            + hashlib.sha256(
                to_canonical_bytes(semantic_report, _CANON),
            ).hexdigest()
        )
        # These raw receipt identities transitively contain input-manifest
        # created_at through their full manifest hashes. Rebind them to the
        # recomputed semantic receipt; retain the originals in command output.
        receipt_manifest = manifest.model_dump(mode="json", by_alias=True)
        del receipt_manifest["created_at"]
        receipt_manifest["artifact_id"] = semantic_digest
        receipt_manifest["integrity"]["sha256"] = semantic_digest.removeprefix("sha256:")
        witnesses.append(
            {
                key: value
                for key, value in raw_witness.items()
                if key not in {"conformance", "conformance_ref", "receipt_byte_binding"}
            }
            | {
                "conformance": semantic_report,
                "conformance_semantic_digest": semantic_digest,
                "conformance_manifest_semantic_digest": "sha256:"
                + hashlib.sha256(
                    to_canonical_bytes(receipt_manifest, _CANON),
                ).hexdigest(),
            }
        )
    if (
        stable.operation_invocations != admitted_invocations
        or stable.search_ledger_events != admitted_events
        or stable.artifact_envelopes != admitted_envelopes
    ):
        raise AssertionError("c1_loop_did_not_reuse_exact_admitted_execution")
    strangle = recompute_playbook_admission_strangle(repo_root)
    if strangle["unexpected_callers"]:
        raise AssertionError(f"c1_shape_only_admission_bypass:{strangle['unexpected_callers']}")
    print(
        json.dumps(
            {
                "proof_id": "c1-admission-cas-readback",
                "raw_run_admissions": raw_witnesses,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )
    return {
        "schema_version": C1_PROOF_SCHEMA,
        "projection_policy": {
            "excluded_run_emission_field": "ArtifactManifest.created_at",
            "recomputed_dependent_identities": [
                "binding.manifest_hash",
                "conformance_ref",
                "receipt_byte_binding",
            ],
            "raw_custody_evidence": "complete_deciding_command_output",
            "semantic_digests_are_cas_addresses": False,
        },
        "proofs": [
            {
                "proof_id": "phase2-playbook-runtime-chain",
                "proof_source": "loop_admission_conformance_cas_readback_recompute",
                "playbook_ids": sorted(registry.playbooks),
                "playbook_step_source": "canonical_workflow_specs_via_node_registry",
                "candidate_step_ids": sorted(candidates),
                "candidate_steps": [
                    candidates[key].model_dump(mode="json") for key in sorted(candidates)
                ],
                "adapter_admissions": witnesses,
                "selected_playbook_id": selected.playbook_id,
                "legacy_workflow_id_disposition": selected.legacy_workflow_id_disposition,
                "stable_terminal": stable.terminal_state.kind.value,
                "executed_legacy_aliases": [
                    item.internal_trace["legacy_alias"] for item in admitted_invocations
                ],
                "out_of_scope_steps": stable.phase2_playbook_trace.out_of_scope_steps,
                "operation_invocation_ids": [item.invocation_id for item in admitted_invocations],
                "search_ledger_event_ids": [item.event_id for item in admitted_events],
                "candidate_artifact_refs": [
                    item.ref.model_dump(mode="json") for item in admitted_envelopes
                ],
                "authority_path_disposition": "loop_only",
                "deviation_terminal": deviation.terminal_state.kind.value
                if deviation is not None
                else None,
                "deviation_operation": (
                    deviation.phase2_playbook_trace.deviation_operation.value
                    if deviation is not None
                    and deviation.phase2_playbook_trace is not None
                    and deviation.phase2_playbook_trace.deviation_operation
                    else None
                ),
            }
        ],
        "strangle_receipt": strangle,
        "return_strangles": _project_return_strangles(repo_root, "GY-C1", return_snapshot),
    }


def _build_lex_bounds_strangle_receipt(repo_root: Path) -> dict[str, Any]:
    src_false_assignments = _find_flag_assignments(
        repo_root=repo_root,
        root=repo_root / "src",
        patterns=_LEX_LEGACY_FLAG_PATTERNS,
    )
    compatibility_test_assignments = _find_flag_assignments(
        repo_root=repo_root,
        root=repo_root / "tests",
        patterns=_LEX_LEGACY_FLAG_PATTERNS,
    )
    unexpected_compatibility_assignments = [
        item
        for item in compatibility_test_assignments
        if item.split(":", maxsplit=1)[0] not in _LEX_COMPATIBILITY_ALLOWLIST
    ]
    return {
        "schema_version": "policyos.policy_design_case.layer3_gy_phase2.strangle_receipt.v1",
        "strangle_receipt": {
            "receipt_id": "layer3-gy-phase2-lex-bounds-strangle",
            "pattern_id": "P28",
            "predecessor_ref": "scientist.policy_design.search._derive_bounds",
            "replacement_ref": "scientist.policy_design.search.derive_phase2_parameter_bounds",
            "replaced_behavior": "optional_bounds_none_to_inferred_legacy_shadow_bounds",
            "default_flipped": True,
            "src_false_assignments": src_false_assignments,
            "compatibility_allowlist": list(_LEX_COMPATIBILITY_ALLOWLIST),
            "compatibility_test_assignments": compatibility_test_assignments,
            "unexpected_compatibility_assignments": unexpected_compatibility_assignments,
            "fence_status": "fenced_compatibility_only",
            "runtime_state_param_fence_status": "rejects_legacy_flags_before_adapter",
            "runtime_injection_path_ref": (
                "polisyos.scientist.nodes.builtins.planning."
                "run_hierarchical_policy_search.RunHierarchicalPolicySearchNode"
            ),
            "runtime_state_param_disallowed_flags": [
                "require_explicit_parameter_bounds=False",
                "allow_legacy_shadow_inferred_bounds=True",
            ],
            "runtime_guard_tests": [
                "tests/unit/scientist/nodes/builtins/planning/"
                "test_run_hierarchical_policy_search.py::"
                "test_run_hierarchical_policy_search_rejects_runtime_legacy_inferred_bounds_config"
            ],
            "deletion_status": "pending_compatibility_tests_only",
            "deletion_condition": (
                "Remove compatibility tests and the legacy inferred-bounds branch after "
                "downstream callers have migrated to explicit bounds."
            ),
            "guard_tests": [
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::"
                "test_layer3_gy_legacy_inferred_bounds_are_fenced_out_of_src",
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::"
                "test_layer3_gy_lex_bounds_strangle_receipt_is_committed_and_fenced",
            ],
        },
    }


def _find_flag_assignments(
    *,
    repo_root: Path,
    root: Path,
    patterns: list[str],
) -> list[str]:
    findings: list[str] = []
    if not root.exists():
        return findings
    compiled = [re.compile(pattern) for pattern in patterns]
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for line_number, line in enumerate(source.splitlines(), start=1):
            if any(pattern.search(line) for pattern in compiled):
                findings.append(f"{path.relative_to(repo_root)}:{line_number}")
    return findings


def _validate_lex_bounds_strangle_receipt(
    payload: dict[str, Any],
    issues: list[dict[str, str]],
) -> None:
    receipt = payload.get("strangle_receipt")
    if not isinstance(receipt, dict):
        issues.append({"code": "phase2_lex_strangle_receipt_missing"})
        return
    for source_ref in receipt.get("src_false_assignments") or []:
        issues.append(
            {
                "code": "phase2_lex_legacy_bounds_flag_in_src",
                "path": str(source_ref),
            }
        )
    for test_ref in receipt.get("unexpected_compatibility_assignments") or []:
        issues.append(
            {
                "code": "phase2_lex_unallowlisted_compatibility_flag",
                "path": str(test_ref),
            }
        )


def _validate_lex_runtime_injection_fence(
    repo_root: Path,
    issues: list[dict[str, str]],
) -> None:
    source_path = (
        repo_root
        / "src/polisyos/scientist/nodes/builtins/planning/run_hierarchical_policy_search.py"
    )
    source = source_path.read_text(encoding="utf-8")
    required_snippets = [
        "_runtime_search_config_from_state",
        "legacy inferred bounds",
        "require_explicit_parameter_bounds",
        "allow_legacy_shadow_inferred_bounds",
    ]
    for snippet in required_snippets:
        if snippet not in source:
            issues.append(
                {
                    "code": "phase2_lex_runtime_injection_fence_missing",
                    "path": str(source_path.relative_to(repo_root)),
                    "snippet": snippet,
                }
            )


def _validate_generated_artifacts_registration(
    repo_root: Path,
    issues: list[dict[str, str]],
) -> None:
    registry_path = repo_root / "architecture/generated_artifacts.toml"
    try:
        generated = tomllib.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        issues.append({"code": "phase2_generated_registry_unreadable", "error": str(exc)})
        generated = {}
    families = generated.get("family", [])
    if not isinstance(families, list) or any(not isinstance(item, dict) for item in families):
        issues.append({"code": "phase2_generated_registry_families_invalid"})
        families = []
    expected_families = (
        (FAMILY_ID, tuple(OUTPUTS), "generated_committed"),
        (HISTORY_FAMILY_ID, tuple(HISTORICAL_OUTPUTS_SHA256), "source_committed"),
    )
    owner_path = "tools/quality/validation/check_layer3_gy_phase2_artifacts.py"
    for family_id, expected_outputs, lifecycle in expected_families:
        matches = [item for item in families if item.get("id") == family_id]
        if not matches:
            code = (
                "phase2_generated_artifacts_family_missing"
                if family_id == FAMILY_ID
                else "phase2_history_family_missing"
            )
            issues.append({"code": code, "family": family_id})
        if len(matches) > 1:
            issues.append({"code": "phase2_family_id_duplicate", "family": family_id})
        for family in matches:
            raw_outputs = family.get("outputs")
            if not isinstance(raw_outputs, list) or any(
                not isinstance(path, str) for path in raw_outputs
            ):
                issues.append({"code": "phase2_family_outputs_invalid", "family": family_id})
                outputs = []
            else:
                outputs = raw_outputs
            for path in sorted(set(outputs)):
                if outputs.count(path) != 1:
                    issues.append(
                        {"code": "phase2_output_duplicate", "family": family_id, "path": path}
                    )
                if path not in expected_outputs:
                    issues.append(
                        {
                            "code": "phase2_output_outside_owned_epoch",
                            "family": family_id,
                            "path": path,
                        }
                    )
            for path in expected_outputs:
                if path not in outputs:
                    issues.append(
                        {"code": "phase2_output_not_registered", "family": family_id, "path": path}
                    )
            if family.get("lifecycle") != lifecycle:
                issues.append({"code": "phase2_family_lifecycle_invalid", "family": family_id})
            if family.get("stale_output_behavior") != "fail":
                issues.append({"code": "phase2_stale_output_not_fail_closed", "family": family_id})
            if family.get("workflow") != owner_path:
                issues.append({"code": "phase2_workflow_not_registered", "family": family_id})
            if family_id == HISTORY_FAMILY_ID and (
                family.get("source_integrity_sha256") != HISTORICAL_OUTPUTS_SHA256
            ):
                issues.append({"code": "phase2_history_integrity_declaration_invalid"})
        # Reconcile ownership against the complete registry, not only the two
        # matched blocks: a second family cannot silently claim these epochs.
        for path in expected_outputs:
            for family in families:
                outputs = family.get("outputs")
                if family.get("id") != family_id and isinstance(outputs, list) and path in outputs:
                    issues.append(
                        {
                            "code": "phase2_output_owner_conflict",
                            "path": path,
                            "family": str(family.get("id")),
                            "expected_family": family_id,
                        }
                    )
    # Historical custody is independently checked even if registration is
    # missing or malformed. The current --write path never reissues these bytes.
    for relative_path, expected_hash in HISTORICAL_OUTPUTS_SHA256.items():
        try:
            raw = (repo_root / relative_path).read_bytes()
        except FileNotFoundError:
            issues.append({"code": "phase2_history_artifact_missing", "path": relative_path})
            continue
        except OSError as exc:
            issues.append(
                {
                    "code": "phase2_history_artifact_unreadable",
                    "path": relative_path,
                    "error": str(exc),
                }
            )
            continue
        actual_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
        if actual_hash != expected_hash:
            issues.append(
                {
                    "code": "phase2_history_artifact_changed",
                    "path": relative_path,
                    "expected_hash": expected_hash,
                    "actual_hash": actual_hash,
                }
            )


def _read_json(path: Path, issues: list[dict[str, str]]) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        issues.append({"code": "phase2_artifact_missing", "path": str(path)})
        return {}
    except json.JSONDecodeError as exc:
        issues.append(
            {"code": "phase2_artifact_invalid_json", "path": str(path), "error": str(exc)}
        )
        return {}
    if not isinstance(payload, dict):
        issues.append({"code": "phase2_artifact_not_object", "path": str(path)})
        return {}
    return payload


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output-format", choices=("json", "text"), default="text")
    parser.add_argument("--check", action="store_true", help="Validate committed artifacts.")
    parser.add_argument("--write", action="store_true", help="Regenerate committed artifacts.")
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--check",
            "--write",
        ),
    )
    if args.check and args.write:
        parser.error("--check and --write are mutually exclusive")
    with contextlib.redirect_stdout(sys.stderr):
        report = validate(args.repo_root.resolve(), write=args.write)
    if args.output_format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    elif report["status"] == "pass":
        action = "write" if args.write else "check"
        print(f"PASS layer3_gy_phase2_artifacts ({action})")
    else:
        print("FAIL layer3_gy_phase2_artifacts")
        for issue in report["issues"]:
            print(f"- {issue}")
    return 0 if report["status"] == "pass" else 1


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
