#!/usr/bin/env python3
"""Validate committed Layer 3 GY recursion/composition artifacts."""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
import tomllib
from itertools import product
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint
from tools.quality.validation._composition_certificate_payload import (
    COMPOSITION_CERTIFICATE_ARTIFACT_SCHEMA,
    _emergent_grounding_verification_record,
    _gyg_p14_evidence_lines,
    _normalise_payload_for_artifact,
    _p14_verification_record,
    _subdesign_verification_records,
    _synthetic_composition_subdesigns,
    _synthetic_empty_meet_subdesigns,
    _unique_records_by_id,
    _validate_certificate_payload,
)

if TYPE_CHECKING:
    from polisyos.runtime.quality.design_axes.coupling_composition import CouplingGraph

FAMILY_ID = "policy-design-case-layer3-gy-composition-artifacts"
CERTIFICATES_PATH = "architecture/policy_design_case/layer3_gy_composition_certificates.json"
BOUNDARY_EVIDENCE_PATH = (
    "architecture/policy_design_case/layer3_gy_composition_boundary_evidence.json"
)


def _run_source_flip(
    repo_root: Path,
    *,
    mutation_id: str,
    source_relative: str,
    old_source: str,
    new_source: str,
    command: tuple[str, ...],
    expected_red_signal: str,
) -> dict[str, Any]:
    """Apply one guarded mutation, run its behavioral probe, and restore bytes."""

    source_path = repo_root / source_relative
    original = source_path.read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8")
    guard_count = text.count(old_source)
    if guard_count != 1:
        return {
            "mutation_id": mutation_id,
            "result": "HARNESS_ERROR",
            "proof": {"source_guard_count": guard_count},
        }
    completed: subprocess.CompletedProcess[str] | None = None
    harness_error: str | None = None
    started = time.monotonic()
    try:
        source_path.write_text(text.replace(old_source, new_source, 1), encoding="utf-8")
        completed = subprocess.run(
            command,
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": f"{repo_root / 'src'}:{repo_root}",
                "JAX_PLATFORMS": "cpu",
            },
            text=True,
            capture_output=True,
            timeout=300,
            check=False,
        )
    except Exception as exc:  # pragma: no cover - emitted as harness evidence.
        harness_error = str(exc)
    finally:
        source_path.write_bytes(original)
    restored = source_path.read_bytes()
    restored_hash = hashlib.sha256(restored).hexdigest()
    if restored != original or restored_hash != original_hash:
        return {
            "mutation_id": mutation_id,
            "result": "HARNESS_ERROR",
            "proof": {
                "error": "source_restore_hash_mismatch",
                "before": original_hash,
                "after": restored_hash,
            },
        }
    if harness_error is not None or completed is None:
        return {
            "mutation_id": mutation_id,
            "result": "HARNESS_ERROR",
            "proof": harness_error or "source_flip_probe_not_run",
        }
    output = f"{completed.stdout}\n{completed.stderr}"
    mutation_red = completed.returncode != 0 and expected_red_signal in output
    return {
        "mutation_id": mutation_id,
        "result": "RED" if mutation_red else "GREEN_MUTATION_SURVIVED",
        "proof": {
            "command": list(command),
            "exit_code": completed.returncode,
            "expected_red_signal": expected_red_signal,
            "signal_observed": expected_red_signal in output,
            "source_restored_sha256": restored_hash,
            "wall_time_seconds": round(time.monotonic() - started, 6),
            "stdout_tail": "\n".join(completed.stdout.splitlines()[-20:]),
            "stderr_tail": "\n".join(completed.stderr.splitlines()[-20:]),
        },
    }


