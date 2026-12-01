"""Plan, measure, and verify deterministic replay from CAS decision packets.

The replay ABI is anchored on artifact ids and decision-packet payload shape.
Callers should expect best-effort environment comparison, explicit completeness
reports for missing/corrupted dependencies, and verification results that
distinguish bit-exact checks from tolerance-bounded metric comparisons.
"""

from __future__ import annotations

import math
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast

from polisyos.common import logger as common_logger
from polisyos.core import artifacts as core_artifacts
from polisyos.core import canon as core_canon
from polisyos.core.artifacts.environment import (
    EnvironmentDiff,
    EnvironmentManifest,
    capture_environment,
    compare_environments,
)
from polisyos.core.contracts import ExecPlan, Metrics, SimulationResult
from polisyos.foundry.execute import resolve_execution_posture

ArtifactID = core_artifacts.ArtifactID
ArtifactRef = core_artifacts.ArtifactRef
ArtifactStore = core_artifacts.ArtifactStore
DependencyGraph = core_artifacts.DependencyGraph
NodeStatus = core_artifacts.NodeStatus
from_canonical_bytes = core_canon.from_canonical_bytes
get_logger = common_logger.get_logger
resolve_dependency_graph = core_artifacts.resolve_dependency_graph

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_PREF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

_STATE_SOURCE_ROLES = frozenset(
    {
        "input.input_bindings_ref",
        "input.data_snapshot_ref",
        "input.state_snapshot_ref",
        "artifact.state_snapshot_ref",
    }
)
_REPLAY_REFERENCE_KINDS = {
    "input.trinity_bundle_ref": "ir.trinity_bundle",
    "input.registry_bundle_ref": "core.registry_bundle",
    "input.data_snapshot_ref": "fabric.data_snapshot",
    "input.state_snapshot_ref": "foundry.state_snapshot",
    "input.input_bindings_ref": "foundry.input_bindings",
    "input.norm_pack_ref": "lex.norm_pack",
    "input.knowledge_bundle_ref": "scholar.knowledge_bundle",
    "input.research_intent_ref": "scholar.research_intent",
    "input.environment_manifest_ref": "foundry.environment_manifest",
    "artifact.exec_plan_ref": "foundry.exec_plan",
    "artifact.simulation_result_ref": "foundry.simulation_result",
}
logger = get_logger(__name__)

if TYPE_CHECKING:
    from polisyos.scientist.policy_design.output import (
        ReplayableAuditBundle,
        _ReplayableAuditBasisAdmission,
    )


class ReplayStrategy(StrEnum):
    """Select the replay engine inferred from the packet dependency layout."""

    FOUNDRY = "foundry"
    SCIENTIST = "scientist"
    NONE = "none"


class CompletenessLevel(StrEnum):
    """Classify whether the artifact graph is replayable without intervention."""

    COMPLETE = "complete"
    RECOVERABLE = "recoverable"
    INCOMPLETE = "incomplete"


class VerificationMode(StrEnum):
    """Choose how a replay output should be compared with the original result."""

    BIT_EXACT = "bit_exact"
    CI_BOUNDED = "ci_bounded"
    SKIP = "skip"


@dataclass(frozen=True)
class SeedResolution:
    """Report the effective random seed and the source field it came from."""

    value: int
    source: str


@dataclass(frozen=True)
class MissingArtifact:
    """Describe a missing or corrupted dependency discovered during graph traversal."""

    artifact_id: str
    role: str
    kind: str | None
    critical: bool
    status: NodeStatus
    manifest_profile_sha256: str | None = None


@dataclass
class CompletenessReport:
    """Summarize dependency-graph completeness and replay-blocking reason codes."""

    level: CompletenessLevel
    strategy: ReplayStrategy
    total_artifacts: int
    present_artifacts: int
    missing: list[MissingArtifact] = field(default_factory=list)
    corrupted: list[MissingArtifact] = field(default_factory=list)
    total_size_bytes: int = 0
    reason_codes: list[str] = field(default_factory=list)
    graph: DependencyGraph | None = None

    @property
    def ok(self) -> bool:
        """Return `True` only when every critical dependency is present and valid."""
        return self.level == CompletenessLevel.COMPLETE

    def summary(self) -> str:
        """Render a compact human-readable status summary for CLI/debug output."""
        lines = [
            f"Completeness: {self.level.value}",
            f"Strategy: {self.strategy.value}",
            f"Artifacts: {self.present_artifacts}/{self.total_artifacts}",
        ]
        if self.reason_codes:
            lines.append(f"Reasons: {', '.join(self.reason_codes)}")
        if self.missing:
            lines.append(f"Missing: {len(self.missing)}")
        if self.corrupted:
            lines.append(f"Corrupted: {len(self.corrupted)}")
        return "\n".join(lines)


def _finite_relative_tolerance(value: float) -> float:
    try:
        tolerance = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("relative_tolerance must be finite and nonnegative") from exc
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("relative_tolerance must be finite and nonnegative")
    return tolerance


def _finite_confidence_level(value: float) -> float:
    try:
        confidence = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("confidence_level must be finite and strictly between 0 and 1") from exc
    if not math.isfinite(confidence) or not 0 < confidence < 1:
        raise ValueError("confidence_level must be finite and strictly between 0 and 1")
    return confidence


