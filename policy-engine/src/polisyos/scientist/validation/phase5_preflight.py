"""Phase-5 fail-closed validation preflight for analyst-facing artifacts."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.ir import CanonSpec, to_canonical_bytes
from polisyos.ir.analytics import ExplanationBundleRef
from polisyos.ir.governance.validation import (
    Phase5ArtifactIdentity,
    Phase5Currentness,
    Phase5GateComponent,
    Phase5InvocationBasis,
    Phase5ReissueComparison,
    Phase5ReissueStatus,
    Phase5SelectedInput,
    Phase5ValidationBasis,
    ValidationReport,
    load_validation_report,
    persist_validation_report,
)
from polisyos.ir.registry import ValidationReportRef
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DRIFT_READINESS_REF,
    ARTIFACT_EXPLANATION_BUNDLE_REF,
    ARTIFACT_FAIRNESS_AUDIT_REPORT_REF,
    ARTIFACT_JUDGE_VERDICT_REF,
    ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
    ARTIFACT_SHIFT_DIAGNOSTIC_REPORT_REF,
    ARTIFACT_VALIDATION_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome
from polisyos.scientist.orchestration.engine.state import ExperimentState

if TYPE_CHECKING:
    from polisyos.scientist.validation.fairness_audit import FairnessIntersectionRequirement

PHASE5_RULE_VERSION = "phase5.publication-rules.v1"
PHASE5_TAXONOMY_VERSION = "phase5.evidence-taxonomy.v1"
PHASE5_SOURCE_BASIS_ID = "phase5.preflight-state-projection.v2"
FAIRNESS_INTERSECTION_REQUIREMENTS_PARAM = "fairness_intersection_requirements"
_UNSET_TARGET_PAYLOAD = object()

_BLOCKING_STATUSES = {"fail", "blocked", "not_run"}
_READINESS_ORDER: dict[str, int] = {
    "ready": 0,
    "monitor": 1,
    "restricted": 2,
    "blocked": 3,
}
_JUDGES = {
    "structural",
    "statistical",
    "robustness",
    "governance",
    "reproducibility",
    "compute",
}
_SENSITIVITY_BUNDLE_KIND = "scientist.sensitivity_analysis_bundle"
_SENSITIVITY_RESULT_KIND = "ir.sensitivity_result"
_SENSITIVITY_KINDS = (_SENSITIVITY_BUNDLE_KIND, _SENSITIVITY_RESULT_KIND)
_SENSITIVITY_KIND_BY_ROLE = {
    ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF: _SENSITIVITY_BUNDLE_KIND,
    ARTIFACT_SENSITIVITY_RESULT_REF: _SENSITIVITY_RESULT_KIND,
}
_E_VALUE_RESULT_FIELDS = {"evalue", "evaluecilower", "evalueresult"}
_PHASE5_REF_KEYS = {
    ARTIFACT_FAIRNESS_AUDIT_REPORT_REF,
    ARTIFACT_SHIFT_DIAGNOSTIC_REPORT_REF,
    ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF,
    ARTIFACT_EXPLANATION_BUNDLE_REF,
    ARTIFACT_JUDGE_VERDICT_REF,
    ARTIFACT_DRIFT_READINESS_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
    "advisor_consensus_ref",
    "cross_method_consensus_ref",
    "method_advisor_result_ref",
    "prediction_result_ref",
    "prediction_interval_result_ref",
    "prediction_set_result_ref",
    "posterior_result_ref",
}
_PHASE5_REF_HINTS = (
    "advisor",
    "consensus",
    "coverage",
    "drift",
    "explanation",
    "fairness",
    "judge",
    "multimodality",
    "posterior",
    "prediction",
    "prior",
    "readiness",
    "recommendation",
    "sensitivity",
    "shift",
)


class Phase5PublicationNode:
    """Reissue under a live Engine attempt even when the target itself is reusable."""

    def validate_cache_hit(
        self, ctx: ExecutionContext, state: ExperimentState, cached_outcome: NodeOutcome
    ) -> bool:
        """Require node execution so cached authority cannot escape rule replay."""
        return False


@dataclass(frozen=True)
class Phase5ArtifactPreflightInput:
    """Inputs for one analyst-facing artifact publication preflight."""

    artifact_ref: ArtifactRef | ExplanationBundleRef | str | None = None
    artifact_kind: str | None = None
    artifact_payload: Any | None = None
    generated_for: str | None = None
    analyst_facing: bool = True
    advisor_result: Any | None = None
    base_readiness: Literal["ready", "monitor", "restricted", "blocked"] = "ready"
    fairness_intersection_requirements: tuple[FairnessIntersectionRequirement, ...] = ()


@dataclass(frozen=True)
class Phase5PublicationResult:
    """Persisted Phase-5 verdict for an artifact publication attempt."""

    validation_report: ValidationReport
    validation_ref: ValidationReportRef
    judge_verdict: Any | None = None
    judge_verdict_ref: ArtifactRef | None = None
    publishable: bool = False
    readiness: str = "blocked"
    blocked_reason: str | None = None
    currentness: Phase5Currentness = "not_established"
    reissue_comparison: Phase5ReissueStatus = "not_requested"


@dataclass(frozen=True)
class Phase5EvidenceBundle:
    """Normalized evidence payloads and ref-resolution diagnostics."""

    payload: dict[str, Any]
    loaded_refs: tuple[str, ...] = ()
    failed_refs: tuple[str, ...] = ()
    selected_inputs: tuple[Phase5SelectedInput, ...] = ()
    target: Phase5SelectedInput | None = None
    target_payload: Any | None = None
    target_canon_spec: CanonSpec | None = None


@dataclass(frozen=True)
class _Phase5RefCandidate:
    """Keep the selected reference intact until its artifact reader resolves it."""

    reference: Any
    ref_text: str
    expected_kind: str | None = None


_FairnessRequirementKey = tuple[str, str, str, tuple[str, ...]]


@dataclass(frozen=True)
class _FairnessIntersectionAssessment:
    """Separate complete comparisons, unavailable coverage, and adverse results."""

    evaluated: frozenset[_FairnessRequirementKey] = frozenset()
    unavailable: frozenset[_FairnessRequirementKey] = frozenset()
    blocking_adverse: frozenset[_FairnessRequirementKey] = frozenset()
    advisory_adverse: frozenset[_FairnessRequirementKey] = frozenset()
    uncertain: frozenset[_FairnessRequirementKey] = frozenset()


class Phase5ValidationBlocked(RuntimeError):
    """Raised when an analyst-facing artifact fails the Phase-5 preflight."""

    def __init__(self, report: ValidationReport) -> None:
        self.report = report
        super().__init__(report.error_summary)


def fairness_intersection_requirements_for_state(
    state: ExperimentState,
) -> tuple[FairnessIntersectionRequirement, ...]:
    """Resolve explicit, source-bound intersection requirements from workflow state.

    The state parameter is a typed boundary serialized as JSON by workflow callers.
    No requirement is inferred from policy prose, frame attributes, or protected
    column names. A malformed or ambiguous declaration fails closed at the owner.
    """
    raw_requirements = state.params.get(FAIRNESS_INTERSECTION_REQUIREMENTS_PARAM, ())
    if not isinstance(raw_requirements, Sequence) or isinstance(raw_requirements, (str, bytes)):
        raise ValueError("fairness_intersection_requirements_must_be_a_sequence")

    from polisyos.scientist.validation.fairness_audit import FairnessIntersectionRequirement

    requirements: list[FairnessIntersectionRequirement] = []
    seen_sources: set[tuple[str, str, str]] = set()
    for raw_requirement in raw_requirements:
        requirement = (
            raw_requirement
            if isinstance(raw_requirement, FairnessIntersectionRequirement)
            else FairnessIntersectionRequirement.model_validate(raw_requirement)
        )
        source_identity = (
            requirement.source,
            requirement.requirement_id,
            requirement.source_ref,
        )
        if source_identity in seen_sources:
            raise ValueError("fairness_intersection_requirement_source_identity_duplicated")
        seen_sources.add(source_identity)
        requirements.append(requirement)
    return tuple(requirements)


def build_phase5_validation_report(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    artifact_ref: ArtifactRef | ExplanationBundleRef | str | None = None,
    artifact_payload: Any | None = None,
    artifact_kind: str | None = None,
    advisor_result: Any | None = None,
    base_readiness: Literal["ready", "monitor", "restricted", "blocked"] = "ready",
    generated_for: str | None = None,
    analyst_facing: bool = False,
    explicit_judge_verdict_ref: str | None = None,
    target_payload_for_basis: Any = _UNSET_TARGET_PAYLOAD,
    reissue_comparison: Phase5ReissueComparison | None = None,
    evaluated_judges: Any | None = None,
    judge_inputs: tuple[Phase5SelectedInput, ...] = (),
    fairness_intersection_requirements: Sequence[FairnessIntersectionRequirement] = (),
) -> ValidationReport:
    """Build the current owner-bound ValidationReport v3 evidence bundle for Phase 5."""

    evidence = collect_phase5_evidence(
        ctx,
        state,
        artifact_ref=artifact_ref,
        artifact_payload=artifact_payload,
        artifact_kind=artifact_kind,
        issuing_judgment=evaluated_judges is not None,
    )
    if judge_inputs:
        evidence = replace(evidence, selected_inputs=(*evidence.selected_inputs, *judge_inputs))
    payload = evidence.payload
    all_mappings = list(_walk_mappings(payload))
    components = [
        _evidence_resolution_component(evidence),
        _prior_sensitivity_component(all_mappings),
        _multimodality_component(all_mappings),
        _conditional_coverage_component(all_mappings),
        _shift_component(payload, all_mappings),
        _explanation_component(all_mappings),
        _fairness_component(
            ctx,
            state,
            payload,
            all_mappings,
            fairness_intersection_requirements,
        ),
        _sensitivity_component(all_mappings),
        _drift_component(all_mappings),
        _advisor_component(state, payload, advisor_result),
        _six_judges_component(
            state, payload, all_mappings, analyst_facing=analyst_facing, evaluated=evaluated_judges
        ),
    ]

    readiness = _resolve_readiness(base_readiness, components)
    gate_failures = _gate_failures(components)
    verdict = _resolve_verdict(components, readiness)
    artifact_ref_text = _artifact_ref_to_text(artifact_ref)
    evidence_refs = sorted(
        {ref for component in components for ref in component.evidence_refs if ref}
    )
    judge_verdict_ref = explicit_judge_verdict_ref or _first_present_string(
        payload.get("judge_verdict_ref"),
        state.artifacts_index.get(ARTIFACT_JUDGE_VERDICT_REF),
        state.reports_index.get(ARTIFACT_JUDGE_VERDICT_REF),
    )
    advisor_consensus = _advisor_consensus_payload(payload, advisor_result)
    basis_target_payload = (
        artifact_payload
        if target_payload_for_basis is _UNSET_TARGET_PAYLOAD
        else target_payload_for_basis
    )
    phase5_basis = _build_phase5_validation_basis(
        ctx,
        state,
        evidence,
        candidate_target_payload=basis_target_payload,
    )
    error_summary = _summary(verdict, readiness, gate_failures)
    if phase5_basis.assessment == "not_established":
        error_summary = (
            f"{error_summary} Phase-5 source currentness is not established: "
            f"{phase5_basis.reason_code}."
        )

    return ValidationReport(
        error_summary=error_summary,
        issues=[],
        verdict=verdict,
        readiness=readiness,
        artifact_ref=artifact_ref_text,
        artifact_kind=artifact_kind,
        phase5_components=components,
        phase5_basis=phase5_basis,
        phase5_reissue=reissue_comparison or Phase5ReissueComparison(),
        gate_failures=gate_failures,
        evidence_refs=evidence_refs,
        judge_verdict_ref=judge_verdict_ref,
        advisor_consensus=advisor_consensus,
        fairness_audit=_first_fairness_audit_payload(all_mappings),
        normalized_payload={
            "phase5": {
                "component_count": len(components),
                "loaded_evidence_refs": list(evidence.loaded_refs),
                "failed_evidence_refs": list(evidence.failed_refs),
                "blocking_component_names": [
                    component.name
                    for component in components
                    if component.required and component.status in _BLOCKING_STATUSES
                ],
            }
        },
        generated_for=generated_for,
    )


def collect_phase5_evidence(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    artifact_ref: ArtifactRef | ExplanationBundleRef | str | None = None,
    artifact_payload: Any | None = None,
    artifact_kind: str | None = None,
    issuing_judgment: bool = False,
) -> Phase5EvidenceBundle:
    """Load Phase-5 evidence refs and project them into one validation payload."""

    payload = _as_mapping(artifact_payload)
    evidence_records: list[dict[str, Any]] = []
    loaded_refs: list[str] = []
    failed_refs: list[str] = []
    candidates: dict[str, _Phase5RefCandidate] = {}
    conflicting_roles: list[str] = []
    selected_inputs: list[Phase5SelectedInput] = []
    target_binding: Phase5SelectedInput | None = None
    selected_target_payload: Any | None = None
    target_canon_spec: CanonSpec | None = None
    expected_target_kind = (
        "scientist.explanation_bundle"
        if artifact_kind == "scientist.explanation_bundle"
        else _expected_phase5_ref_kind("target_artifact", artifact_ref)
    )

    target_record = _phase5_source_record(
        "target_artifact", payload, artifact_kind or _reference_kind(artifact_ref)
    )
    if payload and target_record.get("artifact_kind") in _SENSITIVITY_KINDS:
        evidence_records.append(target_record)
    _add_ref_candidate(
        candidates,
        "target_artifact",
        artifact_ref,
        expected_kind=expected_target_kind,
        conflicting_roles=conflicting_roles,
    )
    for index in (state.artifacts_index, state.reports_index):
        for key, ref in index.items():
            if _is_phase5_ref_key(key):
                # Previous output remains a selected, checked audit input. Only
                # the fresh verdict in this attempt can fill the decision role.
                role = (
                    "prior_judge_verdict_audit"
                    if issuing_judgment and key == ARTIFACT_JUDGE_VERDICT_REF
                    else key
                )
                _add_ref_candidate(
                    candidates,
                    role,
                    ref,
                    expected_kind=_expected_phase5_ref_kind(key, ref),
                    conflicting_roles=conflicting_roles,
                )
    for key, value in payload.items():
        if _is_phase5_ref_key(key):
            _add_ref_candidate(
                candidates,
                key,
                value,
                expected_kind=_expected_phase5_ref_kind(key, value),
                conflicting_roles=conflicting_roles,
            )
    for key, value in state.params.items():
        if key in {
            "judge_verdict",
            "phase5_judge_verdict",
            "method_advisor",
            "method_advisor_result",
            "advisor_result",
            "cross_method_consensus",
            "advisor_consensus",
            "ddm_readiness",
            "drift_readiness",
        }:
            evidence_records.append(
                {
                    "kind": f"phase5.state_param.{key}",
                    "payload": _as_mapping(value) or value,
                }
            )

    for role, reference in _collect_phase5_ref_candidates(payload):
        _add_ref_candidate(
            candidates,
            role,
            reference,
            expected_kind=_expected_phase5_ref_kind(role, reference),
            conflicting_roles=conflicting_roles,
        )

    for role, candidate in sorted(candidates.items()):
        loaded_kind = None
        if candidate.expected_kind == "scientist.explanation_bundle":
            try:
                loaded, selected_input, canon_spec = _load_explanation_bundle_payload(
                    ctx, candidate.reference, role=role
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                failed_refs.append(f"{candidate.ref_text} ({exc})")
                continue
        else:
            loaded_source = _load_ref_payload(
                ctx, candidate, role=role, identify_target=role == "target_artifact"
            )
            if loaded_source is None:
                if _ctx_store(ctx) is not None:
                    failed_refs.append(candidate.ref_text)
                continue
            loaded, loaded_kind, selected_input, canon_spec = loaded_source
        loaded_refs.append(candidate.ref_text)
        if selected_input is None:
            failed_refs.append(f"{role} (phase5_selected_input_profile_not_established)")
        if role == "target_artifact":
            if selected_input is not None:
                if target_binding is not None and target_binding != selected_input:
                    failed_refs.append("target_artifact (conflicting_selected_views)")
                target_binding = selected_input
            selected_target_payload = loaded
            target_canon_spec = canon_spec
        elif selected_input is not None:
            selected_inputs.append(selected_input)
        if role == "prior_judge_verdict_audit":
            continue
        record = _phase5_source_record(
            role,
            loaded,
            loaded_kind,
            _reference_kind(candidate.reference),
            artifact_kind if role == "target_artifact" else None,
            ref_text=candidate.ref_text,
        )
        if candidate.expected_kind == "scientist.explanation_bundle":
            record["selected_artifact_ref"] = _reference_payload(candidate.reference)
        evidence_records.append(record)

    failed_refs.extend(
        f"{role} (conflicting_selected_refs)" for role in sorted(set(conflicting_roles))
    )
    if evidence_records:
        payload = dict(payload)
        payload["_phase5_evidence"] = evidence_records
    return Phase5EvidenceBundle(
        payload=payload,
        loaded_refs=tuple(dict.fromkeys(loaded_refs)),
        failed_refs=tuple(dict.fromkeys(failed_refs)),
        selected_inputs=tuple(
            sorted(selected_inputs, key=lambda item: (item.role, item.artifact.artifact_id))
        ),
        target=target_binding,
        target_payload=selected_target_payload,
        target_canon_spec=target_canon_spec,
    )


def _phase5_source_record(
    role: str, payload: Any, *known_kinds: str | None, ref_text: str | None = None
) -> dict[str, Any]:
    record = {
        "kind": "phase5.loaded_evidence" if ref_text is not None else "phase5.inline_evidence",
        "role": role,
        "payload": payload,
    }
    if ref_text is not None:
        record["artifact_ref"] = ref_text
    for kind in (*known_kinds, _reference_kind(payload), _SENSITIVITY_KIND_BY_ROLE.get(role)):
        if kind in _SENSITIVITY_KINDS:
            record["artifact_kind"] = kind
            break
    return record


def _phase5_payload_sha256(payload: Any, canon_spec: CanonSpec | None = None) -> str | None:
    """Hash one canonical payload without claiming its source or authority."""
    if payload is None:
        return None
    try:
        # Match the producer's canonical encoding, including omission rules
        # for optional model fields. A JSON view may have different bytes.
        encoded = to_canonical_bytes(
            payload,
            canon_spec or CanonSpec(forbid_floats=False),
        )
    except (TypeError, ValueError):
        return None
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _phase5_reference_payload(reference: Any) -> Any:
    """Canonicalize selected refs to JSON-safe values for source-state hashing."""
    model_dump = getattr(reference, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json", exclude_none=False)
    if isinstance(reference, Mapping):
        return dict(reference)
    return reference


def _phase5_state_sha256(state: ExperimentState) -> str | None:
    """Bind all state fields and reference maps this preflight actually consumes."""
    try:
        payload = {
            "params": state.params,
            "artifacts_index": {
                key: _phase5_reference_payload(ref)
                for key, ref in sorted(state.artifacts_index.items())
                if _is_phase5_ref_key(key)
            },
            "reports_index": {
                key: _phase5_reference_payload(ref)
                for key, ref in sorted(state.reports_index.items())
                if _is_phase5_ref_key(key)
            },
        }
    except (AttributeError, TypeError, ValueError):
        return None
    return _phase5_payload_sha256(payload, CanonSpec(forbid_floats=False))


def _capture_phase5_invocation(
    ctx: ExecutionContext,
    state: ExperimentState,
) -> tuple[Phase5InvocationBasis | None, tuple[Phase5SelectedInput, ...], str | None]:
    """Capture and validate the live Engine attempt that is producing this report."""
    binding = getattr(ctx, "_engine_invocation", None)
    if binding is None:
        return None, (), "phase5_engine_attempt_not_established"
    try:
        from polisyos.scientist.orchestration.engine.context import (
            _EngineInvocationBinding,
            _load_engine_owned_invocation_input_state,
        )

        if type(binding) is not _EngineInvocationBinding:
            return None, (), "phase5_engine_invocation_binding_invalid"
        run = ctx.run
        if (
            binding.run_id != run.run_manifest.run_id
            or state.run_id != binding.run_id
            or binding.basis_ref.manifest_profile_sha256 is None
        ):
            return None, (), "phase5_engine_invocation_scope_mismatch"
        attempts = run.read_runtime_invocation_attempts()
        matches = [
            item
            for item in attempts
            if item.basis.attempt_id == binding.attempt_id and item.basis_ref == binding.basis_ref
        ]
        if len(matches) != 1:
            return None, (), "phase5_engine_attempt_not_owner_linked"
        attempt = matches[0]
        basis = attempt.basis
        if basis.run_id != state.run_id or attempt.outcome is not None:
            return None, (), "phase5_engine_attempt_not_active"
        if _load_engine_owned_invocation_input_state(ctx, state) is None:
            return None, (), "phase5_engine_attempt_input_state_not_established"
        selected = (
            _phase5_selected_input_from_ref(ctx, binding.basis_ref, "engine_attempt_basis"),
            _phase5_selected_input_from_ref(ctx, basis.workflow_spec_ref, "engine_workflow_spec"),
            _phase5_selected_input_from_ref(ctx, basis.input_state_ref, "engine_input_state"),
        )
        invocation = Phase5InvocationBasis(
            run_id=basis.run_id,
            attempt_id=basis.attempt_id,
            attempt_basis=selected[0],
            workflow_spec=selected[1],
            input_state=selected[2],
            node_alias=basis.node_alias,
            component_id=basis.component_id,
            source_basis_id=PHASE5_SOURCE_BASIS_ID,
        )
        return invocation, selected, None
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None, (), "phase5_engine_attempt_basis_unavailable"


def _phase5_selected_input_from_ref(
    ctx: ExecutionContext,
    reference: ArtifactRef,
    role: str,
) -> Phase5SelectedInput:
    manifest, selected_ref, _canon_spec = _resolve_selected_input(ctx, reference, role=role)
    return _phase5_selected_input(role, manifest, selected_ref)


def _build_phase5_validation_basis(
    ctx: ExecutionContext,
    state: ExperimentState,
    evidence: Phase5EvidenceBundle,
    *,
    candidate_target_payload: Any,
) -> Phase5ValidationBasis:
    """Record exact selected target/evidence and current Engine/rule/time basis."""
    limitations: list[str] = []
    target = evidence.target
    inline_target_hash = _phase5_payload_sha256(
        candidate_target_payload,
        evidence.target_canon_spec,
    )
    if target is None:
        limitations.append("phase5_target_ref_not_established")
    elif inline_target_hash is not None and inline_target_hash != target.payload_sha256:
        limitations.append("phase5_target_payload_ref_mismatch")
    if evidence.failed_refs:
        limitations.append("phase5_selected_input_resolution_incomplete")
    state_hash = _phase5_state_sha256(state)
    if state_hash is None:
        limitations.append("phase5_source_state_hash_unavailable")
    invocation, invocation_inputs, invocation_reason = _capture_phase5_invocation(ctx, state)
    if invocation_reason is not None:
        limitations.append(invocation_reason)
    selected_inputs = tuple(
        sorted(
            (*evidence.selected_inputs, *invocation_inputs),
            key=lambda item: (item.role, item.artifact.artifact_id),
        )
    )
    reason_code = limitations[0] if limitations else None
    return Phase5ValidationBasis(
        assessment="recomputed" if not limitations else "not_established",
        reason_code=reason_code,
        limitation_codes=limitations,
        rule_version=PHASE5_RULE_VERSION,
        taxonomy_version=PHASE5_TAXONOMY_VERSION,
        evaluated_at=datetime.now(UTC).isoformat(),
        target=target,
        candidate_target_payload_sha256=inline_target_hash,
        inline_target_payload_sha256=inline_target_hash if target is None else None,
        selected_inputs=list(selected_inputs),
        source_state_sha256=state_hash,
        invocation=invocation,
    )


def run_phase5_artifact_preflight(
    ctx: ExecutionContext,
    state: ExperimentState,
    preflight_input: Phase5ArtifactPreflightInput,
) -> Phase5PublicationResult:
    """Recompute and persist one current Phase-5 report for selected inputs."""
    return _run_phase5_artifact_preflight(ctx, state, preflight_input)


def reissue_phase5_artifact_preflight(
    ctx: ExecutionContext,
    state: ExperimentState,
    preflight_input: Phase5ArtifactPreflightInput,
    *,
    previous_ref: ValidationReportRef | None = None,
) -> Phase5PublicationResult:
    """Recompute a fresh report; the previous report contributes audit history only."""
    if previous_ref is None:
        return run_phase5_artifact_preflight(ctx, state, preflight_input)

    prior_report: ValidationReport | None = None
    prior_identity: Phase5ArtifactIdentity | None = None
    prior_basis_unestablished = True
    try:
        if previous_ref.manifest_profile_sha256 is None:
            raise ValueError("phase5_prior_report_profile_not_established")
        prior_selected = _phase5_selected_input_from_ref(ctx, previous_ref, "prior_phase5_report")
        prior_ref = ValidationReportRef.model_validate(
            {
                "artifact_id": prior_selected.artifact.artifact_id,
                "kind": prior_selected.artifact.kind,
                "media_type": prior_selected.artifact.media_type,
                "manifest_profile_sha256": prior_selected.artifact.manifest_profile_sha256,
            }
        )
        prior_report = load_validation_report(_ensure_ir_artifact_store(ctx.store), prior_ref)
        prior_identity = prior_selected.artifact
        prior_basis_unestablished = False
    except Exception:
        # A prior result can never supply the fresh verdict. Retain this as a
        # comparison limitation and run the current producer independently.
        prior_report = None
        prior_identity = None

    return _run_phase5_artifact_preflight(
        ctx,
        state,
        preflight_input,
        previous_report=prior_report,
        previous_identity=prior_identity,
        prior_basis_unestablished=prior_basis_unestablished,
    )


def selected_phase5_validation_report_for_target(
    ctx: ExecutionContext,
    state: ExperimentState,
    target_ref: ArtifactRef,
) -> ValidationReportRef | None:
    """Select only an owner-loaded current-schema report for the exact target view."""
    selected_report = state.artifacts_index.get(ARTIFACT_VALIDATION_REPORT_REF)
    if (
        selected_report is None
        or target_ref.manifest_profile_sha256 is None
        or getattr(selected_report, "manifest_profile_sha256", None) is None
    ):
        return None
    try:
        target = _phase5_selected_input_from_ref(ctx, target_ref, "target_artifact")
        prior = _phase5_selected_input_from_ref(ctx, selected_report, "prior_phase5_report")
        if prior.artifact.manifest_profile_sha256 is None:
            return None
        prior_ref = ValidationReportRef.model_validate(
            {
                "artifact_id": prior.artifact.artifact_id,
                "kind": prior.artifact.kind,
                "media_type": prior.artifact.media_type,
                "manifest_profile_sha256": prior.artifact.manifest_profile_sha256,
            }
        )
        report = load_validation_report(_ensure_ir_artifact_store(ctx.store), prior_ref)
    except Exception:
        return None
    basis = report.phase5_basis
    if (
        basis is None
        or basis.assessment != "recomputed"
        or basis.target is None
        or basis.target.artifact != target.artifact
        or basis.target.payload_sha256 != target.payload_sha256
    ):
        return None
    return prior_ref


def _run_phase5_artifact_preflight(
    ctx: ExecutionContext,
    state: ExperimentState,
    preflight_input: Phase5ArtifactPreflightInput,
    *,
    previous_report: ValidationReport | None = None,
    previous_identity: Phase5ArtifactIdentity | None = None,
    prior_basis_unestablished: bool = False,
) -> Phase5PublicationResult:
    """Run, compare, persist, then reload one fresh Phase-5 result."""
    payload = _as_mapping(preflight_input.artifact_payload)
    judge_verdict = None
    judge_verdict_ref = None
    judge_inputs: tuple[Phase5SelectedInput, ...] = ()
    if preflight_input.analyst_facing:
        judge_verdict, judge_verdict_ref, judge_inputs = _phase5_judge_verdict(
            ctx, state, preflight_input
        )
        payload = dict(payload)
        payload["judge_verdict"] = _as_mapping(judge_verdict)
        if judge_verdict_ref is not None:
            payload["judge_verdict_ref"] = _reference_payload(judge_verdict_ref)
        payload["requires_six_judges"] = True

    report = build_phase5_validation_report(
        ctx,
        state,
        artifact_ref=preflight_input.artifact_ref,
        artifact_payload=payload,
        artifact_kind=preflight_input.artifact_kind,
        advisor_result=preflight_input.advisor_result,
        base_readiness=preflight_input.base_readiness,
        generated_for=preflight_input.generated_for or preflight_input.artifact_kind,
        analyst_facing=preflight_input.analyst_facing,
        explicit_judge_verdict_ref=(
            str(judge_verdict_ref.artifact_id) if judge_verdict_ref is not None else None
        ),
        target_payload_for_basis=preflight_input.artifact_payload,
        evaluated_judges=judge_verdict,
        judge_inputs=judge_inputs,
        fairness_intersection_requirements=preflight_input.fairness_intersection_requirements,
    )
    comparison = _compare_phase5_reissue(
        previous_report,
        report,
        prior_identity=previous_identity,
        prior_basis_unestablished=prior_basis_unestablished,
    )
    report = report.model_copy(update={"phase5_reissue": comparison})

    ir_store = _ensure_ir_artifact_store(ctx.store)
    validation_ref = persist_validation_report(
        ir_store,
        report,
        inputs=_input_refs_for_publication(report.phase5_basis, previous_identity),
    )
    validation_report = load_validation_report(ir_store, validation_ref)
    basis = validation_report.phase5_basis
    currentness: Phase5Currentness = basis.assessment if basis is not None else "not_established"
    publishable = (
        currentness == "recomputed"
        and validation_report.verdict not in {"fail", "blocked"}
        and validation_report.readiness not in {"restricted", "blocked"}
    )
    blocked_reason = None
    if not publishable:
        blocked_reason = (
            "; ".join(basis.limitation_codes)
            if basis is not None and basis.assessment == "not_established"
            else validation_report.error_summary
        )
    return Phase5PublicationResult(
        validation_report=validation_report,
        validation_ref=validation_ref,
        judge_verdict=judge_verdict,
        judge_verdict_ref=judge_verdict_ref,
        publishable=publishable,
        readiness=validation_report.readiness,
        blocked_reason=blocked_reason,
        currentness=currentness,
        reissue_comparison=comparison.status,
    )


def _compare_phase5_reissue(
    previous_report: ValidationReport | None,
    fresh_report: ValidationReport,
    *,
    prior_identity: Phase5ArtifactIdentity | None,
    prior_basis_unestablished: bool,
) -> Phase5ReissueComparison:
    """Classify a fresh reissue without allowing prior verdicts to affect it."""
    if previous_report is None and not prior_basis_unestablished:
        return Phase5ReissueComparison()
    current = fresh_report.phase5_basis
    prior = previous_report.phase5_basis if previous_report is not None else None
    prior_rule = prior.rule_version if prior is not None else None
    prior_taxonomy = prior.taxonomy_version if prior is not None else None
    if prior_basis_unestablished or prior is None or prior.assessment != "recomputed":
        status: Phase5ReissueStatus = "prior_basis_unestablished"
    elif current is None or current.assessment != "recomputed":
        status = "reissue_basis_not_established"
    elif (
        prior.target is None
        or current.target is None
        or prior.target.artifact != current.target.artifact
        or prior.target.payload_sha256 != current.target.payload_sha256
    ):
        status = "prior_target_mismatch"
    else:
        prior_evidence = [
            item.model_dump(mode="json")
            for item in prior.selected_inputs
            if not item.role.startswith("engine_")
        ]
        current_evidence = [
            item.model_dump(mode="json")
            for item in current.selected_inputs
            if not item.role.startswith("engine_")
        ]
        same_inputs = (
            prior_evidence == current_evidence
            and prior.source_state_sha256 == current.source_state_sha256
        )
        if not same_inputs:
            status = "input_basis_changed"
        elif (
            prior.rule_version != current.rule_version
            or prior.taxonomy_version != current.taxonomy_version
        ):
            status = "rules_changed_same_inputs"
        else:
            status = "same_rules_same_inputs"
    return Phase5ReissueComparison(
        status=status,
        prior_report=prior_identity,
        prior_rule_version=prior_rule,
        prior_taxonomy_version=prior_taxonomy,
    )


def enforce_phase5_publication(
    result: Phase5PublicationResult,
    *,
    ctx: ExecutionContext | None = None,
    state: ExperimentState | None = None,
    target_ref: ArtifactRef | None = None,
) -> Phase5PublicationResult:
    """Reopen the bound verdict in its active attempt; never promote a detached result."""
    report = result.validation_report
    if not result.publishable or result.currentness != "recomputed":
        raise Phase5ValidationBlocked(report)
    if ctx is None or state is None or target_ref is None:
        raise Phase5ValidationBlocked(report)
    try:
        actual = load_validation_report(_ensure_ir_artifact_store(ctx.store), result.validation_ref)
        basis = actual.phase5_basis
        invocation, _, reason = _capture_phase5_invocation(ctx, state)
        if (
            actual != report
            or basis is None
            or basis.assessment != "recomputed"
            or basis.rule_version != PHASE5_RULE_VERSION
            or basis.taxonomy_version != PHASE5_TAXONOMY_VERSION
            or basis.source_state_sha256 != _phase5_state_sha256(state)
            or reason is not None
            or invocation is None
            or basis.invocation != invocation
            or basis.target != _phase5_selected_input_from_ref(ctx, target_ref, "target_artifact")
            or actual.verdict not in {"pass", "warn"}
            or actual.readiness not in {"ready", "monitor"}
            or actual.gate_failures
            or _resolve_verdict(actual.phase5_components, actual.readiness) != actual.verdict
        ):
            raise Phase5ValidationBlocked(report)
    except (AttributeError, OSError, TypeError, ValueError, KeyError) as exc:
        raise Phase5ValidationBlocked(report) from exc
    return result


def enforce_phase5_validation_report(report: ValidationReport) -> ValidationReport:
    """Refuse status-only reports because a DTO alone cannot establish live currentness."""
    raise Phase5ValidationBlocked(report)


def _evidence_resolution_component(evidence: Phase5EvidenceBundle) -> Phase5GateComponent:
    if not evidence.failed_refs:
        return _component(
            "evidence_resolution",
            "pass",
            required=True,
            evidence_refs=evidence.loaded_refs,
            summary="Phase-5 evidence refs loaded.",
        )
    return _component(
        "evidence_resolution",
        "blocked",
        required=True,
        evidence_refs=evidence.loaded_refs,
        blockers=[
            "Phase-5 referenced evidence could not be loaded: " + ", ".join(evidence.failed_refs)
        ],
    )


def _prior_sensitivity_component(mappings: Iterable[Mapping[str, Any]]) -> Phase5GateComponent:
    records = [record for record in mappings if "prior_sensitivity" in record]
    if not records:
        return _component(
            "prior_sensitivity",
            "not_applicable",
            required=False,
            summary="No Bayesian posterior prior-sensitivity claim found.",
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    for record in records:
        prior = _as_mapping(record.get("prior_sensitivity"))
        evidence_refs.extend(_collect_ref_strings(prior))
        status = _norm_status(prior.get("status") or prior.get("gate_status"))
        if status in {"not_run", "not_requested", "missing"}:
            blockers.append("Prior-sensitivity checks were not run.")
        elif status in {"fail", "failed", "blocked", "refuse"}:
            blockers.append(f"Prior-sensitivity status is {status}.")
        requested = _tier_value(
            prior.get("readiness_tier_requested")
            or prior.get("requested_tier")
            or prior.get("required_tier")
        )
        achieved = _tier_value(
            prior.get("readiness_tier_achieved")
            or prior.get("achieved_tier")
            or prior.get("readiness_tier")
        )
        if requested is not None and achieved is not None and achieved < requested:
            blockers.append("Requested prior-sensitivity tier was not achieved.")
        if status in {"warn", "warning", "partial"}:
            warnings.append("Prior-sensitivity checks completed with warnings.")
    return _component(
        "prior_sensitivity",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _multimodality_component(mappings: Iterable[Mapping[str, Any]]) -> Phase5GateComponent:
    records = [record for record in mappings if "multimodality_status" in record]
    if not records:
        return _component(
            "multimodality",
            "not_applicable",
            required=False,
            summary="No posterior multimodality claim found.",
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    for record in records:
        status_payload = _as_mapping(record.get("multimodality_status"))
        evidence_refs.extend(_collect_ref_strings(status_payload))
        status = _norm_status(
            status_payload.get("status") or status_payload.get("posterior_readiness")
        )
        mode = _norm_status(status_payload.get("mode") or status_payload.get("classification"))
        downgrade = _as_mapping(status_payload.get("downgrade"))
        readiness = _norm_status(downgrade.get("posterior_readiness"))
        joined = {status, mode, readiness}
        if joined & {
            "refuse_single_policy",
            "not_ready",
            "inconclusive_sampler_geometry",
            "inconclusive_sampling_geometry",
            "inconclusive_low_ess",
            "inconclusive_unvisited_modes_possible",
            "multimodality_detected_policy_relevant",
            "blocked",
            "fail",
        }:
            blockers.append("Posterior geometry does not support a single-policy recommendation.")
        elif any("conditional" in value for value in joined if value):
            warnings.append("Posterior modes require conditional readiness.")
    return _component(
        "multimodality",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _conditional_coverage_component(
    mappings: Iterable[Mapping[str, Any]],
) -> Phase5GateComponent:
    interval_records = [
        record
        for record in mappings
        if _is_prediction_interval_or_set(record) or "conditional_coverage_diagnostic" in record
    ]
    if not interval_records:
        return _component(
            "conditional_coverage",
            "not_applicable",
            required=False,
            summary="No interval or set prediction claim found.",
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    for record in interval_records:
        diagnostic = _as_mapping(record.get("conditional_coverage_diagnostic"))
        if not diagnostic:
            blockers.append(
                "Prediction interval/set claim is missing conditional coverage diagnostics."
            )
            continue
        evidence_refs.extend(_collect_ref_strings(diagnostic))
        status = _norm_status(diagnostic.get("status") or diagnostic.get("gate_status"))
        if status in {"fail", "failed", "unsupported", "blocked", "not_run", "missing"}:
            blockers.append(f"Conditional coverage diagnostic status is {status}.")
        elif status in {"warn", "warning", "pending_outcomes"} or diagnostic.get(
            "pending_outcomes"
        ):
            warnings.append("Conditional coverage diagnostic is pending or degraded.")
    return _component(
        "conditional_coverage",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _shift_component(
    payload: Mapping[str, Any],
    mappings: Iterable[Mapping[str, Any]],
) -> Phase5GateComponent:
    records = list(mappings)
    prediction_claim = any(_is_prediction_result(record) for record in records)
    shift_reports = [
        _as_mapping(record.get("shift_diagnostic_report") or record.get("shift_diagnostic"))
        for record in records
        if "shift_diagnostic_report" in record or "shift_diagnostic" in record
    ]
    if not prediction_claim and not shift_reports:
        return _component(
            "shift",
            "not_applicable",
            required=False,
            summary="No prediction artifact requiring shift diagnostics found.",
        )
    if prediction_claim and not any(shift_reports):
        return _component(
            "shift",
            "blocked",
            blockers=["Prediction artifact is missing a ShiftDiagnosticReport."],
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    for report in shift_reports:
        evidence_refs.extend(_collect_ref_strings(report))
        status = _norm_status(report.get("status") or report.get("shift_status"))
        severity = _norm_status(report.get("severity") or report.get("shift_severity"))
        readiness = _norm_status(_path(report, "readiness_impact", "resulting_readiness"))
        global_verdict = _norm_status(report.get("global_verdict"))
        if status in {"confirmed", "fail", "blocked"} and severity in {
            "severe",
            "critical",
            "high",
        }:
            blockers.append("Confirmed severe distribution shift blocks analyst readiness.")
        elif readiness in {"restricted", "blocked"}:
            blockers.append("Shift diagnostic downgraded readiness below analyst exposure.")
        elif severity in {"moderate", "high"} or readiness == "monitor":
            warnings.append("Shift diagnostic downgraded readiness to monitoring.")
        if global_verdict == "no_shift_detected":
            # A string-valued power claim and library name are not a resolved
            # calibration record. A future verifier must bind that evidence to
            # this report before a no-shift result can close this gate.
            warnings.append("No-shift power evidence is not independently established.")
        else:
            warnings.append("Shift diagnostic power is not established for this regime.")
    if payload.get("shift_diagnostic_report_ref"):
        evidence_refs.append(str(payload["shift_diagnostic_report_ref"]))
    return _component(
        "shift",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _explanation_component(mappings: Iterable[Mapping[str, Any]]) -> Phase5GateComponent:
    records = [
        record
        for record in mappings
        if (record.get("kind") == "scientist.explanation_bundle" and "bundle_id" in record)
        or "faithfulness_claim" in record
        or "bounded_infidelity" in record
    ]
    if not records:
        return _component(
            "explanation",
            "not_applicable",
            required=False,
            summary="No analyst-facing explanation bundle found.",
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    for record in records:
        evidence_refs.extend(_collect_ref_strings(record))
        claim = _norm_status(record.get("faithfulness_claim") or record.get("bounded_infidelity"))
        validation = _as_mapping(record.get("validation") or record.get("berl_validation"))
        validation_status = _norm_status(validation.get("status") or validation.get("gate_status"))
        display_policy = _norm_status(
            record.get("display_policy") or record.get("explanation_policy")
        )
        berl_result = _run_berl_validation(record)
        if claim not in {"bounded", "pass", "true", "verified"}:
            blockers.append("Explanation bundle lacks a bounded-infidelity envelope.")
        if berl_result is not None:
            if not bool(berl_result.get("passed")):
                blockers.append(
                    "Explanation BERL validation did not pass: "
                    + ", ".join(berl_result.get("violations") or ["unknown"])
                )
            if berl_result.get("display_policy") == "diagnostic_only":
                blockers.append("Explanation bundle is diagnostic-only, not analyst-display safe.")
            warnings.extend(str(item) for item in berl_result.get("warnings") or [])
        else:
            blockers.append("Explanation BERL validation unavailable or input malformed.")
        if display_policy in {"diagnostic_only", "internal_only", "research_only"}:
            blockers.append("Explanation bundle is diagnostic-only, not analyst-display safe.")
        elif validation_status in {"warn", "warning"}:
            warnings.append("Explanation validation passed with warnings.")
    return _component(
        "explanation",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _fairness_component(
    ctx: ExecutionContext,
    state: ExperimentState,
    payload: Mapping[str, Any],
    mappings: Iterable[Mapping[str, Any]],
    fairness_intersection_requirements: Sequence[FairnessIntersectionRequirement] = (),
) -> Phase5GateComponent:
    required = bool(
        state.params.get("high_impact")
        or state.params.get("phase5_requires_fairness")
        or state.params.get("protected_attributes")
        or payload.get("requires_fairness_audit")
        or fairness_intersection_requirements
    )
    audit_records = [
        _as_mapping(record.get("fairness_audit") or record.get("fairness_audit_report") or record)
        for record in mappings
        if "fairness_audit" in record
        or "fairness_audit_report" in record
        or record.get("kind") == "scientist.fairness_audit_report"
    ]
    fairness_ref = state.artifacts_index.get(ARTIFACT_FAIRNESS_AUDIT_REPORT_REF)
    if not audit_records and fairness_ref is None:
        return _component(
            "fairness",
            "blocked" if required else "not_applicable",
            required=required,
            blockers=(["Required fairness audit is missing."] if required else []),
            summary=("No fairness audit required." if not required else None),
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs = [str(fairness_ref.artifact_id)] if fairness_ref is not None else []
    expected_requirements = (
        _fairness_intersection_requirement_keys(fairness_intersection_requirements)
        if fairness_intersection_requirements
        else set()
    )
    if expected_requirements:
        from polisyos.ir.analytics import (
            FairnessAuditReport,
            load_fairness_audit_report,
        )
        from polisyos.ir.registry import FairnessAuditReportRef

        owner_loaded_report = None
        try:
            if fairness_ref is None:
                raise ValueError("selected_fairness_report_ref_missing")
            report_ref = FairnessAuditReportRef.model_validate(_reference_payload(fairness_ref))
            if report_ref.manifest_profile_sha256 is None:
                raise ValueError("selected_fairness_report_profile_missing")
            store = _ctx_store(ctx)
            if store is None:
                raise ValueError("fairness_report_store_unavailable")
            owner_loaded_report = load_fairness_audit_report(
                _ensure_ir_artifact_store(store), report_ref
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            blockers.append("Required fairness scope lacks an owner-loaded selected audit report.")
            audit_records = []
        if owner_loaded_report is not None:
            selected_payload = owner_loaded_report.model_dump(mode="json")
            for embedded_audit in audit_records:
                try:
                    embedded_payload = FairnessAuditReport.model_validate(
                        embedded_audit
                    ).model_dump(mode="json")
                except (TypeError, ValueError):
                    blockers.append("Embedded fairness audit report is malformed.")
                    continue
                if embedded_payload != selected_payload:
                    blockers.append(
                        "Embedded fairness audit differs from the selected persisted report."
                    )
            audit_records = [selected_payload]
    if not audit_records and fairness_ref is not None and expected_requirements:
        blockers.append("Required fairness report scope could not be read for reconciliation.")
    for audit in audit_records:
        evidence_refs.extend(_collect_ref_strings(audit))
        status = _norm_status(
            audit.get("status") or audit.get("gate_status") or audit.get("decision")
        )
        power = _norm_status(audit.get("power_status") or audit.get("sample_power"))
        deployable = audit.get("deployable")
        auto_allowed = audit.get("auto_decision_allowed")
        if status in {"refuse", "hard_refuse", "not_computable", "blocked", "fail"}:
            blockers.append(f"Fairness audit status is {status}.")
        if required and deployable is False:
            blockers.append("Required fairness audit is not deployable.")
        if required and auto_allowed is False and payload.get("automated_decision"):
            blockers.append("Fairness audit refuses automated decisioning.")
        if required and power in {"underpowered", "not_computable", "insufficient"}:
            blockers.append(
                "Required high-impact fairness audit is underpowered or not computable."
            )
        elif status in {"warn", "warning"}:
            warnings.append("Fairness audit passed with warnings.")
        if expected_requirements:
            coverage = _as_mapping(
                _as_mapping(audit.get("input_summary")).get("intersectional_coverage")
            )
            priority_selection = _as_mapping(coverage.get("priority_selection"))
            try:
                reported_requirements = _fairness_intersection_requirement_keys(
                    priority_selection.get("requirements", ())
                )
            except (TypeError, ValueError):
                reported_requirements = set()
                blockers.append("Fairness audit intersection requirement scope is malformed.")
            missing_requirements = expected_requirements - reported_requirements
            if missing_requirements:
                blockers.append(
                    "Fairness audit did not consume every case and population intersection "
                    "requirement."
                )
            resolved_intersections = _as_sequence(
                priority_selection.get("prioritized_intersections")
            )
            intersection_assessment = _assess_fairness_requirements(
                expected_requirements,
                resolved_intersections,
                _as_sequence(_as_mapping(audit.get("input_summary")).get("groups")),
                _as_sequence(audit.get("group_metrics")),
                _as_sequence(audit.get("parity_tests")),
                _as_mapping(audit.get("config")),
            )
            if intersection_assessment.unavailable:
                blockers.append(
                    "Fairness audit could not reconcile every observed group and reference-pair "
                    "result for required intersections."
                )
            if intersection_assessment.blocking_adverse:
                blockers.append(
                    "Fairness audit found a conclusive blocking adverse result for a required "
                    "intersection."
                )
            if intersection_assessment.advisory_adverse:
                warnings.append(
                    "Fairness audit found a conclusive adverse result on a nonblocking "
                    "intersection metric."
                )
            if intersection_assessment.uncertain:
                warnings.append(
                    "Fairness audit has a required intersection comparison with an uncertain "
                    "result."
                )
            if coverage.get("complete") is not True:
                blockers.append("Required fairness audit intersectional coverage is incomplete.")
    return _component(
        "fairness",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        required=required,
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
        summary=(
            "Phase 5 reconciles group inventory, per-group metrics, and all reference comparisons "
            "within the selected fairness report. The original protected rows are not available "
            "here for independent group-membership recomputation."
            if expected_requirements
            else None
        ),
    )


def _fairness_intersection_requirement_keys(
    requirements: object,
) -> set[tuple[str, str, str, tuple[str, ...]]]:
    from polisyos.scientist.validation.fairness_audit import FairnessIntersectionRequirement

    if not isinstance(requirements, Sequence) or isinstance(requirements, (str, bytes)):
        return set()
    keys: set[tuple[str, str, str, tuple[str, ...]]] = set()
    for requirement in requirements:
        parsed = (
            requirement
            if isinstance(requirement, FairnessIntersectionRequirement)
            else FairnessIntersectionRequirement.model_validate(requirement)
        )
        keys.add(
            (
                parsed.source,
                parsed.requirement_id,
                parsed.source_ref,
                tuple(sorted(parsed.attribute_names)),
            )
        )
    return keys


def _assess_fairness_requirements(
    expected_requirements: set[_FairnessRequirementKey],
    prioritized_intersections: Sequence[object],
    group_inventory: Sequence[object],
    group_metrics: Sequence[object],
    parity_tests: Sequence[object],
    audit_config: Mapping[str, Any],
) -> _FairnessIntersectionAssessment:
    """Reconcile every expected group against its reference comparison evidence.

    Group completeness is established within the selected report by reconciling its
    group inventory with metric rows and the exact reference-pair tests. The source
    protected rows are not available here for an independent census.
    """
    intersections_by_requirement: dict[_FairnessRequirementKey, list[Mapping[str, Any]]] = {
        requirement: [] for requirement in expected_requirements
    }
    for intersection in prioritized_intersections:
        record = _as_mapping(intersection)
        attributes = record.get("attribute_names")
        if not isinstance(attributes, Sequence) or isinstance(attributes, (str, bytes)):
            continue
        if len(attributes) < 2 or any(
            not isinstance(value, str) or not value for value in attributes
        ):
            continue
        if len(attributes) != len(set(attributes)):
            continue
        canonical_attributes = tuple(sorted(attributes))
        for source in _as_sequence(record.get("sources")):
            source_record = _as_mapping(source)
            key_parts = (
                source_record.get("source"),
                source_record.get("requirement_id"),
                source_record.get("source_ref"),
            )
            if not all(isinstance(value, str) and value for value in key_parts):
                continue
            requirement_key = (
                key_parts[0],
                key_parts[1],
                key_parts[2],
                canonical_attributes,
            )
            if requirement_key in intersections_by_requirement:
                intersections_by_requirement[requirement_key].append(record)

    statistical_config = _as_mapping(audit_config.get("statistical_tests"))
    alpha = _finite_number(statistical_config.get("alpha"))
    require_pass_to_deploy = audit_config.get("require_pass_to_deploy")
    if alpha is None or not 0.0 < alpha < 1.0 or not isinstance(require_pass_to_deploy, bool):
        return _FairnessIntersectionAssessment(unavailable=frozenset(expected_requirements))

    evaluated: set[_FairnessRequirementKey] = set()
    unavailable: set[_FairnessRequirementKey] = set()
    blocking_adverse: set[_FairnessRequirementKey] = set()
    advisory_adverse: set[_FairnessRequirementKey] = set()
    uncertain: set[_FairnessRequirementKey] = set()
    for requirement, records in intersections_by_requirement.items():
        if len(records) != 1 or records[0].get("evaluation_status") != "evaluated":
            unavailable.add(requirement)
            continue
        attributes = records[0].get("attribute_names")
        assert isinstance(attributes, Sequence)
        attribute_label = " x ".join(attributes)
        result = _reconcile_intersection_pair_results(
            attribute_label,
            group_inventory,
            group_metrics,
            parity_tests,
            alpha=alpha,
            require_pass_to_deploy=require_pass_to_deploy,
        )
        if result.complete:
            evaluated.add(requirement)
        else:
            unavailable.add(requirement)
        if result.blocking_adverse:
            blocking_adverse.add(requirement)
        if result.advisory_adverse:
            advisory_adverse.add(requirement)
        if result.uncertain:
            uncertain.add(requirement)
    unavailable.update(expected_requirements - evaluated)
    return _FairnessIntersectionAssessment(
        evaluated=frozenset(evaluated),
        unavailable=frozenset(unavailable),
        blocking_adverse=frozenset(blocking_adverse),
        advisory_adverse=frozenset(advisory_adverse),
        uncertain=frozenset(uncertain),
    )


@dataclass(frozen=True)
class _FairnessGroupPairAssessment:
    complete: bool
    blocking_adverse: bool = False
    advisory_adverse: bool = False
    uncertain: bool = False


def _reconcile_intersection_pair_results(
    attribute_label: str,
    group_inventory: Sequence[object],
    group_metrics: Sequence[object],
    parity_tests: Sequence[object],
    *,
    alpha: float,
    require_pass_to_deploy: bool,
) -> _FairnessGroupPairAssessment:
    """Match inventory, each group estimate, and each reference comparison exactly."""
    inventory_rows = [
        _as_mapping(item)
        for item in group_inventory
        if _as_mapping(item).get("attribute") == attribute_label
    ]
    metric_rows = [
        _as_mapping(item)
        for item in group_metrics
        if _as_mapping(item).get("attribute") == attribute_label
    ]
    inventory_by_group: dict[str, dict[str, Any]] = {}
    metrics_by_group: dict[str, dict[str, Any]] = {}
    for row in inventory_rows:
        group, count, effective_n = (
            row.get("value"),
            row.get("n"),
            _finite_number(row.get("effective_n")),
        )
        if (
            not isinstance(group, str)
            or not group
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count <= 0
            or effective_n is None
            or effective_n <= 0
            or group in inventory_by_group
        ):
            return _FairnessGroupPairAssessment(complete=False)
        inventory_by_group[group] = {"n": count, "effective_n": effective_n}
    for row in metric_rows:
        group = row.get("group")
        count = row.get("n")
        effective_n = _finite_number(row.get("effective_n"))
        if (
            not isinstance(group, str)
            or not group
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count <= 0
            or effective_n is None
            or effective_n <= 0
            or group in metrics_by_group
        ):
            return _FairnessGroupPairAssessment(complete=False)
        metrics_by_group[group] = row
    if len(inventory_by_group) < 2 or inventory_by_group.keys() != metrics_by_group.keys():
        return _FairnessGroupPairAssessment(complete=False)

    references: set[str] = set()
    rates: dict[str, float] = {}
    for group, metric in metrics_by_group.items():
        summary = inventory_by_group[group]
        count = metric.get("n")
        effective_n = _finite_number(metric.get("effective_n"))
        if (
            count != summary["n"]
            or effective_n is None
            or not math.isclose(effective_n, summary["effective_n"], rel_tol=1e-9, abs_tol=1e-9)
        ):
            return _FairnessGroupPairAssessment(complete=False)
        reference = metric.get("reference_group")
        if not isinstance(reference, str) or not reference:
            return _FairnessGroupPairAssessment(complete=False)
        references.add(reference)
        rate = _observed_selection_rate(metric, expected_n=summary["n"])
        if rate is None:
            return _FairnessGroupPairAssessment(complete=False)
        rates[group] = rate
    if len(references) != 1:
        return _FairnessGroupPairAssessment(complete=False)
    reference_group = next(iter(references))
    if reference_group not in metrics_by_group:
        return _FairnessGroupPairAssessment(complete=False)

    expected_pairs = {
        (group, reference_group) for group in metrics_by_group if group != reference_group
    }
    selection_tests = [
        _as_mapping(test)
        for test in parity_tests
        if _as_mapping(test).get("attribute") == attribute_label
        and _as_mapping(test).get("metric") == "selection_rate"
    ]
    tests_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for test in selection_tests:
        group, reference = test.get("group"), test.get("reference_group")
        if not isinstance(group, str) or not isinstance(reference, str):
            return _FairnessGroupPairAssessment(complete=False)
        tests_by_pair.setdefault((group, reference), []).append(test)
    if tests_by_pair.keys() != expected_pairs or any(
        len(pair_tests) != 1 for pair_tests in tests_by_pair.values()
    ):
        return _FairnessGroupPairAssessment(complete=False)

    complete = True
    blocking_adverse = False
    advisory_adverse = False
    uncertain = False
    for (group, reference), pair_tests in tests_by_pair.items():
        status = _reconcile_pair_result(
            pair_tests[0],
            attribute_label=attribute_label,
            group=group,
            reference_group=reference,
            group_rate=rates[group],
            reference_rate=rates[reference],
            alpha=alpha,
            require_pass_to_deploy=require_pass_to_deploy,
        )
        if status is None:
            complete = False
        elif status == "blocking_adverse":
            blocking_adverse = True
        elif status == "advisory_adverse":
            advisory_adverse = True
        elif status == "uncertain":
            uncertain = True
    return _FairnessGroupPairAssessment(
        complete=complete,
        blocking_adverse=blocking_adverse,
        advisory_adverse=advisory_adverse,
        uncertain=uncertain,
    )


def _observed_selection_rate(
    group_metric: Mapping[str, Any],
    *,
    expected_n: int,
) -> float | None:
    """Validate a reported proportion against its actual numerator/denominator fields."""
    selection_rate = _as_mapping(_as_mapping(group_metric.get("metrics")).get("selection_rate"))
    estimate = _finite_number(selection_rate.get("estimate"))
    numerator = _finite_number(selection_rate.get("numerator"))
    denominator = _finite_number(selection_rate.get("denominator"))
    count_numerator = selection_rate.get("count_numerator")
    count_denominator = selection_rate.get("count_denominator")
    ci_low = _finite_number(selection_rate.get("ci_low"))
    ci_high = _finite_number(selection_rate.get("ci_high"))
    if (
        selection_rate.get("status") != "PASS"
        or estimate is None
        or numerator is None
        or denominator is None
        or denominator <= 0
        or not 0 <= numerator <= denominator
        or not 0 <= estimate <= 1
        or not math.isclose(estimate, numerator / denominator, rel_tol=1e-9, abs_tol=1e-9)
        or not isinstance(count_numerator, int)
        or isinstance(count_numerator, bool)
        or not 0 <= count_numerator <= expected_n
        or not isinstance(count_denominator, int)
        or isinstance(count_denominator, bool)
        or count_denominator != expected_n
        or ci_low is None
        or ci_high is None
        or not 0 <= ci_low <= ci_high <= 1
    ):
        return None
    return estimate


def _reconcile_pair_result(
    test: Mapping[str, Any],
    *,
    attribute_label: str,
    group: str,
    reference_group: str,
    group_rate: float,
    reference_rate: float,
    alpha: float,
    require_pass_to_deploy: bool,
) -> str | None:
    """Recompute the pair's point estimate and configured disposition."""
    expected_test_id = f"{attribute_label}.selection_rate.{group}_vs_{reference_group}"
    if test.get("test_id") != expected_test_id or test.get("required") is not True:
        return None
    if not isinstance(test.get("blocking"), bool):
        return None
    test_alpha = _finite_number(test.get("alpha"))
    threshold = _finite_number(test.get("threshold"))
    estimate = _finite_number(test.get("estimate"))
    absolute_estimate = _finite_number(test.get("abs_estimate"))
    ratio = _finite_number(test.get("ratio"))
    ratio_threshold = _finite_number(test.get("ratio_threshold"))
    p_value = _finite_number(test.get("p_value"))
    adjusted_p_value = _finite_number(test.get("p_value_adjusted"))
    if (
        test_alpha is None
        or not math.isclose(test_alpha, alpha, rel_tol=0.0, abs_tol=1e-12)
        or threshold is None
        or threshold < 0
        or estimate is None
        or absolute_estimate is None
        or not math.isclose(estimate, group_rate - reference_rate, rel_tol=1e-9, abs_tol=1e-9)
        or not math.isclose(absolute_estimate, abs(estimate), rel_tol=1e-9, abs_tol=1e-9)
        or (p_value is not None and not 0 <= p_value <= 1)
        or (adjusted_p_value is not None and not 0 <= adjusted_p_value <= 1)
        or (adjusted_p_value is not None and p_value is None)
        or (ratio_threshold is not None and ratio_threshold < 0)
    ):
        return None

    expected_ratio = None if abs(reference_rate) <= 1e-12 else group_rate / reference_rate
    if expected_ratio is None:
        if ratio is not None:
            return None
    elif ratio is None or not math.isclose(ratio, expected_ratio, rel_tol=1e-9, abs_tol=1e-9):
        return None

    ci_low = _finite_number(test.get("ci_low"))
    ci_high = _finite_number(test.get("ci_high"))
    raw_ci_low, raw_ci_high = test.get("ci_low"), test.get("ci_high")
    if (raw_ci_low is None) != (raw_ci_high is None):
        return None
    if ci_low is not None and ci_high is not None and ci_low > ci_high:
        return None

    ratio_failure = ratio is not None and ratio_threshold is not None and ratio < ratio_threshold
    significant_gap = (
        absolute_estimate > threshold and adjusted_p_value is not None and adjusted_p_value < alpha
    )
    expected_status = "FAIL" if ratio_failure or significant_gap else "PASS"
    if (
        expected_status == "PASS"
        and require_pass_to_deploy
        and ci_low is not None
        and ci_high is not None
        and max(abs(ci_low), abs(ci_high)) > threshold
    ):
        expected_status = "WARN"
    actual_status = test.get("status")
    expected_decision = {"PASS": "pass", "WARN": "warn", "FAIL": "fail"}[expected_status]
    if actual_status != expected_status or test.get("decision") != expected_decision:
        return None
    if expected_status == "FAIL":
        return "blocking_adverse" if test["blocking"] else "advisory_adverse"
    return "uncertain" if expected_status == "WARN" else "pass"


