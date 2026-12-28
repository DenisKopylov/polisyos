"""Public policy verified service module API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from polisyos.common.serialization import extract_llm_json_object
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.scholar import ResearchIntent, ResearchIntentRef
from polisyos.core.contracts.trinity import TrinityBundleRef
from polisyos.ir.analytics.cross_graph import (
    CrossGraphEvidenceProfile,
    EvidenceSourceKind,
    EvidenceSourceState,
    EvidenceSourceStatus,
)
from polisyos.lex.knowledge.search import LegalKnowledgeGraph
from polisyos.lex.knowledge.types import LegalFactResult, LegalSourceBundle
from polisyos.scientist.agent.knowledge_tools import KnowledgeToolkit
from polisyos.scientist.agent.prompts import get_source_verifier_prompt
from polisyos.scientist.evidence.sources import (
    build_path_source_status,
    normalize_evidence_sources_config,
    update_source_status,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF,
    ARTIFACT_METRICS_REF,
    INPUT_RESEARCH_INTENT_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.llm.factory import create_traced_gateway_client
from polisyos.scientist.validation.policy_verified.models import (
    LegalCandidatePack,
    LegalRetrievalStatus,
    LegalSourcePack,
    PolicyEvidenceLink,
    PolicyOption,
    PolicyOptionSet,
    PolicyRequestFrame,
    SourceCoverageGap,
    SourceVerificationReport,
    VerifiedLegalClaim,
    VerifiedPolicyReport,
)

_POLICY_VERIFIED_MODEL_ERRORS = (TypeError, ValueError, ValidationError)
_POLICY_VERIFIED_ARTIFACT_LOAD_ERRORS = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    ValidationError,
)
_POLICY_VERIFIED_TOOLKIT_ERRORS = (
    AttributeError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)
_POLICY_VERIFIED_JSON_ERRORS = (TypeError, ValueError, json.JSONDecodeError)
_POLICY_VERIFIED_ASYNC_RUN_ERRORS = (RuntimeError, TypeError, ValueError)
POLICY_VERIFIED_HARDCODED_FORMALIZER_STRANGLED = "policy_verified_hardcoded_formalizer_strangled"
_VERIFIED_FINDINGS_LIMIT = 30
_CONSTRAINTS_AND_TIMING_LIMIT = 20
_SUPPORTED_POLICY_REQUEST_JURISDICTION_ORIGINS = frozenset(
    {"policy_request_jurisdiction", "jurisdiction", "research_intent"}
)


def build_policy_request_frame(ctx: ExecutionContext, state: ExperimentState) -> PolicyRequestFrame:
    """Build policy request frame."""
    intent = _load_research_intent(ctx.store, state.inputs.get(INPUT_RESEARCH_INTENT_REF))
    params = state.params
    raw_question = (
        str(params.get("policy_question") or "").strip()
        or str(params.get("policy_request") or "").strip()
        or str(params.get("problem_statement") or "").strip()
        or str(params.get("research_question") or "").strip()
        or str(getattr(intent, "topic", "") or "").strip()
        or "Design a policy option set grounded in applicable legal sources."
    )
    jurisdiction = str(params.get("policy_request_jurisdiction") or "").strip()
    jurisdiction_origin: (
        Literal["policy_request_jurisdiction", "jurisdiction", "research_intent"] | None
    ) = "policy_request_jurisdiction" if jurisdiction else None
    if not jurisdiction:
        jurisdiction = str(params.get("jurisdiction") or "").strip()
        jurisdiction_origin = "jurisdiction" if jurisdiction else None
    if not jurisdiction:
        jurisdiction = str(getattr(intent, "jurisdiction", "") or "").strip()
        jurisdiction_origin = "research_intent" if jurisdiction else None
    jurisdiction = jurisdiction or None
    as_of = (
        str(params.get("policy_request_as_of") or "").strip()
        or str(params.get("as_of") or "").strip()
        or None
    )
    domain = (
        str(params.get("policy_request_domain") or "").strip()
        or str(params.get("domain") or "").strip()
        or str(getattr(intent, "domain", "") or "").strip()
        or None
    )
    goals = _string_list(params.get("goals")) or _string_list(params.get("policy_goals"))
    constraints = _string_list(params.get("constraints")) or _string_list(
        params.get("policy_constraints")
    )
    evaluation_criteria = _string_list(params.get("evaluation_criteria")) or _string_list(
        params.get("success_criteria")
    )
    notes = _string_list(params.get("notes"))
    if intent is not None:
        notes.extend(list(getattr(intent, "notes", []) or []))
    request_id = _stable_id(
        "policy_request",
        raw_question,
        jurisdiction,
        jurisdiction_origin or "",
        as_of or "",
        domain or "",
    )
    return PolicyRequestFrame(
        request_id=request_id,
        policy_question=raw_question,
        jurisdiction=jurisdiction,
        jurisdiction_origin=jurisdiction_origin,
        as_of=as_of,
        policy_domain=domain,
        target_context=dict(params.get("target_context") or {})
        if isinstance(params.get("target_context"), dict)
        else {},
        evaluation_criteria=evaluation_criteria,
        goals=goals,
        constraints=constraints,
        notes=notes,
    )


def assemble_legal_candidate_pack(
    ctx: ExecutionContext,
    state: ExperimentState,
    frame: PolicyRequestFrame,
) -> LegalCandidatePack:
    """Build candidate legal recall hits for a policy request frame."""
    jurisdiction_limitation = _policy_request_jurisdiction_limitation(frame)
    if jurisdiction_limitation is not None:
        return LegalCandidatePack(
            request_id=frame.request_id,
            queries=[frame.policy_question],
            legal_retrieval_status=[
                LegalRetrievalStatus(
                    query=frame.policy_question,
                    route="hybrid_facts",
                    limitation_code=jurisdiction_limitation,
                )
            ],
            notes=[jurisdiction_limitation],
        )
    toolkit = _build_legal_toolkit(ctx, state)
    legal_status = _resolve_legal_source_status(ctx, state, toolkit=toolkit)
    if toolkit is None:
        return LegalCandidatePack(
            request_id=frame.request_id,
            queries=[frame.policy_question],
            source_statuses={"legal": legal_status},
            legal_retrieval_status=[
                LegalRetrievalStatus(
                    query=frame.policy_question,
                    route="hybrid_facts",
                    limitation_code=f"legal_graph_unavailable:{legal_status.status.value}",
                )
            ],
            notes=[f"legal_graph_unavailable:{legal_status.status.value}"],
        )
    queries = _plan_recall_queries(frame, state)
    max_queries = _int_param(state, "max_candidate_queries", 40)
    merged = LegalCandidatePack(request_id=frame.request_id, queries=queries[:max_queries])
    fact_map: dict[str, LegalFactResult] = {}
    provision_map: dict[str, Any] = {}
    for query in queries[:max_queries]:
        pack = toolkit.assemble_legal_candidate_pack(
            query,
            jurisdiction=frame.jurisdiction,
            domain=frame.policy_domain,
            as_of=frame.as_of,
        )
        merged.legal_retrieval_status.extend(pack.legal_retrieval_status)
        for fact in pack.fact_hits:
            fact_map[fact.fact_id] = fact
            merged.hit_reasons.setdefault(fact.fact_id, "legal_recall")
            merged.source_family_hints.setdefault(
                fact.fact_id,
                fact.legal_unit_subtype or fact.top_domain or "",
            )
            if fact.provision_anchor or fact.provision_citation:
                merged.anchor_coverage_hints.setdefault(
                    fact.fact_id,
                    [fact.provision_anchor or fact.provision_citation],
                )
        for provision in pack.provision_hits:
            provision_map[provision.provision_id] = provision
            merged.hit_reasons.setdefault(provision.provision_id, "provision_recall")
            if provision.anchor_path:
                merged.anchor_coverage_hints.setdefault(
                    provision.provision_id, [provision.anchor_path]
                )
    merged.fact_hits = list(fact_map.values())
    merged.provision_hits = list(provision_map.values())
    merged.source_statuses["legal"] = legal_status
    return merged


def expand_legal_source_pack(
    ctx: ExecutionContext,
    state: ExperimentState,
    candidate_pack: LegalCandidatePack,
    frame: PolicyRequestFrame | None,
) -> LegalSourcePack:
    """Resolve candidate hits into legal source bundles and anchor coverage."""
    if frame is None:
        return LegalSourcePack(
            request_id=candidate_pack.request_id,
            unresolved_anchor_hints=["policy_request_frame_not_established"],
            notes=["policy_request_frame_not_established"],
        )
    if candidate_pack.request_id != frame.request_id:
        return LegalSourcePack(
            request_id=candidate_pack.request_id,
            unresolved_anchor_hints=["policy_request_frame_mismatch"],
            notes=["policy_request_frame_mismatch"],
        )
    jurisdiction_limitation = _policy_request_jurisdiction_limitation(frame)
    if jurisdiction_limitation is not None:
        return LegalSourcePack(
            request_id=candidate_pack.request_id,
            unresolved_anchor_hints=[jurisdiction_limitation],
            notes=[jurisdiction_limitation],
        )
    toolkit = _build_legal_toolkit(ctx, state)
    legal_status = _resolve_legal_source_status(ctx, state, toolkit=toolkit)
    if toolkit is None:
        return LegalSourcePack(
            request_id=candidate_pack.request_id,
            unresolved_anchor_hints=["legal_graph_unavailable"],
            source_statuses={"legal": legal_status},
            notes=[f"legal_graph_unavailable:{legal_status.status.value}"],
        )
    pack = toolkit.expand_legal_source_pack(
        candidate_pack,
        max_source_docs=_int_param(state, "max_source_docs", 120),
        max_reference_hops=_int_param(state, "max_reference_hops", 2),
    )
    if not pack.source_bundles:
        pack.unresolved_anchor_hints.extend(
            hint
            for values in candidate_pack.anchor_coverage_hints.values()
            for hint in values
            if hint
        )
    return pack.model_copy(
        update={
            "source_statuses": {
                **dict(candidate_pack.source_statuses),
                "legal": legal_status,
            }
        }
    )


def verify_source_pack(
    ctx: ExecutionContext,
    state: ExperimentState,
    frame: PolicyRequestFrame,
    candidate_pack: LegalCandidatePack,
    source_pack: LegalSourcePack,
) -> SourceVerificationReport:
    """Record source bindings and unresolved legal claim-verification limits."""
    if frame.request_id != candidate_pack.request_id:
        return _source_verification_refusal(
            frame,
            code="policy_request_frame_mismatch",
            description="The legal candidate pack belongs to a different policy request frame.",
        )
    if candidate_pack.request_id != source_pack.request_id:
        return _source_verification_refusal(
            frame,
            code="legal_source_pack_request_mismatch",
            description="The legal source pack belongs to a different candidate request.",
        )
    jurisdiction_limitation = _policy_request_jurisdiction_limitation(frame)
    if jurisdiction_limitation is not None:
        return _source_verification_refusal(
            frame,
            code=jurisdiction_limitation,
            description=(
                "Legal source review needs a jurisdiction selected with an attributable "
                "policy-request origin."
            ),
        )
    source_scope_limitation = _source_pack_jurisdiction_limitation(
        frame, candidate_pack, source_pack
    )
    if source_scope_limitation is not None:
        return _source_verification_refusal(
            frame,
            code=source_scope_limitation,
            description=(
                "The selected source pack does not establish that each source bundle belongs "
                "to the policy request jurisdiction."
            ),
        )
    baseline_claims = _baseline_verified_claims(candidate_pack, source_pack)
    gaps = _initial_gaps(candidate_pack, source_pack, baseline_claims)
    report = SourceVerificationReport(
        request_id=frame.request_id,
        verified_claims=baseline_claims,
        unresolved_critical_gaps=gaps,
        verified_claim_citation_coverage_pct=_claim_citation_coverage_pct(baseline_claims),
        # A fresh verification starts its own cycle. Recovery owns the accumulated count.
        verification_cycles_completed=1,
        needs_expert_review=any(gap.severity == "critical" for gap in gaps),
        source_statuses={
            **dict(candidate_pack.source_statuses),
            **dict(source_pack.source_statuses),
        },
        notes=[
            "baseline_source_verification",
            "legal_claim_relation_verification_not_established",
            "verifier_disagreement_not_established",
        ],
    )
    llm_candidate_gaps, llm_gaps, verifier_calls = _maybe_verify_with_llm(
        state=state,
        frame=frame,
        source_pack=source_pack,
    )
    all_gaps = _merge_gaps(report.unresolved_critical_gaps, llm_candidate_gaps)
    all_gaps = _merge_gaps(all_gaps, llm_gaps)
    if verifier_calls or llm_candidate_gaps or llm_gaps:
        report = report.model_copy(
            update={
                "unresolved_critical_gaps": all_gaps,
                "verifier_calls_total": verifier_calls,
                "needs_expert_review": report.needs_expert_review
                or any(gap.severity == "critical" for gap in all_gaps),
                "notes": [*report.notes, "llm_source_verification_candidate_only"],
            }
        )
    elif all_gaps != report.unresolved_critical_gaps:
        report = report.model_copy(update={"unresolved_critical_gaps": all_gaps})
    return report


def review_source_gaps(
    state: ExperimentState,
    frame: PolicyRequestFrame,
    source_pack: LegalSourcePack,
    report: SourceVerificationReport,
) -> SourceVerificationReport:
    """Augment source verification with bundle-level coverage gap review."""
    report = report.for_current_use()
    gaps = list(report.unresolved_critical_gaps)
    extra_gaps = []
    for bundle in source_pack.source_bundles:
        if any(claim.bundle_id == bundle.bundle_id for claim in report.verified_claims):
            continue
        extra_gaps.append(
            SourceCoverageGap(
                gap_id=_stable_id("gap", bundle.bundle_id, "bundle_without_claims"),
                category="bundle_without_claims",
                description=f"No verified claim extracted for {bundle.doc_name or bundle.doc_id}.",
                severity="critical"
                if bundle.source_family in {"approval_bundle", "amendment_bundle"}
                else "warning",
                related_bundle_ids=[bundle.bundle_id],
                suggested_queries=[
                    frame.policy_question,
                    f"{bundle.doc_name} {bundle.doc_reestr_code}".strip(),
                ],
            )
        )
    merged = _merge_gaps(gaps, extra_gaps)
    needs_expert_review = report.needs_expert_review or any(
        g.severity == "critical" for g in merged
    )
    return report.model_copy(
        update={
            "unresolved_critical_gaps": merged,
            "needs_expert_review": needs_expert_review,
            "notes": [*report.notes, "gap_review_completed"],
        }
    )


def recover_source_gaps(
    ctx: ExecutionContext,
    state: ExperimentState,
    frame: PolicyRequestFrame,
    candidate_pack: LegalCandidatePack,
    source_pack: LegalSourcePack,
    report: SourceVerificationReport,
) -> tuple[LegalCandidatePack, LegalSourcePack, SourceVerificationReport]:
    """Run one bounded recovery cycle for unresolved legal source gaps."""
    reviewed_report = review_source_gaps(state, frame, source_pack, report)
    if _policy_request_jurisdiction_limitation(frame) is not None:
        return (
            candidate_pack,
            source_pack,
            reviewed_report.model_copy(
                update={
                    "notes": [
                        *reviewed_report.notes,
                        "recovery_skipped_jurisdiction_missing",
                    ],
                    "needs_expert_review": True,
                }
            ),
        )
    if not reviewed_report.unresolved_critical_gaps:
        return candidate_pack, source_pack, reviewed_report

    completed_cycles = max(0, int(reviewed_report.verification_cycles_completed))
    if completed_cycles >= 2:
        exhausted = reviewed_report.model_copy(
            update={
                "notes": [*reviewed_report.notes, "recovery_budget_exhausted"],
                "needs_expert_review": reviewed_report.needs_expert_review
                or bool(reviewed_report.unresolved_critical_gaps),
            }
        )
        return candidate_pack, source_pack, exhausted

    toolkit = _build_legal_toolkit(ctx, state)
    if toolkit is None:
        unavailable = reviewed_report.model_copy(
            update={
                "notes": [*reviewed_report.notes, "recovery_skipped_legal_graph_unavailable"],
            }
        )
        return candidate_pack, source_pack, unavailable

    retry_queries = _plan_gap_recovery_queries(frame, source_pack, reviewed_report)
    retry_limit = _int_param(state, "max_gap_review_calls", 80)
    retry_queries = retry_queries[:retry_limit]
    if not retry_queries:
        no_queries = reviewed_report.model_copy(
            update={"notes": [*reviewed_report.notes, "recovery_skipped_no_queries"]}
        )
        return candidate_pack, source_pack, no_queries

    retry_candidate_pack = LegalCandidatePack(
        request_id=candidate_pack.request_id, queries=retry_queries
    )
    fact_map = {fact.fact_id: fact for fact in candidate_pack.fact_hits}
    provision_map = {
        provision.provision_id: provision for provision in candidate_pack.provision_hits
    }
    hit_reasons = dict(candidate_pack.hit_reasons)
    source_family_hints = dict(candidate_pack.source_family_hints)
    anchor_coverage_hints = {
        key: list(values) for key, values in candidate_pack.anchor_coverage_hints.items()
    }
    retry_retrieval_status = []
    for query in retry_queries:
        pack = toolkit.assemble_legal_candidate_pack(
            query,
            jurisdiction=frame.jurisdiction,
            domain=frame.policy_domain,
            as_of=frame.as_of,
        )
        retry_candidate_pack.queries.extend(pack.queries)
        retry_retrieval_status.extend(pack.legal_retrieval_status)
        for fact in pack.fact_hits:
            fact_map[fact.fact_id] = fact
            hit_reasons[fact.fact_id] = "gap_recovery"
            source_family_hints[fact.fact_id] = fact.legal_unit_subtype or fact.top_domain or ""
            if fact.provision_anchor or fact.provision_citation:
                values = anchor_coverage_hints.setdefault(fact.fact_id, [])
                candidate_anchor = fact.provision_anchor or fact.provision_citation
                if candidate_anchor and candidate_anchor not in values:
                    values.append(candidate_anchor)
        for provision in pack.provision_hits:
            provision_map[provision.provision_id] = provision
            hit_reasons[provision.provision_id] = "gap_recovery"
            if provision.anchor_path:
                values = anchor_coverage_hints.setdefault(provision.provision_id, [])
                if provision.anchor_path not in values:
                    values.append(provision.anchor_path)
    merged_candidate_pack = candidate_pack.model_copy(
        update={
            "queries": _dedupe_texts([*candidate_pack.queries, *retry_queries]),
            "fact_hits": list(fact_map.values()),
            "provision_hits": list(provision_map.values()),
            "hit_reasons": hit_reasons,
            "source_family_hints": source_family_hints,
            "anchor_coverage_hints": anchor_coverage_hints,
            "legal_retrieval_status": [
                *candidate_pack.legal_retrieval_status,
                *retry_retrieval_status,
            ],
            "notes": [*candidate_pack.notes, "gap_recovery_queries"],
        }
    )

    expanded_retry_pack = toolkit.expand_legal_source_pack(
        merged_candidate_pack,
        max_source_docs=_int_param(state, "max_source_docs", 120),
        max_reference_hops=_int_param(state, "max_reference_hops", 2),
    )
    merged_source_pack = _merge_source_packs(source_pack, expanded_retry_pack)
    # Verification reads the node's admitted state. The owning node journals the
    # new cycle count only once, after it has persisted the recovered report.
    retry_report = verify_source_pack(ctx, state, frame, merged_candidate_pack, merged_source_pack)
    merged_claims = _merge_verified_claims(
        reviewed_report.verified_claims, retry_report.verified_claims
    )
    recomputed_gaps = _initial_gaps(merged_candidate_pack, merged_source_pack, merged_claims)
    # A new search may fill a missing bundle. Its silence cannot resolve a
    # prior reviewer finding or confer semantic proof on an earlier proposal.
    unresolved = [
        gap
        for gap in reviewed_report.unresolved_critical_gaps
        if gap.category != "no_source_bundles" or not merged_source_pack.source_bundles
    ]
    merged_gaps = _merge_gaps(
        _merge_gaps(unresolved, recomputed_gaps), retry_report.unresolved_critical_gaps
    )
    final_report = reviewed_report.model_copy(
        update={
            "verified_claims": merged_claims,
            "unresolved_critical_gaps": merged_gaps,
            "verification_cycles_completed": completed_cycles + 1,
            "verifier_calls_total": reviewed_report.verifier_calls_total
            + retry_report.verifier_calls_total,
            "adjudicator_calls_total": reviewed_report.adjudicator_calls_total
            + retry_report.adjudicator_calls_total,
            "verified_claim_citation_coverage_pct": _claim_citation_coverage_pct(merged_claims),
            "needs_expert_review": any(gap.severity == "critical" for gap in merged_gaps),
            "source_statuses": {
                **reviewed_report.source_statuses,
                **retry_report.source_statuses,
            },
            "notes": _dedupe_texts(
                [*reviewed_report.notes, *retry_report.notes, "gap_recovery_cycle_completed"]
            ),
        }
    )
    return merged_candidate_pack, merged_source_pack, final_report


def draft_policy_option_set(
    state: ExperimentState,
    frame: PolicyRequestFrame,
    report: SourceVerificationReport,
) -> PolicyOptionSet:
    """Create verified options only from admitted claims and retain hypotheses for gaps."""
    report = report.for_current_use()
    verified_claims = report.verified_claims
    citations = sorted({claim.citation_label for claim in verified_claims if claim.citation_label})
    constraints = [
        claim.claim_text
        for claim in verified_claims
        if claim.claim_type in {"obligation", "prohibition", "exception", "conflict"}
    ][:8]
    thresholds = [claim.claim_text for claim in verified_claims if claim.claim_type == "threshold"][
        :6
    ]
    timing = [
        claim.claim_text
        for claim in verified_claims
        if claim.claim_type in {"temporal", "enters_into_force"}
    ][:6]
    verified_options: list[PolicyOption] = []
    if verified_claims:
        verified_options.append(
            PolicyOption(
                option_id="verified_option_1",
                title="Policy option draft",
                summary=frame.policy_question,
                intervention_outline={
                    "policy_question": frame.policy_question,
                    "domain": frame.policy_domain or "custom",
                },
                legal_basis_refs=citations,
                evidence_links=[
                    PolicyEvidenceLink(option_id="verified_option_1", claim_id=claim.claim_id)
                    for claim in verified_claims[:20]
                ],
                constraints=constraints,
                thresholds=thresholds,
                timing=timing,
                notes=["verified_only_option"],
            )
        )
    hypothesis_options: list[PolicyOption] = []
    if bool(state.params.get("allow_hypotheses", True)) and report.unresolved_critical_gaps:
        hypothesis_options.append(
            PolicyOption(
                option_id="hypothesis_option_1",
                title="Policy option draft",
                summary="Exploratory option that requires additional legal verification before adoption.",
                intervention_outline={
                    "policy_question": frame.policy_question,
                    "mode": "hypothesis",
                },
                hypothesis_basis=True,
                notes=[gap.description for gap in report.unresolved_critical_gaps[:5]],
            )
        )
    return PolicyOptionSet(
        request_id=frame.request_id,
        verified_options=verified_options,
        hypothesis_options=hypothesis_options,
    )


def formalize_policy_option_set(
    ctx: ExecutionContext,
    state: ExperimentState,
    frame: PolicyRequestFrame,
    option_set: PolicyOptionSet,
) -> TrinityBundleRef | None:
    """Resolve a caller-supplied Trinity bundle without synthesizing policy authority."""

    del ctx, frame, option_set
    existing_ref = state.inputs.get(INPUT_TRINITY_BUNDLE_REF)
    if existing_ref is None:
        return None
    return TrinityBundleRef.model_validate(existing_ref.model_dump())


def _format_evidence_details(
    report: SourceVerificationReport, option_set: PolicyOptionSet
) -> tuple[list[str], list[str], list[str]]:
    """Format bounded excerpts and the full citation appendix of the supplied record."""
    constraints_and_timing = []
    for option in option_set.verified_options:
        constraints_and_timing.extend(option.constraints)
        constraints_and_timing.extend(option.thresholds)
        constraints_and_timing.extend(option.timing)
    verified_findings = [
        _format_verified_finding(claim)
        for claim in report.verified_claims[:_VERIFIED_FINDINGS_LIMIT]
    ]
    citation_appendix = sorted(
        {
            f"{claim.citation_label} [{claim.doc_id}:{claim.anchor}]"
            for claim in report.verified_claims
            if claim.citation_label or claim.anchor
        }
    )
    return (
        verified_findings,
        constraints_and_timing[:_CONSTRAINTS_AND_TIMING_LIMIT],
        citation_appendix,
    )


def build_verified_policy_report(
    state: ExperimentState,
    frame: PolicyRequestFrame,
    report: SourceVerificationReport,
    option_set: PolicyOptionSet,
) -> VerifiedPolicyReport:
    """Build every section from the same request-bound, current evidence."""
    if report.request_id != frame.request_id or option_set.request_id != frame.request_id:
        raise ValueError("policy_report_request_mismatch")
    report = report.for_current_use()
    # A cached option cannot restore authority lost by its underlying evidence.
    if option_set.verified_options or any(
        not option.hypothesis_basis or option.legal_basis_refs or option.evidence_links
        for option in option_set.hypothesis_options
    ):
        option_set = draft_policy_option_set(state, frame, report)
    verified_findings, constraints_and_timing, citation_appendix = _format_evidence_details(
        report, option_set
    )
    intervention_legal_basis_map = {
        option.option_id: list(option.legal_basis_refs)
        for option in [*option_set.verified_options, *option_set.hypothesis_options]
    }
    simulation_notes: list[str] = []
    if ARTIFACT_METRICS_REF in state.artifacts_index:
        simulation_notes.append("Simulation artifacts are available for this policy package.")
    if ARTIFACT_CAUSAL_REPORT_REF in state.artifacts_index:
        simulation_notes.append(
            "Causal evaluation artifacts are available for this policy package."
        )
    missing_evidence = [gap.description for gap in report.unresolved_critical_gaps]
    for source_name, source_status in sorted(report.source_statuses.items()):
        if source_status.status is EvidenceSourceState.AVAILABLE:
            continue
        missing_evidence.append(
            f"Evidence source '{source_name}' is unavailable ({source_status.status.value})."
        )
    quote_attributed_claims = [
        claim
        for claim in report.verified_claims
        if claim.quote.strip()
        and claim.doc_id.strip()
        and claim.version_id.strip()
        and claim.anchor.strip()
    ]
    source_grounded_option_count = len(option_set.verified_options)
    draft_option_count = len(option_set.hypothesis_options)
    executive_summary = (
        f"Source review found {len(quote_attributed_claims)} quote-attributed legal claims "
        f"for '{frame.policy_question}'. "
        f"{source_grounded_option_count} source-grounded option(s) and "
        f"{draft_option_count} draft option(s) needing legal evidence were prepared."
    )
    return VerifiedPolicyReport(
        request_id=frame.request_id,
        executive_summary=executive_summary,
        verified_legal_basis=report.verified_claims,
        policy_options=[*option_set.verified_options, *option_set.hypothesis_options],
        constraints_and_timing=constraints_and_timing,
        simulation_and_causal_implications=simulation_notes,
        verified_findings=verified_findings,
        hypotheses=[option.summary for option in option_set.hypothesis_options],
        missing_evidence=missing_evidence,
        unresolved_critical_gaps=report.unresolved_critical_gaps,
        citation_appendix=citation_appendix,
        intervention_legal_basis_map=intervention_legal_basis_map,
        needs_expert_review=report.needs_expert_review,
        source_statuses=dict(report.source_statuses),
        notes=[
            f"evidence_source_unavailable:{name}:{status.status.value}"
            for name, status in sorted(report.source_statuses.items())
            if status.status is not EvidenceSourceState.AVAILABLE
        ],
    )


def _load_research_intent(store: FileSystemCAS, raw_ref: Any) -> ResearchIntent | None:
    from polisyos.core.artifacts import load_core_json_artifact

    if raw_ref is None:
        return None
    try:
        ref = ResearchIntentRef.model_validate(
            raw_ref.model_dump() if hasattr(raw_ref, "model_dump") else raw_ref
        )
    except _POLICY_VERIFIED_MODEL_ERRORS:
        return None
    try:
        payload = load_core_json_artifact(store, ref)
    except _POLICY_VERIFIED_ARTIFACT_LOAD_ERRORS:
        return None
    try:
        return ResearchIntent.model_validate(payload)
    except _POLICY_VERIFIED_MODEL_ERRORS:
        return None


def _build_legal_toolkit(ctx: ExecutionContext, state: ExperimentState) -> KnowledgeToolkit | None:
    profile = _load_cross_graph_profile(ctx.store, state)
    evidence_sources = _resolve_evidence_sources(state, profile)
    legal_db_path = str(evidence_sources.legal_db_path or "").strip()
    if not legal_db_path:
        return None
    db_path = Path(legal_db_path)
    if not db_path.exists():
        return None
    try:
        legal_graph = LegalKnowledgeGraph(
            db_path=db_path,
            index_dir=db_path.parent,
            openai_api_key=os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY_1"),
        )
    except _POLICY_VERIFIED_TOOLKIT_ERRORS:
        return None
    return KnowledgeToolkit(legal_graph=legal_graph)


def _resolve_evidence_sources(
    state: ExperimentState,
    profile: CrossGraphEvidenceProfile | None,
):
    params = dict(state.params)
    if profile is not None:
        for field, value in profile.source_refs.model_dump(mode="json").items():
            if value is not None and not params.get(field):
                params[field] = value
    return normalize_evidence_sources_config(params)


def _resolve_legal_source_status(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    toolkit: KnowledgeToolkit | None,
) -> EvidenceSourceStatus:
    profile = _load_cross_graph_profile(ctx.store, state)
    profile_status = None
    if profile is not None:
        profile_status = profile.source_statuses.get(EvidenceSourceKind.LEGAL.value)
    if profile_status is not None and toolkit is not None:
        return update_source_status(
            profile_status,
            state=EvidenceSourceState.AVAILABLE,
            detail=profile_status.detail or "policy_verified_legal_toolkit_ready",
        )
    if profile_status is not None and toolkit is None:
        if profile_status.status in {
            EvidenceSourceState.MISSING_CONFIG,
            EvidenceSourceState.MISSING_PATH,
            EvidenceSourceState.DISABLED,
            EvidenceSourceState.QUERY_FAILED,
        }:
            return profile_status
        return update_source_status(
            profile_status,
            state=EvidenceSourceState.INIT_FAILED,
            detail=profile_status.detail or "policy_verified_legal_toolkit_unavailable",
        )

    evidence_sources = _resolve_evidence_sources(state, profile)
    inferred = build_path_source_status(
        EvidenceSourceKind.LEGAL,
        evidence_sources.legal_db_path,
        detail="policy_verified_legal_toolkit",
    )
    if toolkit is not None:
        return update_source_status(
            inferred,
            state=EvidenceSourceState.AVAILABLE,
            detail="policy_verified_legal_toolkit_ready",
        )
    if inferred.status in {EvidenceSourceState.MISSING_CONFIG, EvidenceSourceState.MISSING_PATH}:
        return inferred
    return update_source_status(
        inferred,
        state=EvidenceSourceState.INIT_FAILED,
        detail="policy_verified_legal_toolkit_unavailable",
    )


def _load_cross_graph_profile(
    store: FileSystemCAS,
    state: ExperimentState,
) -> CrossGraphEvidenceProfile | None:
    from polisyos.core.artifacts import load_core_json_artifact

    raw_ref = state.artifacts_index.get(ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF)
    if raw_ref is None:
        return None
    try:
        return CrossGraphEvidenceProfile.model_validate(load_core_json_artifact(store, raw_ref))
    except (*_POLICY_VERIFIED_ARTIFACT_LOAD_ERRORS, *_POLICY_VERIFIED_MODEL_ERRORS):
        return None


def _plan_recall_queries(frame: PolicyRequestFrame, state: ExperimentState) -> list[str]:
    candidates = [
        frame.policy_question,
        *frame.goals,
        *frame.constraints,
    ]
    if frame.policy_domain:
        candidates.append(f"{frame.policy_domain} {frame.policy_question}")
        candidates.append(f"{frame.policy_domain} пороги винятки строки")
    candidates.extend(
        [
            f"{frame.policy_question} може має право",
            f"{frame.policy_question} крім за винятком",
            f"{frame.policy_question} порядок встановлюється",
            f"{frame.policy_question} набирає чинності",
        ]
    )
    seen: set[str] = set()
    queries: list[str] = []
    for item in candidates:
        text = str(item or "").strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        queries.append(text)
    return queries


def _baseline_verified_claims(
    candidate_pack: LegalCandidatePack,
    source_pack: LegalSourcePack,
) -> list[VerifiedLegalClaim]:
    """Keep Lex candidates unverified until a typed semantic proof is available.

    The current legal source-relation owner explicitly remains candidate-only.
    Exact document, version, anchor, and quote binding establishes where text came
    from; it does not establish that an extracted or translated claim is entailed
    by that text. LegalSourcePack carries no independent semantic proof receipt.
    """
    del candidate_pack, source_pack
    return []


def _policy_request_jurisdiction_limitation(frame: PolicyRequestFrame) -> str | None:
    """Return why the request's jurisdiction cannot authorize a new legal lookup."""
    if frame.jurisdiction is None:
        return "policy_request_jurisdiction_missing"
    if frame.jurisdiction_origin not in _SUPPORTED_POLICY_REQUEST_JURISDICTION_ORIGINS:
        return "policy_request_jurisdiction_origin_not_established"
    return None