@dataclass(frozen=True)
class VerificationConfig:
    """Configure replay verification mode and numeric tolerance parameters."""

    mode: VerificationMode = VerificationMode.BIT_EXACT
    relative_tolerance: float = 1e-6
    confidence_level: float = 0.95

    def __post_init__(self) -> None:
        """Reject an undefined or unbounded numeric comparison configuration."""
        object.__setattr__(
            self, "relative_tolerance", _finite_relative_tolerance(self.relative_tolerance)
        )
        object.__setattr__(
            self, "confidence_level", _finite_confidence_level(self.confidence_level)
        )


@dataclass
class VerificationResult:
    """Return replay verification status and comparison diagnostics."""

    passed: bool
    mode: VerificationMode
    details: dict[str, Any] = field(default_factory=dict)
    original_ref: str | None = None
    replay_ref: str | None = None

    @property
    def skipped(self) -> bool:
        """Return whether the requested comparison was deliberately not performed."""
        return self.mode is VerificationMode.SKIP


@dataclass
class ReplayPlan:
    """Bundle packet payload, inferred replay strategy, seed, and completeness state."""

    packet_ref: ArtifactID
    strategy: ReplayStrategy
    seed: SeedResolution
    completeness: CompletenessReport
    payload: dict[str, Any]
    packet_profile_ref: ArtifactRef | None = None
    reference_bindings: dict[str, ArtifactRef] = field(default_factory=dict)
    legacy_reference_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PacketSnapshot:
    """One root manifest selection and payload read through that immutable view."""

    ref: ArtifactRef
    payload: dict[str, Any]
    inputs: tuple[core_artifacts.InputRef, ...]


def _read_packet_snapshot(store: ArtifactStore, packet_ref: ArtifactID) -> _PacketSnapshot:
    manifest, _declaration = core_artifacts.read_core_manifest_profile(store, packet_ref)
    selected = core_artifacts.artifact_ref_for_manifest(manifest)
    return _PacketSnapshot(
        ref=selected,
        payload=_load_packet_payload(store, selected),
        inputs=tuple(manifest.inputs),
    )


def _packet_reference_bindings(
    snapshot: _PacketSnapshot,
) -> tuple[dict[str, ArtifactRef], tuple[str, ...]]:
    """Bind consumed payload IDs to exact edges, keeping legacy provenance explicit."""
    references = [
        (role, artifact_id)
        for role, artifact_id in _extract_payload_refs(snapshot.payload)
        if role in _REPLAY_REFERENCE_KINDS
    ]
    if not any(edge.manifest_profile_sha256 is not None for edge in snapshot.inputs):
        return {}, tuple(role for role, _artifact_id in references)

    bindings: dict[str, ArtifactRef] = {}
    for role, artifact_id in references:
        aliases = {role, role.split(".", 1)[1]}
        candidates = [edge for edge in snapshot.inputs if edge.role in aliases]
        identities = {(str(edge.artifact_id), edge.manifest_profile_sha256) for edge in candidates}
        if len(identities) != 1:
            raise ValueError(f"replay_input_binding_missing_or_ambiguous:{role}")
        selected_id, profile = identities.pop()
        if selected_id != str(artifact_id) or profile is None:
            raise ValueError(f"replay_input_binding_mismatch:{role}")
        bindings[role] = ArtifactRef(
            artifact_id=artifact_id,
            kind=_REPLAY_REFERENCE_KINDS[role],
            media_type="application/json",
            manifest_profile_sha256=profile,
        )
    return bindings, ()


def _selected_replay_reference(
    bindings: Mapping[str, ArtifactRef] | None,
    role: str,
    expected_id: ArtifactID | None,
) -> ArtifactID | ArtifactRef | None:
    """Select a view of the named payload ID, never substitute a different artifact."""
    if bindings is None or role not in bindings:
        return expected_id
    selected = bindings[role]
    if (
        not isinstance(selected, ArtifactRef)
        or expected_id is None
        or selected.artifact_id != expected_id
        or selected.kind != _REPLAY_REFERENCE_KINDS[role]
        or selected.media_type != "application/json"
        or selected.manifest_profile_sha256 is None
    ):
        raise ValueError(f"replay_input_binding_mismatch:{role}")
    return selected


@dataclass(frozen=True)
class ReplayBundleMeasurement:
    """Describe replay readiness and similarity for a persisted replayable bundle."""

    replay_bundle_ref: ArtifactRef
    completeness: CompletenessReport
    verification_mode: str
    passed: bool
    overall_similarity: float
    reason_codes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def set_global_seeds(seed: int) -> None:
    """Initialize Python and NumPy RNGs before replay execution."""
    random.seed(seed)
    try:
        import numpy as np

        np.random.seed(seed)
    except ImportError as exc:
        logger.debug("Failed to initialize numpy random seed: %s", exc)


def normalize_artifact_id(value: str) -> ArtifactID:
    """Parse a `sha256:<hex>` or raw 64-hex digest into `ArtifactID`.

    Raises:
        ValueError: If `value` is not a supported CAS artifact identifier.
    """
    if _SHA256_PREF_RE.fullmatch(value):
        return ArtifactID.model_validate(value)
    if _SHA256_HEX_RE.fullmatch(value):
        return ArtifactID(f"sha256:{str.__str__(value)}")
    raise ValueError(f"Invalid artifact reference: {value}")


def try_parse_artifact_id(value: Any) -> ArtifactID | None:
    """Return a normalized artifact id or `None` for non-string/malformed values."""
    if not isinstance(value, str):
        return None
    try:
        return normalize_artifact_id(value)
    except ValueError:
        return None


