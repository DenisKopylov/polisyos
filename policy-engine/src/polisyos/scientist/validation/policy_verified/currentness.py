"""Currentness admission for engine-produced verified policy reports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from polisyos.core.artifacts import ArtifactReader
from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
from polisyos.core.contracts.scientist import VerifiedPolicyReportRef
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.validation.policy_verified.models import (
    VerifiedPolicyReport,
    load_verified_policy_report,
)

VerifiedPolicyReportCurrentness = Literal["current", "stale", "not_established", "invalid"]
VERIFIED_POLICY_REPORT_SOURCE_BASIS_ID = "verified-policy-report-state-v2"
# BuildVerifiedPolicyReportNode receives the complete producer-visible maps. The
# explicit refs are separately declared because the node also reads them directly.
VERIFIED_POLICY_REPORT_SOURCE_READ_PATHS = (
    "run_id",
    "execution_profile",
    "inputs",
    "artifacts_index",
    "reports_index",
    "params",
    "policy_request_ref",
    "policy_option_set_ref",
    "source_verification_report_ref",
    "verified_policy_report_ref",
    "params.fairness_intersection_requirements",
)


@dataclass(frozen=True)
class VerifiedPolicyReportAdmission:
    """Currentness result for a selected policy-verification report."""

    status: VerifiedPolicyReportCurrentness
    report: VerifiedPolicyReport | None
    artifact_ref: ArtifactRef | None
    reason_code: str

    @property
    def is_current(self) -> bool:
        """Return whether the report has an exact current producer receipt."""
        return self.status == "current" and self.report is not None


def artifact_manifest_inputs_match(
    store: ArtifactReader,
    artifact_ref: ArtifactRef,
    expected_inputs: Mapping[str, ArtifactRef],
) -> bool:
    """Check exact producer input edges for one selected artifact view.

    Each expected role must occur once and bind the same artifact ID and
    selected manifest profile. Unrelated roles are allowed for producers that
    also read optional context artifacts.
    """
    try:
        manifest = store.get_manifest(artifact_ref)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    for role, expected_ref in expected_inputs.items():
        matching_edges = [edge for edge in manifest.inputs if edge.role == role]
        if len(matching_edges) != 1:
            return False
        edge = matching_edges[0]
        if (
            str(edge.artifact_id) != str(expected_ref.artifact_id)
            or edge.manifest_profile_sha256 != expected_ref.manifest_profile_sha256
        ):
            return False
    return True


def _has_unproven_positive_projection(report: VerifiedPolicyReport) -> bool:
    """Return whether a v1 report projects legal authority without semantic proof.

    SourceVerificationReport v1 has no independently verified claim-to-source
    relation. A producer receipt therefore cannot make these derived positive
    fields admissible; candidate and hypothesis-only reports remain replayable.
    """
    return bool(
        report.verified_legal_basis
        or report.verified_findings
        or report.citation_appendix
        or any(
            not option.hypothesis_basis or option.legal_basis_refs or option.evidence_links
            for option in report.policy_options
        )
        or any(report.intervention_legal_basis_map.values())
    )


def resolve_current_verified_policy_report(
    ctx: ExecutionContext,
    state: ExperimentState,
    selector: ArtifactRef | None = None,
) -> VerifiedPolicyReportAdmission:
    """Resolve current policy-report evidence through its engine producer and source maps."""
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_VERIFIED_POLICY_REPORT_REF,
    )

    selected_refs = [
        ref
        for ref in (
            state.verified_policy_report_ref,
            state.artifacts_index.get(ARTIFACT_VERIFIED_POLICY_REPORT_REF),
        )
        if ref is not None
    ]
    artifact_ref = selector or (selected_refs[0] if selected_refs else None)
    if artifact_ref is None:
        return VerifiedPolicyReportAdmission(
            "not_established", None, None, "verified_policy_report_absent"
        )
    key = artifact_ref_identity_key(artifact_ref)
    if not selected_refs or any(artifact_ref_identity_key(ref) != key for ref in selected_refs):
        return VerifiedPolicyReportAdmission(
            "stale", None, artifact_ref, "verified_policy_report_not_currently_selected"
        )

    try:
        report = load_verified_policy_report(
            ctx.store,
            VerifiedPolicyReportRef.model_validate(artifact_ref.model_dump(mode="json")),
        )
    except Exception:
        return VerifiedPolicyReportAdmission(
            "invalid", None, artifact_ref, "verified_policy_report_owner_profile_invalid"
        )

    try:
        from polisyos.scientist.nodes.builtins.decide.build_verified_policy_report import (
            BuildVerifiedPolicyReportNode,
        )
        from polisyos.scientist.orchestration.engine.producer_currentness import (
            resolve_engine_produced_artifact,
        )

        spec = BuildVerifiedPolicyReportNode().spec
        producer = resolve_engine_produced_artifact(
            ctx,
            state,
            artifact_ref,
            expected_component_id=str(spec.metadata.component_id),
            expected_node_spec=spec,
            source_read_paths=VERIFIED_POLICY_REPORT_SOURCE_READ_PATHS,
        )
    except Exception:
        return VerifiedPolicyReportAdmission(
            "not_established", report, artifact_ref, "verified_policy_report_currentness_failed"
        )
    if producer.status == "current" and _has_unproven_positive_projection(report):
        return VerifiedPolicyReportAdmission(
            "not_established",
            None,
            artifact_ref,
            "verified_policy_report_semantic_proof_not_established",
        )
    return VerifiedPolicyReportAdmission(
        producer.status,
        report,
        artifact_ref,
        producer.reason_code,
    )


__all__ = [
    "VERIFIED_POLICY_REPORT_SOURCE_BASIS_ID",
    "VERIFIED_POLICY_REPORT_SOURCE_READ_PATHS",
    "VerifiedPolicyReportAdmission",
    "VerifiedPolicyReportCurrentness",
    "artifact_manifest_inputs_match",
    "resolve_current_verified_policy_report",
]