def _source_verification_refusal(
    frame: PolicyRequestFrame,
    *,
    code: str,
    description: str,
) -> SourceVerificationReport:
    """Create a critical refusal before baseline or LLM verification can run."""
    return SourceVerificationReport(
        request_id=frame.request_id,
        unresolved_critical_gaps=[
            SourceCoverageGap(
                gap_id=_stable_id("gap", frame.request_id, code),
                category=code,
                description=description,
                severity="critical",
            )
        ],
        verification_cycles_completed=0,
        needs_expert_review=True,
        notes=[code, "baseline_not_run", "llm_verification_not_run"],
    )


def _source_pack_jurisdiction_limitation(
    frame: PolicyRequestFrame,
    candidate_pack: LegalCandidatePack,
    source_pack: LegalSourcePack,
) -> str | None:
    """Require each selected bundle to retain a candidate with matching scope."""
    facts_by_id = {fact.fact_id: fact for fact in candidate_pack.fact_hits}
    provisions_by_id = {item.provision_id: item for item in candidate_pack.provision_hits}
    if not source_pack.source_bundles:
        return None
    for bundle in source_pack.source_bundles:
        scoped_candidates = [
            facts_by_id[fact_id] for fact_id in bundle.candidate_fact_ids if fact_id in facts_by_id
        ]
        scoped_candidates.extend(
            provisions_by_id[provision_id]
            for provision_id in bundle.candidate_provision_ids
            if provision_id in provisions_by_id
        )
        if not scoped_candidates:
            return "legal_source_jurisdiction_not_established"
        for candidate in scoped_candidates:
            declared_jurisdiction = str(getattr(candidate, "jurisdiction", "") or "").strip()
            if not declared_jurisdiction:
                return "legal_source_jurisdiction_not_established"
            if declared_jurisdiction.casefold() != str(frame.jurisdiction).casefold():
                return "legal_source_jurisdiction_mismatch"
    return None


