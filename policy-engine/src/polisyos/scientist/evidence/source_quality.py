"""Deterministic source-quality scoring for deep-research evidence bundles."""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import ArtifactRef, ArtifactStore, InputRef, artifact_ref_identity_key
from polisyos.scholar import (
    ScholarCandidateSourceLineageRecord,
    ScholarSourceLineageProjection,
    build_scholar_source_lineage_projection,
)
from polisyos.scholar.search.models import SourceMetadata, SourceQualitySignal, WebEvidenceBundle

ClaimFamily = Literal[
    "recommendation",
    "factual",
    "empirical",
    "numerical",
    "causal",
    "legal",
    "normative",
    "forecast",
    "distributional",
    "welfare",
    "implementation",
    "caveat",
]
SourceClass = Literal["primary", "academic", "institutional", "news", "web"]
SourceInvalidationType = Literal[
    "none",
    "stale",
    "withdrawn",
    "contradicted",
    "unavailable",
    "superseded",
]
SourceInvalidationState = Literal["publishable", "stale", "review", "withdraw"]
SourceFreshnessState = Literal["fresh", "stale", "unknown"]
SourceConflictLevel = Literal["none", "minor", "material", "blocking"]
ScoreCalibration = Literal["advisory"]
IndependenceStatus = Literal["independent", "dependent", "not_established"]

SOURCE_QUALITY_REPORT_SCHEMA_VERSION = "policyos.scientist.source_quality_report.v3"

_AUTHORITY_DOMAINS: dict[str, float] = {
    ".gov": 0.95,
    ".edu": 0.85,
    "europa.eu": 0.95,
    "who.int": 0.95,
    "oecd.org": 0.9,
    "worldbank.org": 0.88,
    "imf.org": 0.86,
    "un.org": 0.86,
}
_PRIMARY_SOURCE_TYPES = {"government", "law", "statute", "regulation", "official"}
_SECONDARY_SOURCE_TYPES = {"academic", "journal", "working_paper"}
_NEWS_SOURCE_TYPES = {"news", "press", "media"}
_SCORE_CALIBRATION_REASON = "score_calibration:advisory_v1"
_ADVISORY_SCORE_WEIGHTS = {
    "authority": 0.32,
    "freshness": 0.22,
    "primary_source": 0.22,
    "anti_seo": 0.16,
    "independent": 0.08,
}
_FRESHNESS_TTL_DAYS: dict[str, dict[SourceClass, int]] = {
    "recommendation": {
        "primary": 730,
        "academic": 1095,
        "institutional": 365,
        "news": 90,
        "web": 180,
    },
    "empirical": {
        "primary": 730,
        "academic": 1095,
        "institutional": 365,
        "news": 90,
        "web": 180,
    },
    "numerical": {
        "primary": 365,
        "academic": 730,
        "institutional": 180,
        "news": 30,
        "web": 90,
    },
    "causal": {
        "primary": 730,
        "academic": 1825,
        "institutional": 365,
        "news": 60,
        "web": 90,
    },
    "normative": {
        "primary": 3650,
        "academic": 1825,
        "institutional": 1095,
        "news": 90,
        "web": 180,
    },
    "forecast": {
        "primary": 180,
        "academic": 365,
        "institutional": 90,
        "news": 30,
        "web": 45,
    },
    "distributional": {
        "primary": 365,
        "academic": 1095,
        "institutional": 180,
        "news": 60,
        "web": 90,
    },
    "implementation": {
        "primary": 365,
        "academic": 365,
        "institutional": 180,
        "news": 60,
        "web": 90,
    },
    "caveat": {
        "primary": 365,
        "academic": 730,
        "institutional": 180,
        "news": 90,
        "web": 180,
    },
}
_CLAIM_FAMILY_ALIASES: dict[str, str] = {
    "claim": "empirical",
    "empirical": "empirical",
    "evidence": "empirical",
    "fact": "empirical",
    "factual": "empirical",
    "legal": "normative",
    "normative": "normative",
    "statute": "normative",
    "statutory": "normative",
    "compliance": "normative",
    "welfare": "causal",
    "cost_benefit": "causal",
    "benefit_cost": "causal",
    "equity": "distributional",
    "distribution": "distributional",
    "distributional": "distributional",
}
_DEFAULT_FRESHNESS_TTL_DAYS: dict[SourceClass, int] = {
    "primary": 365,
    "academic": 730,
    "institutional": 180,
    "news": 60,
    "web": 90,
}
_INVALIDATION_STATES: dict[str, SourceInvalidationState] = {
    "none": "publishable",
    "stale": "stale",
    "withdrawn": "withdraw",
    "contradicted": "review",
    "unavailable": "review",
    "superseded": "review",
}
_CONFLICT_STATES: dict[str, SourceInvalidationState] = {
    "none": "publishable",
    "minor": "publishable",
    "material": "review",
    "blocking": "review",
}
_STATE_PRIORITY: dict[SourceInvalidationState, int] = {
    "publishable": 0,
    "stale": 1,
    "review": 2,
    "withdraw": 3,
}