def run_source_flip_mutations(repo_root: Path) -> tuple[dict[str, Any], ...]:
    """Run the Stage-3 decisive source mutations serially with exact restore."""

    python = sys.executable
    strangle = _run_source_flip(
        repo_root,
        mutation_id="gy_g_fixture_caller_reintroduced",
        source_relative="src/polisyos/runtime/quality/workspace/loop.py",
        old_source="\n\n__all__ = [",
        new_source=(
            "\n\ndef _reintroduced_fixture_caller() -> None:\n"
            "    run_recursive_case()\n"
            "\n\n__all__ = ["
        ),
        command=(
            python,
            "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
            "--repo-root",
            ".",
            "--check",
            "--output-format",
            "json",
        ),
        expected_red_signal="layer3_gy_depth_n_strangle_receipt_red",
    )
    coupling = _run_source_flip(
        repo_root,
        mutation_id="empty_coupling_assumed_independent",
        source_relative=("src/polisyos/runtime/quality/design_axes/coupling_composition.py"),
        old_source=(
            "    elif (\n"
            '        graph.evidence_state == "absent"\n'
            "        or graph.module_discovery_ref is None\n"
            "        or not graph.interaction_edges\n"
            "    ):\n"
        ),
        new_source=(
            "    elif (\n"
            '        graph.evidence_state == "absent"\n'
            "        or graph.module_discovery_ref is None\n"
            "    ):\n"
        ),
        command=(
            python,
            "-m",
            "pytest",
            (
                "tests/unit/runtime/quality/test_depth_n_universality.py::"
                "test_missing_coupling_evidence_defaults_toward_entanglement"
            ),
            "-q",
        ),
        expected_red_signal=("empty_coupling_without_observed_boundary_must_default_entangled"),
    )
    n5_owner = _run_source_flip(
        repo_root,
        mutation_id="n5_joint_simulation_owner_bypassed",
        source_relative="src/polisyos/runtime/quality/recursive_generation_cycle.py",
        old_source=(
            "                joint_simulation = self._joint_simulation_controller.run(request)\n"
        ),
        new_source=(
            "                raise RecursiveGenerationCycleError(\n"
            '                    "joint_simulation_owner_bypassed"\n'
            "                )\n"
        ),
        command=(
            python,
            "-m",
            "pytest",
            (
                "tests/unit/runtime/quality/test_depth_n_universality.py::"
                "test_coupled_parent_runs_real_n5_and_records_interactions"
            ),
            "-q",
        ),
        expected_red_signal="joint_simulation_owner_bypassed",
    )
    unsupported_label = _run_source_flip(
        repo_root,
        mutation_id="unsupported_n5_relabelled_joint_simulated",
        source_relative="src/polisyos/runtime/quality/generation_cycle.py",
        old_source=(
            '        return "simulation_blocked", '
            "tuple(dict.fromkeys(str(item) for item in blockers))\n"
        ),
        new_source=(
            '        return "joint_simulated", '
            "tuple(dict.fromkeys(str(item) for item in blockers))\n"
        ),
        command=(
            python,
            "-m",
            "pytest",
            (
                "tests/unit/runtime/quality/test_generation_cycle.py::"
                "test_real_unsupported_n5_result_is_serialized_as_simulation_blocked"
            ),
            "-q",
        ),
        expected_red_signal="unsupported_n5_result_must_block",
    )
    default_route = _run_source_flip(
        repo_root,
        mutation_id="gy_g_production_default_route_removed",
        source_relative="src/polisyos/runtime/http/services/control/generation_cycle.py",
        old_source=(
            "    resolved_controller = controller or "
            "build_default_recursive_generation_cycle_controller(\n"
        ),
        new_source=(
            "    resolved_controller = controller or RecursiveGenerationCycleController(\n"
        ),
        command=(
            python,
            "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
            "--repo-root",
            ".",
            "--check",
            "--output-format",
            "json",
        ),
        expected_red_signal="layer3_gy_depth_n_strangle_receipt_red",
    )
    return (strangle, coupling, n5_owner, unsupported_label, default_route)


def declared_outputs() -> list[str]:
    """Return the generated artifacts this validator writes in --write mode."""

    return [BOUNDARY_EVIDENCE_PATH, CERTIFICATES_PATH]