def _initial_gaps(
    candidate_pack: LegalCandidatePack,
    source_pack: LegalSourcePack,
    claims: list[VerifiedLegalClaim],
) -> list[SourceCoverageGap]:
    """Report exact source-binding failures and the missing semantic admission proof."""
    claimed_bundle_ids = {claim.bundle_id for claim in claims}
    facts_by_id = {fact.fact_id: fact for fact in candidate_pack.fact_hits}
    gaps: list[SourceCoverageGap] = []
    if not source_pack.source_bundles:
        gaps.append(
            SourceCoverageGap(
                gap_id=_stable_id(
                    "gap", candidate_pack.request_id, "no_selected_legal_source_bundle"
                ),
                category="no_source_bundles",
                description=(
                    "No selected legal source bundle is available; legal claims remain unverified."
                ),
                severity="critical",
                suggested_queries=candidate_pack.queries[:3],
            )
        )
        return gaps

    for bundle in source_pack.source_bundles:
        if bundle.bundle_id in claimed_bundle_ids:
            continue
        candidate_ids = list(dict.fromkeys(bundle.candidate_fact_ids))
        bindings: list[tuple[str, str]] = []
        for fact_id in candidate_ids:
            fact = facts_by_id.get(fact_id)
            reason = (
                "candidate_fact_not_in_selected_pack"
                if fact is None
                else _candidate_fact_source_binding_reason(fact, bundle)
            )
            bindings.append((fact_id, reason))

        if any(
            reason == "semantic_relation_verification_not_established" for _, reason in bindings
        ):
            category = "semantic_relation_verification_missing"
        elif bindings:
            category = "candidate_source_binding_unverified"
        else:
            category = "no_quote_backed_claims"

        binding_summary = (
            "; ".join(f"{fact_id}:{reason}" for fact_id, reason in bindings)
            if bindings
            else "no_candidate_fact_associated_with_bundle"
        )
        gaps.append(
            SourceCoverageGap(
                gap_id=_stable_id("gap", bundle.bundle_id, "legal_claim_admission_unresolved"),
                category=category,
                description=(
                    f"Legal claims for {bundle.doc_name or bundle.doc_id} remain unresolved. "
                    f"Candidate bindings: {binding_summary}. Independent legal "
                    "claim-to-source semantic verification is not established; no candidate "
                    "was admitted."
                ),
                severity="critical",
                related_bundle_ids=[bundle.bundle_id],
                suggested_queries=_dedupe_texts(
                    [*candidate_pack.queries[:3], bundle.doc_name, bundle.doc_reestr_code]
                ),
            )
        )
    return gaps