class SourceOriginMemberProjection(BaseModel):
    """Exact source and witness lineage carried into the quality report."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    connector_id: str
    dataset_id: str
    source_ref: ArtifactRef
    transport_witness_ref: ArtifactRef
    raw_material_sha256: str
    source_epoch_context_sha256: str
    source_parent_refs: tuple[InputRef, ...] = ()
    witness_parent_refs: tuple[InputRef, ...] = ()


class SourceOriginGroupProjection(BaseModel):
    """One reopened source-origin group bound to matched report source IDs."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    status: Literal["recomputed", "not_established"]
    reason_code: str = Field(min_length=1)
    shared_origin_digest: str | None = None
    members: tuple[SourceOriginMemberProjection, ...] = Field(min_length=1)
    source_ids_by_member: tuple[tuple[str, ...], ...]

    @model_validator(mode="after")
    def _member_source_ids_align(self) -> SourceOriginGroupProjection:
        if len(self.members) != len(self.source_ids_by_member):
            raise ValueError("source_origin_member_source_id_count_mismatch")
        if any(len(ids) != len(set(ids)) for ids in self.source_ids_by_member):
            raise ValueError("source_origin_member_source_id_duplicate")
        return self


class SourceOriginQualityReconciliation(BaseModel):
    """Source lineage evidence for quality review with no empirical independence claim."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.scientist.source_origin_reconciliation.v1"] = (
        "policyos.scientist.source_origin_reconciliation.v1"
    )
    read_status: Literal["recomputed", "not_established"]
    mapping_status: Literal["complete", "partial", "not_established"]
    source_collection_ref: ArtifactRef | None = None
    collection_admission_scope: Literal["finite_source_fixture", "not_established"] = (
        "not_established"
    )
    external_source_rights: Literal["not_established"] = "not_established"
    production_currentness: Literal["not_established"] = "not_established"
    reason_code: str | None = Field(default=None, min_length=1)
    groups: tuple[SourceOriginGroupProjection, ...] = ()
    unmatched_source_ids: tuple[str, ...] = ()
    authority_purpose: Literal["source_origin_reconciliation"] = "source_origin_reconciliation"
    interpretation_limit: Literal["lineage_only_not_independence"] = "lineage_only_not_independence"


class SourceQualityEvidenceReport(BaseModel):
    """Source quality plus the selected Scholar bundle's candidate lineage."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.scientist.source_quality_evidence_report.v1"] = (
        "policyos.scientist.source_quality_evidence_report.v1"
    )
    bundle_id: str = Field(min_length=1)
    source_quality_report: dict[str, Any]
    source_lineage: ScholarSourceLineageProjection

    @model_validator(mode="after")
    def _projection_matches_report(self) -> SourceQualityEvidenceReport:
        if self.bundle_id != self.source_lineage.bundle_id:
            raise ValueError("source_quality_lineage_bundle_mismatch")
        return self

    @property
    def candidate_lineage_records(self) -> tuple[ScholarCandidateSourceLineageRecord, ...]:
        """Expose Scholar's shared projection records for compatibility."""
        return self.source_lineage.records

    @property
    def candidate_lineage_status(self) -> Literal["overlap_unknown", "not_established"]:
        """Summarize whether any candidate citation was content-bound."""
        return (
            "overlap_unknown"
            if any(row.source_binding_status == "recomputed" for row in self.source_lineage.records)
            else "not_established"
        )


SourceCandidateLineageRecord = ScholarCandidateSourceLineageRecord