def _dict_section(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def determine_replay_strategy(payload: dict[str, Any]) -> ReplayStrategy:
    """Infer the replay strategy from packet `inputs` and `artifacts` references."""
    inputs = _dict_section(payload, "inputs")
    artifacts = _dict_section(payload, "artifacts")
    has_exec_plan = isinstance(artifacts.get("exec_plan_ref"), str)
    has_registry = isinstance(inputs.get("registry_bundle_ref"), str)
    has_snapshot = any(
        isinstance(inputs.get(key), str)
        for key in ("input_bindings_ref", "data_snapshot_ref", "state_snapshot_ref")
    ) or isinstance(artifacts.get("state_snapshot_ref"), str)
    has_trinity = isinstance(inputs.get("trinity_bundle_ref"), str)

    if has_exec_plan and has_registry and has_snapshot:
        return ReplayStrategy.FOUNDRY
    if has_trinity and has_registry and has_snapshot:
        return ReplayStrategy.SCIENTIST
    return ReplayStrategy.NONE


def resolve_effective_seed(
    payload: dict[str, Any],
    *,
    store: ArtifactStore | None = None,
    default: int = 0,
    reference_bindings: Mapping[str, ArtifactRef] | None = None,
) -> SeedResolution:
    """Resolve the replay seed from packet metadata, run records, or ExecPlan."""
    from polisyos.core.artifacts import load_core_json_artifact

    artifacts = _dict_section(payload, "artifacts")
    exec_plan_ref = try_parse_artifact_id(artifacts.get("exec_plan_ref"))
    selector = _selected_replay_reference(
        reference_bindings, "artifact.exec_plan_ref", exec_plan_ref
    )
    replay_block = payload.get("replay")
    if isinstance(replay_block, dict):
        replay_seed = replay_block.get("effective_seed")
        if isinstance(replay_seed, int):
            return SeedResolution(value=replay_seed, source="payload.replay.effective_seed")

    run_record = payload.get("run_record")
    if isinstance(run_record, dict):
        rr_seed = run_record.get("seed")
        if isinstance(rr_seed, int):
            return SeedResolution(value=rr_seed, source="payload.run_record.seed")

    seed = payload.get("seed")
    if isinstance(seed, int):
        return SeedResolution(value=seed, source="payload.seed")

    if store is not None and selector is not None:
        try:
            plan_payload = load_core_json_artifact(store, selector)
            plan = ExecPlan.model_validate(plan_payload)
            posture = resolve_execution_posture(plan, None)
            return SeedResolution(value=posture.seed, source=posture.seed_source)
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            logger.debug("Failed to resolve effective seed from exec plan: %s", exc)

    return SeedResolution(value=default, source="default")


def compare_current_environment(
    store: ArtifactStore,
    payload: dict[str, Any],
    *,
    reference_bindings: Mapping[str, ArtifactRef] | None = None,
) -> list[EnvironmentDiff]:
    """Compare the captured environment manifest with the current process environment.

    Missing manifests or decode failures are treated as soft failures and return
    an empty diff list after debug logging.
    """
    from polisyos.core.artifacts import load_core_json_artifact

    inputs = _dict_section(payload, "inputs")
    env_ref = try_parse_artifact_id(inputs.get("environment_manifest_ref"))
    selector = _selected_replay_reference(
        reference_bindings, "input.environment_manifest_ref", env_ref
    )
    if selector is None:
        return []
    try:
        original_payload = load_core_json_artifact(store, selector)
        original_env = EnvironmentManifest.model_validate(original_payload)
        current_env = capture_environment(include_git=False, include_dependencies=True)
        return compare_environments(original_env, current_env)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("Failed to compare environments: %s", exc)
        return []


def build_replay_plan(store: ArtifactStore, packet_ref: ArtifactID) -> ReplayPlan:
    """Load a decision packet, infer strategy/seed, and compute completeness."""
    try:
        snapshot = _read_packet_snapshot(store, packet_ref)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("Failed to load replay packet snapshot: %s", exc)
        return ReplayPlan(
            packet_ref=packet_ref,
            strategy=ReplayStrategy.NONE,
            seed=SeedResolution(value=0, source="packet_unavailable"),
            completeness=_unreadable_packet_report(packet_ref),
            payload={},
        )
    payload = snapshot.payload
    completeness = _snapshot_completeness(store, snapshot)
    strategy = determine_replay_strategy(payload)
    bindings: dict[str, ArtifactRef] = {}
    legacy_roles: tuple[str, ...] = ()
    if completeness.level is not CompletenessLevel.INCOMPLETE:
        bindings, legacy_roles = _packet_reference_bindings(snapshot)
    seed = resolve_effective_seed(payload, store=store, reference_bindings=bindings)
    return ReplayPlan(
        packet_ref=packet_ref,
        strategy=strategy,
        seed=seed,
        completeness=completeness,
        payload=payload,
        packet_profile_ref=snapshot.ref,
        reference_bindings=bindings,
        legacy_reference_roles=legacy_roles,
    )


def measure_replayable_audit_bundle(
    store: ArtifactStore,
    replay_bundle_ref: ArtifactRef,
) -> ReplayBundleMeasurement:
    """Check replay-bundle dependencies and run semantic replay when snapshots exist."""
    from polisyos.scientist.policy_design.output import _admit_replayable_audit_bundle_basis

    admission = _admit_replayable_audit_bundle_basis(store, replay_bundle_ref)
    return _measure_replayable_audit_bundle_admission(
        store,
        replay_bundle_ref,
        admission.bundle,
        admission,
    )


def _measure_replayable_audit_bundle_admission(
    store: ArtifactStore,
    replay_bundle_ref: ArtifactRef,
    bundle: ReplayableAuditBundle | None,
    admission: _ReplayableAuditBasisAdmission,
) -> ReplayBundleMeasurement:
    """Render shared basis admission checks as completeness and replay outcome."""
    references = list(admission.references)
    root = admission.root
    root_failure_kind = root.failure_kind
    ref_by_role = {item.role: item.ref for item in references}
    unselected_roles = {item.role for item in references if item.selected_profile_missing}
    mismatched_roles = set(admission.input_mismatch_roles)
    duplicate_roles = set(admission.duplicate_input_roles)
    integrity_errors = {
        item.role: item.integrity_error for item in references if item.integrity_error is not None
    }
    integrity_failure_roles = {item.role for item in references if item.integrity_ok is False}

    missing: list[MissingArtifact] = [
        MissingArtifact(
            artifact_id=str(ref_by_role[role].artifact_id),
            role=role,
            kind=ref_by_role[role].kind,
            critical=True,
            status=NodeStatus.MISSING_MANIFEST,
        )
        for role in sorted(unselected_roles)
    ]
    if root_failure_kind in {"profile_missing", "selected_manifest_missing"}:
        missing.append(
            MissingArtifact(
                artifact_id=str(root.ref.artifact_id),
                role="replay_bundle",
                kind=root.ref.kind,
                critical=True,
                status=NodeStatus.MISSING_MANIFEST,
            )
        )
    corrupted_roles = (
        mismatched_roles | duplicate_roles | integrity_failure_roles
    ) - unselected_roles
    corrupted = [
        MissingArtifact(
            artifact_id=str(ref_by_role[role].artifact_id),
            role=role,
            kind=ref_by_role[role].kind,
            critical=True,
            status=NodeStatus.CORRUPTED,
        )
        for role in sorted(corrupted_roles)
        if role in ref_by_role
    ]
    if root_failure_kind in {"owner_mismatch", "integrity"}:
        corrupted.append(
            MissingArtifact(
                artifact_id=str(root.ref.artifact_id),
                role="replay_bundle",
                kind=root.ref.kind,
                critical=True,
                status=NodeStatus.CORRUPTED,
            )
        )
    total_size_bytes = (root.byte_size or 0) + sum(
        int(item.byte_size or 0)
        for item in references
        if item.lineage_matches and not item.selected_profile_missing and item.integrity_ok is True
    )

    reason_codes: list[str] = []
    if root.error_code is not None:
        reason_codes.append(root.error_code)
    if bundle is not None and bundle.candidate_ref is None:
        reason_codes.append("candidate_ref_missing")
    if bundle is not None and bundle.evaluation_ref is None:
        reason_codes.append("evaluation_ref_missing")
    if unselected_roles or root_failure_kind == "profile_missing":
        reason_codes.append("bundle_dependency_selected_profile_missing")
    if missing:
        reason_codes.append("bundle_dependency_missing")
    if integrity_failure_roles or root_failure_kind == "integrity":
        reason_codes.append("bundle_dependency_integrity_failed")
    if root_failure_kind == "owner_mismatch":
        reason_codes.append("bundle_dependency_owner_mismatch")
    if mismatched_roles:
        reason_codes.append("bundle_dependency_input_mismatch")
    if duplicate_roles:
        reason_codes.append("bundle_dependency_input_duplicate")

    completeness_level = (
        CompletenessLevel.COMPLETE
        if not missing and not corrupted and not reason_codes
        else CompletenessLevel.INCOMPLETE
    )
    completeness = CompletenessReport(
        level=completeness_level,
        strategy=ReplayStrategy.SCIENTIST,
        total_artifacts=len(references) + 1,
        present_artifacts=max(len(references) + 1 - len(missing) - len(corrupted), 0),
        missing=missing,
        corrupted=corrupted,
        total_size_bytes=total_size_bytes,
        reason_codes=sorted(set(reason_codes)),
    )
    if completeness.level != CompletenessLevel.COMPLETE:
        return ReplayBundleMeasurement(
            replay_bundle_ref=replay_bundle_ref,
            completeness=completeness,
            verification_mode="artifact_snapshot",
            passed=False,
            overall_similarity=0.0,
            reason_codes=list(completeness.reason_codes),
            details={
                "artifact_ref_count": len(references) + 1,
                "trace_notes": list(bundle.trace_notes) if bundle is not None else [],
                "unselected_profile_roles": sorted(unselected_roles),
                "root_admission_error": root.error_code,
                "root_integrity_error": root.integrity_error,
                "integrity_errors": integrity_errors,
                "input_mismatch_roles": sorted(mismatched_roles),
                "duplicate_input_roles": sorted(duplicate_roles),
            },
        )

    if bundle is None:
        raise ValueError("replay_bundle_basis_not_established")

    if _bundle_has_runtime_snapshot(bundle):
        try:
            measured = _measure_scientist_replay_from_bundle(store, replay_bundle_ref, bundle)
            return ReplayBundleMeasurement(
                replay_bundle_ref=replay_bundle_ref,
                completeness=completeness,
                verification_mode=measured["verification_mode"],
                passed=bool(measured["passed"]),
                overall_similarity=float(measured["overall_similarity"]),
                reason_codes=list(measured["reason_codes"]),
                details=dict(measured["details"]),
            )
        except Exception as exc:
            return ReplayBundleMeasurement(
                replay_bundle_ref=replay_bundle_ref,
                completeness=completeness,
                verification_mode="semantic_diff",
                passed=False,
                overall_similarity=0.0,
                reason_codes=["replay_execution_failed"],
                details={
                    "artifact_ref_count": len(references) + 1,
                    "trace_notes": list(bundle.trace_notes),
                    "replay_error": f"{type(exc).__name__}: {exc}",
                },
            )

    return ReplayBundleMeasurement(
        replay_bundle_ref=replay_bundle_ref,
        completeness=completeness,
        verification_mode="artifact_snapshot",
        passed=True,
        overall_similarity=1.0,
        reason_codes=["replay_execution_not_available"],
        details={
            "artifact_ref_count": len(references) + 1,
            "trace_notes": list(bundle.trace_notes),
            "snapshot_only": True,
        },
    )


def _bundle_has_runtime_snapshot(bundle: Any) -> bool:
    return bool(
        bundle.runtime_input_refs
        and bundle.runtime_params_snapshot
        and (bundle.workflow_id or bundle.runtime_params_snapshot.get("workflow_id"))
    )


def _measure_scientist_replay_from_bundle(
    store: ArtifactStore,
    replay_bundle_ref: ArtifactRef,
    bundle: Any,
) -> dict[str, Any]:
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_DECISION_PACKET_REF,
        ARTIFACT_SIMULATION_RESULT_REF,
    )
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.workflows.builder import run_selected_workflow
    from polisyos.scientist.replay.diff import compute_replay_diff

    replay_run_id = f"replay_bundle_{str(replay_bundle_ref.artifact_id)[7:19]}"
    params_snapshot = dict(bundle.runtime_params_snapshot or {})
    if bundle.workflow_id is not None:
        params_snapshot.setdefault("workflow_id", bundle.workflow_id)
    params_snapshot.setdefault("replay_mode", True)
    state = ExperimentState(
        schema_version="1.3",
        run_id=replay_run_id,
        inputs=dict(bundle.runtime_input_refs),
        artifacts_index=dict(bundle.runtime_artifacts_index),
        reports_index=dict(bundle.runtime_reports_index),
        params=params_snapshot,
        execution_profile=bundle.execution_profile,
    )
    replay_result = run_selected_workflow(initial_state=state, store=store)
    replay_state = replay_result.state
    replay_evaluation_ref = _resolve_replay_evaluation_ref(replay_state)
    if bundle.evaluation_ref is None or replay_evaluation_ref is None:
        raise ValueError("Measured replay requires both original and replayed evaluation refs.")
    original_payload = _load_artifact_payload_for_diff(store, bundle.evaluation_ref)
    replayed_payload = _load_artifact_payload_for_diff(store, replay_evaluation_ref)
    diff = compute_replay_diff(original_payload, replayed_payload)
    reason_codes: list[str] = []
    if not diff.structural_match:
        reason_codes.append("semantic_diff_exceeded_tolerance")
    return {
        "verification_mode": "semantic_diff",
        "passed": diff.structural_match,
        "overall_similarity": diff.overall_similarity,
        "reason_codes": reason_codes,
        "details": {
            "replay_run_id": replay_run_id,
            "replay_decision_packet_ref": _artifact_id_from_index(
                replay_state.artifacts_index,
                ARTIFACT_DECISION_PACKET_REF,
            ),
            "replay_simulation_result_ref": _artifact_id_from_index(
                replay_state.artifacts_index,
                ARTIFACT_SIMULATION_RESULT_REF,
            ),
            "replay_evaluation_ref": str(replay_evaluation_ref.artifact_id),
            "environment_diffs": [],
            "semantic_diff_summary": {
                "overall_similarity": diff.overall_similarity,
                "structural_match": diff.structural_match,
                "field_diff_count": len(diff.field_diffs),
            },
            "field_diffs": [item.model_dump(mode="json") for item in diff.field_diffs[:50]],
            "reason_codes": reason_codes,
        },
    }