def _candidate_fact_source_binding_reason(
    fact: LegalFactResult,
    bundle: LegalSourceBundle,
) -> str:
    """Check exact source identity without treating it as semantic proof."""
    if not fact.doc_id or fact.doc_id != bundle.doc_id:
        return "document_identity_mismatch"
    if not fact.version_id or not bundle.version_id or fact.version_id != bundle.version_id:
        return "version_identity_mismatch"
    if not fact.provision_anchor:
        return "provision_anchor_missing"
    anchors = [
        anchor for anchor in bundle.primary_anchors if anchor.anchor == fact.provision_anchor
    ]
    if not anchors:
        return "provision_anchor_not_selected"
    if len(anchors) != 1:
        return "provision_anchor_not_unique"
    anchor = anchors[0]
    if (
        anchor.doc_id != fact.doc_id
        or not anchor.version_id
        or anchor.version_id != fact.version_id
    ):
        return "source_anchor_identity_mismatch"
    if not fact.source_quote_uk:
        return "source_quote_missing"
    if fact.source_quote_uk not in anchor.provision_text:
        return "source_quote_not_exact_in_anchor"
    if fact.fact_text != fact.source_quote_uk:
        return "claim_text_not_identical_to_source_quote"
    return "semantic_relation_verification_not_established"