class SourceQualityAssessment(BaseModel):
    """Decision-facing source-quality assessment with explicit advisory scoring."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    claim_family: str
    source_class: SourceClass
    score_calibration: ScoreCalibration = "advisory"
    overall_quality_score: float = Field(ge=0.0, le=1.0)
    freshness_ttl_days: int = Field(ge=1)
    freshness_state: SourceFreshnessState
    invalidation_state: SourceInvalidationState
    publishable: bool
    independent_evidence: bool
    independence_status: IndependenceStatus
    duplicate_of_source_id: str | None = None
    conflict_level: SourceConflictLevel = "none"
    quality_signal: SourceQualitySignal
    reasons: list[str] = Field(default_factory=list)


def score_web_evidence_bundle_sources(bundle: WebEvidenceBundle) -> list[SourceQualitySignal]:
    """Return one heuristic quality signal per source in a bundle."""

    return [score_source_quality(source) for source in bundle.sources]


def score_source_quality(
    source: SourceMetadata,
    *,
    now: datetime | None = None,
) -> SourceQualitySignal:
    """Score source authority, freshness and anti-SEO posture without claiming truth."""

    clock = now or datetime.now(UTC)
    domain = source.domain or urllib.parse.urlparse(str(source.url)).hostname or ""
    source_type = _normalize_token(source.source_type)
    reasons: list[str] = []

    authority = _authority_score(domain)
    if authority >= 0.85:
        reasons.append("recognized_authoritative_domain")
    elif domain.endswith(".org"):
        authority = max(authority, 0.62)
        reasons.append("nonprofit_or_institutional_domain")
    elif source.quality_score:
        authority = max(authority, min(0.8, source.quality_score))
        reasons.append("inherited_scholar_quality_score")

    primary = 0.25
    if source_type in _PRIMARY_SOURCE_TYPES or domain.endswith(".gov"):
        primary = 0.95
        reasons.append("primary_or_official_source_type")
    elif source_type in _SECONDARY_SOURCE_TYPES or domain.endswith(".edu"):
        primary = 0.72
        reasons.append("research_or_academic_source_type")
    elif source_type in {"news", "web"}:
        primary = 0.4
        reasons.append("general_web_source_type")

    freshness = _freshness_score(source, now=clock)
    if source.page_age_days is not None:
        reasons.append(f"page_age_days:{source.page_age_days}")
    elif source.published_at is None and source.fetched_at is None:
        reasons.append("freshness_unknown")

    anti_seo = max(0.0, min(1.0, 1.0 - float(source.anti_seo_score or 0.0)))
    if anti_seo < 0.75:
        reasons.append("seo_spam_risk")

    duplicate = 1.0 if source.duplicate_of_source_id else 0.0
    if duplicate:
        reasons.append(f"duplicate_of:{source.duplicate_of_source_id}")
    reasons.append(_SCORE_CALIBRATION_REASON)

    return SourceQualitySignal(
        source_id=source.source_id,
        authority_score=round(max(0.0, min(1.0, authority)), 6),
        freshness_score=round(max(0.0, min(1.0, freshness)), 6),
        primary_source_score=round(max(0.0, min(1.0, primary)), 6),
        anti_seo_score=round(anti_seo, 6),
        duplicate_score=duplicate,
        reasons=sorted(dict.fromkeys(reasons)),
    )


def evaluate_source_quality(
    source: SourceMetadata,
    *,
    claim_family: str,
    now: datetime | None = None,
    invalidation_type: str | None = None,
    conflict_level: SourceConflictLevel = "none",
) -> SourceQualityAssessment:
    """Return the decision-facing source quality posture for one claim/source pair."""

    clock = now or datetime.now(UTC)
    signal = score_source_quality(source, now=clock)
    source_class = classify_source_class(source)
    ttl_days = source_freshness_ttl_days(claim_family, source_class)
    freshness_state = _freshness_state(source, ttl_days=ttl_days, now=clock)
    invalidation_state = source_invalidation_state(invalidation_type)
    conflict_state = _conflict_invalidation_state(conflict_level)
    reasons = list(signal.reasons)

    if freshness_state == "stale":
        invalidation_state = _stricter_state(invalidation_state, "stale")
        reasons.append(f"freshness_ttl_exceeded:{ttl_days}")
    elif freshness_state == "unknown":
        reasons.append("freshness_ttl_unassessed")

    if invalidation_type:
        normalized_invalidation = _normalize_token(invalidation_type)
        reasons.append(f"source_invalidation:{normalized_invalidation}")
        if normalized_invalidation == "withdrawn":
            reasons.append("withdrawn_source_blocks_publication")
            if source_class == "primary":
                reasons.append("withdrawn_primary_source_blocks_publication")

    if conflict_level == "minor":
        reasons.append("minor_source_conflict_advisory")
    elif conflict_level == "material":
        reasons.append("material_source_conflict_requires_review")
    elif conflict_level == "blocking":
        reasons.append("blocking_source_conflict_requires_review")

    invalidation_state = _stricter_state(invalidation_state, conflict_state)
    duplicate = bool(source.duplicate_of_source_id)
    independence_status: IndependenceStatus = "dependent" if duplicate else "not_established"
    if duplicate:
        reasons.append("duplicate_not_independent_evidence")
    else:
        reasons.append("independence_not_established")

    return SourceQualityAssessment(
        source_id=source.source_id,
        claim_family=_normalize_claim_family(claim_family),
        source_class=source_class,
        overall_quality_score=advisory_quality_score(
            signal,
            independence_status=independence_status,
        ),
        freshness_ttl_days=ttl_days,
        freshness_state=freshness_state,
        invalidation_state=invalidation_state,
        publishable=invalidation_state == "publishable",
        independent_evidence=(
            invalidation_state == "publishable" and independence_status == "independent"
        ),
        independence_status=independence_status,
        duplicate_of_source_id=source.duplicate_of_source_id,
        conflict_level=conflict_level,
        quality_signal=signal,
        reasons=sorted(dict.fromkeys(reasons)),
    )


def build_source_quality_report(
    *,
    sources: Sequence[Mapping[str, Any] | SourceMetadata],
    claim_families: Sequence[str] | None = None,
    now: datetime | None = None,
    source_collection_ref: ArtifactRef | None = None,
    source_collection_store: ArtifactStore | None = None,
) -> dict[str, Any]:
    """Build advisory quality and exact, reopened source-origin lineage evidence."""

    clock = now or datetime.now(UTC)
    families = list(
        dict.fromkeys(_normalize_claim_family(family) for family in (claim_families or []))
    ) or ["recommendation"]
    legacy_claim_family = families[0]
    normalized_sources = [
        (item, _coerce_source_metadata(item, index=index)) for index, item in enumerate(sources)
    ]
    source_origin_reconciliation, origin_duplicate_of = _resolve_source_origin_reconciliation(
        normalized_sources,
        source_collection_ref=source_collection_ref,
        source_collection_store=source_collection_store,
    )
    assessments: list[dict[str, Any]] = []
    claim_family_assessments: dict[str, list[dict[str, Any]]] = {family: [] for family in families}
    issues: list[dict[str, Any]] = []
    if (
        source_collection_ref is not None
        and source_origin_reconciliation.read_status != "recomputed"
    ):
        issues.append(
            _source_quality_issue(
                code="source_origin_collection_readback_unverified",
                severity="warn",
                source_id="source_collection",
                message="The selected source collection could not be reopened for lineage review.",
                next_action="Reopen the exact selected source collection and preserve its limitations.",
                reason_code=source_origin_reconciliation.reason_code,
            )
        )
    elif (
        source_origin_reconciliation.read_status == "recomputed"
        and source_origin_reconciliation.mapping_status == "partial"
    ):
        issues.append(
            _source_quality_issue(
                code="source_origin_source_mapping_partial",
                severity="warn",
                source_id="source_collection",
                message="Some report sources do not bind to exact source collection members.",
                next_action="Keep unmapped sources at not_established until exact selected refs resolve.",
                unmatched_source_ids=list(source_origin_reconciliation.unmatched_source_ids),
            )
        )

    for index, (item, source) in enumerate(normalized_sources):
        if source is None:
            issues.append(
                _source_quality_issue(
                    code="source_quality_source_unreadable",
                    severity="fail",
                    source_id=f"source_{index + 1}",
                    message="Source quality input could not be normalized to source metadata.",
                    next_action="Persist source_id, url, domain, and source_type for each evidence source.",
                )
            )
            continue
        duplicate_of_source_id = origin_duplicate_of.get(source.source_id)
        if duplicate_of_source_id is not None and source.duplicate_of_source_id is None:
            source = source.model_copy(update={"duplicate_of_source_id": duplicate_of_source_id})
        raw = item if isinstance(item, Mapping) else {}
        for family in families:
            assessment = evaluate_source_quality(
                source,
                claim_family=family,
                now=clock,
                invalidation_type=_source_invalidation_type(raw),
                conflict_level=_source_conflict_level(raw),
            )
            row = assessment.model_dump(mode="json")
            claim_family_assessments[family].append(row)
            if family == legacy_claim_family:
                assessments.append(row)
            if not assessment.publishable:
                issues.append(
                    _source_quality_issue(
                        code="source_quality_not_publishable",
                        severity="fail",
                        source_id=assessment.source_id,
                        claim_family=assessment.claim_family,
                        message=(
                            f"Source {assessment.source_id} is in "
                            f"{assessment.invalidation_state} state for "
                            f"{assessment.claim_family} claims."
                        ),
                        next_action=(
                            "Replace withdrawn/blocked sources, refresh stale sources, "
                            "or route the claim for human review."
                        ),
                        invalidation_state=assessment.invalidation_state,
                        source_class=assessment.source_class,
                    )
                )
            if assessment.independence_status == "dependent":
                issues.append(
                    _source_quality_issue(
                        code="source_quality_duplicate_not_independent",
                        severity="warn",
                        source_id=assessment.source_id,
                        claim_family=assessment.claim_family,
                        message=(
                            f"Source {assessment.source_id} duplicates "
                            f"{assessment.duplicate_of_source_id} and cannot add independent evidence."
                        ),
                        next_action="Deduplicate sources before counting independent evidence hits.",
                        duplicate_of_source_id=assessment.duplicate_of_source_id,
                    )
                )
            elif assessment.independence_status == "not_established":
                issues.append(
                    _source_quality_issue(
                        code="source_quality_independence_not_established",
                        severity="warn",
                        source_id=assessment.source_id,
                        claim_family=assessment.claim_family,
                        message=(
                            f"Source {assessment.source_id} has no verified lineage showing whether "
                            "it is independent of the other evidence."
                        ),
                        next_action=(
                            "Resolve the source to a study, sample, dataset, or reviewed independence "
                            "record before counting independent support."
                        ),
                        source_class=assessment.source_class,
                    )
                )
            if assessment.freshness_state == "unknown":
                issues.append(
                    _source_quality_issue(
                        code="source_quality_freshness_unknown",
                        severity="warn",
                        source_id=assessment.source_id,
                        claim_family=assessment.claim_family,
                        message=f"Source {assessment.source_id} has no machine-readable freshness timestamp.",
                        next_action="Attach published_at, fetched_at, or page_age_days for source freshness review.",
                        source_class=assessment.source_class,
                    )
                )

    source_rows: dict[str, list[dict[str, Any]]] = {}
    for family_rows in claim_family_assessments.values():
        for row in family_rows:
            source_rows.setdefault(str(row["source_id"]), []).append(row)

    return {
        "schema_version": SOURCE_QUALITY_REPORT_SCHEMA_VERSION,
        "status": _source_quality_status(issues),
        "score_calibration": "advisory",
        "claim_families": sorted(families),
        "claim_family_assessments": claim_family_assessments,
        "legacy_assessments_claim_family": legacy_claim_family,
        "source_origin_reconciliation": source_origin_reconciliation.model_dump(mode="json"),
        "assessments": assessments,
        "issues": issues,
        "blocking_issue_count": sum(1 for issue in issues if issue.get("severity") == "fail"),
        "summary": {
            # Keep the v3 summary aligned with the legacy single-family list.
            # Consumers that need the complete mixed-family result can read the
            # additive per-family map and its explicit all-family count below.
            "source_count": len(assessments),
            "publishable_source_count": sum(
                1 for assessment in assessments if assessment.get("publishable") is True
            ),
            "independent_source_count": sum(
                1 for assessment in assessments if assessment.get("independent_evidence") is True
            ),
            "dependent_source_count": sum(
                1
                for assessment in assessments
                if assessment.get("independence_status") == "dependent"
            ),
            "independence_not_established_count": sum(
                1
                for assessment in assessments
                if assessment.get("independence_status") == "not_established"
            ),
            "unique_source_count": len(source_rows),
            "source_claim_family_assessment_count": sum(len(rows) for rows in source_rows.values()),
            "all_claim_families_publishable_source_count": sum(
                1
                for rows in source_rows.values()
                if all(row.get("publishable") is True for row in rows)
            ),
            "target_population_fit_status": "not_established",
            "target_population_fit_reason": "target_population_basis_not_supplied",
        },
    }


def build_source_quality_evidence_report(
    *,
    bundle: WebEvidenceBundle | Mapping[str, Any],
    source_lineage: ScholarSourceLineageProjection | None = None,
    claim_families: Sequence[str] | None = None,
    now: datetime | None = None,
    source_bytes_store: ArtifactStore | None = None,
    source_collection_ref: ArtifactRef | None = None,
    source_collection_store: ArtifactStore | None = None,
) -> SourceQualityEvidenceReport:
    """Reconcile selected source quality and preserve Scholar lineage candidates.

    Candidate publication relationships are carried to this consumer with their
    exact claim and snippet bindings. The report does not promote a candidate
    relationship into verified dependence or independent-source credit.
    """
    payload = bundle.model_dump(mode="python") if isinstance(bundle, WebEvidenceBundle) else bundle
    selected = WebEvidenceBundle.model_validate(payload)
    lineage = build_scholar_source_lineage_projection(
        selected,
        source_bytes_store=source_bytes_store,
    )
    # A bundle digest alone does not bind the caller's records or verification statuses.
    if source_lineage is not None and source_lineage != lineage:
        raise ValueError("source_quality_lineage_bundle_binding_mismatch")
    report = build_source_quality_report(
        sources=selected.sources,
        claim_families=claim_families,
        now=now,
        source_collection_ref=source_collection_ref,
        source_collection_store=source_collection_store,
    )
    for row in lineage.records:
        report["issues"].append(
            _source_quality_issue(
                code=(
                    "source_quality_candidate_lineage_overlap_unknown"
                    if row.source_binding_status == "recomputed"
                    else "source_quality_candidate_lineage_source_binding_unestablished"
                ),
                severity="warn",
                source_id=row.source_id,
                message=(
                    f"Candidate {row.relation_type} relationship {row.relation_id} "
                    f"links {row.source_id} to {row.target_source_id}; source dependence "
                    "and independence remain unverified. Citation bytes are "
                    f"{row.source_binding_status}."
                ),
                next_action=(
                    "Keep both sources at zero independent evidence credit until a "
                    "content-bound independent review resolves the relationship."
                ),
                relation_id=row.relation_id,
                target_source_id=row.target_source_id,
                claim_ids=list(row.claim_ids),
            )
        )
    report["issues"] = sorted(
        report["issues"],
        key=lambda issue: (
            str(issue.get("source_id", "")),
            str(issue.get("code", "")),
            str(issue.get("relation_id", "")),
        ),
    )
    report["status"] = _source_quality_status(report["issues"])
    return SourceQualityEvidenceReport(
        bundle_id=selected.bundle_id,
        source_quality_report=report,
        source_lineage=lineage,
    )


def classify_source_class(source: SourceMetadata) -> SourceClass:
    """Map source metadata into the freshness/authority calibration classes."""

    domain = source.domain or urllib.parse.urlparse(str(source.url)).hostname or ""
    normalized_domain = domain.lower()
    source_type = _normalize_token(source.source_type)
    if source_type in _PRIMARY_SOURCE_TYPES or normalized_domain.endswith(".gov"):
        return "primary"
    if source_type in _SECONDARY_SOURCE_TYPES or normalized_domain.endswith(".edu"):
        return "academic"
    if source_type in _NEWS_SOURCE_TYPES:
        return "news"
    if _authority_score(domain) >= 0.75 or normalized_domain.endswith(".org"):
        return "institutional"
    return "web"


def source_freshness_ttl_days(claim_family: str, source_class: str) -> int:
    """Return the freshness TTL for a claim family and source class."""

    normalized_family = _normalize_claim_family(claim_family)
    normalized_class = _normalize_source_class(source_class)
    family_policy = _FRESHNESS_TTL_DAYS.get(normalized_family)
    if family_policy is not None:
        return family_policy.get(
            normalized_class,
            _DEFAULT_FRESHNESS_TTL_DAYS[normalized_class],
        )
    return _DEFAULT_FRESHNESS_TTL_DAYS[normalized_class]


def source_invalidation_state(invalidation_type: str | None) -> SourceInvalidationState:
    """Map a source invalidation signal to decision-validity state semantics."""

    normalized = _normalize_token(invalidation_type or "none")
    return _INVALIDATION_STATES.get(normalized, "review")


def advisory_quality_score(
    signal: SourceQualitySignal,
    *,
    independence_status: IndependenceStatus = "not_established",
) -> float:
    """Combine component scores into a transparent advisory score."""

    independent_score = 1.0 if independence_status == "independent" else 0.0
    score = (
        signal.authority_score * _ADVISORY_SCORE_WEIGHTS["authority"]
        + signal.freshness_score * _ADVISORY_SCORE_WEIGHTS["freshness"]
        + signal.primary_source_score * _ADVISORY_SCORE_WEIGHTS["primary_source"]
        + signal.anti_seo_score * _ADVISORY_SCORE_WEIGHTS["anti_seo"]
        + independent_score * _ADVISORY_SCORE_WEIGHTS["independent"]
    )
    return round(max(0.0, min(1.0, score)), 6)


def _authority_score(domain: str) -> float:
    normalized = domain.lower().strip(".")
    score = 0.35
    for suffix, value in _AUTHORITY_DOMAINS.items():
        clean_suffix = suffix.strip(".")
        if normalized == clean_suffix or normalized.endswith(f".{clean_suffix}"):
            score = max(score, value)
    return score


def _freshness_score(source: SourceMetadata, *, now: datetime) -> float:
    age_days = _source_age_days(source, now=now)
    if age_days is None:
        return 0.35
    if age_days <= 30:
        return 1.0
    if age_days <= 365:
        return 0.85
    if age_days <= 1095:
        return 0.65
    if age_days <= 3650:
        return 0.45
    return 0.25


def _freshness_state(
    source: SourceMetadata,
    *,
    ttl_days: int,
    now: datetime,
) -> SourceFreshnessState:
    age_days = _source_age_days(source, now=now)
    if age_days is None:
        return "unknown"
    return "fresh" if age_days <= ttl_days else "stale"


def _source_age_days(source: SourceMetadata, *, now: datetime) -> int | None:
    if source.page_age_days is not None:
        return max(0, source.page_age_days)
    timestamp = source.published_at or source.fetched_at
    if timestamp is None:
        return None
    clock = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    observed_at = timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)
    return max(0, int((clock - observed_at).total_seconds() // 86_400))


def _conflict_invalidation_state(conflict_level: SourceConflictLevel) -> SourceInvalidationState:
    return _CONFLICT_STATES[conflict_level]


def _stricter_state(
    left: SourceInvalidationState,
    right: SourceInvalidationState,
) -> SourceInvalidationState:
    return left if _STATE_PRIORITY[left] >= _STATE_PRIORITY[right] else right


def _normalize_claim_family(claim_family: str) -> str:
    normalized = _normalize_token(claim_family) or "recommendation"
    return _CLAIM_FAMILY_ALIASES.get(normalized, normalized)


def _coerce_source_metadata(
    item: Mapping[str, Any] | SourceMetadata,
    *,
    index: int,
) -> SourceMetadata | None:
    if isinstance(item, SourceMetadata):
        return item
    if not isinstance(item, Mapping):
        return None
    source_id = _source_id(item, index=index)
    url = _source_url(item, source_id=source_id)
    domain = _source_domain(item, url=url)
    source_type = _source_type(item)
    try:
        return SourceMetadata(
            source_id=source_id,
            url=url,
            title=str(item.get("title") or item.get("name") or ""),
            domain=domain,
            source_type=source_type,
            provider=str(item.get("provider") or ""),
            search_query=str(item.get("search_query") or ""),
            search_rank=int(item.get("search_rank") or 0),
            fetched_at=item.get("fetched_at")
            if isinstance(item.get("fetched_at"), datetime)
            else None,
            published_at=(
                item.get("published_at") if isinstance(item.get("published_at"), datetime) else None
            ),
            page_age_days=_optional_int(item.get("page_age_days") or item.get("age_days")),
            fetch_status=str(item.get("fetch_status") or item.get("status") or "ok"),
            content_type=str(item.get("content_type") or "application/octet-stream"),
            content_sha256=(
                str(item.get("content_sha256")) if item.get("content_sha256") else None
            ),
            artifact_id=str(item.get("artifact_id")) if item.get("artifact_id") else None,
            raw_artifact_ref=_source_artifact_ref(item),
            byte_size=_optional_int(item.get("byte_size")),
            quality_score=float(item.get("quality_score") or 0.0),
            anti_seo_score=float(item.get("anti_seo_score") or 0.0),
            duplicate_of_source_id=(
                str(item.get("duplicate_of_source_id"))
                if item.get("duplicate_of_source_id")
                else None
            ),
            paywalled=bool(item.get("paywalled") or False),
            error=str(item.get("error") or ""),
        )
    except Exception:
        return None


def _source_artifact_ref(item: Mapping[str, Any]) -> ArtifactRef | None:
    """Parse only a full selected source view, never a bare identifier or URL."""

    raw = item.get("raw_artifact_ref", item.get("source_ref"))
    if isinstance(raw, ArtifactRef):
        return raw
    if isinstance(raw, Mapping):
        return ArtifactRef.model_validate(dict(raw))
    return None


def _resolve_source_origin_reconciliation(
    normalized_sources: Sequence[tuple[object, SourceMetadata | None]],
    *,
    source_collection_ref: ArtifactRef | None,
    source_collection_store: ArtifactStore | None,
) -> tuple[SourceOriginQualityReconciliation, dict[str, str]]:
    """Reopen one exact collection and map only matching selected source views."""

    source_ids = sorted(
        {source.source_id for _, source in normalized_sources if source is not None}
    )
    if source_collection_ref is None:
        return (
            SourceOriginQualityReconciliation(
                read_status="not_established",
                mapping_status="not_established",
                reason_code="source_collection_ref_not_supplied",
                unmatched_source_ids=tuple(source_ids),
            ),
            {},
        )
    if (
        source_collection_ref.kind != "fabric.source_collection"
        or source_collection_ref.media_type != "application/json"
        or source_collection_ref.manifest_profile_sha256 is None
    ):
        return (
            SourceOriginQualityReconciliation(
                read_status="not_established",
                mapping_status="not_established",
                source_collection_ref=source_collection_ref,
                reason_code="source_collection_ref_not_selected",
                unmatched_source_ids=tuple(source_ids),
            ),
            {},
        )
    if source_collection_store is None:
        return (
            SourceOriginQualityReconciliation(
                read_status="not_established",
                mapping_status="not_established",
                source_collection_ref=source_collection_ref,
                reason_code="source_collection_store_not_supplied",
                unmatched_source_ids=tuple(source_ids),
            ),
            {},
        )
    from polisyos.fabric.ingestion import load_source_collection

    try:
        reopened = load_source_collection(source_collection_store, source_collection_ref)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return (
            SourceOriginQualityReconciliation(
                read_status="not_established",
                mapping_status="not_established",
                source_collection_ref=source_collection_ref,
                reason_code="source_collection_readback_refused",
                unmatched_source_ids=tuple(source_ids),
            ),
            {},
        )
    source_ids_by_ref: dict[tuple[str, str, str, str | None], list[str]] = {}
    for _, source in normalized_sources:
        if source is None or source.raw_artifact_ref is None:
            continue
        raw_ref = source.raw_artifact_ref
        if raw_ref.manifest_profile_sha256 is None:
            continue
        source_ids_by_ref.setdefault(artifact_ref_identity_key(raw_ref), []).append(
            source.source_id
        )

    projections: list[SourceOriginGroupProjection] = []
    matched_source_ids: set[str] = set()
    duplicate_of: dict[str, str] = {}
    for binding in reopened.source_origin_bindings:
        member_source_ids = tuple(
            tuple(
                sorted(set(source_ids_by_ref.get(artifact_ref_identity_key(member.source_ref), ())))
            )
            for member in binding.members
        )
        matched_source_ids.update(source_id for group in member_source_ids for source_id in group)
        projections.append(
            SourceOriginGroupProjection(
                status=binding.status,
                reason_code=binding.reason_code,
                shared_origin_digest=binding.shared_origin_digest,
                members=tuple(
                    SourceOriginMemberProjection.model_validate(member.model_dump(mode="python"))
                    for member in binding.members
                ),
                source_ids_by_member=member_source_ids,
            )
        )
        if binding.status == "recomputed":
            group_source_ids = sorted(
                {source_id for group in member_source_ids for source_id in group}
            )
            if len(group_source_ids) > 1:
                representative = group_source_ids[0]
                for source_id in group_source_ids[1:]:
                    duplicate_of.setdefault(source_id, representative)
    unmatched_source_ids = tuple(sorted(set(source_ids) - matched_source_ids))
    mapping_complete = not unmatched_source_ids and all(
        all(member_source_ids for member_source_ids in projection.source_ids_by_member)
        for projection in projections
    )
    return (
        SourceOriginQualityReconciliation(
            read_status="recomputed",
            mapping_status="complete" if mapping_complete else "partial",
            source_collection_ref=source_collection_ref,
            collection_admission_scope=reopened.collection.admission_scope,
            groups=tuple(projections),
            unmatched_source_ids=unmatched_source_ids,
        ),
        duplicate_of,
    )


def _source_id(item: Mapping[str, Any], *, index: int) -> str:
    for key in (
        "source_id",
        "norm_id",
        "id",
        "data_snapshot_ref",
        "artifact_id",
        "url",
        "source_family",
    ):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return f"source_{index + 1}"


def _source_url(item: Mapping[str, Any], *, source_id: str) -> str:
    for key in ("url", "final_url", "canonical_url"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    safe_id = urllib.parse.quote(source_id, safe="")
    return f"https://policyos.example/sources/{safe_id}"


def _source_domain(item: Mapping[str, Any], *, url: str) -> str:
    domain = str(item.get("domain") or item.get("host") or "").strip()
    if domain:
        return domain
    return urllib.parse.urlparse(url).hostname or "policyos.example"


def _source_type(item: Mapping[str, Any]) -> str:
    source_type = _normalize_token(str(item.get("source_type") or item.get("source_kind") or ""))
    if source_type:
        return source_type
    if item.get("norm_id"):
        return "law"
    if item.get("source_family"):
        return "official"
    return "web"


def _optional_int(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _source_invalidation_type(item: Mapping[str, Any]) -> str | None:
    if not isinstance(item, Mapping):
        return None
    for key in ("invalidation_type", "source_invalidation", "validity_state"):
        value = _normalize_token(str(item.get(key) or ""))
        if value:
            return value
    if item.get("withdrawn") is True:
        return "withdrawn"
    if item.get("superseded") is True:
        return "superseded"
    return None


def _source_conflict_level(item: Mapping[str, Any]) -> SourceConflictLevel:
    value = _normalize_token(str(item.get("conflict_level") or "none"))
    if value in {"none", "minor", "material", "blocking"}:
        return value  # type: ignore[return-value]
    return "none"


def _source_quality_issue(
    *,
    code: str,
    severity: str,
    source_id: str,
    message: str,
    next_action: str,
    **extra: object,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "layer": "scientist_policy_artifacts",
        "phase": "source_quality",
        "source_id": source_id,
        "message": message,
        "next_action": next_action,
        **extra,
    }


def _source_quality_status(issues: Sequence[Mapping[str, Any]]) -> str:
    if any(issue.get("severity") == "fail" for issue in issues):
        return "fail"
    if any(issue.get("severity") == "warn" for issue in issues):
        return "warn"
    return "pass"


def _normalize_source_class(source_class: str) -> SourceClass:
    normalized = _normalize_token(source_class)
    if normalized in {"primary", "official", "government", "law", "statute", "regulation"}:
        return "primary"
    if normalized in {"academic", "journal", "working_paper", "research"}:
        return "academic"
    if normalized in {"institutional", "nonprofit", "ngo", "organization"}:
        return "institutional"
    if normalized in _NEWS_SOURCE_TYPES:
        return "news"
    return "web"


def _normalize_token(value: str | None) -> str:
    return str(value or "").strip().lower().replace("-", "_")


__all__ = [
    "SOURCE_QUALITY_REPORT_SCHEMA_VERSION",
    "SourceOriginGroupProjection",
    "SourceOriginQualityReconciliation",
    "SourceCandidateLineageRecord",
    "SourceQualityAssessment",
    "SourceQualityEvidenceReport",
    "advisory_quality_score",
    "build_source_quality_report",
    "build_source_quality_evidence_report",
    "classify_source_class",
    "evaluate_source_quality",
    "score_source_quality",
    "score_web_evidence_bundle_sources",
    "source_freshness_ttl_days",
    "source_invalidation_state",
]