def _resolve_replay_evaluation_ref(state: Any) -> ArtifactRef | None:
    raw = state.params.get("policy_evaluation_ref")
    if isinstance(raw, ArtifactRef):
        return raw
    if isinstance(raw, dict):
        try:
            return ArtifactRef.model_validate(raw)
        except Exception:
            return None
    return None


def _load_artifact_payload_for_diff(
    store: ArtifactStore,
    ref: ArtifactRef,
) -> dict[str, Any]:
    from polisyos.core.artifacts import load_core_json_artifact

    payload = load_core_json_artifact(store, ref)
    if isinstance(payload, dict):
        return payload
    return {"value": payload}


def _artifact_id_from_index(index: dict[str, ArtifactRef], key: str) -> str | None:
    ref = index.get(key)
    return None if ref is None else str(ref.artifact_id)


def completeness_check(
    store: ArtifactStore,
    packet_ref: ArtifactID,
    *,
    payload: dict[str, Any] | None = None,
    max_depth: int = 200,
    max_nodes: int = 10_000,
    verify_integrity: bool = True,
) -> CompletenessReport:
    """Traverse packet dependencies and classify missing/corrupted replay inputs.

    The root packet itself is always treated as critical. Missing non-critical
    side artifacts downgrade the report to `RECOVERABLE`; unresolved strategy,
    missing required roles, or corruption yield `INCOMPLETE`.
    """
    try:
        snapshot = _read_packet_snapshot(store, packet_ref)
    except (FileNotFoundError, OSError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("Failed to load replay packet payload: %s", exc)
        return _unreadable_packet_report(packet_ref)
    if payload is not None and payload != snapshot.payload:
        report = _unreadable_packet_report(packet_ref)
        report.reason_codes = ["packet_payload_binding_mismatch"]
        return report
    return _snapshot_completeness(
        store,
        snapshot,
        max_depth=max_depth,
        max_nodes=max_nodes,
        verify_integrity=verify_integrity,
    )


def _unreadable_packet_report(packet_ref: ArtifactID) -> CompletenessReport:
    return CompletenessReport(
        level=CompletenessLevel.INCOMPLETE,
        strategy=ReplayStrategy.NONE,
        total_artifacts=1,
        present_artifacts=0,
        missing=[
            MissingArtifact(
                artifact_id=str(packet_ref),
                role="root",
                kind="scientist.decision_packet",
                critical=True,
                status=NodeStatus.MISSING,
            )
        ],
        reason_codes=["packet_unreadable"],
    )


def _snapshot_completeness(
    store: ArtifactStore,
    snapshot: _PacketSnapshot,
    *,
    max_depth: int = 200,
    max_nodes: int = 10_000,
    verify_integrity: bool = True,
) -> CompletenessReport:
    packet_payload = snapshot.payload
    reasons: list[str] = []
    legacy_roles: tuple[str, ...] = ()
    try:
        bindings, legacy_roles = _packet_reference_bindings(snapshot)
    except ValueError as exc:
        bindings = {}
        reasons.append(str(exc))
    legacy_edges_only = not any(edge.manifest_profile_sha256 for edge in snapshot.inputs)
    if legacy_edges_only and (legacy_roles or snapshot.inputs):
        reasons.append("legacy_payload_reference_profiles_not_established")

    strategy = determine_replay_strategy(packet_payload)
    if strategy == ReplayStrategy.NONE:
        reasons.append("strategy_unresolved")

    graph = resolve_dependency_graph(
        store,
        snapshot.ref,
        root_role="root",
        max_depth=max_depth,
        max_nodes=max_nodes,
        verify_integrity=verify_integrity,
    )
    payload_refs = _extract_payload_refs(packet_payload)
    roles_by_id: dict[str, set[str]] = {}
    for role, artifact_id in payload_refs:
        roles_by_id.setdefault(str(artifact_id), set()).add(role)
    traversal_refs = list(payload_refs)
    if legacy_edges_only:
        # Keep the selected root frozen. Only explicitly ID-only children use
        # Core's existing weaker reader; modern missing profiles stay unresolved.
        traversal_refs.extend((edge.role, edge.artifact_id) for edge in snapshot.inputs)
    graph_ids = {node.artifact_id.hex for node in graph.nodes.values()}
    graph_views = {
        (node.artifact_id.hex, node.manifest_profile_sha256) for node in graph.nodes.values()
    }
    legacy_present = {
        node.artifact_id.hex
        for node in graph.nodes.values()
        if node.manifest_profile_sha256 is None and node.status == NodeStatus.PRESENT
    }
    for role, artifact_id in traversal_refs:
        selected = bindings.get(role)
        if legacy_edges_only and selected is None:
            if artifact_id.hex in legacy_present:
                continue
        elif (selected is None and artifact_id.hex in graph_ids) or (
            selected is not None
            and (artifact_id.hex, selected.manifest_profile_sha256) in graph_views
        ):
            continue
        if max_depth < 1:
            continue
        profile = selected.manifest_profile_sha256 if selected is not None else None
        already_counted_root = (artifact_id.hex, profile) in graph_views
        remaining_nodes = max_nodes - len(graph.nodes) + int(already_counted_root)
        if remaining_nodes < 1:
            raise ValueError(f"Dependency graph exceeded max_nodes={max_nodes}")
        try:
            subgraph = resolve_dependency_graph(
                store,
                selected or artifact_id,
                root_role=role,
                max_depth=max_depth - 1,
                max_nodes=remaining_nodes,
                verify_integrity=verify_integrity,
            )
        except ValueError as exc:
            raise ValueError(
                f"Replay subgraph admission refused with traversal capacity={remaining_nodes}, "
                f"merged max_nodes={max_nodes}; final union feasibility not established: {exc}"
            ) from exc
        _merge_graph(graph, subgraph, max_nodes=max_nodes, depth_offset=1)
        graph_ids.update(node.artifact_id.hex for node in subgraph.nodes.values())
        graph_views.update(
            (node.artifact_id.hex, node.manifest_profile_sha256) for node in subgraph.nodes.values()
        )
        legacy_present.update(
            node.artifact_id.hex
            for node in subgraph.nodes.values()
            if node.manifest_profile_sha256 is None and node.status == NodeStatus.PRESENT
        )

    critical_roles = _critical_roles(strategy)
    missing: list[MissingArtifact] = []
    corrupted: list[MissingArtifact] = []

    snapshot_status = _snapshot_presence_status(graph, roles_by_id, bindings)
    for node in graph.nodes.values():
        if node.status == NodeStatus.PRESENT:
            continue
        role = _resolve_role(node.role, roles_by_id.get(str(node.artifact_id)))
        critical = _is_critical_role(
            role,
            strategy=strategy,
            critical_roles=critical_roles,
            snapshot_status=snapshot_status,
        )
        item = MissingArtifact(
            artifact_id=str(node.artifact_id),
            role=role,
            kind=node.kind,
            critical=critical,
            status=node.status,
            manifest_profile_sha256=node.manifest_profile_sha256,
        )
        if node.status == NodeStatus.CORRUPTED:
            corrupted.append(item)
        else:
            missing.append(item)

    required_missing = _missing_required_roles(strategy, payload_refs, snapshot_status)
    if required_missing:
        reasons.extend(required_missing)
    has_critical_missing = any(item.critical for item in missing) or len(corrupted) > 0
    has_missing = len(missing) > 0
    if (
        strategy == ReplayStrategy.NONE
        or has_critical_missing
        or required_missing
        or any(reason.startswith("replay_input_binding_") for reason in reasons)
    ):
        level = CompletenessLevel.INCOMPLETE
    elif has_missing:
        level = CompletenessLevel.RECOVERABLE
    else:
        level = CompletenessLevel.COMPLETE

    present_count = sum(1 for node in graph.nodes.values() if node.status == NodeStatus.PRESENT)
    return CompletenessReport(
        level=level,
        strategy=strategy,
        total_artifacts=graph.total_artifacts,
        present_artifacts=present_count,
        missing=missing,
        corrupted=corrupted,
        total_size_bytes=graph.total_size_bytes,
        reason_codes=sorted(set(reasons)),
        graph=graph,
    )


def verify_replay(
    store: ArtifactStore,
    *,
    original_payload: dict[str, Any],
    replay_simulation_ref: ArtifactID | ArtifactRef | None,
    config: VerificationConfig,
    original_reference_bindings: Mapping[str, ArtifactRef] | None = None,
) -> VerificationResult:
    """Compare original and replayed simulation outputs using the selected mode."""
    if config.mode == VerificationMode.SKIP:
        return VerificationResult(
            passed=False,
            mode=VerificationMode.SKIP,
            details={"reason": "verification_skipped"},
        )

    original_sim_ref = _extract_simulation_result_ref(original_payload)
    original_selector = _selected_replay_reference(
        original_reference_bindings, "artifact.simulation_result_ref", original_sim_ref
    )
    replay_id = (
        replay_simulation_ref.artifact_id
        if isinstance(replay_simulation_ref, ArtifactRef)
        else replay_simulation_ref
    )
    if config.mode == VerificationMode.BIT_EXACT:
        if original_sim_ref is None or replay_simulation_ref is None:
            return VerificationResult(
                passed=False,
                mode=VerificationMode.BIT_EXACT,
                details={"reason": "missing_simulation_result_ref"},
                original_ref=str(original_sim_ref) if original_sim_ref else None,
                replay_ref=str(replay_id) if replay_id else None,
            )
        passed = original_sim_ref == replay_id
        return VerificationResult(
            passed=passed,
            mode=VerificationMode.BIT_EXACT,
            details={"match": passed},
            original_ref=str(original_sim_ref),
            replay_ref=str(replay_id),
        )

    if original_sim_ref is None or original_selector is None or replay_simulation_ref is None:
        return VerificationResult(
            passed=False,
            mode=VerificationMode.CI_BOUNDED,
            details={
                "reason": "missing_simulation_result_ref",
                "scientific_qualification": "UNQUALIFIED",
            },
            original_ref=str(original_sim_ref) if original_sim_ref else None,
            replay_ref=str(replay_id) if replay_id else None,
        )

    tolerance = _finite_relative_tolerance(config.relative_tolerance)
    confidence = _finite_confidence_level(config.confidence_level)
    original_metrics = _load_metrics_values(store, original_selector)
    replay_metrics = _load_metrics_values(store, replay_simulation_ref)
    mismatches: dict[str, dict[str, Any]] = {}
    for key in sorted(set(original_metrics) | set(replay_metrics)):
        if key not in original_metrics or key not in replay_metrics:
            mismatches[key] = {"reason": "missing_key"}
            continue
        a_val = original_metrics[key]
        b_val = replay_metrics[key]
        if isinstance(a_val, (int, float)) and isinstance(b_val, (int, float)):
            baseline = abs(float(a_val))
            diff = abs(float(a_val) - float(b_val))
            relative = diff / baseline if baseline > 1e-12 else diff
            if relative > tolerance:
                mismatches[key] = {
                    "original": a_val,
                    "replay": b_val,
                    "relative_diff": relative,
                    "tolerance": tolerance,
                }
            continue
        if a_val != b_val:
            mismatches[key] = {
                "original": a_val,
                "replay": b_val,
                "reason": "non_numeric_mismatch",
            }

    return VerificationResult(
        passed=len(mismatches) == 0,
        mode=VerificationMode.CI_BOUNDED,
        details={
            "confidence_level": confidence,
            "scientific_qualification": "UNQUALIFIED",
            "mismatches": mismatches,
        },
        original_ref=str(original_sim_ref),
        replay_ref=str(replay_id),
    )


def _load_packet_payload(
    store: ArtifactStore, packet_ref: ArtifactID | ArtifactRef
) -> dict[str, Any]:
    from polisyos.core.artifacts import load_core_json_artifact

    payload = load_core_json_artifact(store, packet_ref)
    if not isinstance(payload, dict):
        raise ValueError(f"DecisionPacket payload must be object, got: {type(payload).__name__}")
    return payload


def _extract_payload_refs(payload: dict[str, Any]) -> list[tuple[str, ArtifactID]]:
    refs: list[tuple[str, ArtifactID]] = []
    for section_name, section_prefix in (("inputs", "input"), ("artifacts", "artifact")):
        section = payload.get(section_name)
        if not isinstance(section, dict):
            continue
        for role, value in section.items():
            artifact_id = try_parse_artifact_id(value)
            if artifact_id is None:
                continue
            refs.append((f"{section_prefix}.{role}", artifact_id))
    return refs


def _merge_graph(
    target: DependencyGraph,
    source: DependencyGraph,
    *,
    max_nodes: int,
    depth_offset: int,
) -> None:
    if len(target.nodes.keys() | source.nodes.keys()) > max_nodes:
        raise ValueError(f"Dependency graph exceeded max_nodes={max_nodes}")
    for hex_id, src_node in source.nodes.items():
        src_node = replace(src_node, depth=src_node.depth + depth_offset)
        dst_node = target.nodes.get(hex_id)
        if dst_node is None:
            target.nodes[hex_id] = src_node
            continue
        if src_node.status == NodeStatus.CORRUPTED or (
            dst_node.status == NodeStatus.MISSING_MANIFEST
            and dst_node.manifest_profile_sha256 is None
            and src_node.manifest_profile_sha256 is None
        ):
            target.nodes[hex_id] = src_node
            continue
        if (
            dst_node.status not in (NodeStatus.PRESENT, NodeStatus.CORRUPTED)
            and src_node.status == NodeStatus.PRESENT
        ):
            target.nodes[hex_id] = src_node
            continue
        if dst_node.role is None and src_node.role is not None:
            dst_node.role = src_node.role
    target.edges.extend(source.edges)


def _critical_roles(strategy: ReplayStrategy) -> frozenset[str]:
    if strategy == ReplayStrategy.FOUNDRY:
        return frozenset(
            {
                "artifact.exec_plan_ref",
                "artifact.lowered_ir_ref",
                "input.registry_bundle_ref",
                "input.input_bindings_ref",
            }
        )
    if strategy == ReplayStrategy.SCIENTIST:
        return frozenset(
            {
                "input.trinity_bundle_ref",
                "input.registry_bundle_ref",
                "input.input_bindings_ref",
            }
        )
    return frozenset()


def _resolve_role(node_role: str | None, payload_roles: set[str] | None) -> str:
    if payload_roles:
        return sorted(payload_roles)[0]
    return node_role or "unknown"


def _snapshot_presence_status(
    graph: DependencyGraph,
    roles_by_id: dict[str, set[str]],
    bindings: Mapping[str, ArtifactRef],
) -> dict[str, bool]:
    status = dict.fromkeys(_STATE_SOURCE_ROLES, False)
    for artifact_ref, roles in roles_by_id.items():
        artifact_id = ArtifactID.model_validate(artifact_ref)
        for role in roles:
            selected = bindings.get(role)
            if role in status and any(
                node.artifact_id == artifact_id
                and node.status == NodeStatus.PRESENT
                and (
                    selected is None
                    or node.manifest_profile_sha256 == selected.manifest_profile_sha256
                )
                for node in graph.nodes.values()
            ):
                status[role] = True
    return status


def _is_critical_role(
    role: str,
    *,
    strategy: ReplayStrategy,
    critical_roles: frozenset[str],
    snapshot_status: dict[str, bool],
) -> bool:
    if role in critical_roles:
        return True
    if role in _STATE_SOURCE_ROLES:
        return not any(snapshot_status.values())
    return strategy == ReplayStrategy.NONE


def _missing_required_roles(
    strategy: ReplayStrategy,
    payload_refs: list[tuple[str, ArtifactID]],
    snapshot_status: dict[str, bool],
) -> list[str]:
    roles_present = {role for role, _ in payload_refs}
    missing: list[str] = []
    if strategy == ReplayStrategy.FOUNDRY:
        for required in (
            "artifact.exec_plan_ref",
            "artifact.lowered_ir_ref",
            "input.registry_bundle_ref",
            "input.input_bindings_ref",
        ):
            if required not in roles_present:
                missing.append(f"missing_required_role:{required}")
    if strategy == ReplayStrategy.SCIENTIST:
        for required in (
            "input.trinity_bundle_ref",
            "input.registry_bundle_ref",
            "input.input_bindings_ref",
        ):
            if required not in roles_present:
                missing.append(f"missing_required_role:{required}")
    snapshot_roles_present = roles_present & _STATE_SOURCE_ROLES
    if strategy in (ReplayStrategy.FOUNDRY, ReplayStrategy.SCIENTIST):
        if not snapshot_roles_present:
            missing.append("missing_required_snapshot_ref")
        elif not any(snapshot_status.values()):
            missing.append("missing_all_snapshot_artifacts")
    return missing


def _extract_simulation_result_ref(payload: dict[str, Any]) -> ArtifactID | None:
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict):
        return None
    return try_parse_artifact_id(artifacts.get("simulation_result_ref"))


def _load_metrics_values(
    store: ArtifactStore, sim_ref: ArtifactID | ArtifactRef
) -> dict[str, float | int | str]:
    from polisyos.core.artifacts import load_core_json_artifact

    sim_payload = load_core_json_artifact(store, sim_ref)
    simulation_result = SimulationResult.model_validate(sim_payload)
    metrics_payload = load_core_json_artifact(store, simulation_result.metrics_ref)
    metrics = Metrics.model_validate(metrics_payload)
    return dict(metrics.values)


__all__ = [
    "CompletenessLevel",
    "CompletenessReport",
    "MissingArtifact",
    "ReplayBundleMeasurement",
    "ReplayPlan",
    "ReplayStrategy",
    "SeedResolution",
    "VerificationConfig",
    "VerificationMode",
    "VerificationResult",
    "build_replay_plan",
    "compare_current_environment",
    "completeness_check",
    "determine_replay_strategy",
    "measure_replayable_audit_bundle",
    "normalize_artifact_id",
    "resolve_effective_seed",
    "set_global_seeds",
    "try_parse_artifact_id",
    "verify_replay",
]