def _claim_citation_coverage_pct(claims: list[VerifiedLegalClaim]) -> float:
    if not claims:
        return 0.0
    cited = sum(1 for claim in claims if claim.quote.strip() and claim.anchor.strip())
    return round((cited / max(len(claims), 1)) * 100.0, 2)


def _merge_verified_claims(
    baseline: list[VerifiedLegalClaim],
    additions: list[VerifiedLegalClaim],
) -> list[VerifiedLegalClaim]:
    merged: dict[tuple[str, str, str], VerifiedLegalClaim] = {}
    for claim in [*baseline, *additions]:
        key = (
            claim.claim_type.strip().lower(),
            claim.anchor.strip().lower(),
            claim.claim_text.strip().lower(),
        )
        current = merged.get(key)
        if current is None or claim.confidence > current.confidence:
            merged[key] = claim
    return list(merged.values())


def _merge_gaps(
    baseline: list[SourceCoverageGap],
    additions: list[SourceCoverageGap],
) -> list[SourceCoverageGap]:
    merged: dict[str, SourceCoverageGap] = {}
    severity = {"info": 0, "warning": 1, "critical": 2}
    for gap in [*baseline, *additions]:
        old = merged.get(gap.gap_id)
        if old is None or (not gap.resolved, severity[gap.severity]) > (
            not old.resolved,
            severity[old.severity],
        ):
            merged[gap.gap_id] = gap
    return list(merged.values())