def _finite_number(value: object) -> float | None:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _sensitivity_key(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(char for char in value.casefold() if char.isalnum())


def _has_e_value_result(payload: Mapping[str, Any], *, descend: bool = True) -> bool:
    # Legacy sensitivity payloads may retain computed results at any depth.
    # The configured thresholds describe the criterion before any calculation.
    records = _walk_mappings(payload, skip_keys=("thresholds",)) if descend else (payload,)
    return any(
        value is not None and _sensitivity_key(key) in _E_VALUE_RESULT_FIELDS
        for record in records
        for key, value in record.items()
    )


def _sensitivity_component(mappings: Iterable[Mapping[str, Any]]) -> Phase5GateComponent:
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    has_index_record = False
    has_e_value = False
    for record in mappings:
        kind = record.get("kind")
        if kind in ("phase5.loaded_evidence", "phase5.inline_evidence"):
            kind = record.get("artifact_kind")
            if kind not in _SENSITIVITY_KINDS:
                continue
            evidence_refs.extend(_collect_ref_strings(record))
            record = _as_mapping(record.get("payload"))
            if kind == record.get("kind") == _SENSITIVITY_BUNDLE_KIND:
                continue  # The typed bundle is also visited directly.
        elif not (
            kind == _SENSITIVITY_BUNDLE_KIND
            or "sensitivity_analysis_bundle" in record
            or "sensitivity_indices" in record
            or "sensitivity" in record
        ):
            continue
        nested_bundle = record.get("sensitivity_analysis_bundle") or record.get("sensitivity")
        bundle = _as_mapping(nested_bundle or record)
        canonical_bundle = (
            bundle.get("kind") == _SENSITIVITY_BUNDLE_KIND
            or kind == _SENSITIVITY_BUNDLE_KIND
            or "sensitivity_analysis_bundle" in record
        )
        scoped_source = kind in _SENSITIVITY_KINDS
        evidence_refs.extend(_collect_ref_strings(bundle))
        has_e_value = has_e_value or _has_e_value_result(
            record if scoped_source else bundle,
            descend=scoped_source or canonical_bundle or bool(nested_bundle),
        )
        if kind == _SENSITIVITY_RESULT_KIND:
            continue
        has_index_record = True
        indices = (
            bundle.get("indices") or bundle.get("sensitivity_indices") or bundle.get("first_order")
        )
        if not isinstance(indices, list) or not indices:
            message = "Sensitivity artifact has no normalized index list to validate."
            if canonical_bundle:
                blockers.append(message)
            else:
                warnings.append(message)
            continue
        for index in indices:
            index_payload = _as_mapping(index)
            if any(
                _sensitivity_key(index_payload.get(key)).startswith("evalue")
                for key in ("name", "parameter")
            ):
                has_e_value = True
                continue
            has_ci = bool(index_payload.get("ci") or index_payload.get("confidence_interval"))
            has_se = index_payload.get("standard_error") is not None
            has_blocking_reason = bool(index_payload.get("blocking_reason"))
            if has_blocking_reason:
                blockers.append(
                    f"Sensitivity index {index_payload.get('name') or '<unknown>'} has a blocking reason."
                )
            elif not (has_ci or has_se):
                blockers.append(
                    f"Sensitivity index {index_payload.get('name') or '<unknown>'} lacks uncertainty evidence."
                )
    if has_e_value:
        # This reader has no admitted same-run effect-scale evidence for E-values.
        blockers.append(
            "E-value requires verified effect-scale evidence for the selected run "
            "(selected_effect_scale_not_established)."
        )
    elif not has_index_record:
        return _component(
            "sensitivity",
            "not_applicable",
            required=False,
            summary="No sensitivity artifact found.",
        )
    return _component(
        "sensitivity",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _drift_component(mappings: Iterable[Mapping[str, Any]]) -> Phase5GateComponent:
    records = [
        record
        for record in mappings
        if "readiness_state" in record or "ddm_readiness" in record or "drift_readiness" in record
    ]
    if not records:
        return _component(
            "drift",
            "not_applicable",
            required=False,
            summary="No drift/readiness monitor found.",
        )
    blockers: list[str] = []
    warnings: list[str] = []
    evidence_refs: list[str] = []
    for record in records:
        evidence_refs.extend(_collect_ref_strings(record))
        readiness = str(
            record.get("readiness_state")
            or record.get("ddm_readiness")
            or record.get("drift_readiness")
            or ""
        ).upper()
        if readiness in {"R1", "R0", "BLOCKED"}:
            blockers.append(f"Drift readiness {readiness} blocks analyst exposure.")
        elif readiness in {"R2", "RESTRICTED"}:
            blockers.append(f"Drift readiness {readiness} restricts analyst exposure.")
        elif readiness in {"R3", "MONITOR"}:
            warnings.append("Drift readiness requires monitoring.")
    return _component(
        "drift",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=evidence_refs,
        blockers=blockers,
        warnings=warnings,
    )


def _advisor_component(
    state: ExperimentState,
    payload: Mapping[str, Any],
    advisor_result: Any | None,
) -> Phase5GateComponent:
    required = bool(
        advisor_result is not None
        or state.params.get("phase5_require_advisor_consensus")
        or payload.get("requires_advisor_consensus")
        or payload.get("method_advisor")
    )
    consensus = _advisor_consensus_payload(payload, advisor_result)
    if not required and consensus is None:
        return _component(
            "advisor",
            "not_applicable",
            required=False,
            summary="No analyst-facing method recommendation found.",
        )
    if consensus is None:
        return _component(
            "advisor",
            "blocked",
            blockers=["Method recommendation is missing cross-method consensus."],
        )
    status = _norm_status(consensus.get("status"))
    allowed = consensus.get("recommendation_allowed")
    if (
        status in {"not_enough_methods", "not_comparable", "not_run", "refuse", "hard_refuse"}
        or allowed is False
    ):
        return _component(
            "advisor",
            "blocked",
            blockers=[f"Advisor consensus status is {status or '<missing>'}."],
        )
    if status in {"warn", "warning"}:
        return _component(
            "advisor",
            "warn",
            warnings=["Advisor consensus is degraded."],
        )
    return _component("advisor", "pass")


def _six_judges_component(
    state: ExperimentState,
    payload: Mapping[str, Any],
    mappings: Iterable[Mapping[str, Any]],
    *,
    analyst_facing: bool = False,
    evaluated: Any | None = None,
) -> Phase5GateComponent:
    """Only this attempt's stack output may satisfy the gate."""
    required = (
        analyst_facing
        or state.params.get("phase5_require_judge_verdict")
        or payload.get("requires_six_judges")
        or payload.get("judge_verdict_ref")
        or any("judge_verdict" in item or "per_judge" in item for item in mappings)
    )
    if not required:
        return _component(
            "six_judges", "not_applicable", required=False, summary="No six-judge verdict attached."
        )
    if evaluated is None:
        return _component(
            "six_judges", "blocked", blockers=["Phase 5 requires the six-judge stack verdict."]
        )
    blockers: list[str] = []
    warnings: list[str] = []
    if not evaluated.is_promotable or evaluated.blocking_failures:
        blockers.append("Six-judge assessment did not authorize promotion.")
    if set(evaluated.per_judge) != _JUDGES:
        blockers.append("Six-judge assessment has incomplete or unexpected judges.")
    for name, decision in evaluated.per_judge.items():
        if decision.judge_name != name:
            blockers.append(f"Judge {name} has a mismatched identity.")
        if not decision.passed and decision.is_fatal:
            blockers.append(f"Judge {name} failed fatally.")
        elif not decision.passed or decision.warnings:
            warnings.append(f"Judge {name} reported limitations.")
        if {"judge_inactive", "judge_unavailable"}.intersection(decision.violations):
            blockers.append(f"Judge {name} is unavailable.")
    return _component(
        "six_judges",
        "blocked" if blockers else ("warn" if warnings else "pass"),
        evidence_refs=_collect_ref_strings(_as_mapping(evaluated)),
        blockers=blockers,
        warnings=warnings,
    )


def _component(
    name: str,
    status: str,
    *,
    required: bool = True,
    evidence_refs: Iterable[str] | None = None,
    blockers: Iterable[str] | None = None,
    warnings: Iterable[str] | None = None,
    summary: str | None = None,
) -> Phase5GateComponent:
    return Phase5GateComponent(
        name=name,
        status=status,  # type: ignore[arg-type]
        required=required,
        evidence_refs=sorted(set(evidence_refs or [])),
        blockers=list(blockers or []),
        warnings=list(warnings or []),
        summary=summary,
    )


def _as_mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, BaseModel):
        return dict(value.model_dump(mode="json", exclude_none=False))
    if is_dataclass(value) and not isinstance(value, type):
        return dict(asdict(value))
    if isinstance(value, Mapping):
        return dict(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return dict(model_dump(mode="json", exclude_none=False))
    return {}


def _as_sequence(value: object) -> Sequence[object]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return value
    return ()


def _walk_mappings(value: Any, *, skip_keys: tuple[str, ...] = ()) -> Iterable[Mapping[str, Any]]:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", exclude_none=False)
    elif is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, Mapping):
        yield value
        for key, child in value.items():
            if key not in skip_keys:
                yield from _walk_mappings(child, skip_keys=skip_keys)
    elif isinstance(value, list | tuple):
        for child in value:
            yield from _walk_mappings(child, skip_keys=skip_keys)


def _ctx_store(ctx: ExecutionContext) -> Any | None:
    return getattr(ctx, "store", None)


def _is_phase5_ref_key(key: str) -> bool:
    key_text = str(key)
    return key_text in _PHASE5_REF_KEYS or (
        key_text.endswith("_ref") and any(hint in key_text for hint in _PHASE5_REF_HINTS)
    )


def _add_ref_candidate(
    candidates: dict[str, _Phase5RefCandidate],
    role: str,
    value: Any,
    *,
    expected_kind: str | None = None,
    conflicting_roles: list[str] | None = None,
) -> None:
    if value is None or isinstance(value, list | tuple):
        return
    kind = _reference_kind(value)
    required_kind = expected_kind or (
        "scientist.explanation_bundle" if kind == "scientist.explanation_bundle" else None
    )
    ref_text = _ref_to_artifact_id(value)
    if ref_text is None and required_kind is None:
        return
    if ref_text is None:
        ref_text = value if isinstance(value, str) else f"invalid:{role}"
    candidate = _Phase5RefCandidate(
        reference=value,
        ref_text=ref_text,
        expected_kind=required_kind,
    )
    existing = candidates.get(role)
    if existing is None:
        candidates[role] = candidate
    elif _reference_identity_key(existing.reference) != _reference_identity_key(value):
        if conflicting_roles is not None:
            conflicting_roles.append(role)


def _expected_phase5_ref_kind(role: str, reference: Any) -> str | None:
    """Resolve the fixed BERL kind from its declared Phase-5 slot or typed ref."""
    if "explanation_bundle" in str(role).casefold() or (
        _reference_kind(reference) == "scientist.explanation_bundle"
    ):
        return "scientist.explanation_bundle"
    return None


def _collect_phase5_ref_candidates(payload: Mapping[str, Any]) -> list[tuple[str, Any]]:
    refs: list[tuple[str, Any]] = []
    for record in _walk_mappings(payload):
        for key, value in record.items():
            if not _is_phase5_ref_key(str(key)):
                continue
            if isinstance(value, list | tuple):
                refs.extend((f"{key}.{index}", item) for index, item in enumerate(value))
                continue
            refs.append((str(key), value))
    return refs


def _reference_profile(value: Any) -> str | None:
    if isinstance(value, Mapping):
        profile = value.get("manifest_profile_sha256")
    else:
        profile = getattr(value, "manifest_profile_sha256", None)
    return str(profile) if isinstance(profile, str) else None


def _ref_to_artifact_id(value: Any) -> str | None:
    if value is None:
        return None
    artifact_id = getattr(value, "artifact_id", None)
    if artifact_id is not None:
        return str(artifact_id)
    if isinstance(value, Mapping):
        mapped = value.get("artifact_id")
        return str(mapped) if mapped else None
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        try:
            ArtifactID.model_validate(candidate)
        except (TypeError, ValueError):
            return None
        return candidate
    return None


def _load_ref_payload(
    ctx: ExecutionContext,
    candidate: _Phase5RefCandidate,
    *,
    role: str,
    identify_target: bool,
) -> tuple[Any, str | None, Phase5SelectedInput | None, CanonSpec] | None:
    from polisyos.core.artifacts import load_core_json_artifact

    store = _ctx_store(ctx)
    if store is None:
        return None
    try:
        manifest, selected_ref, canon_spec = _resolve_selected_input(
            ctx,
            candidate.reference,
            role=role,
            expected_kind=candidate.expected_kind,
            allow_unselected_profile=_reference_profile(candidate.reference) is None,
        )
        payload = load_core_json_artifact(store, selected_ref)
        loaded_kind = (
            manifest.kind if identify_target and manifest.kind in _SENSITIVITY_KINDS else None
        )
        selected_input = (
            None
            if _reference_profile(candidate.reference) is None
            else _phase5_selected_input(role, manifest, selected_ref)
        )
        return payload, loaded_kind, selected_input, canon_spec
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _load_explanation_bundle_payload(
    ctx: ExecutionContext, reference: Any, *, role: str
) -> tuple[dict[str, Any], Phase5SelectedInput | None, CanonSpec]:
    store = _ctx_store(ctx)
    if store is None:
        raise ValueError("explanation_bundle_store_unavailable")
    from polisyos.berl import load_explanation_bundle

    # The BERL owner checks the requested manifest first and preserves typed
    # refusals. Only an unqualified diagnostic must resolve its candidate first.
    profile = _reference_profile(reference)
    if profile is not None and _core_artifact_ref(reference) is None:
        raise ValueError("phase5_artifact_ref_invalid")
    bundle = load_explanation_bundle(store, _reference_payload(reference)) if profile else None
    manifest, selected_ref, canon_spec = _resolve_selected_input(
        ctx,
        reference,
        role=role,
        expected_kind="scientist.explanation_bundle",
        allow_unselected_profile=profile is None,
    )
    if bundle is None:
        bundle = load_explanation_bundle(store, selected_ref.model_dump(mode="python"))
    return (
        bundle.model_dump(mode="json"),
        (
            None
            if _reference_profile(reference) is None
            else _phase5_selected_input(role, manifest, selected_ref)
        ),
        canon_spec,
    )


def _reference_identity_key(value: Any) -> tuple[str, str | None, str | None, str | None]:
    """Return every caller-selected reference field relevant to manifest identity."""
    reference = _core_artifact_ref(value)
    if reference is None:
        return (
            _ref_to_artifact_id(value) or "",
            _reference_kind(value),
            None,
            _reference_profile(value),
        )
    return (
        str(reference.artifact_id),
        reference.kind,
        reference.media_type,
        reference.manifest_profile_sha256,
    )


def _core_artifact_ref(value: Any) -> ArtifactRef | None:
    """Adapt a supported typed ref or mapping without discarding its selected profile."""
    if isinstance(value, ArtifactRef):
        return value
    payload = _reference_payload(value)
    if not isinstance(payload, Mapping):
        return None
    try:
        return ArtifactRef.model_validate(payload)
    except (TypeError, ValueError):
        return None


def _resolve_selected_input(
    ctx: ExecutionContext,
    reference: Any,
    *,
    role: str,
    expected_kind: str | None = None,
    allow_unselected_profile: bool = False,
) -> tuple[Any, ArtifactRef, CanonSpec]:
    """Resolve and pin one complete exact-profile artifact view."""
    from polisyos.core.artifacts import artifact_ref_for_manifest, read_core_manifest_profile

    store = _ctx_store(ctx)
    if store is None:
        raise ValueError("phase5_artifact_store_unavailable")
    selected = _core_artifact_ref(reference)
    artifact_id = _ref_to_artifact_id(reference)
    if selected is None and artifact_id is None:
        raise ValueError("phase5_artifact_ref_invalid")
    if selected is None and _reference_profile(reference) is not None:
        raise ValueError("phase5_artifact_ref_invalid")
    if selected is not None and expected_kind is not None and selected.kind != expected_kind:
        raise ValueError("phase5_selected_artifact_ref_kind_mismatch")
    selected_profile = selected.manifest_profile_sha256 if selected is not None else None
    if selected_profile is None and not allow_unselected_profile:
        raise ValueError(f"phase5_selected_input_profile_not_established:{role}")
    selector: ArtifactID | ArtifactRef = (
        selected
        if selected is not None and selected_profile is not None
        else ArtifactID.model_validate(artifact_id)
    )
    try:
        manifest, _declaration = read_core_manifest_profile(store, selector)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        if selected_profile is None:
            raise ValueError(f"phase5_selected_input_profile_not_established:{role}") from exc
        raise
    reference_kind = _reference_kind(reference)
    reference_media_type = (
        reference.get("media_type")
        if isinstance(reference, Mapping)
        else getattr(reference, "media_type", None)
    )
    if expected_kind is not None and manifest.kind != expected_kind:
        raise ValueError("phase5_selected_artifact_kind_mismatch")
    if reference_kind is not None and reference_kind != manifest.kind:
        raise ValueError("phase5_selected_artifact_ref_kind_mismatch")
    if isinstance(reference_media_type, str) and reference_media_type != manifest.media_type:
        raise ValueError("phase5_selected_artifact_ref_media_type_mismatch")
    selected_ref = artifact_ref_for_manifest(manifest)
    if selected_profile is not None and artifact_ref_identity_key(
        selected
    ) != artifact_ref_identity_key(selected_ref):
        raise ValueError("phase5_selected_artifact_profile_mismatch")
    canon = manifest.canon
    canon_spec = CanonSpec(
        name=canon.name if canon is not None else "polisyos.canon.json",
        version=canon.version if canon is not None else "0.2.0",
        forbid_floats=canon.forbid_floats if canon is not None else False,
        forbid_nan_inf=canon.forbid_nan_inf if canon is not None else True,
        exclude_none=canon.exclude_none if canon is not None else True,
        max_depth=canon.max_depth if canon is not None else 128,
        sort_keys=canon.sort_keys if canon is not None else True,
        separators=canon.separators if canon is not None else (",", ":"),
        ensure_ascii=canon.ensure_ascii if canon is not None else False,
    )
    return manifest, selected_ref, canon_spec


def _phase5_selected_input(
    role: str, manifest: Any, selected_ref: ArtifactRef
) -> Phase5SelectedInput:
    """Build a strict selected-input binding from the manifest actually read."""
    schema = manifest.artifact_schema
    producer = manifest.producer
    return Phase5SelectedInput(
        role=role,
        artifact=Phase5ArtifactIdentity(
            artifact_id=str(selected_ref.artifact_id),
            kind=selected_ref.kind,
            media_type=selected_ref.media_type,
            manifest_profile_sha256=selected_ref.manifest_profile_sha256,
        ),
        payload_sha256=str(manifest.artifact_id),
        manifest_created_at=manifest.created_at.isoformat(),
        schema_name=schema.name if schema is not None else None,
        schema_version=schema.version if schema is not None else None,
        producer_component=str(producer.component) if producer is not None else None,
        producer_version=producer.version if producer is not None else None,
    )


def _reference_payload(reference: Any) -> Any:
    model_dump = getattr(reference, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="python")
    if isinstance(reference, Mapping):
        return dict(reference)
    return reference


def _reference_kind(reference: Any) -> str | None:
    if isinstance(reference, Mapping):
        kind = reference.get("kind")
    else:
        kind = getattr(reference, "kind", None)
    return str(kind) if isinstance(kind, str) else None


def _verified_judge_inputs(
    ctx: ExecutionContext,
    state: ExperimentState,
    bundle: Any,
    target: Any,
    target_manifest: Any,
) -> tuple[Phase5SelectedInput, ...]:
    """Reopen the current Engine input, candidate, evaluation and replay evidence."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.scientist.methods.autotune.models import BenchmarkEvaluation
    from polisyos.scientist.orchestration.engine.context import (
        _load_engine_owned_invocation_input_state,
    )
    from polisyos.scientist.policy_design.output import load_replayable_audit_bundle
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        load_policy_candidate_schema,
    )

    if bundle.run_id != state.run_id or getattr(ctx, "_engine_invocation", None) is None:
        raise ValueError("phase5_judge_run_mismatch")
    original = _load_engine_owned_invocation_input_state(ctx, state)
    if original is None or _judge_input_bundle_from_state(original) != bundle:
        raise ValueError("phase5_judge_inputs_changed")
    if (
        bundle.candidate_ref is None
        or bundle.evaluation_ref is None
        or bundle.replay_bundle_ref is None
    ):
        raise ValueError("phase5_judge_source_missing")
    selected = []
    for key in sorted(type(bundle).model_fields):
        ref = getattr(bundle, key)
        if not isinstance(ref, ArtifactRef):
            continue
        selected.append(_phase5_selected_input_from_ref(ctx, ref, f"judge.{key}"))
        load_core_json_artifact(ctx.store, ref)
    candidate = load_policy_candidate_schema(ctx.store, bundle.candidate_ref)
    evaluation = BenchmarkEvaluation.model_validate(
        load_core_json_artifact(ctx.store, bundle.evaluation_ref)
    )
    replay = load_replayable_audit_bundle(ctx.store, bundle.replay_bundle_ref)
    if (
        candidate.model_dump(mode="json") != bundle.candidate.model_dump(mode="json")
        or bundle.candidate_ref.kind != PolicyCandidateSchema.ARTIFACT_KIND
        or evaluation != bundle.benchmark_evaluation
        or evaluation.candidate_ref != bundle.candidate_ref
        or replay.candidate_ref != bundle.candidate_ref
        or replay.evaluation_ref != bundle.evaluation_ref
        or replay.run_id != state.run_id
    ):
        raise ValueError("phase5_judge_subject_mismatch")
    if bundle.data_readiness_report_ref is not None:
        from polisyos.ir.analytics import load_data_readiness_report
        from polisyos.ir.registry import DataReadinessReportRef

        readiness = load_data_readiness_report(
            _ensure_ir_artifact_store(ctx.store),
            DataReadinessReportRef.model_validate(
                bundle.data_readiness_report_ref.model_dump(mode="json")
            ),
        )
        if bundle.data_readiness_report is not None and readiness != bundle.data_readiness_report:
            raise ValueError("phase5_judge_readiness_mismatch")
    if bundle.replay_verification_ref is not None:
        from polisyos.scientist.replay.verification import load_replay_verification_report

        measured = load_replay_verification_report(
            ctx.store,
            bundle.replay_verification_ref,
            expected_run_id=state.run_id,
            expected_replay_bundle_ref=bundle.replay_bundle_ref,
            expected_candidate_ref=bundle.candidate_ref,
            expected_evaluation_ref=bundle.evaluation_ref,
        )
        if (
            bundle.replay_verification_report is not None
            and measured != bundle.replay_verification_report
        ):
            raise ValueError("phase5_judge_replay_mismatch")
    _check_judge_subject(target, target_manifest, bundle)
    return tuple(selected)


def _check_judge_subject(target: Any, manifest: Any, bundle: Any) -> None:
    """Bind declared target subjects to the views actually evaluated for this attempt."""
    document = _as_mapping(target)
    if document.get("candidate_id") not in (None, bundle.candidate.candidate_id):
        raise ValueError("phase5_judge_target_mismatch")
    if manifest.kind == "scientist.policy_artifact_bundle" and (
        _core_artifact_ref(document.get("replayable_audit_bundle_ref")) != bundle.replay_bundle_ref
    ):
        raise ValueError("phase5_judge_replay_target_mismatch")
    for key in ("candidate_ref", "evaluation_ref"):
        expected = getattr(bundle, key)
        roles = {key, f"policy_{key}"}
        edges = [edge for edge in manifest.inputs if edge.role.split(".")[-1] in roles]
        if manifest.kind == "scientist.decision_packet" and not edges:
            raise ValueError("phase5_packet_subject_not_established")
        if any(
            edge.artifact_id != expected.artifact_id
            or edge.manifest_profile_sha256 != expected.manifest_profile_sha256
            for edge in edges
        ):
            raise ValueError("phase5_judge_target_edge_mismatch")
        for section in (
            document,
            _as_mapping(document.get("inputs")),
            _as_mapping(document.get("artifacts")),
        ):
            for role in roles:
                declared = section.get(role)
                if declared is None:
                    continue
                if isinstance(declared, str) and edges and declared == str(expected.artifact_id):
                    continue
                if _core_artifact_ref(declared) != expected:
                    raise ValueError("phase5_judge_target_mismatch")


def _phase5_judge_verdict(
    ctx: ExecutionContext,
    state: ExperimentState,
    request: Phase5ArtifactPreflightInput,
) -> tuple[Any, ArtifactRef | None, tuple[Phase5SelectedInput, ...]]:
    from polisyos.scientist.methods.search.judge_stack import JudgeStack, persist_judge_verdict

    store = _ctx_store(ctx)
    bundle = _judge_input_bundle_from_state(state)
    selected: tuple[Phase5SelectedInput, ...] = ()
    target = None
    if store is None or bundle is None or request.artifact_ref is None:
        verdict = _blocked_judge_verdict("phase5_judge_input_missing")
    else:
        try:
            from polisyos.core.artifacts import load_core_json_artifact

            manifest, ref, _ = _resolve_selected_input(
                ctx,
                request.artifact_ref,
                role="target_artifact",
                expected_kind=request.artifact_kind,
            )
            target = _phase5_selected_input("target_artifact", manifest, ref)
            selected = _verified_judge_inputs(
                ctx, state, bundle, load_core_json_artifact(store, ref), manifest
            )
            verdict = JudgeStack(store=store).evaluate_phase5_preflight(bundle)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError):
            verdict = _blocked_judge_verdict("phase5_judge_input_not_established")
    if store is None:
        return verdict, None, ()
    inputs = [
        input_ref_from_artifact_ref(
            ArtifactRef.model_validate(item.artifact.model_dump()),
            role=item.role,
        )
        for item in (*selected, *((target,) if target else ()))
    ]
    ref = persist_judge_verdict(store, verdict, inputs=inputs)
    return verdict.model_copy(update={"audit_log_ref": ref}), ref, selected


def _judge_input_bundle_from_state(state: ExperimentState) -> Any | None:
    if all(
        state.params.get(key) is not None
        for key in ("phase5_judge_input_bundle", "judge_input_bundle")
    ):
        return None
    for key in ("phase5_judge_input_bundle", "judge_input_bundle"):
        value = state.params.get(key)
        if value is None:
            continue
        from polisyos.scientist.methods.search.judge_stack import JudgeInputBundle

        if isinstance(value, JudgeInputBundle):
            return value
        try:
            return JudgeInputBundle.model_validate(value)
        except (TypeError, ValueError):
            continue
    return None


def _blocked_judge_verdict(reason: str) -> Any:
    from polisyos.ir import FailureSeverity, TypedFailureCard
    from polisyos.scientist.methods.search.judge_stack import (
        JudgeName,
        JudgeVerdict,
        SingleJudgeVerdict,
    )

    per_judge = {}
    failures = []
    for judge in JudgeName:
        card = TypedFailureCard(
            judge_name=judge.value,
            failure_type=reason,
            severity=FailureSeverity.BLOCKER,
            description="Phase 5 could not build a judge input bundle for this artifact.",
            remediation_hint="Provide phase5_judge_input_bundle for the active run.",
        )
        failures.append(card)
        per_judge[judge.value] = SingleJudgeVerdict(
            judge_name=judge.value,
            passed=False,
            is_fatal=True,
            failure_card=card,
            violations=[reason],
            escalation_level="fatal",
        )
    return JudgeVerdict(
        per_judge=per_judge,
        composite_decision="reject",
        blocking_failures=failures,
    )


def _input_refs_for_publication(
    basis: Phase5ValidationBasis | None,
    prior_report: Phase5ArtifactIdentity | None,
) -> list[InputRef] | None:
    """Persist every exact selected target, evidence, and invocation ref as lineage."""
    if basis is None:
        return None
    selected = list(basis.selected_inputs)
    if basis.target is not None:
        selected.append(basis.target)
    inputs_by_key: dict[tuple[str, str, str | None], InputRef] = {}
    for item in selected:
        ref = ArtifactRef(
            artifact_id=ArtifactID.model_validate(item.artifact.artifact_id),
            kind=item.artifact.kind,
            media_type=item.artifact.media_type,
            manifest_profile_sha256=item.artifact.manifest_profile_sha256,
        )
        edge = input_ref_from_artifact_ref(ref, role=item.role)
        inputs_by_key[(str(edge.artifact_id), edge.role, edge.manifest_profile_sha256)] = edge
    if prior_report is not None:
        ref = ArtifactRef(
            artifact_id=ArtifactID.model_validate(prior_report.artifact_id),
            kind=prior_report.kind,
            media_type=prior_report.media_type,
            manifest_profile_sha256=prior_report.manifest_profile_sha256,
        )
        edge = input_ref_from_artifact_ref(ref, role="prior_phase5_report_audit")
        inputs_by_key[(str(edge.artifact_id), edge.role, edge.manifest_profile_sha256)] = edge
    return (
        sorted(
            inputs_by_key.values(),
            key=lambda item: (item.role, str(item.artifact_id), item.manifest_profile_sha256 or ""),
        )
        or None
    )


def _run_berl_validation(record: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        from polisyos.berl.contracts.validation_rules import (
            validate_persisted_explanation_bundle_payload,
        )

        # The envelope kind is a transport discriminator, not a BERL field.
        bundle_payload = dict(record)
        if bundle_payload.get("kind") == "scientist.explanation_bundle":
            bundle_payload.pop("kind")
        _, result = validate_persisted_explanation_bundle_payload(bundle_payload)
        return {
            "passed": result.passed,
            "display_policy": result.display_policy,
            "violations": list(result.violations),
            "warnings": list(result.warnings),
        }
    except (ImportError, TypeError, ValueError):
        return None


def _first_fairness_audit_payload(mappings: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    for record in mappings:
        if "fairness_audit" in record:
            return _as_mapping(record.get("fairness_audit"))
        if "fairness_audit_report" in record:
            return _as_mapping(record.get("fairness_audit_report"))
        if record.get("kind") == "scientist.fairness_audit_report":
            return _as_mapping(record)
    return None


def _resolve_readiness(base: str, components: Iterable[Phase5GateComponent]) -> str:
    readiness = base
    for component in components:
        if component.required and component.status in {"blocked", "fail", "not_run"}:
            readiness = _max_readiness(readiness, "blocked")
        elif component.status == "warn":
            readiness = _max_readiness(readiness, "monitor")
    return readiness


def _resolve_verdict(components: Iterable[Phase5GateComponent], readiness: str) -> str:
    component_list = list(components)
    if any(
        component.required and component.status in _BLOCKING_STATUSES
        for component in component_list
    ):
        return "blocked"
    if readiness in {"restricted", "blocked"}:
        return "blocked"
    if any(component.status == "warn" for component in component_list) or readiness == "monitor":
        return "warn"
    return "pass"


def _gate_failures(components: Iterable[Phase5GateComponent]) -> list[str]:
    failures: list[str] = []
    for component in components:
        if not component.required or component.status not in _BLOCKING_STATUSES:
            continue
        failures.extend(component.blockers or [f"{component.name}:{component.status}"])
    return failures


def _summary(verdict: str, readiness: str, failures: list[str]) -> str:
    if failures:
        return (
            f"Phase 5 validation {verdict}; readiness={readiness}; {len(failures)} gate failure(s)."
        )
    return f"Phase 5 validation {verdict}; readiness={readiness}."


def _max_readiness(left: str, right: str) -> str:
    return left if _READINESS_ORDER.get(left, 0) >= _READINESS_ORDER.get(right, 0) else right


def _norm_status(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip().lower().replace("-", "_")


def _tier_value(value: Any) -> int | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    text = str(raw).strip().upper()
    text = text.replace("READINESSTIER.", "").replace("TIER_", "T").replace("R_", "R")
    if text.startswith("R") and text[1:].isdigit():
        return int(text[1:])
    if text.startswith("T") and text[1:].isdigit():
        return int(text[1:])
    if text.isdigit():
        return int(text)
    aliases = {"low": 1, "medium": 2, "high": 3, "strict": 4}
    return aliases.get(text.lower())


def _path(payload: Mapping[str, Any], *keys: str) -> Any:
    current: Any = payload
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _artifact_ref_to_text(ref: ArtifactRef | ExplanationBundleRef | str | None) -> str | None:
    if ref is None:
        return None
    if isinstance(ref, str):
        return ref
    return str(ref.artifact_id)


def _first_present_string(*values: Any) -> str | None:
    for value in values:
        if value is None:
            continue
        ref_text = _ref_to_artifact_id(value)
        return ref_text or str(value)
    return None


def _collect_ref_strings(payload: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for key, value in payload.items():
        if not key.endswith("_ref") and key not in {"artifact_ref", "evidence_refs"}:
            continue
        if isinstance(value, list | tuple):
            refs.extend(_ref_to_artifact_id(item) or str(item) for item in value if item)
        elif value:
            refs.append(_ref_to_artifact_id(value) or str(value))
    return refs


def _is_prediction_interval_or_set(record: Mapping[str, Any]) -> bool:
    contract_id = str(record.get("contract_id") or record.get("kind") or "")
    return (
        "prediction_interval_result" in contract_id
        or "prediction_set_result" in contract_id
        or {"lower", "upper"}.issubset(record.keys())
        or "prediction_set" in record
    )


def _is_prediction_result(record: Mapping[str, Any]) -> bool:
    contract_id = str(record.get("contract_id") or record.get("kind") or "")
    return (
        "prediction_result" in contract_id
        or "prediction_interval_result" in contract_id
        or "prediction_set_result" in contract_id
    )


def _advisor_consensus_payload(
    payload: Mapping[str, Any],
    advisor_result: Any | None,
) -> dict[str, Any] | None:
    if advisor_result is not None:
        consensus = getattr(advisor_result, "cross_method_consensus", None)
        if consensus is not None:
            return _as_mapping(consensus)
    for key in ("advisor_consensus", "cross_method_consensus"):
        value = payload.get(key)
        if value is not None:
            return _as_mapping(value)
    method_advisor = _as_mapping(payload.get("method_advisor"))
    if method_advisor.get("cross_method_consensus") is not None:
        return _as_mapping(method_advisor.get("cross_method_consensus"))
    return None
