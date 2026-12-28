"""Public scientist publisher module API and decision-grade compiler."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import math
import tempfile
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    CoreJsonStructureBoundsScanner,
    SegmentedArtifactMetadata,
    SegmentedArtifactProfile,
    artifact_manifest_profile_sha256,
    iter_segmented_artifact,
    read_core_json_artifact_bounded,
    write_segmented_artifact,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import (
    CanonSpec,
    from_canonical_obj,
)
from polisyos.scientist.evidence.claims.export import (
    ClaimExportAudience,
    ClaimLedgerExport,
    _claim_publication_ready,
)
from polisyos.scientist.evidence.claims.head_index import (
    ClaimDeliveryLease,
    ClaimLedgerCurrentHeadProjection,
    ClaimLedgerExportService,
    ClaimLedgerHeadResolutionNonReceipt,
    ClaimLedgerOwnerKey,
    ClaimLedgerOwnerPort,
    PersistedClaimLedgerHead,
    _RepositoryClaimLedgerOwner,
    project_claim_ledger_current_head,
)
from polisyos.scientist.evidence.claims.models import ClaimPublishability
from polisyos.scientist.governance.continuous.reports import (
    DecisionValidityReport,
    export_public_validity_report,
)
from polisyos.scientist.governance.human_review.models import HumanReviewPacket
from polisyos.scientist.governance.human_review.packets import review_packet_summary
from polisyos.scientist.methods.research_dag.models import ResearchDAGArtifact
from polisyos.scientist.methods.research_dag.replay import (
    legacy_replay_status,
    public_replay_export,
)

if TYPE_CHECKING:
    from polisyos.scientist.orchestration.orchestrator import DecisionCard
    from polisyos.scientist.validation.decision_validity import DecisionValidityService


DECISION_GRADE_COMPILER_FLAG = "scientist.best_in_class.wave2.phase2_7.decision_grade_compiler"
COMPILER_BACKED_DECISION_CARD_FLAG = (
    "scientist.best_in_class.wave2.phase2_7.compiler_backed_decision_card"
)
DECISION_GRADE_EXPORT_KIND = "scientist.decision_grade_export"
DECISION_GRADE_EXPORT_SCHEMA_NAME = "polisyos.scientist.DecisionGradeExport"
DECISION_GRADE_EXPORT_SCHEMA_VERSION = "1.1"
DECISION_GRADE_EXPORT_SEGMENT_KIND = "scientist.decision_grade_export.segment"
DECISION_GRADE_EXPORT_SEGMENT_INDEX_KIND = "scientist.decision_grade_export.segment_index"
_SEGMENTED_ARTIFACT_ROOT_SCHEMA_NAME = "polisyos.core.segmented_artifact.root"

FORBIDDEN_PUBLIC_EXPORT_TOKENS: tuple[str, ...] = (
    "hidden_benchmark",
    "hidden_eval",
    "hidden_holdout",
    "private_eval",
    "internal_monitor",
    "benchmark_answer",
    "raw_transcript",
    "system_prompt",
    "developer_prompt",
)


class OutputAudience(str, Enum):
    """Audience-specific compiler tiers."""

    PUBLIC = "public"
    REVIEWER = "reviewer"
    EXPERT = "expert"
    MACHINE = "machine"


class OutputOmissionRecord(BaseModel):
    """Intentional omission from an audience export."""

    model_config = ConfigDict(extra="forbid")

    field_path: str = Field(min_length=1)
    audience: OutputAudience
    reason: str = Field(min_length=1)
    hidden_ref: ArtifactRef | None = None

    @field_validator("field_path", "reason")
    @classmethod
    def _non_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("output omission fields cannot be blank")
        return value


class DecisionGradeExport(BaseModel):
    """Compiled output tier derived from the same claim ledger and research DAG."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1"] = "1.1"
    run_id: str = Field(min_length=1)
    audience: OutputAudience
    claims_ref: ArtifactRef
    research_dag_ref: ArtifactRef
    payload: dict[str, Any]
    omissions: list[OutputOmissionRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_export_contract(self) -> DecisionGradeExport:
        if self.payload.get("schema_version") != self.schema_version:
            raise ValueError("decision_grade_export_payload_schema_version_mismatch")
        trust = self.payload.get("trust_provenance")
        if not isinstance(trust, Mapping):
            raise ValueError("decision-grade exports require trust_provenance")
        if trust.get("schema_version") != self.schema_version:
            raise ValueError("decision_grade_export_trust_schema_version_mismatch")
        _validate_trust_refs(
            trust,
            claims_ref=self.claims_ref,
            research_dag_ref=self.research_dag_ref,
            schema_version=self.schema_version,
        )
        current_head = ClaimLedgerCurrentHeadProjection.model_validate(
            self.payload.get("claim_current_head")
        )
        if current_head.ledger_artifact_ref != self.claims_ref:
            raise ValueError("decision-grade claim current-head trust mismatch")
        _validate_current_head_trust(
            trust,
            current_head=current_head,
            schema_version=self.schema_version,
        )
        governance = self.payload.get("continuous_governance")
        if (
            isinstance(governance, Mapping)
            and "status" in governance
            and "continuous_governance_status" in trust
            and governance.get("status") != trust.get("continuous_governance_status")
        ):
            raise ValueError("decision_grade_export_validity_status_mismatch")

        blocked_count = _blocked_count(self.payload)
        visible_blocked = _has_visible_blocked_claims(self.payload)
        if blocked_count > 0:
            if self.audience in {
                OutputAudience.REVIEWER,
                OutputAudience.EXPERT,
                OutputAudience.MACHINE,
            }:
                if not visible_blocked:
                    raise ValueError("reviewer/expert/machine exports must include blocked claims")
            elif not any(_omission_covers_blockers(item) for item in self.omissions):
                raise ValueError("blocked claims cannot be silently omitted")

        if self.audience is OutputAudience.PUBLIC:
            if any(item.hidden_ref is not None for item in self.omissions):
                raise ValueError("public omissions must not expose hidden refs")
            _raise_if_forbidden_public_export(self.payload)
        return self

    def current_card(
        self,
        *,
        claim_owner: ClaimLedgerOwnerPort,
        validity: DecisionValidityService,
        can_read_packet: Callable[[str], bool],
    ) -> DecisionCard:
        """Build a current card only while its exact Claim and packet bindings are held."""
        report = self.payload.get("continuous_governance")
        report = report if isinstance(report, Mapping) else {}
        packet = report.get("decision_packet_ref")
        packet_id = packet.get("artifact_id") if isinstance(packet, Mapping) else packet
        if (
            not isinstance(packet_id, str)
            or self.schema_version != DECISION_GRADE_EXPORT_SCHEMA_VERSION
            or not isinstance(claim_owner, _RepositoryClaimLedgerOwner)
            or validity is not claim_owner.completed_batches
        ):
            raise ValueError("decision_packet_claim_projection_not_established")
        selected = validity.read_registered_packet_ref(packet_id)
        if selected is None or (
            isinstance(packet, Mapping) and ArtifactRef.model_validate(packet) != selected
        ):
            raise ValueError("decision_packet_view_not_current")
        if not can_read_packet(packet_id):
            raise ValueError("decision_packet_access_not_established")
        current_head = ClaimLedgerCurrentHeadProjection.model_validate(
            self.payload.get("claim_current_head")
        )
        return _apply_under_current_claim_fence(
            store=claim_owner.store,
            claim_owner=claim_owner,
            claim_owner_key=current_head.owner_key,
            audience=self.audience,
            expected_packet_ref=selected,
            apply=lambda head, claim_export: decision_grade_export_current_card_from_snapshot(
                self,
                head=head,
                claim_export=claim_export,
                validity=validity,
                selected_packet_ref=selected,
                can_read_packet=can_read_packet,
            ),
        )


class HistoricalDecisionGradeExportMetadata(BaseModel):
    """Non-authoritative identifiers for an export whose claims are not re-admitted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0", "1.1"]
    run_id: str = Field(min_length=1)
    audience: OutputAudience
    claim_currentness: Literal["not_established"] = "not_established"


def decision_grade_export_current_card_from_snapshot(
    export: DecisionGradeExport,
    *,
    head: PersistedClaimLedgerHead,
    claim_export: ClaimLedgerExport,
    validity: DecisionValidityService,
    selected_packet_ref: ArtifactRef,
    can_read_packet: Callable[[str], bool],
) -> DecisionCard:
    """Project a card from an already-held Claim and packet-bound snapshot.

    This function does not resolve Claim ownership. Call it inside the callback
    supplied to ``apply_current_decision_grade_export[_async]``.
    """
    from polisyos.scientist.orchestration.orchestrator import DecisionCard

    _verify_claim_export_snapshot(export, head, claim_export)
    if type(selected_packet_ref) is not ArtifactRef:
        raise ValueError("decision_packet_view_not_current")
    report = export.payload.get("continuous_governance")
    report = report if isinstance(report, Mapping) else {}
    packet = report.get("decision_packet_ref")
    packet_id = packet.get("artifact_id") if isinstance(packet, Mapping) else packet
    if (
        not isinstance(packet_id, str)
        or str(selected_packet_ref.artifact_id) != packet_id
        or (
            isinstance(packet, Mapping)
            and ArtifactRef.model_validate(packet) != selected_packet_ref
        )
    ):
        raise ValueError("decision_packet_claim_projection_not_established")
    before = validity.read_run_index_projection(selected_packet_ref)
    if before is None or before.decision_packet_ref != packet_id:
        raise ValueError("decision_packet_validity_not_established")
    if validity.read_run_index_projection(selected_packet_ref) != before:
        raise ValueError("decision_packet_validity_changed")
    live = before.status.value
    if live == "active" and not before.review_required and not before.superseded_by_ref:
        return DecisionCard.from_decision_grade_export(export)

    status = "review_required" if live in {"active", "requires_human_review"} else live
    reasons = [f"current_packet={status}"]
    if before.superseded_by_ref and can_read_packet(before.superseded_by_ref):
        reasons.append(f"replacement={before.superseded_by_ref}")
    view = export.model_dump(mode="json")
    view["payload"]["continuous_governance"] = {**report, "status": status}
    view["payload"]["trust_provenance"]["continuous_governance_status"] = status
    card = DecisionCard.from_decision_grade_export(view, additional_warnings=tuple(reasons))
    return replace(
        card,
        decision_status_source="DecisionValidityService.read_run_index_projection",
    )


def compile_decision_grade_export(
    *,
    run_id: str,
    audience: OutputAudience | str,
    research_dag_ref: ArtifactRef,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
    research_dag: ResearchDAGArtifact,
    decision_payload: Mapping[str, Any] | None = None,
    evidence_bundle_ref: ArtifactRef | None = None,
    benchmark_authority_verdict: Any | None = None,
    human_review_packet: HumanReviewPacket | None = None,
    human_review_packet_ref: ArtifactRef | None = None,
    continuous_governance_report: DecisionValidityReport | Mapping[str, Any] | None = None,
    continuous_governance_report_ref: ArtifactRef | None = None,
    reissue_packet_ref: ArtifactRef | None = None,
    withdrawal_record_ref: ArtifactRef | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> DecisionGradeExport:
    """Compile one audience-specific output from governed research artifacts."""

    resolved_audience = OutputAudience(audience)
    decision = dict(decision_payload or {})
    claim_audience = _claim_export_audience(resolved_audience)
    before = claim_owner.resolve_current(owner_key=claim_owner_key)
    if isinstance(before, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(before.code)
    claim_export = ClaimLedgerExportService(claim_owner=claim_owner).export(
        owner_key=claim_owner_key,
        audience=claim_audience,
    )
    if isinstance(claim_export, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(claim_export.code)
    confirmed_export = ClaimLedgerExportService(claim_owner=claim_owner).export(
        owner_key=claim_owner_key,
        audience=claim_audience,
    )
    if isinstance(confirmed_export, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(confirmed_export.code)
    after = claim_owner.resolve_current(owner_key=claim_owner_key)
    if isinstance(after, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(after.code)
    if after != before or confirmed_export != claim_export:
        raise ValueError("claim_head_changed_during_export")
    if claim_export.audience != claim_audience:
        raise ValueError("claim_owner_export_audience_mismatch")
    claim_current_head = project_claim_ledger_current_head(
        head=before,
        claim_export=claim_export,
    )
    claims_ref = before.statement.ledger_artifact_ref
    _validate_compile_sources(
        run_id=run_id,
        claims_ref=claims_ref,
        claim_export=claim_export,
        research_dag=research_dag,
    )
    ledger_summary = _claim_summary_from_export(claim_export)
    blocked_summary = _blocked_summary_from_export(claim_export)
    replay_export = public_replay_export(research_dag)
    governance = _continuous_governance_payload(
        continuous_governance_report,
        audience=resolved_audience,
    )
    trust = _trust_provenance(
        claims_ref=claims_ref,
        claim_current_head=claim_current_head,
        research_dag_ref=research_dag_ref,
        claim_export=claim_export,
        research_dag=research_dag,
        research_replay=replay_export,
        continuous_governance=governance,
        evidence_bundle_ref=evidence_bundle_ref,
        human_review_packet_ref=human_review_packet_ref,
        continuous_governance_report_ref=continuous_governance_report_ref,
        reissue_packet_ref=reissue_packet_ref,
        withdrawal_record_ref=withdrawal_record_ref,
    )

    omissions = _omissions_for_claim_export(claim_export, audience=resolved_audience)
    common = {
        "schema_version": DECISION_GRADE_EXPORT_SCHEMA_VERSION,
        "run_id": run_id,
        "audience": resolved_audience.value,
        "claim_ledger_summary": ledger_summary,
        "research_dag_summary": _research_dag_summary(research_dag, replay_export),
        "continuous_governance": governance,
        "trust_provenance": trust,
        "claim_current_head": claim_current_head.model_dump(mode="json"),
        "metadata": dict(metadata or {}),
    }

    if resolved_audience is OutputAudience.PUBLIC:
        payload = {
            **common,
            "tier": "public_summary",
            "summary": _public_summary(claim_export.model_dump(mode="json")),
            "approved_claims": _visible_claims(claim_export.model_dump(mode="json")),
            "limits": _public_limits(
                ledger_summary=ledger_summary,
                blocked_summary=blocked_summary,
                replay_export=replay_export,
            ),
            "blocked_claim_summary": {
                "schema_version": "1.0",
                "run_id": run_id,
                "blocked_count": blocked_summary.get("blocked_count", 0),
                "blocked_claims_omitted": bool(blocked_summary.get("blocked_count", 0)),
            },
            "research_path": _public_research_path(replay_export),
        }
    elif resolved_audience is OutputAudience.REVIEWER:
        payload = {
            **common,
            "tier": "reviewer_packet",
            "claim_ledger_export": claim_export.model_dump(mode="json"),
            "blocked_claim_summary": blocked_summary,
            "reviewer_controls": _reviewer_controls(human_review_packet),
            "evidence": _evidence_payload(
                claim_export,
                evidence_bundle_ref=evidence_bundle_ref,
            ),
            "research_replay": replay_export,
        }
    elif resolved_audience is OutputAudience.EXPERT:
        payload = {
            **common,
            "tier": "expert_appendix",
            "claim_ledger_export": claim_export.model_dump(mode="json"),
            "blocked_claim_summary": blocked_summary,
            "methods": _methods_payload(research_dag, replay_export),
            "uncertainty": _dict_section(decision, "uncertainty"),
            "assumptions": _assumptions_payload(decision),
            "benchmark_authority": _benchmark_payload(benchmark_authority_verdict),
            "research_replay": replay_export,
        }
    else:
        payload = {
            **common,
            "tier": "machine_export",
            "claim_ledger_export": claim_export.model_dump(mode="json"),
            "blocked_claim_summary": blocked_summary,
            "research_replay": replay_export,
            "refs": {
                "claims_ref": _artifact_ref_payload(claims_ref),
                "research_dag_ref": _artifact_ref_payload(research_dag_ref),
                "evidence_bundle_ref": _optional_artifact_ref_payload(evidence_bundle_ref),
                "human_review_packet_ref": _optional_artifact_ref_payload(human_review_packet_ref),
                "continuous_governance_report_ref": _optional_artifact_ref_payload(
                    continuous_governance_report_ref
                ),
                "reissue_packet_ref": _optional_artifact_ref_payload(reissue_packet_ref),
                "withdrawal_record_ref": _optional_artifact_ref_payload(withdrawal_record_ref),
            },
            "frontend_trust_view": _frontend_trust_view(
                trust=trust,
                claim_export=claim_export.model_dump(mode="json"),
                blocked_summary=blocked_summary,
                replay_export=replay_export,
            ),
        }

    return DecisionGradeExport(
        run_id=run_id,
        audience=resolved_audience,
        claims_ref=claims_ref,
        research_dag_ref=research_dag_ref,
        payload=payload,
        omissions=omissions,
    )


def compile_decision_grade_exports(
    *,
    run_id: str,
    research_dag_ref: ArtifactRef,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
    research_dag: ResearchDAGArtifact,
    audiences: tuple[OutputAudience | str, ...] = tuple(OutputAudience),
    **kwargs: Any,
) -> dict[OutputAudience, DecisionGradeExport]:
    """Compile multiple audience tiers and validate shared provenance refs."""

    exports = {
        OutputAudience(audience): compile_decision_grade_export(
            run_id=run_id,
            audience=OutputAudience(audience),
            research_dag_ref=research_dag_ref,
            claim_owner=claim_owner,
            claim_owner_key=claim_owner_key,
            research_dag=research_dag,
            **kwargs,
        )
        for audience in audiences
    }
    assert_decision_grade_exports_consistent(exports.values())
    return exports


def assert_decision_grade_exports_consistent(
    exports: Any,
) -> None:
    """Ensure output tiers share one Claim head, status and readiness summary."""

    export_list = list(exports)
    if not export_list:
        raise ValueError("at least one decision-grade export is required")
    claims_refs = {_artifact_ref_key(item.claims_ref) for item in export_list}
    dag_refs = {_artifact_ref_key(item.research_dag_ref) for item in export_list}
    if len(claims_refs) != 1 or len(dag_refs) != 1:
        raise ValueError("decision-grade exports must share claims_ref and research_dag_ref")
    current_head_views: set[str] = set()
    ledger_summaries: set[str] = set()
    validity_statuses: set[str] = set()
    validity_bindings: set[str] = set()
    validity_report_refs: set[str] = set()
    metadata_views: set[str] = set()
    run_ids: set[str] = set()
    schema_versions: set[str] = set()
    audiences: set[OutputAudience] = set()
    non_public_claim_projections: list[dict[str, str]] = []
    public_export: DecisionGradeExport | None = None
    for item in export_list:
        if item.audience in audiences:
            raise ValueError("decision-grade exports must have one output per audience")
        audiences.add(item.audience)
        schema_versions.add(item.schema_version)
        if item.payload.get("run_id") != item.run_id:
            raise ValueError("decision-grade export run binding mismatch")
        if item.payload.get("audience") != item.audience.value:
            raise ValueError("decision-grade export audience binding mismatch")
        run_ids.add(item.run_id)
        metadata_views.add(_projection_json_key(item.payload.get("metadata")))
        if item.audience is OutputAudience.PUBLIC:
            public_export = item
        current_head = ClaimLedgerCurrentHeadProjection.model_validate(
            item.payload.get("claim_current_head")
        )
        current_head_views.add(
            json.dumps(
                current_head.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        ledger_summary = item.payload.get("claim_ledger_summary")
        if not isinstance(ledger_summary, Mapping):
            raise ValueError("decision-grade exports require a claim ledger summary")
        ledger_summaries.add(
            json.dumps(
                ledger_summary,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        governance = item.payload.get("continuous_governance")
        trust = item.payload.get("trust_provenance")
        if not isinstance(governance, Mapping) or not isinstance(trust, Mapping):
            raise ValueError("decision-grade exports require validity status projections")
        governance_status = governance.get("status")
        trust_status = trust.get("continuous_governance_status")
        if governance_status != trust_status:
            raise ValueError("decision-grade export validity status projections disagree")
        validity_statuses.add(_projection_json_key(governance_status))
        validity_bindings.add(_validity_binding_projection(governance))
        sidecar_refs = trust.get("sidecar_refs")
        report_ref = (
            sidecar_refs.get("continuous_governance_report_ref")
            if isinstance(sidecar_refs, Mapping)
            else None
        )
        validity_report_refs.add(_projection_json_key(report_ref))
        if item.audience is not OutputAudience.PUBLIC:
            rows = item.payload.get("claim_ledger_export")
            if not isinstance(rows, Mapping) or not isinstance(rows.get("claims"), list):
                raise ValueError("non-public decision-grade exports require claim status rows")
            non_public_claim_projections.append(_claim_projection(rows["claims"], public=False))

    if audiences != set(OutputAudience):
        raise ValueError("decision-grade export bundle must include every output audience")
    if len(schema_versions) != 1:
        raise ValueError("decision-grade exports must share one schema version")
    if len(run_ids) != 1:
        raise ValueError("decision-grade exports must share one run")
    if len(metadata_views) != 1:
        raise ValueError("decision-grade exports must share one decision metadata projection")
    if len(current_head_views) != 1:
        raise ValueError("decision-grade exports must share one exact Claim head projection")
    if len(ledger_summaries) != 1:
        raise ValueError("decision-grade exports must share one Claim readiness summary")
    if len(validity_statuses) != 1:
        raise ValueError("decision-grade exports must share one current validity status")
    if len(validity_bindings) != 1 or len(validity_report_refs) != 1:
        raise ValueError("decision-grade exports must share one validity source binding")
    if non_public_claim_projections and any(
        status_view != non_public_claim_projections[0]
        for status_view in non_public_claim_projections[1:]
    ):
        raise ValueError("decision-grade exports disagree on claim projections")
    if public_export is not None and non_public_claim_projections:
        _assert_public_claim_projection(
            public_export,
            non_public_claim_projections[0],
        )


def _projection_json_key(value: Any) -> str:
    """Return one canonical comparison key for JSON-shaped projection data."""

    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("decision-grade projection is not canonical JSON") from exc


def _claim_projection(
    claim_rows: object,
    *,
    public: bool,
) -> dict[str, str]:
    """Return a claim-ID keyed projection of public decision-bearing fields."""

    if not isinstance(claim_rows, list):
        raise ValueError("decision-grade export claim rows are not a list")
    fields = (
        "text",
        "claim_type",
        "support_status",
        "publishability",
        "readiness_level",
        "source_attribution",
    )
    result: dict[str, str] = {}
    for row in claim_rows:
        if not isinstance(row, Mapping):
            raise ValueError("decision-grade export claim row is not a mapping")
        claim_id = row.get("claim_id")
        if not isinstance(claim_id, str) or not claim_id.strip() or claim_id in result:
            raise ValueError("decision-grade export claim IDs are missing or duplicated")
        if public and row.get("publishability") != ClaimPublishability.PUBLISHABLE.value:
            raise ValueError("public decision-grade claims must retain publishable status")
        result[claim_id] = _projection_json_key(tuple(row.get(field) for field in fields))
    return result


def _validity_binding_projection(governance: Mapping[str, Any]) -> str:
    """Return the decision packet and status source identity for one audience."""

    packet_ref = governance.get("decision_packet_ref")
    if isinstance(packet_ref, Mapping):
        packet_id = packet_ref.get("artifact_id")
        if not isinstance(packet_id, str) or not packet_id.strip():
            raise ValueError("decision-grade validity packet reference is invalid")
    elif isinstance(packet_ref, ArtifactRef):
        packet_id = str(packet_ref.artifact_id)
    elif isinstance(packet_ref, str) or packet_ref is None:
        packet_id = packet_ref
        if isinstance(packet_id, str) and not packet_id.strip():
            raise ValueError("decision-grade validity packet reference is invalid")
    else:
        raise ValueError("decision-grade validity packet reference is invalid")
    return _projection_json_key(
        {
            "schema_version": governance.get("schema_version"),
            "status": governance.get("status"),
            "decision_packet_id": packet_id,
        }
    )


def _assert_public_claim_projection(
    public_export: DecisionGradeExport,
    non_public_projections: Mapping[str, str],
) -> None:
    """Check visible claim projections and require reasons for hidden claims."""

    public_statuses = _claim_projection(
        public_export.payload.get("approved_claims"),
        public=True,
    )
    if any(
        non_public_projections.get(claim_id) != status
        for claim_id, status in public_statuses.items()
    ):
        raise ValueError("public decision-grade claim projections diverge from the owner export")

    expected_omission_paths = {
        f"claim_ledger_export.claims[{claim_id}]"
        for claim_id in non_public_projections.keys() - public_statuses.keys()
    }
    actual_omission_paths = {
        omission.field_path
        for omission in public_export.omissions
        if omission.field_path.startswith("claim_ledger_export.claims[")
    }
    if actual_omission_paths != expected_omission_paths:
        raise ValueError("public decision-grade claim omissions are incomplete or unexplained")


def decision_grade_export_inputs(export: DecisionGradeExport) -> list[InputRef]:
    """Return manifest lineage inputs for a persisted decision-grade export."""

    return [
        input_ref_from_artifact_ref(export.claims_ref, role="claims"),
        input_ref_from_artifact_ref(export.research_dag_ref, role="research_dag"),
    ]


def _verify_claim_export_snapshot(
    export: DecisionGradeExport,
    head: PersistedClaimLedgerHead,
    claim_export: ClaimLedgerExport,
) -> None:
    """Reject any owner, generation, audience, projection, or omission mismatch."""
    claim_audience = _claim_export_audience(export.audience)
    if claim_export.audience != claim_audience:
        raise ValueError("claim_owner_export_audience_mismatch")
    current_projection = project_claim_ledger_current_head(
        head=head,
        claim_export=claim_export,
    )
    if (
        export.run_id != claim_export.run_id
        or export.claims_ref != head.statement.ledger_artifact_ref
        or ClaimLedgerCurrentHeadProjection.model_validate(export.payload.get("claim_current_head"))
        != current_projection
        or export.payload.get("claim_ledger_summary") != _claim_summary_from_export(claim_export)
    ):
        raise ValueError("decision_grade_claim_owner_projection_mismatch")
    blocked_summary = _blocked_summary_from_export(claim_export)
    if export.audience is OutputAudience.PUBLIC:
        expected_blocked = {
            "schema_version": "1.0",
            "run_id": export.run_id,
            "blocked_count": blocked_summary.get("blocked_count", 0),
            "blocked_claims_omitted": bool(blocked_summary.get("blocked_count", 0)),
        }
        if (
            export.payload.get("approved_claims")
            != _visible_claims(claim_export.model_dump(mode="json"))
            or export.payload.get("blocked_claim_summary") != expected_blocked
            or export.omissions
            != _omissions_for_claim_export(
                claim_export,
                audience=OutputAudience.PUBLIC,
            )
        ):
            raise ValueError("decision_grade_claim_owner_projection_mismatch")
    elif (
        export.payload.get("claim_ledger_export") != claim_export.model_dump(mode="json")
        or export.payload.get("blocked_claim_summary") != blocked_summary
    ):
        raise ValueError("decision_grade_claim_owner_projection_mismatch")


def _apply_under_current_claim_fence[Result](
    *,
    store: Any,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
    audience: OutputAudience,
    apply: Callable[[PersistedClaimLedgerHead, ClaimLedgerExport], Result],
    expected_packet_ref: ArtifactRef | None = None,
) -> Result:
    """Run one consumer effect under the appointed owner and exact store fence."""
    if type(claim_owner) is not _RepositoryClaimLedgerOwner:
        raise ValueError("claim_owner_fence_not_established")
    if claim_owner.store is not store:
        raise ValueError("claim_owner_store_mismatch")

    result = _RepositoryClaimLedgerOwner.apply_current_export(
        claim_owner,
        owner_key=claim_owner_key,
        audience=_claim_export_audience(audience),
        expected_packet_ref=expected_packet_ref,
        apply=apply,
    )
    if isinstance(result, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(result.code)
    return result


def _verify_current_claim_export(
    export: DecisionGradeExport,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
) -> None:
    """Reject any change in owner, generation, audience projection or omissions."""
    before = claim_owner.resolve_current(owner_key=claim_owner_key)
    if isinstance(before, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(before.code)
    claim_export = ClaimLedgerExportService(claim_owner=claim_owner).export(
        owner_key=claim_owner_key,
        audience=_claim_export_audience(export.audience),
    )
    if isinstance(claim_export, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(claim_export.code)
    after = claim_owner.resolve_current(owner_key=claim_owner_key)
    if isinstance(after, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(after.code)
    if before != after:
        raise ValueError("decision_grade_claim_owner_projection_mismatch")
    _verify_claim_export_snapshot(export, before, claim_export)


def _segmented_export_context(
    *,
    head: PersistedClaimLedgerHead,
    claim_export: ClaimLedgerExport,
    audience: OutputAudience,
    run_id: str,
    schema_version: str,
) -> dict[str, str]:
    """Bind segment traversal to the exact owner and audience snapshot."""
    claim_digest = _canonical_json_sha256(claim_export, chunk_bytes=64 * 1024)
    return {
        "audience": audience.value,
        "claim_head_content_hash": head.head_content_hash,
        "claim_head_manifest_profile_sha256": head.head_ref.manifest_profile_sha256 or "",
        "claim_head_ref": str(head.head_ref.artifact_id),
        "claim_ledger_manifest_profile_sha256": (
            head.statement.ledger_artifact_ref.manifest_profile_sha256 or ""
        ),
        "claim_ledger_ref": str(head.statement.ledger_artifact_ref.artifact_id),
        "claim_projection_sha256": claim_digest,
        "generation": str(head.statement.generation),
        "owner_scope_ref": str(head.statement.owner_key.scope_ref),
        "run_id": run_id,
        "schema_version": schema_version,
    }


def _iter_json_string_tokens(value: str, *, ensure_ascii: bool) -> Iterator[str]:
    """Yield one JSON string in bounded pieces without escaping the whole value."""
    yield '"'
    for offset in range(0, len(value), 8192):
        encoded = json.dumps(value[offset : offset + 8192], ensure_ascii=ensure_ascii)
        yield encoded[1:-1]
    yield '"'


def _iter_canonical_json_tokens(
    value: object,
    *,
    spec: CanonSpec,
    depth: int = 0,
) -> Iterator[str]:
    """Yield the Core canonical JSON representation without building a full tree."""
    if depth > spec.max_depth:
        raise ValueError("Canonical JSON recursion depth exceeds max_depth")
    if value is None:
        yield "null"
        return
    if isinstance(value, bool):
        yield "true" if value else "false"
        return
    if isinstance(value, str):
        yield from _iter_json_string_tokens(value, ensure_ascii=spec.ensure_ascii)
        return
    if isinstance(value, int):
        yield json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=spec.ensure_ascii,
            separators=spec.separators,
        )
        return
    if isinstance(value, float):
        if spec.forbid_nan_inf and (math.isnan(value) or math.isinf(value)):
            raise ValueError("NaN/Inf forbidden in canonical JSON")
        if spec.forbid_floats:
            raise ValueError("float forbidden in canonical JSON")
        yield '{"_type":"float","repr":'
        yield from _iter_json_string_tokens(
            "0" if value == 0.0 else format(value, ".17g"),
            ensure_ascii=spec.ensure_ascii,
        )
        yield "}"
        return

    if isinstance(value, ClaimLedgerExport):
        # This projection can contain many claims; retain its existing arrays.
        model_value: object = {
            "schema_version": value.schema_version,
            "run_id": value.run_id,
            "audience": value.audience,
            "lifecycle_status": value.lifecycle_status,
            "claims": value.claims,
            "comparison_records": value.comparison_records,
            "omitted_claim_ids": value.omitted_claim_ids,
            "blocked_claim_ids": value.blocked_claim_ids,
            "superseded_claim_ids": value.superseded_claim_ids,
            "metadata": value.metadata,
        }
        yield from _iter_canonical_json_tokens(model_value, spec=spec, depth=depth + 1)
        return
    if isinstance(value, DecisionGradeExport):
        # Keep the large generic payload by reference; model_dump would copy it.
        model_value: object = {
            "schema_version": value.schema_version,
            "run_id": value.run_id,
            "audience": value.audience,
            "claims_ref": value.claims_ref,
            "research_dag_ref": value.research_dag_ref,
            "payload": value.payload,
            "omissions": value.omissions,
        }
        yield from _iter_canonical_json_tokens(model_value, spec=spec, depth=depth + 1)
        return
    if isinstance(value, BaseModel):
        model_value = value.model_dump(
            mode="python",
            by_alias=True,
            exclude_none=spec.exclude_none,
        )
        yield from _iter_canonical_json_tokens(model_value, spec=spec, depth=depth + 1)
        return
    if dataclasses.is_dataclass(value):
        model_value = {
            field.name: getattr(value, field.name)
            for field in dataclasses.fields(value)
            if not (spec.exclude_none and getattr(value, field.name) is None)
        }
        yield from _iter_canonical_json_tokens(model_value, spec=spec, depth=depth + 1)
        return
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        yield '{"_type":"datetime","iso_utc":'
        yield from _iter_json_string_tokens(
            moment.isoformat().replace("+00:00", "Z"), ensure_ascii=spec.ensure_ascii
        )
        yield "}"
        return
    if isinstance(value, date):
        yield '{"_type":"date","iso":'
        yield from _iter_json_string_tokens(value.isoformat(), ensure_ascii=spec.ensure_ascii)
        yield "}"
        return
    if isinstance(value, Decimal):
        yield '{"_type":"decimal","value":'
        yield from _iter_json_string_tokens(str(value), ensure_ascii=spec.ensure_ascii)
        yield "}"
        return
    if isinstance(value, (bytes, bytearray, memoryview)):
        view = memoryview(value)
        if not view.contiguous:
            view = memoryview(bytes(view))
        view = view.cast("B")
        yield '{"_type":"bytes","data":"'
        # Three-byte aligned input chunks concatenate to the same canonical base64.
        chunk_size = 48 * 1024
        chunk_size -= chunk_size % 3
        for offset in range(0, view.nbytes, chunk_size):
            yield base64.b64encode(view[offset : offset + chunk_size]).decode("ascii")
        yield '","encoding":"base64"}'
        return
    if isinstance(value, Mapping):
        keys = list(value.keys())
        if any(not isinstance(key, str) for key in keys):
            raise ValueError("JSON keys must be strings")
        if "_type" in value:
            kind = value.get("_type")
            if not isinstance(kind, str) or kind not in {
                "array_digest",
                "bytes",
                "bytes_hex",
                "date",
                "datetime",
                "decimal",
                "float",
                "float_hex",
            }:
                raise ValueError(f"Unknown canonical _type: {kind!r}")
        if spec.sort_keys:
            keys.sort()
        yield "{"
        for index, key in enumerate(keys):
            if index:
                yield ","
            yield from _iter_json_string_tokens(key, ensure_ascii=spec.ensure_ascii)
            yield ":"
            yield from _iter_canonical_json_tokens(value[key], spec=spec, depth=depth + 2)
        yield "}"
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, memoryview)):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield from _iter_canonical_json_tokens(item, spec=spec, depth=depth + 1)
        yield "]"
        return
    raise TypeError(f"Unsupported type for canonical JSON: {type(value)}")


def _iter_canonical_json_bytes(value: object, *, chunk_bytes: int) -> Iterator[bytes]:
    """Encode a Core JSON value in bounded byte chunks."""
    if type(chunk_bytes) is not int or chunk_bytes < 1:
        raise ValueError("canonical_json_chunk_size_invalid")
    spec = CanonSpec(forbid_floats=False)
    buffer = bytearray()
    for token in _iter_canonical_json_tokens(value, spec=spec):
        encoded = token.encode("utf-8")
        offset = 0
        while offset < len(encoded):
            take = min(chunk_bytes - len(buffer), len(encoded) - offset)
            buffer.extend(encoded[offset : offset + take])
            offset += take
            if len(buffer) == chunk_bytes:
                yield bytes(buffer)
                buffer.clear()
    if buffer:
        yield bytes(buffer)


def _canonical_json_matches_spool(
    spool: Any,
    value: object,
    *,
    chunk_bytes: int,
) -> bool:
    """Compare a bounded canonical stream with the exact spooled input bytes."""
    spool.seek(0)
    for chunk in _iter_canonical_json_bytes(value, chunk_bytes=chunk_bytes):
        if spool.read(len(chunk)) != chunk:
            return False
    return spool.read(1) == b""


def _canonical_json_sha256(value: object, *, chunk_bytes: int) -> str:
    """Hash canonical JSON incrementally without retaining a serialized payload."""
    digest = hashlib.sha256()
    for chunk in _iter_canonical_json_bytes(value, chunk_bytes=chunk_bytes):
        digest.update(chunk)
    return digest.hexdigest()


def _raise_segmented_json_bounds_refusal(
    *,
    code: str,
    limit_name: str,
    limits: CoreJsonReadLimits,
    manifest_bytes: int,
    observed_bytes: int,
    observed_depth: int,
    observed_elements: int,
) -> None:
    """Raise the same typed resource refusal used by bounded Core JSON reads."""
    raise CoreJsonReadBoundsRefusalError(
        code,
        limits=limits,
        max_manifest_bytes=limits.max_manifest_bytes,
        observed_manifest_bytes=manifest_bytes,
        observed_bytes=observed_bytes,
        observed_depth=observed_depth,
        observed_elements=observed_elements,
        limit_name=limit_name,
        observed_manifest_selection_bytes=manifest_bytes,
        observed_manifest_verification_bytes=0,
        payload_integrity_verified=False,
        source_usage_complete=False,
        failure_stage="segmented_payload_stream",
    )


def _reject_non_json_constant(value: str) -> None:
    """Reject JavaScript numeric constants outside strict JSON."""
    raise ValueError(f"invalid_json_constant:{value}")


def _write_decision_grade_export(
    *,
    store: Any,
    export: DecisionGradeExport,
    head: PersistedClaimLedgerHead,
    claim_export: ClaimLedgerExport,
    inputs: list[InputRef],
    segmented_profile: SegmentedArtifactProfile | None,
) -> ArtifactRef:
    options = ArtifactWriteOptions(
        kind=DECISION_GRADE_EXPORT_KIND,
        media_type="application/json",
        schema=SchemaInfo(
            name=DECISION_GRADE_EXPORT_SCHEMA_NAME,
            version=DECISION_GRADE_EXPORT_SCHEMA_VERSION,
        ),
        inputs=inputs,
    )
    if segmented_profile is None:
        return store.put_json(
            export,
            PutOptions(
                kind=DECISION_GRADE_EXPORT_KIND,
                media_type="application/json",
                schema=options.schema,
                inputs=inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    if type(segmented_profile) is not SegmentedArtifactProfile:
        raise ValueError("decision_grade_export_segmented_profile_invalid")
    return write_segmented_artifact(
        store,
        _iter_canonical_json_bytes(
            export,
            chunk_bytes=min(segmented_profile.max_segment_bytes, 64 * 1024),
        ),
        options=options,
        profile=segmented_profile,
        context=_segmented_export_context(
            head=head,
            claim_export=claim_export,
            audience=export.audience,
            run_id=export.run_id,
            schema_version=export.schema_version,
        ),
        segment_kind=DECISION_GRADE_EXPORT_SEGMENT_KIND,
        index_kind=DECISION_GRADE_EXPORT_SEGMENT_INDEX_KIND,
    )


def persist_decision_grade_export(
    store: Any,
    export: DecisionGradeExport,
    *,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
    inputs: list[InputRef] | None = None,
    segmented_profile: SegmentedArtifactProfile | None = None,
) -> ArtifactRef:
    """Persist only inside the exact current Claim, epoch, and source-rights fence."""

    export = DecisionGradeExport.model_validate(export.model_dump(mode="python"))
    if export.schema_version != DECISION_GRADE_EXPORT_SCHEMA_VERSION:
        raise ValueError("legacy_decision_grade_export_not_current_admission")
    required_inputs = decision_grade_export_inputs(export)
    if inputs is not None and any(item not in inputs for item in required_inputs):
        raise ValueError("decision_grade_export_lineage_inputs_missing_or_unbound")

    def persist_locked(
        head: PersistedClaimLedgerHead,
        claim_export: ClaimLedgerExport,
    ) -> ArtifactRef:
        _verify_claim_export_snapshot(export, head, claim_export)
        return _write_decision_grade_export(
            store=store,
            export=export,
            head=head,
            claim_export=claim_export,
            inputs=list(inputs) if inputs is not None else required_inputs,
            segmented_profile=segmented_profile,
        )

    return _apply_under_current_claim_fence(
        store=store,
        claim_owner=claim_owner,
        claim_owner_key=claim_owner_key,
        audience=export.audience,
        apply=persist_locked,
    )


def _load_fenced_decision_grade_export(
    *,
    store: Any,
    ref: ArtifactRef,
    audience: OutputAudience,
    head: PersistedClaimLedgerHead,
    claim_export: ClaimLedgerExport,
    segmented_profile: SegmentedArtifactProfile | None,
    read_limits: CoreJsonReadLimits,
) -> DecisionGradeExport:
    if type(ref) is not ArtifactRef or ref.kind != DECISION_GRADE_EXPORT_KIND:
        raise ValueError("decision_grade_export_ref_not_established")
    bounded = read_core_json_artifact_bounded(store, ref, limits=read_limits)
    manifest = bounded.manifest
    if (
        manifest.artifact_id != ref.artifact_id
        or manifest.kind != DECISION_GRADE_EXPORT_KIND
        or manifest.media_type != "application/json"
        or (
            ref.manifest_profile_sha256 is not None
            and artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
        )
        or manifest.artifact_schema is None
    ):
        raise ValueError("decision_grade_export_manifest_mismatch")
    schema = manifest.artifact_schema
    if schema.name == _SEGMENTED_ARTIFACT_ROOT_SCHEMA_NAME:
        if schema.version != "1" or segmented_profile is None:
            raise ValueError("decision_grade_export_segmented_profile_required")
        metadata = SegmentedArtifactMetadata.model_validate(bounded.value)
        if (
            metadata.byte_size > read_limits.max_bytes
            or metadata.segment_count > read_limits.max_elements
        ):
            raise ValueError("decision_grade_export_segmented_read_limit_exceeded")
        bounded_profile = segmented_profile.model_copy(
            update={
                "max_manifest_bytes": min(
                    segmented_profile.max_manifest_bytes,
                    read_limits.max_manifest_bytes,
                )
            }
        )
        expected_context = _segmented_export_context(
            head=head,
            claim_export=claim_export,
            audience=audience,
            run_id=claim_export.run_id,
            schema_version=DECISION_GRADE_EXPORT_SCHEMA_VERSION,
        )
        if metadata.context != expected_context:
            raise ValueError("decision_grade_export_owner_context_mismatch")
        with tempfile.SpooledTemporaryFile(
            max_size=min(1024 * 1024, read_limits.max_bytes),
            mode="w+b",
        ) as payload_spool:
            payload_size = 0
            payload_digest = hashlib.sha256()
            scanner = CoreJsonStructureBoundsScanner()
            for chunk in iter_segmented_artifact(
                store,
                ref,
                profile=bounded_profile,
                expected_context=expected_context,
                segment_kind=DECISION_GRADE_EXPORT_SEGMENT_KIND,
                index_kind=DECISION_GRADE_EXPORT_SEGMENT_INDEX_KIND,
            ):
                if type(chunk) is not bytes:
                    raise ValueError("decision_grade_export_segmented_chunk_invalid")
                payload_size += len(chunk)
                if payload_size > read_limits.max_bytes:
                    _raise_segmented_json_bounds_refusal(
                        code="canon_profile_bounded_bytes_exceeded",
                        limit_name="max_bytes",
                        limits=read_limits,
                        manifest_bytes=bounded.observed_manifest_bytes,
                        observed_bytes=payload_size,
                        observed_depth=scanner.max_depth,
                        observed_elements=scanner.elements,
                    )
                scanner.feed(chunk)
                if scanner.max_depth > read_limits.max_depth:
                    _raise_segmented_json_bounds_refusal(
                        code="canon_profile_bounded_depth_exceeded",
                        limit_name="max_depth",
                        limits=read_limits,
                        manifest_bytes=bounded.observed_manifest_bytes,
                        observed_bytes=payload_size,
                        observed_depth=scanner.max_depth,
                        observed_elements=scanner.elements,
                    )
                if scanner.elements > read_limits.max_elements:
                    _raise_segmented_json_bounds_refusal(
                        code="canon_profile_bounded_elements_exceeded",
                        limit_name="max_elements",
                        limits=read_limits,
                        manifest_bytes=bounded.observed_manifest_bytes,
                        observed_bytes=payload_size,
                        observed_depth=scanner.max_depth,
                        observed_elements=scanner.elements,
                    )
                payload_digest.update(chunk)
                payload_spool.write(chunk)
            if (
                payload_size != metadata.byte_size
                or payload_digest.hexdigest() != metadata.content_sha256
            ):
                raise ValueError("decision_grade_export_segmented_content_mismatch")
            payload_spool.seek(0)
            payload_text = io.TextIOWrapper(
                payload_spool,
                encoding="utf-8",
                errors="strict",
            )
            try:
                raw_value = json.load(payload_text, parse_constant=_reject_non_json_constant)
            finally:
                payload_text.detach()
            decoded = from_canonical_obj(
                raw_value,
                max_depth=read_limits.max_depth,
            )
            del raw_value
            export = DecisionGradeExport.model_validate(decoded)
            del decoded
            if not _canonical_json_matches_spool(
                payload_spool,
                export,
                chunk_bytes=min(bounded_profile.max_segment_bytes, 64 * 1024),
            ):
                raise ValueError("decision_grade_export_segmented_canonical_mismatch")
    elif (
        schema.name == DECISION_GRADE_EXPORT_SCHEMA_NAME
        and schema.version == DECISION_GRADE_EXPORT_SCHEMA_VERSION
    ):
        export = DecisionGradeExport.model_validate(bounded.value)
    else:
        raise ValueError("decision_grade_export_schema_mismatch")

    if export.audience is not audience:
        raise ValueError("decision_grade_export_audience_mismatch")
    if not all(item in manifest.inputs for item in decision_grade_export_inputs(export)):
        raise ValueError("decision_grade_export_lineage_inputs_missing_or_unbound")
    if export.schema_version != DECISION_GRADE_EXPORT_SCHEMA_VERSION:
        raise ValueError("legacy_decision_grade_export_not_current_admission")
    _verify_claim_export_snapshot(export, head, claim_export)
    return export


def apply_current_decision_grade_export[Result](
    store: Any,
    ref: ArtifactRef,
    *,
    audience: OutputAudience,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
    read_limits: CoreJsonReadLimits,
    apply: Callable[[DecisionGradeExport, PersistedClaimLedgerHead, ClaimLedgerExport], Result],
    expected_packet_ref: ArtifactRef | None = None,
    segmented_profile: SegmentedArtifactProfile | None = None,
) -> Result:
    """Run a consumer while one persisted export matches the held owner snapshot.

    Consumers delivering bytes must perform the delivery inside ``apply``. A
    callback that returns a response object or stream only establishes the
    current cut while that object is being constructed.
    """

    def read_locked(
        head: PersistedClaimLedgerHead,
        claim_export: ClaimLedgerExport,
    ) -> Result:
        export = _load_fenced_decision_grade_export(
            store=store,
            ref=ref,
            audience=audience,
            head=head,
            claim_export=claim_export,
            segmented_profile=segmented_profile,
            read_limits=read_limits,
        )
        return apply(export, head, claim_export)

    return _apply_under_current_claim_fence(
        store=store,
        claim_owner=claim_owner,
        claim_owner_key=claim_owner_key,
        audience=audience,
        expected_packet_ref=expected_packet_ref,
        apply=read_locked,
    )


async def apply_current_decision_grade_export_async[Result](
    store: Any,
    ref: ArtifactRef,
    *,
    audience: OutputAudience,
    claim_owner: ClaimLedgerOwnerPort,
    claim_owner_key: ClaimLedgerOwnerKey,
    read_limits: CoreJsonReadLimits,
    timeout_seconds: float,
    apply: Callable[
        [DecisionGradeExport, PersistedClaimLedgerHead, ClaimLedgerExport, ClaimDeliveryLease],
        Awaitable[Result],
    ],
    expected_packet_ref: ArtifactRef | None = None,
    segmented_profile: SegmentedArtifactProfile | None = None,
) -> Result:
    """Keep Claim and source fences held through bounded asynchronous delivery."""
    if type(claim_owner) is not _RepositoryClaimLedgerOwner:
        raise ValueError("claim_owner_fence_not_established")
    if claim_owner.store is not store:
        raise ValueError("claim_owner_store_mismatch")
    import anyio

    async def read_locked(
        head: PersistedClaimLedgerHead,
        claim_export: ClaimLedgerExport,
        lease: ClaimDeliveryLease,
    ) -> Result:
        def load() -> DecisionGradeExport:
            return _load_fenced_decision_grade_export(
                store=store,
                ref=ref,
                audience=audience,
                head=head,
                claim_export=claim_export,
                segmented_profile=segmented_profile,
                read_limits=read_limits,
            )

        export = await anyio.to_thread.run_sync(load, abandon_on_cancel=False)
        await lease.checkpoint()
        return await apply(export, head, claim_export, lease)

    result = await _RepositoryClaimLedgerOwner.apply_current_export_async(
        claim_owner,
        owner_key=claim_owner_key,
        audience=_claim_export_audience(audience),
        expected_packet_ref=expected_packet_ref,
        timeout_seconds=timeout_seconds,
        apply=read_locked,
    )
    if isinstance(result, ClaimLedgerHeadResolutionNonReceipt):
        raise ValueError(result.code)
    return result


def load_historical_decision_grade_export_metadata(
    store: Any,
    ref: ArtifactRef,
    *,
    read_limits: CoreJsonReadLimits,
    segmented_profile: SegmentedArtifactProfile | None = None,
) -> HistoricalDecisionGradeExportMetadata:
    """Read only non-claim metadata; no currentness or source authority is implied."""
    if type(ref) is not ArtifactRef or ref.kind != DECISION_GRADE_EXPORT_KIND:
        raise ValueError("decision_grade_export_ref_not_established")
    bounded = read_core_json_artifact_bounded(store, ref, limits=read_limits)
    manifest = bounded.manifest
    if (
        manifest.artifact_id != ref.artifact_id
        or manifest.kind != DECISION_GRADE_EXPORT_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or (
            ref.manifest_profile_sha256 is not None
            and artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
        )
    ):
        raise ValueError("decision_grade_export_manifest_mismatch")
    schema = manifest.artifact_schema
    if schema.name == _SEGMENTED_ARTIFACT_ROOT_SCHEMA_NAME:
        if schema.version != "1" or segmented_profile is None:
            raise ValueError("decision_grade_export_segmented_profile_required")
        metadata = SegmentedArtifactMetadata.model_validate(bounded.value)
        try:
            return HistoricalDecisionGradeExportMetadata(
                schema_version=metadata.context["schema_version"],
                run_id=metadata.context["run_id"],
                audience=metadata.context["audience"],
            )
        except (KeyError, ValueError) as error:
            raise ValueError("decision_grade_export_historical_metadata_invalid") from error
    if schema.name != DECISION_GRADE_EXPORT_SCHEMA_NAME or schema.version not in {
        "1.0",
        DECISION_GRADE_EXPORT_SCHEMA_VERSION,
    }:
        raise ValueError("decision_grade_export_schema_mismatch")
    export = DecisionGradeExport.model_validate(bounded.value)
    return HistoricalDecisionGradeExportMetadata(
        schema_version=export.schema_version,
        run_id=export.run_id,
        audience=export.audience,
    )


def load_decision_grade_export(store: Any, ref: ArtifactRef) -> DecisionGradeExport:
    """Refuse unfenced reads; use current admission or the sanitized history API."""
    del store, ref
    raise ValueError("claim_owner_required_for_decision_grade_export_read")


def _validate_compile_sources(
    *,
    run_id: str,
    claims_ref: ArtifactRef,
    claim_export: ClaimLedgerExport,
    research_dag: ResearchDAGArtifact,
) -> None:
    if claim_export.run_id != run_id:
        raise ValueError("claim ledger run_id must match decision-grade export run_id")
    if research_dag.run_id != run_id:
        raise ValueError("research DAG run_id must match decision-grade export run_id")
    if research_dag.claim_ledger_ref is not None and research_dag.claim_ledger_ref != claims_ref:
        raise ValueError("research DAG claim_ledger_ref must match claims_ref")


def publish_decision(state: Mapping[str, Any]) -> dict[str, Any]:
    """Build a canonical decision packet payload from engine state."""
    run_id = str(state.get("run_id") or "unknown")
    return {
        "schema_version": "2.0",
        "generated_at": datetime.now(UTC).isoformat(),
        "run_id": run_id,
        "run_record": {
            "schema_version": "2.0",
            "run_id": run_id,
            "seed": int(state.get("params", {}).get("random_seed", 0) or 0),
            "engine": "scientist.engine",
        },
        "simulation_results": state.get("simulation_results"),
        "governance": state.get("feedback"),
        "notes": [],
    }


def _claim_export_audience(audience: OutputAudience) -> ClaimExportAudience:
    if audience is OutputAudience.PUBLIC:
        return ClaimExportAudience.PUBLIC
    if audience is OutputAudience.REVIEWER:
        return ClaimExportAudience.REVIEWER
    if audience is OutputAudience.EXPERT:
        return ClaimExportAudience.EXPERT
    return ClaimExportAudience.MACHINE


def _claim_summary_from_export(export: ClaimLedgerExport) -> dict[str, Any]:
    publishability_counts: dict[str, int] = {}
    for claim in export.claims:
        publishability_counts[claim.publishability] = (
            publishability_counts.get(claim.publishability, 0) + 1
        )
    review_required = [
        claim.claim_id for claim in export.claims if claim.publishability == "review_required"
    ]
    lifecycle_limitations = export.metadata.get("lifecycle_limitation_by_claim", {})
    if isinstance(lifecycle_limitations, Mapping):
        review_required = sorted(
            {
                *review_required,
                *(
                    str(claim_id)
                    for claim_id, action in lifecycle_limitations.items()
                    if action == "review_required"
                ),
            }
        )
    return {
        "schema_version": export.schema_version,
        "run_id": export.run_id,
        "claim_count": len(export.claims),
        "family_assignment_count": export.metadata.get("family_assignment_count", 0),
        "baseline_record_count": export.metadata.get("baseline_record_count", 0),
        "alternative_record_count": export.metadata.get("alternative_record_count", 0),
        "comparison_record_count": export.metadata.get("comparison_record_count", 0),
        "lifecycle_status": export.lifecycle_status,
        "publishability_counts": publishability_counts,
        "blocked_claim_ids": list(export.blocked_claim_ids),
        "review_required_claim_ids": review_required,
        "publication_ready": _claim_publication_ready(
            publishability_counts,
            blocked_claim_ids=export.blocked_claim_ids,
            review_required_claim_ids=review_required,
            has_lifecycle_limitations=bool(export.metadata.get("lifecycle_limited_claim_ids")),
            claim_currentness=export.metadata.get("claim_currentness"),
            claim_bridge_pending=export.metadata.get("claim_bridge_pending"),
            require_current_head=True,
        ),
        "claim_currentness": export.metadata.get("claim_currentness"),
        "claim_bridge_pending": bool(export.metadata.get("claim_bridge_pending")),
    }


def _blocked_summary_from_export(export: ClaimLedgerExport) -> dict[str, Any]:
    blocked = [
        {
            "claim_id": claim.claim_id,
            "text": claim.text,
            "blocked_reasons": list(claim.blocked_reasons),
            "counterevidence_ref_count": claim.counterevidence_ref_count,
            "reviewer_ref_count": claim.reviewer_ref_count,
        }
        for claim in export.claims
        if claim.claim_id in export.blocked_claim_ids and claim.visible
    ]
    return {
        "schema_version": export.schema_version,
        "run_id": export.run_id,
        "lifecycle_status": export.lifecycle_status,
        "blocked_count": len(export.blocked_claim_ids),
        "blocked_claims": blocked,
        "superseded_claim_ids": list(export.superseded_claim_ids),
    }


def _trust_provenance(
    *,
    claims_ref: ArtifactRef,
    claim_current_head: ClaimLedgerCurrentHeadProjection,
    research_dag_ref: ArtifactRef,
    claim_export: ClaimLedgerExport,
    research_dag: ResearchDAGArtifact,
    research_replay: Mapping[str, Any],
    continuous_governance: Mapping[str, Any],
    evidence_bundle_ref: ArtifactRef | None,
    human_review_packet_ref: ArtifactRef | None,
    continuous_governance_report_ref: ArtifactRef | None,
    reissue_packet_ref: ArtifactRef | None,
    withdrawal_record_ref: ArtifactRef | None,
) -> dict[str, Any]:
    return {
        "schema_version": DECISION_GRADE_EXPORT_SCHEMA_VERSION,
        "claims_ref": _artifact_ref_payload(claims_ref),
        "claim_head_ref": _artifact_ref_payload(claim_current_head.head_ref),
        "claim_head_content_hash": claim_current_head.head_content_hash,
        "claim_head_generation": claim_current_head.head_generation,
        "claim_currentness": claim_current_head.claim_currentness,
        "claim_bridge_pending": claim_current_head.claim_bridge_pending,
        "pending_receipt_refs": list(claim_current_head.pending_receipt_refs),
        "pending_batch_receipt_refs": list(claim_current_head.pending_batch_receipt_refs),
        "pending_affected_claim_ids": list(claim_current_head.pending_affected_claim_ids),
        "pending_mapping_unresolved": claim_current_head.pending_mapping_unresolved,
        "completed_batch_denominator_established": (
            claim_current_head.completed_batch_denominator_established
        ),
        "research_dag_ref": _artifact_ref_payload(research_dag_ref),
        "claim_count": len(claim_export.claims),
        "blocked_claim_count": len(claim_export.blocked_claim_ids),
        "research_step_count": len(research_replay.get("steps", []) or []),
        "research_dag_status": research_replay.get("replay_status")
        or legacy_replay_status(research_dag),
        "workflow_id": research_dag.workflow_id,
        "continuous_governance_status": continuous_governance.get("status"),
        "sidecar_refs": {
            "evidence_bundle_ref": _optional_artifact_ref_payload(evidence_bundle_ref),
            "human_review_packet_ref": _optional_artifact_ref_payload(human_review_packet_ref),
            "continuous_governance_report_ref": _optional_artifact_ref_payload(
                continuous_governance_report_ref
            ),
            "reissue_packet_ref": _optional_artifact_ref_payload(reissue_packet_ref),
            "withdrawal_record_ref": _optional_artifact_ref_payload(withdrawal_record_ref),
        },
    }


def _validate_current_head_trust(
    trust: Mapping[str, Any],
    *,
    current_head: ClaimLedgerCurrentHeadProjection,
    schema_version: str,
) -> None:
    """Reject any serialized trust view that diverges from its typed owner read."""

    expected = {
        "claim_head_ref": _artifact_ref_payload_for_schema(
            current_head.head_ref,
            schema_version=schema_version,
        ),
        "claim_head_content_hash": current_head.head_content_hash,
        "claim_head_generation": current_head.head_generation,
        "claim_currentness": current_head.claim_currentness,
        "claim_bridge_pending": current_head.claim_bridge_pending,
        "pending_receipt_refs": list(current_head.pending_receipt_refs),
        "pending_batch_receipt_refs": list(current_head.pending_batch_receipt_refs),
        "pending_affected_claim_ids": list(current_head.pending_affected_claim_ids),
        "pending_mapping_unresolved": current_head.pending_mapping_unresolved,
        "completed_batch_denominator_established": (
            current_head.completed_batch_denominator_established
        ),
    }
    if any(trust.get(key) != value for key, value in expected.items()):
        raise ValueError("decision-grade claim current-head trust mismatch")


def _research_dag_summary(
    dag: ResearchDAGArtifact,
    replay_export: Mapping[str, Any],
) -> dict[str, Any]:
    node_type_counts: dict[str, int] = {}
    for node in dag.nodes:
        node_type_counts[node.node_type.value] = node_type_counts.get(node.node_type.value, 0) + 1
    return {
        "schema_version": dag.schema_version,
        "run_id": dag.run_id,
        "workflow_id": dag.workflow_id,
        "node_count": len(dag.nodes),
        "edge_count": len(dag.edges),
        "node_type_counts": node_type_counts,
        "replay_status": replay_export.get("replay_status"),
        "hidden_content_redacted": dag.hidden_content_redacted,
    }


def _public_summary(
    claim_export_payload: Mapping[str, Any],
) -> str:
    metadata = claim_export_payload.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get("claim_currentness") != "current":
        return "Public claim summary withheld while Claim Ledger currentness is not established."
    omitted = claim_export_payload.get("omitted_claim_ids")
    for claim in claim_export_payload.get("claims", []) or []:
        if isinstance(claim, Mapping) and claim.get("visible") is True:
            text = claim.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()
    if isinstance(omitted, list) and omitted:
        return "Public claim summary withheld because owner-qualified claims are limited."
    return "Public claim summary withheld because no owner-qualified public claims are available."


def _visible_claims(claim_export_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for claim in claim_export_payload.get("claims", []) or []:
        if isinstance(claim, Mapping) and claim.get("visible") is True:
            claims.append(
                {
                    "claim_id": claim.get("claim_id"),
                    "text": claim.get("text"),
                    "claim_type": claim.get("claim_type"),
                    "support_status": claim.get("support_status"),
                    "publishability": claim.get("publishability"),
                    "readiness_level": claim.get("readiness_level"),
                    "source_attribution": list(claim.get("source_attribution", []) or []),
                }
            )
    return claims


def _public_limits(
    *,
    ledger_summary: Mapping[str, Any],
    blocked_summary: Mapping[str, Any],
    replay_export: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "claim_count": ledger_summary.get("claim_count", 0),
        "blocked_claim_count": blocked_summary.get("blocked_count", 0),
        "claim_currentness": ledger_summary.get("claim_currentness"),
        "claim_bridge_pending": bool(ledger_summary.get("claim_bridge_pending")),
        "publication_ready": bool(ledger_summary.get("publication_ready")),
        "review_required_claim_ids": list(
            ledger_summary.get("review_required_claim_ids", []) or []
        ),
        "omits_blocked_claim_details": bool(blocked_summary.get("blocked_count", 0)),
        "research_replay_status": replay_export.get("replay_status"),
    }


def _public_research_path(replay_export: Mapping[str, Any]) -> dict[str, Any]:
    steps = replay_export.get("steps", []) or []
    return {
        "run_id": replay_export.get("run_id"),
        "workflow_id": replay_export.get("workflow_id"),
        "replay_status": replay_export.get("replay_status"),
        "step_count": len(steps) if isinstance(steps, list) else 0,
        "hidden_content_redacted": replay_export.get("hidden_content_redacted", True),
    }


def _reviewer_controls(packet: HumanReviewPacket | None) -> dict[str, Any]:
    if packet is None:
        return {
            "packet_status": "not_attached",
            "controls": [
                "request_explanation",
                "request_rerun",
                "approve_or_reject_release",
            ],
            "recommended_reviewer_actions": ["verify_claims", "approve_or_reject_release"],
        }
    return {
        "packet_status": "attached",
        **review_packet_summary(packet),
    }


def _evidence_payload(
    claim_export: ClaimLedgerExport,
    *,
    evidence_bundle_ref: ArtifactRef | None,
) -> dict[str, Any]:
    claims = claim_export.claims
    return {
        "evidence_bundle_ref": _optional_artifact_ref_payload(evidence_bundle_ref),
        "evidence_ref_count": sum(claim.evidence_ref_count for claim in claims),
        "counterevidence_ref_count": sum(claim.counterevidence_ref_count for claim in claims),
        "claims_without_evidence": [
            claim.claim_id for claim in claims if claim.evidence_ref_count == 0
        ],
    }


def _methods_payload(
    dag: ResearchDAGArtifact,
    replay_export: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "workflow_id": dag.workflow_id,
        "research_dag": _research_dag_summary(dag, replay_export),
        "research_path": replay_export,
        "artifact_ref_count": sum(len(node.artifact_refs) for node in dag.nodes),
        "claim_link_count": sum(len(node.claim_ids) for node in dag.nodes),
    }


def _assumptions_payload(decision_payload: Mapping[str, Any]) -> dict[str, Any]:
    assumptions: list[str] = []
    for key in ("causal", "causal_validity", "uncertainty", "welfare", "analysis_limits"):
        section = _dict_section(decision_payload, key)
        for nested_key in ("assumptions", "unresolved_assumptions", "limits", "gaps"):
            value = section.get(nested_key)
            if isinstance(value, list):
                assumptions.extend(str(item) for item in value)
    return {"items": sorted(set(assumptions)), "count": len(set(assumptions))}


def _benchmark_payload(verdict: Any | None) -> dict[str, Any]:
    if verdict is None:
        return {"status": "not_attached"}
    public_export = getattr(verdict, "public_export", None)
    if callable(public_export):
        exported = public_export()
        return dict(exported) if isinstance(exported, Mapping) else {"status": "unavailable"}
    if isinstance(verdict, Mapping):
        return dict(verdict)
    model_dump = getattr(verdict, "model_dump", None)
    if callable(model_dump):
        return dict(model_dump(mode="json"))
    return {"status": "unavailable"}


def _continuous_governance_payload(
    report: DecisionValidityReport | Mapping[str, Any] | None,
    *,
    audience: OutputAudience,
) -> dict[str, Any]:
    if report is None:
        return {"status": "not_attached"}
    if isinstance(report, DecisionValidityReport):
        if audience is OutputAudience.PUBLIC:
            return export_public_validity_report(report)
        return report.model_dump(mode="json")
    return dict(report)


def _frontend_trust_view(
    *,
    trust: Mapping[str, Any],
    claim_export: Mapping[str, Any],
    blocked_summary: Mapping[str, Any],
    replay_export: Mapping[str, Any],
) -> dict[str, Any]:
    blocked_claim_ids = [
        str(item.get("claim_id"))
        for item in blocked_summary.get("blocked_claims", []) or []
        if isinstance(item, Mapping) and item.get("claim_id")
    ]
    return {
        "claims_ref": trust.get("claims_ref"),
        "research_dag_ref": trust.get("research_dag_ref"),
        "claim_count": trust.get("claim_count", 0),
        "blocked_claim_count": blocked_summary.get("blocked_count", 0),
        "approved_claim_ids": [
            claim.get("claim_id")
            for claim in claim_export.get("claims", []) or []
            if isinstance(claim, Mapping) and claim.get("publishability") == "publishable"
        ],
        "blocked_claim_ids": blocked_claim_ids,
        "research_step_count": trust.get("research_step_count", 0),
        "research_replay_status": replay_export.get("replay_status"),
        "continuous_governance_status": trust.get("continuous_governance_status"),
    }


def _omissions_for_claim_export(
    claim_export: Any,
    *,
    audience: OutputAudience,
) -> list[OutputOmissionRecord]:
    if audience is not OutputAudience.PUBLIC:
        return []
    omissions: list[OutputOmissionRecord] = []
    for exported_claim in claim_export.claims:
        if exported_claim.visible:
            continue
        field_path = f"claim_ledger_export.claims[{exported_claim.claim_id}]"
        reason = exported_claim.omission_reason or "claim hidden from public audience"
        omissions.append(
            OutputOmissionRecord(
                field_path=field_path,
                audience=audience,
                reason=reason,
            )
        )
    if claim_export.blocked_claim_ids:
        omissions.append(
            OutputOmissionRecord(
                field_path="blocked_claim_summary.blocked_claims",
                audience=audience,
                reason="blocked claim details are visible only to reviewer, expert or machine tiers",
            )
        )
    return omissions


def _dict_section(payload: Mapping[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def _artifact_ref_payload(ref: ArtifactRef) -> dict[str, str]:
    return ref.model_dump(mode="json")


def _legacy_artifact_ref_payload(ref: ArtifactRef) -> dict[str, str]:
    """Render the exact v1.0 reference projection used by historical exports."""
    return {
        "artifact_id": str(ref.artifact_id),
        "kind": ref.kind,
        "media_type": ref.media_type,
    }


def _artifact_ref_key(ref: ArtifactRef) -> tuple[str, str, str, str | None]:
    return artifact_ref_identity_key(ref)


def _legacy_artifact_ref_key(ref: ArtifactRef) -> tuple[str, str, str]:
    """Return the historical v1.0 projection key, which did not bind views."""
    return (str(ref.artifact_id), ref.kind, ref.media_type)


def _artifact_ref_key_for_schema(
    ref: ArtifactRef,
    *,
    schema_version: str,
) -> tuple[str, str, str] | tuple[str, str, str, str | None]:
    if schema_version == "1.0":
        return _legacy_artifact_ref_key(ref)
    return _artifact_ref_key(ref)


def _artifact_ref_payload_for_schema(
    ref: ArtifactRef,
    *,
    schema_version: str,
) -> dict[str, str]:
    if schema_version == "1.0":
        return _legacy_artifact_ref_payload(ref)
    return _artifact_ref_payload(ref)


def _artifact_ref_mapping_key(
    value: object,
    *,
    schema_version: str = DECISION_GRADE_EXPORT_SCHEMA_VERSION,
) -> tuple[str, str, str] | tuple[str, str, str, str | None]:
    if not isinstance(value, Mapping):
        raise ValueError("trust_provenance artifact ref is not a mapping")
    try:
        ref = ArtifactRef.model_validate(value)
        return _artifact_ref_key_for_schema(ref, schema_version=schema_version)
    except (TypeError, ValueError) as exc:
        raise ValueError("trust_provenance artifact ref is invalid") from exc


def _optional_artifact_ref_payload(ref: ArtifactRef | None) -> dict[str, str] | None:
    return _artifact_ref_payload(ref) if ref is not None else None


def _validate_trust_refs(
    trust: Mapping[str, Any],
    *,
    claims_ref: ArtifactRef,
    research_dag_ref: ArtifactRef,
    schema_version: str,
) -> None:
    claims = trust.get("claims_ref")
    dag = trust.get("research_dag_ref")
    if not isinstance(claims, Mapping) or not isinstance(dag, Mapping):
        raise ValueError("trust_provenance requires claims_ref and research_dag_ref")
    if _artifact_ref_mapping_key(claims, schema_version=schema_version) != (
        _artifact_ref_key_for_schema(claims_ref, schema_version=schema_version)
    ):
        raise ValueError("trust_provenance claims_ref does not match export claims_ref")
    if _artifact_ref_mapping_key(dag, schema_version=schema_version) != (
        _artifact_ref_key_for_schema(research_dag_ref, schema_version=schema_version)
    ):
        raise ValueError("trust_provenance research_dag_ref does not match export research_dag_ref")


def _blocked_count(payload: Mapping[str, Any]) -> int:
    summary = payload.get("blocked_claim_summary")
    if isinstance(summary, Mapping) and isinstance(summary.get("blocked_count"), int):
        return int(summary["blocked_count"])
    claim_export = payload.get("claim_ledger_export")
    if isinstance(claim_export, Mapping):
        return sum(
            1
            for claim in claim_export.get("claims", []) or []
            if isinstance(claim, Mapping) and claim.get("publishability") == "blocked"
        )
    return 0


def _has_visible_blocked_claims(payload: Mapping[str, Any]) -> bool:
    summary = payload.get("blocked_claim_summary")
    if isinstance(summary, Mapping):
        blocked_claims = summary.get("blocked_claims")
        if isinstance(blocked_claims, list) and blocked_claims:
            return True
    claim_export = payload.get("claim_ledger_export")
    if isinstance(claim_export, Mapping):
        return any(
            isinstance(claim, Mapping)
            and claim.get("publishability") == "blocked"
            and claim.get("visible") is True
            for claim in claim_export.get("claims", []) or []
        )
    return False


def _omission_covers_blockers(omission: OutputOmissionRecord) -> bool:
    return "blocked" in omission.field_path.lower() or "blocked" in omission.reason.lower()


def _raise_if_forbidden_public_export(value: Any, *, path: str = "payload") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            lowered_key = str(key).lower()
            if any(token in lowered_key for token in FORBIDDEN_PUBLIC_EXPORT_TOKENS):
                raise ValueError(f"public export contains forbidden key: {path}.{key}")
            _raise_if_forbidden_public_export(item, path=f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _raise_if_forbidden_public_export(item, path=f"{path}[{index}]")
    elif isinstance(value, str):
        lowered_value = value.lower()
        if any(token in lowered_value for token in FORBIDDEN_PUBLIC_EXPORT_TOKENS):
            raise ValueError(f"public export contains forbidden value at {path}")


__all__ = [
    "COMPILER_BACKED_DECISION_CARD_FLAG",
    "DECISION_GRADE_COMPILER_FLAG",
    "DECISION_GRADE_EXPORT_KIND",
    "DECISION_GRADE_EXPORT_SCHEMA_NAME",
    "DECISION_GRADE_EXPORT_SCHEMA_VERSION",
    "DECISION_GRADE_EXPORT_SEGMENT_INDEX_KIND",
    "DECISION_GRADE_EXPORT_SEGMENT_KIND",
    "FORBIDDEN_PUBLIC_EXPORT_TOKENS",
    "DecisionGradeExport",
    "HistoricalDecisionGradeExportMetadata",
    "OutputAudience",
    "OutputOmissionRecord",
    "assert_decision_grade_exports_consistent",
    "apply_current_decision_grade_export",
    "apply_current_decision_grade_export_async",
    "compile_decision_grade_export",
    "compile_decision_grade_exports",
    "decision_grade_export_current_card_from_snapshot",
    "decision_grade_export_inputs",
    "load_decision_grade_export",
    "load_historical_decision_grade_export_metadata",
    "persist_decision_grade_export",
    "publish_decision",
]