def validate(
    repo_root: Path,
    *,
    write: bool = False,
    corrupt_field_drift_check: bool = False,
) -> dict[str, Any]:
    """Validate or regenerate the committed GY-G composition proof artifact."""

    issues: list[dict[str, str]] = []
    _ensure_src_path(repo_root)
    generated = tomllib.loads(
        (repo_root / "architecture/generated_artifacts.toml").read_text(encoding="utf-8")
    )
    family = {item.get("id"): item for item in generated.get("family", [])}.get(FAMILY_ID)
    if not family:
        issues.append({"code": "layer3_gy_composition_family_missing"})
    else:
        outputs = set(family.get("outputs") or [])
        for path in declared_outputs():
            if path not in outputs:
                issues.append(
                    {
                        "code": "layer3_gy_composition_output_not_registered",
                        "path": path,
                    }
                )
        if family.get("stale_output_behavior") != "fail":
            issues.append({"code": "layer3_gy_composition_stale_output_not_fail_closed"})
        if "--check" not in list(family.get("check_command") or []):
            issues.append({"code": "layer3_gy_composition_check_command_missing_check_mode"})

    # Boundary receipts are computed from the finite operand model. The
    # composition producer subsequently opens these bytes through its usual
    # verifier-facing reader, including when there is no previous receipt.
    if write and not issues:
        _, boundary_evidence = _boundary_evidence_cases()
        (repo_root / BOUNDARY_EVIDENCE_PATH).write_text(
            json.dumps(boundary_evidence, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    live = build_live_composition_artifacts(repo_root)
    live_payload = _normalise_payload_for_artifact(live[CERTIFICATES_PATH])
    live_comparison = _checked_comparison_payload(live_payload, issues, path="$live")
    if write and not issues:
        output_path = repo_root / CERTIFICATES_PATH
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(live_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    elif not write:
        committed_boundaries = _read_json(repo_root / BOUNDARY_EVIDENCE_PATH, issues)
        if committed_boundaries != live[BOUNDARY_EVIDENCE_PATH]:
            issues.append(
                {
                    "code": "layer3_gy_composition_boundary_evidence_drift",
                    "path": BOUNDARY_EVIDENCE_PATH,
                }
            )
        committed = _read_json(repo_root / CERTIFICATES_PATH, issues)
        if committed:
            committed_comparison = _checked_comparison_payload(committed, issues, path="$committed")
            if (
                committed_comparison is not None
                and live_comparison is not None
                and committed_comparison != live_comparison
            ):
                issues.append(
                    {
                        "code": "layer3_gy_composition_certificate_drift",
                        "path": CERTIFICATES_PATH,
                    }
                )
            if (
                corrupt_field_drift_check
                and committed_comparison is not None
                and (live_comparison is not None)
            ):
                corrupt = json.loads(json.dumps(committed))
                corrupt["certificates"][0]["certificate_id"] = "composition-certificate-corrupt"
                if comparison_payload(corrupt) != live_comparison:
                    issues.append({"code": "layer3_gy_composition_corrupt_field_drift_detected"})
                else:
                    issues.append({"code": "layer3_gy_composition_corrupt_field_not_detected"})

    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "checked_artifacts": declared_outputs(),
        "family_id": FAMILY_ID,
        "write": write,
        "corrupt_field_drift_check": corrupt_field_drift_check,
    }


def build_live_composition_artifacts(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Recompute GY-G through canonical composition and the depth-N router."""

    _ensure_src_path(repo_root)
    from polisyos.pdc import ArtifactRef, gy_content_hash
    from polisyos.runtime.quality.design_axes.coupling_composition import (
        CouplingEdge,
        _composition_claim_digest,
        build_composition_receipt,
        classify_coupling,
        compose_subdesigns,
        decompose_design,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        recompute_depth_n_strangle_receipt,
    )

    independent_children = _synthetic_composition_subdesigns(
        artifact_ref_factory=ArtifactRef.from_payload
    )
    graphs, boundary_evidence = _boundary_evidence_cases()
    independent_graph = graphs["independent"]
    independent_witness = boundary_evidence["coupling_boundary_verifications"][0]
    observations = independent_witness["observations"]
    endpoints = {tuple(row["input"]): sum(row["output"]) for row in observations}
    joint_claim_digest = _composition_claim_digest(
        {
            "claim_ref": "claim://program/system-effect",
            "required_grounding": ["system_dynamics"],
            "target_policy_program_ref": independent_graph.design_ref,
            "outcome_variable": "total_units",
            "numeric_effect": endpoints[1, 1] - endpoints[0, 0],
        }
    )
    if joint_claim_digest is None:
        raise ValueError("composition_fixture_joint_claim_invalid")
    joint_scope_digest = independent_witness["binding"]["scope_digest"]
    independent_classification = classify_coupling(independent_graph)
    independent_decomposition = decompose_design(
        independent_graph,
        independent_classification,
        critical_path_module_refs=independent_graph.module_refs,
    )
    independent_receipt = build_composition_receipt(independent_decomposition)
    independent_certificate = compose_subdesigns(
        parent_workspace_id="ws-parent",
        subdesigns=independent_children,
        graph=independent_graph,
        claims=(),
        authority_scope="contract_testing",
    )
    feedback_edge = CouplingEdge(
        boundary_ref="boundary://gyg/feedback",
        source_module_ref=independent_children[0].workspace_id,
        target_module_ref=independent_children[1].workspace_id,
        relation="tariff_take_up_feedback",
        interaction_strength="strong",
        feedback_intensity="high",
        feedback=True,
        evidence_ref="evidence://gyg/feedback",
    )
    feedback_back_edge = CouplingEdge(
        boundary_ref="boundary://gyg/feedback",
        source_module_ref=independent_children[1].workspace_id,
        target_module_ref=independent_children[0].workspace_id,
        relation="take_up_response",
        interaction_strength="strong",
        feedback_intensity="none",
        feedback=False,
        evidence_ref="evidence://gyg/feedback-back-edge",
    )
    feedback_graph = independent_graph.model_copy(
        update={
            "graph_id": "graph-gyg-feedback",
            "graph_ref": "pdc://gyg/feedback/coupling-graph",
            "design_ref": "pdc://gyg/feedback/design",
            "interaction_edges": [feedback_edge, feedback_back_edge],
        }
    )
    feedback_certificate = compose_subdesigns(
        parent_workspace_id="ws-gyg-feedback",
        subdesigns=independent_children,
        graph=feedback_graph,
        claims=(),
    )
    recursive_result = _build_lane0_depth_n_run(
        repo_root,
        subdesigns=independent_children,
    )
    strangle_receipt = recompute_depth_n_strangle_receipt(repo_root)
    p14_independent = _p14_verification_record(
        verification_id="p14-independent-test",
        evidence_lines=_gyg_p14_evidence_lines(independent=True),
        raw_count=2,
        effective_count=2,
        gy_content_hash=gy_content_hash,
        artifact_ref_factory=ArtifactRef.from_payload,
    )
    p14_dependent = _p14_verification_record(
        verification_id="p14-dependent-test",
        evidence_lines=_gyg_p14_evidence_lines(independent=False),
        raw_count=2,
        effective_count=1,
        gy_content_hash=gy_content_hash,
        artifact_ref_factory=ArtifactRef.from_payload,
    )
    payload = {
        "schema_version": COMPOSITION_CERTIFICATE_ARTIFACT_SCHEMA,
        "owner": "team-runtime-quality",
        "writer_role": "system_verifier",
        "authority_scope": "contract_testing",
        "proof_source": "recursive_generation_cycle_recomputed",
        "produced_by": "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
        "composition_engine_owner": ("polisyos.runtime.quality.design_axes.coupling_composition"),
        "certificates": [
            independent_certificate.model_dump(mode="json"),
            feedback_certificate.model_dump(mode="json"),
        ],
        "composition_receipts": [independent_receipt.model_dump(mode="json")],
        "composition_replay_inputs": {
            independent_certificate.certificate_id: {
                "graph": independent_graph.model_dump(mode="json"),
                "subdesign_refs": [child.internal_trace_ref for child in independent_children],
                "claims": [],
            }
        },
        "independence_consistency_verifications": [
            {
                "verification_id": "independence-consistency-other-edge",
                "writer_role": "system_verifier",
                "produced_by": (
                    "tools/quality/validation/check_layer3_gy_composition_artifacts.py"
                ),
                "binding": {
                    "graph_hash": _recomputed_foreign_graph_hash(independent_graph),
                    "boundary_ref": "boundary://other-edge",
                    "source_module_ref": "ws-other-a",
                    "target_module_ref": "ws-other-b",
                    "relation": "observed_independent_measurement",
                },
            }
        ],
        "p14_independence_verifications": [p14_independent, p14_dependent],
        "emergent_grounding_verifications": [
            _emergent_grounding_verification_record(
                verification_id="emergent-grounding-decision-test",
                grounding_ref=(
                    "repo://architecture/policy_design_case/"
                    "layer3_gy_composition_certificates.json"
                    "#emergent-grounding-decision-test"
                ),
                evidence_kind="measurement",
                decision_grade="decision_admissible",
                claim_content_sha256=joint_claim_digest,
                scope_digest=joint_scope_digest,
            ),
            _emergent_grounding_verification_record(
                verification_id="emergent-grounding-simulation-test",
                grounding_ref=(
                    "repo://architecture/policy_design_case/"
                    "layer3_gy_composition_certificates.json"
                    "#emergent-grounding-simulation-test"
                ),
                evidence_kind="simulation",
                decision_grade="advisory_admissible",
                claim_content_sha256=joint_claim_digest,
                scope_digest=joint_scope_digest,
            ),
        ],
        "recursive_runs": [
            recursive_result.model_dump(mode="json"),
        ],
        "depth_n_strangle_receipt": strangle_receipt.model_dump(mode="json"),
    }
    return {
        CERTIFICATES_PATH: _normalise_payload_for_artifact(payload),
        BOUNDARY_EVIDENCE_PATH: boundary_evidence,
    }


def _boundary_evidence_cases() -> tuple[dict[str, CouplingGraph], dict[str, Any]]:
    """Recompute boundary evidence for two finite contract-testing models."""
    from polisyos.pdc import ArtifactRef, gy_content_hash
    from polisyos.runtime.quality.design_axes.coupling_composition import (
        CouplingEdge,
        _composition_boundary_binding,
        _composition_exact_digest,
        _composition_scope_digest,
        build_coupling_graph,
    )

    children = _synthetic_composition_subdesigns(artifact_ref_factory=ArtifactRef.from_payload)
    source, target = (child.workspace_id for child in children)
    graphs = {}
    rows = []
    for case_id, cross_effect in (("independent", 0), ("sequential", 2)):
        # Enumerate the exact finite interventions on the two switches. Hold
        # each switch fixed in turn and test the cross-effect on both outcomes.
        readings = {
            (a, b): (100 + 4 * a, 40 + 3 * b + cross_effect * a * b)
            for a, b in product((0, 1), repeat=2)
        }
        source_invariant = all(readings[a, 0][0] == readings[a, 1][0] for a in (0, 1))
        target_invariant = all(readings[0, b][1] == readings[1, b][1] for b in (0, 1))
        if not source_invariant or target_invariant != (case_id == "independent"):
            raise ValueError("composition_fixture_boundary_property_mismatch")

        observations = [
            {"input": list(inputs), "output": list(outputs)} for inputs, outputs in readings.items()
        ]
        verification_id = f"{case_id}@{_composition_exact_digest(observations)}"
        proof_ref = f"repo://{BOUNDARY_EVIDENCE_PATH}#{verification_id}"
        edge = CouplingEdge(
            boundary_ref=f"boundary://gyg/observed-{case_id}",
            source_module_ref=source,
            target_module_ref=target,
            relation=("independent_feedback_survey" if target_invariant else "cross_effect"),
            interaction_strength="none" if target_invariant else "strong",
            evidence_ref=f"evidence://gyg/{case_id}" if target_invariant else proof_ref,
            independence_consistency_ref=proof_ref if target_invariant else None,
        )
        graph = build_coupling_graph(
            design_ref=f"pdc://gyg/{case_id}/design",
            module_refs=(source, target),
            module_discovery_ref=f"pdc://gyg/{case_id}/module-discovery",
            interaction_edges=(edge,),
            evidence_state="observed",
            rule_version_ref="policyos.gy.composition.test.v1",
        )
        graphs[case_id] = graph
        rows.append(
            {
                "verification_id": verification_id,
                "status": "verified",
                "observation_protocol": "complete_binary_switches.v1",
                "binding": _composition_boundary_binding(
                    gy_content_hash(graph.model_dump(mode="json")),
                    edge,
                    scope_digest=_composition_scope_digest(
                        graph, subdesigns=children, parent_workspace_id="ws-parent"
                    ),
                ),
                "observations": observations,
            }
        )
    return graphs, {
        "schema_version": (
            "policyos.policy_design_case.layer3_gy.composition_boundary_verifications.v1"
        ),
        "owner": "team-runtime-quality",
        "writer_role": "system_verifier",
        "produced_by": "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
        "authority_scope": "contract_testing",
        "coupling_boundary_verifications": rows,
        "subdesign_contract_verifications": _unique_records_by_id(
            _subdesign_verification_records(
                [
                    *children,
                    *_synthetic_empty_meet_subdesigns(
                        artifact_ref_factory=ArtifactRef.from_payload
                    ),
                ],
                gy_content_hash=gy_content_hash,
            )
        ),
    }


def _recomputed_foreign_graph_hash(graph: Any) -> str:
    """Return a valid content digest for a distinct graph used by the negative control."""

    from polisyos.pdc import gy_content_hash

    foreign_graph = graph.model_copy(update={"graph_id": f"{graph.graph_id}.foreign"})
    return gy_content_hash(foreign_graph.model_dump(mode="json"))


def _build_lane0_depth_n_run(
    repo_root: Path,
    *,
    subdesigns: list[Any],
) -> Any:
    """Run a depth-three mini-world through real N6, N5, and composition owners."""

    import asyncio
    from decimal import Decimal
    from importlib import import_module
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.pdc import SearchTerminalKind, SearchTerminalState, gy_content_hash
    from polisyos.runtime.quality.design_axes.coupling_composition import (
        derive_recursive_design_graph,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.generation_cycle import (
        CandidateGroundingObservation,
        GenerationCycleController,
        PendingN8ValuePort,
        SimulationPortObservation,
    )
    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleBudget,
        RecursiveGenerationCycleController,
    )
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState

    problem_payload = json.loads(
        (
            repo_root
            / "architecture/policy_design_case/layer3_gy_second_domain_smoke_design_problem.json"
        ).read_text(encoding="utf-8")
    )["design_problem"]

    class _Lane0GenerationPort:
        def __init__(self, node_ref: str) -> None:
            self._node_ref = node_ref

        async def __call__(
            self,
            problem: DesignProblem,
            *,
            cycle_index: int,
        ) -> SimpleNamespace:
            del problem
            node_slug = self._node_ref.rsplit("/", 1)[-1]
            candidate_id = f"candidate_lane0_depth_n_{node_slug}_{cycle_index}"
            identity = hashlib.sha256(f"{self._node_ref}:{cycle_index}".encode()).hexdigest()
            atom = SimpleNamespace(
                intervention_id=f"lane0_depth_n_intervention_{node_slug}_{cycle_index}",
                content_hash=f"sha256:{identity}",
                status="candidate_unverified",
                world_model_record_ref=f"world_model_record_lane0_depth_n_{node_slug}_{cycle_index}",
                target_world_slots=("final_queue_length",),
            )
            candidate = SimpleNamespace(
                candidate_id=candidate_id,
                atom=atom,
                diversity_key=("queue", "claims", "lane0", node_slug, str(cycle_index)),
                status="candidate_unverified",
            )
            ranking = SimpleNamespace(
                candidate_id=candidate.candidate_id,
                score=0.2,
                # The scripted leaf has no additional evidence to acquire.
                # Give the scheduler that input and let it decide whether to stop.
                voi_estimate=0.0,
                trust_level="search_guiding",
                promotion_allowed=False,
            )
            return SimpleNamespace(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(ranking,),
                grounding_dispositions=(),
            )

    class _Lane0GroundingPort:
        def __call__(
            self,
            *,
            candidate: Any,
            **kwargs: Any,
        ) -> CandidateGroundingObservation:
            del kwargs
            return CandidateGroundingObservation(
                candidate_id=str(candidate.candidate_id),
                status="grounding_gap",
                grounding_score=0.2,
                issue_codes=("lane0_grounding_gap",),
                current_valid=False,
            )

    class _Lane0SimulationPort:
        def __call__(
            self,
            *,
            candidate: Any,
            **kwargs: Any,
        ) -> SimulationPortObservation:
            del kwargs
            return SimulationPortObservation(
                candidate_id=str(candidate.candidate_id),
                status="simulation_pending_n5",
                authority_blockers=("lane0_joint_request_not_leaf_owned",),
            )

    leaf_terminal = SearchTerminalState(
        kind=SearchTerminalKind.SEARCH_CEILING_REPAIR_REQUIRED,
        reason="Terminal emitted by the canonical generation-cycle owner.",
        # The scheduler stops before N8 when there is no information gain.
        blocking_obligations=["lane0_grounding_gap", "roi_below_threshold"],
    )

    root = "design://gy-n10/depth/root"
    unary = "design://gy-n10/depth/one"
    branch = "design://gy-n10/depth/two"
    leaves = ("design://gy-n10/depth/three-a", "design://gy-n10/depth/three-b")
    node_refs = (root, unary, branch, *leaves)
    graph = derive_recursive_design_graph(
        design_ref=root,
        module_refs=node_refs[1:],
        parent_child_edges=(
            (root, unary),
            (unary, branch),
            (branch, leaves[0]),
            (branch, leaves[1]),
        ),
        rule_version_ref="policyos.gy.depth_n.lane0.v1",
    )
    base_problem = DesignProblem.model_validate(problem_payload)
    problems = {
        node_ref: base_problem.model_copy(
            update={
                "design_problem_id": f"depth_n_{index}",
                "objectives": [
                    base_problem.objectives[0].model_copy(
                        update={"metric_id": "final_queue_length"}
                    )
                ],
                "outcome_of_interest": base_problem.outcome_of_interest.model_copy(
                    update={
                        "target_variable": "final_queue_length",
                        "metric_id": "final_queue_length",
                        "estimand": "effect on the final claims queue length",
                        "direction": "minimize",
                    }
                ),
            }
        )
        for index, node_ref in enumerate(node_refs)
    }
    n5_module = import_module(
        "tools.quality.validation.check_layer3_gy_joint_simulation_horizon_contract"
    )
    request = n5_module._coupled_request()
    request_graph = request.coupling_graph
    if request_graph is None:
        raise AssertionError("lane0_coupled_request_missing_graph")
    request_edges = [
        edge.model_copy(
            update={
                "source_module_ref": leaves[0],
                "target_module_ref": leaves[1],
            }
        )
        for edge in request_graph.interaction_edges
    ]
    branch_problem_ref = gy_content_hash(problems[branch].model_dump(mode="json"))
    request_atoms: list[InterventionAtomBinding] = []
    for atom in request.intervention_atoms:
        draft = atom.model_copy(update={"problem_frame_ref": branch_problem_ref})
        content_hash = intervention_atom_content_hash(draft)
        bound = draft.model_copy(
            update={
                "atom_id": f"atom_{content_hash.removeprefix('sha256:')[:16]}",
                "content_hash": content_hash,
            }
        )
        request_atoms.append(
            InterventionAtomBinding.model_validate(bound.model_dump(mode="python"))
        )
    request = request.model_copy(
        update={
            "intervention_atoms": tuple(request_atoms),
            "coupling_graph": request_graph.model_copy(
                update={
                    "design_ref": branch,
                    "module_refs": list(leaves),
                    "interaction_edges": request_edges,
                    "evidence_state": "observed",
                }
            ),
        }
    )
    bound_subdesigns = tuple(
        child.model_copy(
            update={
                "workspace_id": leaf_ref,
                "parent_workspace_id": branch,
                "search_exit": child.search_exit.model_copy(
                    update={
                        "workspace_id": leaf_ref,
                        "terminal_state": leaf_terminal,
                    }
                ),
            }
        )
        for child, leaf_ref in zip(subdesigns, leaves, strict=True)
    )
    with TemporaryDirectory(prefix="policyos-gyg-lane0-cas-") as cas_root:
        candidate_store = FileSystemCAS(Path(cas_root) / "candidate-cas")

        def _lane0_leaf_controller(
            node_ref: str,
            problem: DesignProblem,
        ) -> GenerationCycleController:
            del problem
            return GenerationCycleController(
                generation_port=_Lane0GenerationPort(node_ref),
                grounding_port=_Lane0GroundingPort(),
                simulation_port=_Lane0SimulationPort(),
                value_port=PendingN8ValuePort(),
                promotion_port=CanonicalN9PromotionPort(repo_root=repo_root),
                repo_root=repo_root,
                authority_scope="contract_testing",
                artifact_store=candidate_store,
            )

        controller = RecursiveGenerationCycleController.for_contract_testing(
            cycle_controller_factory=_lane0_leaf_controller,
            repo_root=repo_root,
            artifact_store=candidate_store,
        )
        return asyncio.run(
            controller.run(
                graph,
                problems_by_node=problems,
                budget_state=BudgetState(
                    limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                ),
                recursive_budget=RecursiveCycleBudget(
                    max_depth=3,
                    max_nodes=5,
                    min_cycles_per_leaf=1,
                    max_cycles_per_leaf=2,
                ),
                joint_simulation_requests_by_node={branch: request},
                subdesign_contracts_by_node={branch: bound_subdesigns},
            )
        )


def comparison_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Project a validated candidate run for replay with fresh N5 work records.

    Keep the recorded evidence intact. Verify the original recursive hash and
    the address of the embedded result before comparing fresh simulations.
    """
    from polisyos.core.canon import content_hash
    from polisyos.core.canon.canon_json import CanonSpec, to_canonical_bytes
    from polisyos.runtime.quality.n5_replay_numerical_projection import (
        project_n5_diagnostic_freshness_bytes,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveGenerationCycleRun,
    )

    projected = json.loads(json.dumps(payload))
    spec = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    for raw_run in projected["recursive_runs"]:
        run = RecursiveGenerationCycleRun.model_validate(raw_run)
        if run.authority_scope != "contract_testing":
            raise ValueError("layer3_gy_composition_candidate_run_required")
        # The full run hash already bound the emission-specific CAS address.
        del raw_run["content_hash"]
        for raw_node, node in zip(raw_run["nodes"], run.nodes, strict=True):
            simulation = node.joint_simulation
            if simulation is None:
                continue
            selector = node.joint_simulation_ref
            if (
                selector is None
                or selector.manifest_profile_sha256 is None
                or node.joint_simulation_request is None
            ):
                raise ValueError("layer3_gy_composition_n5_selected_input_missing")
            encoded = to_canonical_bytes(raw_node["joint_simulation"], spec)
            if str(selector.artifact_id) != "sha256:" + content_hash(encoded):
                raise ValueError("layer3_gy_composition_n5_cas_binding_invalid")
            raw_node["joint_simulation"] = project_n5_diagnostic_freshness_bytes(simulation).decode(
                "utf-8"
            )
            # The media, kind and manifest profile remain subject to exact comparison.
            del raw_node["joint_simulation_ref"]["artifact_id"]
            del raw_node["joint_simulation_request"]["world_model_record"]["created_at"]
    return projected


def _checked_comparison_payload(
    payload: dict[str, Any], issues: list[dict[str, str]], *, path: str
) -> dict[str, Any] | None:
    before = len(issues)
    _validate_certificate_payload(payload, issues, path=path)
    if len(issues) != before:
        return None
    try:
        return comparison_payload(payload)
    except (KeyError, TypeError, ValueError) as exc:
        issues.append(
            {
                "code": "layer3_gy_composition_comparison_invalid",
                "path": path,
                "error": str(exc),
            }
        )
        return None


def _read_json(path: Path, issues: list[dict[str, str]]) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        issues.append({"code": "layer3_gy_composition_artifact_missing", "path": str(path)})
        return {}
    except json.JSONDecodeError as exc:
        issues.append(
            {
                "code": "layer3_gy_composition_artifact_invalid_json",
                "path": str(path),
                "error": str(exc),
            }
        )
        return {}
    if not isinstance(payload, dict):
        issues.append({"code": "layer3_gy_composition_artifact_not_object", "path": str(path)})
        return {}
    return payload


def _ensure_src_path(repo_root: Path) -> None:
    src_path = repo_root / "src"
    if str(src_path) not in sys.path:
        sys.path.insert(0, str(src_path))


def main(argv: list[str] | None = None) -> int:
    started = time.perf_counter()
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--output-format", choices=("json", "text"), default="text")
    parser.add_argument("--check", action="store_true", help="Validate committed artifacts.")
    parser.add_argument(
        "--write", action="store_true", help="Regenerate committed proof artifacts."
    )
    parser.add_argument(
        "--corrupt-field-drift-check",
        action="store_true",
        help="Mutate a committed field in memory and assert drift is detectable.",
    )
    parser.add_argument(
        "--source-flip-mutations",
        action="store_true",
        help="Run restoring Stage-3 source mutations serially.",
    )
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--check",
            "--corrupt-field-drift-check",
            "--source-flip-mutations",
            "--write",
        ),
    )
    if args.check and args.write:
        parser.error("--check and --write are mutually exclusive")

    if args.source_flip_mutations:
        results = run_source_flip_mutations(Path(args.repo_root).resolve())
        report = {
            "results": list(results),
            "validator_wall_time_seconds": round(time.perf_counter() - started, 6),
        }
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if all(row.get("result") == "RED" for row in results) else 1

    with contextlib.redirect_stdout(sys.stderr):
        report = validate(
            Path(args.repo_root).resolve(),
            write=args.write,
            corrupt_field_drift_check=args.corrupt_field_drift_check,
        )
    report["validator_wall_time_seconds"] = round(time.perf_counter() - started, 6)
    if args.output_format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Layer 3 GY composition artifacts: {report['status']}")
        for issue in report["issues"]:
            print(json.dumps(issue, sort_keys=True))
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