def _merge_source_packs(
    baseline: LegalSourcePack,
    additions: LegalSourcePack,
) -> LegalSourcePack:
    bundle_map = {bundle.bundle_id: bundle for bundle in baseline.source_bundles}
    for bundle in additions.source_bundles:
        bundle_map[bundle.bundle_id] = bundle
    return baseline.model_copy(
        update={
            "source_bundles": list(bundle_map.values()),
            "unresolved_anchor_hints": _dedupe_texts(
                [*baseline.unresolved_anchor_hints, *additions.unresolved_anchor_hints]
            ),
            "notes": [
                *baseline.notes,
                *[note for note in additions.notes if note not in baseline.notes],
            ],
        }
    )


def _plan_gap_recovery_queries(
    frame: PolicyRequestFrame,
    source_pack: LegalSourcePack,
    report: SourceVerificationReport,
) -> list[str]:
    candidates: list[str] = [frame.policy_question]
    for gap in report.unresolved_critical_gaps:
        candidates.extend(gap.suggested_queries)
        if gap.related_bundle_ids:
            candidates.extend(gap.related_bundle_ids)
    candidates.extend(source_pack.unresolved_anchor_hints)
    for bundle in source_pack.source_bundles:
        if bundle.source_family in {"approval_bundle", "amendment_bundle", "appendix_heavy"}:
            candidates.append(f"{bundle.doc_name} {bundle.doc_reestr_code}".strip())
    return _dedupe_texts(candidates)


def _dedupe_texts(values: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(text)
    return deduped


def _format_verified_finding(claim: VerifiedLegalClaim) -> str:
    citation = claim.citation_label or f"{claim.doc_id}:{claim.anchor}"
    return f"{claim.claim_text} [{citation}]"


def _string_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _stable_id(prefix: str, *parts: str) -> str:
    normalized = "|".join(part.strip() for part in parts if part is not None)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _int_param(state: ExperimentState, key: str, default: int) -> int:
    try:
        return max(0, int(state.params.get(key, default)))
    except (TypeError, ValueError):
        return default


def _maybe_verify_with_llm(
    *,
    state: ExperimentState,
    frame: PolicyRequestFrame,
    source_pack: LegalSourcePack,
) -> tuple[list[SourceCoverageGap], list[SourceCoverageGap], int]:
    """Keep LLM claim proposals explicitly unresolved while retaining calls and gaps."""
    client = create_traced_gateway_client(
        model_name=str(state.params.get("source_verifier_model") or "gpt-5.4"),
        run_id=state.run_id,
        provider_hint=str(state.params.get("llm_provider") or "") or None,
    )
    if client is None or not source_pack.source_bundles:
        return [], [], 0

    async def _run() -> tuple[
        list[SourceCoverageGap],
        list[SourceCoverageGap],
        int,
    ]:
        sem = asyncio.Semaphore(8)
        max_calls = _int_param(state, "max_verifier_calls", 500)
        bundles = source_pack.source_bundles[:max_calls]

        async def _verify_bundle(
            bundle: LegalSourceBundle,
        ) -> tuple[
            list[SourceCoverageGap],
            list[SourceCoverageGap],
        ]:
            async with sem:
                user_payload = {
                    "policy_question": frame.policy_question,
                    "jurisdiction": frame.jurisdiction,
                    "as_of": frame.as_of,
                    "source_bundle": bundle.model_dump(mode="json"),
                }
                response = await client.generate(
                    system=get_source_verifier_prompt(),
                    user=json.dumps(user_payload, ensure_ascii=False),
                    response_format={"type": "json_object"},
                    temperature=0.1,
                    max_tokens=1800,
                )
                payload = _parse_json_object(response.content)
                if not isinstance(payload, dict):
                    return [], []
                bundle_candidate_gaps: list[SourceCoverageGap] = []
                bundle_gaps: list[SourceCoverageGap] = []
                raw_claims = payload.get("claims", [])
                for item in raw_claims if isinstance(raw_claims, list) else []:
                    if not isinstance(item, dict):
                        continue
                    claim_text = str(item.get("claim_text") or "").strip()
                    if not claim_text:
                        continue
                    anchor = str(item.get("anchor") or "").strip()
                    claim_type = str(item.get("claim_type") or "").strip()
                    quote = str(item.get("quote") or "").strip()
                    bundle_candidate_gaps.append(
                        SourceCoverageGap(
                            gap_id=_stable_id(
                                "gap",
                                bundle.bundle_id,
                                "llm_claim_candidate_unverified",
                                anchor,
                                claim_type,
                                claim_text,
                            ),
                            category="llm_claim_candidate_unverified",
                            description=(
                                "LLM-proposed claim remains candidate-only because independent "
                                "legal claim-to-source semantic verification is unavailable: "
                                f"{claim_text}"
                            ),
                            severity="warning",
                            related_bundle_ids=[bundle.bundle_id],
                            suggested_queries=_dedupe_texts([frame.policy_question, quote]),
                        )
                    )
                raw_unresolved = payload.get("unresolved", [])
                for item in raw_unresolved if isinstance(raw_unresolved, list) else []:
                    if not isinstance(item, dict):
                        continue
                    description = str(
                        item.get("description") or "Unresolved source ambiguity."
                    ).strip()
                    category = str(item.get("category") or "unresolved").strip()
                    bundle_gaps.append(
                        SourceCoverageGap(
                            gap_id=_stable_id("gap", bundle.bundle_id, category, description),
                            category=category,
                            description=description,
                            severity="warning",
                            related_bundle_ids=[bundle.bundle_id],
                        )
                    )
                return bundle_candidate_gaps, bundle_gaps

        results = await asyncio.gather(
            *[_verify_bundle(bundle) for bundle in bundles],
            return_exceptions=True,
        )
        candidate_gaps: list[SourceCoverageGap] = []
        gaps: list[SourceCoverageGap] = []
        for outcome in results:
            if isinstance(outcome, BaseException):
                if isinstance(outcome, (AssertionError, KeyboardInterrupt, SystemExit)):
                    raise outcome
                continue
            bundle_candidate_gaps, bundle_gaps = outcome
            candidate_gaps.extend(bundle_candidate_gaps)
            gaps.extend(bundle_gaps)
        return candidate_gaps, gaps, len(bundles)

    try:
        return asyncio.run(_run())
    except _POLICY_VERIFIED_ASYNC_RUN_ERRORS:
        return [], [], 0


def _parse_json_object(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return dict(extract_llm_json_object(raw))
    except _POLICY_VERIFIED_JSON_ERRORS:
        return None


__all__ = [
    "assemble_legal_candidate_pack",
    "build_policy_request_frame",
    "build_verified_policy_report",
    "draft_policy_option_set",
    "expand_legal_source_pack",
    "formalize_policy_option_set",
    "POLICY_VERIFIED_HARDCODED_FORMALIZER_STRANGLED",
    "recover_source_gaps",
    "review_source_gaps",
    "verify_source_pack",
]
