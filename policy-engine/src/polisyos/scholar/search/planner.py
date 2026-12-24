"""Research brief generation and adaptive query-graph planning."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import TYPE_CHECKING, Literal

from polisyos.scholar.search.models import (
    QueryClaimContext,
    QueryGraph,
    QueryNode,
    QueryReplayContext,
    ResearchBrief,
    SearchBudgetControls,
    SearchConstraints,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from polisyos.core.contracts.scholar import ResearchIntent
    from polisyos.scholar_requirement import ScholarSupportRequirementSpec

_DEFAULT_PERSPECTIVES = [
    "official policy source",
    "fiscal cost and budget impact",
    "implementation evidence",
    "causal evaluation and outcomes",
    "legal constraints",
    "equity and distributional impact",
    "cross-jurisdiction comparison",
]

_DOMAIN_PERSPECTIVES: dict[str, list[str]] = {
    "fiscal": [
        "official budget authority",
        "fiscal cost and budget impact",
        "macroeconomic spillovers",
        "implementation evidence",
        "cross-jurisdiction comparison",
    ],
    "health": [
        "official health authority",
        "clinical outcomes",
        "public health implementation",
        "equity and access",
        "cost effectiveness",
    ],
    "education": [
        "education ministry or agency guidance",
        "learning outcomes evidence",
        "program implementation",
        "equity and inclusion",
        "budget impact",
    ],
    "labor": [
        "official labor regulation",
        "employment and wage outcomes",
        "firm compliance and implementation",
        "worker equity and segmentation",
        "cross-jurisdiction comparison",
    ],
}

_SOURCE_TYPE_HINTS = {
    "official policy source": ["government", "law", "policy"],
    "official budget authority": ["budget", "government"],
    "official health authority": ["government", "health"],
    "official labor regulation": ["law", "government"],
    "education ministry or agency guidance": ["government", "education"],
    "clinical outcomes": ["academic", "health"],
    "causal evaluation and outcomes": ["academic"],
    "learning outcomes evidence": ["academic", "education"],
    "cross-jurisdiction comparison": ["government", "academic"],
}

_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "for",
    "from",
    "has",
    "how",
    "in",
    "is",
    "of",
    "on",
    "or",
    "the",
    "to",
    "what",
    "which",
    "with",
}


def build_research_brief(
    *,
    question: str | None = None,
    intent: ResearchIntent | None = None,
    locale: str = "en-US",
    perspectives: Sequence[str] | None = None,
) -> ResearchBrief:
    """Normalize a free-form research request or `ResearchIntent` into a search brief."""
    if intent is not None:
        question_text = (intent.topic or intent.domain or question or "").strip()
        domain = (intent.domain or "").strip().lower()
        jurisdictions = [value.strip() for value in intent.jurisdictions if value.strip()]
        if intent.jurisdiction and intent.jurisdiction.strip():
            jurisdictions.append(intent.jurisdiction.strip())
        time_window_start = intent.time_window.start if intent.time_window else None
        time_window_end = intent.time_window.end if intent.time_window else None
        notes = list(intent.notes)
    else:
        question_text = (question or "").strip()
        domain = ""
        jurisdictions = []
        time_window_start = None
        time_window_end = None
        notes = []

    if not question_text:
        raise ValueError("question or intent.topic/domain is required")

    selected_perspectives = list(
        perspectives or _DOMAIN_PERSPECTIVES.get(domain, _DEFAULT_PERSPECTIVES)
    )
    seed_terms = _extract_seed_terms(question_text)
    required_source_types = sorted(
        {
            hint
            for perspective in selected_perspectives
            for hint in _SOURCE_TYPE_HINTS.get(perspective, ["web"])
        }
    )
    preferred_domains = _infer_preferred_domains(domain, jurisdictions)
    return ResearchBrief(
        question=question_text,
        domain=domain,
        jurisdictions=sorted(dict.fromkeys(jurisdictions)),
        time_window_start=time_window_start,
        time_window_end=time_window_end,
        locale=locale,
        perspectives=selected_perspectives,
        required_source_types=required_source_types,
        preferred_domains=preferred_domains,
        seed_terms=seed_terms,
        notes=notes,
    )


def plan_query_graph(
    brief: ResearchBrief,
    *,
    max_depth: int = 2,
    per_perspective_queries: int = 2,
    requirement_specs: Sequence[ScholarSupportRequirementSpec] | None = None,
    claim_texts: Sequence[str] | None = None,
    root_query_mode: Literal["literal", "template"] = "literal",
) -> QueryGraph:
    """Build a query DAG with explicit candidate claim context and query mode."""
    if max_depth < 0:
        raise ValueError("max_depth must be >= 0")
    if per_perspective_queries < 1:
        raise ValueError("per_perspective_queries must be >= 1")

    claim_contexts = _claim_contexts(
        brief,
        requirement_specs or (),
        claim_texts=claim_texts or (),
    )
    if brief.scoped_query is not None:
        # These nodes are exact lookups in one selected corpus. They are never
        # reformulated or offered to the public web provider chain.
        if brief.question != brief.scoped_query.original_question:
            raise ValueError("scoped search question mismatch")
        variants = brief.scoped_query.variants()
        scoped_nodes = [
            QueryNode(
                node_id=_node_id(
                    variant.query,
                    perspective="exact",
                    depth=0,
                    parent_id=None,
                    query_mode="literal",
                    claim_contexts=claim_contexts,
                    identity_context=variant.provenance_ref,
                ),
                query=_normalize_query_text(variant.query),
                perspective=f"exact:{variant.locale}",
                rationale=variant.provenance_ref,
                query_mode="literal",
                claim_contexts=claim_contexts,
            )
            for variant in variants
        ]
        return QueryGraph(
            brief=brief, nodes=scoped_nodes, root_node_ids=[node.node_id for node in scoped_nodes]
        )

    root_query = _compose_query(
        brief.question,
        jurisdiction=None,
        perspective=None,
        time_window_start=brief.time_window_start,
        time_window_end=brief.time_window_end,
    )
    root_query = _normalize_query_text(root_query)
    root_id = _node_id(
        root_query,
        perspective="root",
        depth=0,
        parent_id=None,
        query_mode=root_query_mode,
        claim_contexts=claim_contexts,
    )
    nodes = [
        QueryNode(
            node_id=root_id,
            query=root_query,
            perspective="root",
            depth=0,
            parent_id=None,
            rationale="root broad query",
            query_mode=root_query_mode,
            claim_contexts=claim_contexts,
        )
    ]

    if max_depth >= 1:
        for perspective in brief.perspectives:
            for jurisdiction in _jurisdictions_or_none(brief.jurisdictions):
                for variant_index in range(per_perspective_queries):
                    query = _compose_query(
                        brief.question,
                        jurisdiction=jurisdiction,
                        perspective=perspective,
                        time_window_start=brief.time_window_start,
                        time_window_end=brief.time_window_end,
                        preferred_domains=brief.preferred_domains if variant_index == 0 else [],
                        source_hints=_SOURCE_TYPE_HINTS.get(perspective, []),
                        variant_index=variant_index,
                    )
                    query = _normalize_query_text(query)
                    nodes.append(
                        QueryNode(
                            node_id=_node_id(
                                query,
                                perspective=perspective,
                                depth=1,
                                parent_id=root_id,
                                query_mode="template",
                                claim_contexts=claim_contexts,
                            ),
                            query=query,
                            perspective=perspective,
                            depth=1,
                            parent_id=root_id,
                            rationale=f"perspective expansion: {perspective}",
                            query_mode="template",
                            claim_contexts=claim_contexts,
                        )
                    )

    return QueryGraph(brief=brief, nodes=nodes, root_node_ids=[root_id])


def apply_adaptive_query_reformulation(
    graph: QueryGraph,
    *,
    node_id: str,
    min_hit_count: int = 2,
    max_children: int = 2,
) -> list[QueryNode]:
    """Expand a low-yield query node with broader and domain-focused reformulations."""
    if graph.brief.scoped_query is not None:
        return []
    node = graph.node_by_id(node_id)
    if node.hit_count >= min_hit_count or node.depth >= 8:
        return []

    query_variants = _reformulate_query(
        node.query,
        perspective=node.perspective,
        brief=graph.brief,
    )[:max_children]
    children: list[QueryNode] = []
    for variant in query_variants:
        if variant == node.query:
            continue
        variant = _normalize_query_text(variant)
        child = QueryNode(
            node_id=_node_id(
                variant,
                perspective=node.perspective,
                depth=node.depth + 1,
                parent_id=node.node_id,
                query_mode="template",
                claim_contexts=node.claim_contexts,
            ),
            query=variant,
            perspective=node.perspective,
            depth=node.depth + 1,
            parent_id=node.node_id,
            rationale="adaptive reformulation after low search yield",
            query_mode="template",
            claim_contexts=list(node.claim_contexts),
        )
        if child.node_id not in {existing.node_id for existing in graph.nodes}:
            graph.nodes.append(child)
            children.append(child)
            node.reformulations.append(variant)
    if children:
        node.status = "expanded"
    return children


def bind_query_graph_replay_context(
    graph: QueryGraph,
    *,
    constraints: SearchConstraints,
    budgets: SearchBudgetControls,
    result_limit: int | None,
    index_version: str = "not_established",
    threshold: float | None = None,
) -> QueryGraph:
    """Bind pending nodes to the exact constraints and budget for this execution."""
    constraints_payload = constraints.model_dump(mode="json", exclude_none=True)
    constraints_sha256 = hashlib.sha256(
        json.dumps(
            constraints_payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    locale = constraints.locale.strip() or graph.brief.locale
    for node in graph.nodes:
        if node.status != "pending" and node.replay_context is None:
            # Historical nodes lacked replay inputs; keep the missing fact unknown.
            continue
        query_mode = node.query_mode or "literal"
        if query_mode == "semantic":
            raise ValueError("semantic query expansion requires a configured semantic producer")
        normalized_query = _normalize_query_text(node.query)
        node.query = normalized_query
        node.query_mode = query_mode
        replay_payload = {
            "query": normalized_query,
            "query_mode": query_mode,
            "locale": locale,
            "normalization_version": "unicode_nfc_whitespace_v1",
            "index_version": index_version,
            "constraints_sha256": constraints_sha256,
            "search_budget": budgets.model_dump(mode="json"),
            "threshold": threshold,
            "result_limit": result_limit,
            "claim_contexts": [
                context.model_dump(mode="json", exclude_none=True)
                for context in node.claim_contexts
            ],
        }
        replay_key = hashlib.sha256(
            json.dumps(
                replay_payload,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        expected = QueryReplayContext(
            query_mode=query_mode,
            locale=locale,
            normalization_version="unicode_nfc_whitespace_v1",
            index_version=index_version,
            constraints_sha256=constraints_sha256,
            search_budget=budgets,
            threshold=threshold,
            result_limit=result_limit,
            replay_key=replay_key,
        )
        if node.replay_context is not None and node.replay_context != expected:
            raise ValueError("query replay context changed; start a new search bundle")
        node.replay_context = expected
    return graph


def _claim_contexts(
    brief: ResearchBrief,
    requirements: Sequence[ScholarSupportRequirementSpec],
    *,
    claim_texts: Sequence[str],
) -> list[QueryClaimContext]:
    request = brief.scoped_query
    if request is not None:
        return [
            QueryClaimContext(
                claim_id=request.claim_id,
                population_scope=request.population_scope,
                period_start=request.as_of.isoformat(),
                period_end=request.as_of.isoformat(),
                support_gap=request.gap,
                context_basis="scoped_search_request",
                unresolved_dimensions=["comparison_scope"],
            )
        ]
    contexts: list[QueryClaimContext] = []
    if not requirements and claim_texts:
        for index, claim_text in enumerate(claim_texts):
            if not claim_text.strip():
                continue
            unresolved = ["population_scope", "comparison_scope", "support_gap"]
            if brief.time_window_start is None and brief.time_window_end is None:
                unresolved.append("period")
            contexts.append(
                QueryClaimContext(
                    claim_id=f"claim.{index + 1}",
                    population_scope=None,
                    period_start=brief.time_window_start,
                    period_end=brief.time_window_end,
                    context_basis="claim_text_input",
                    unresolved_dimensions=unresolved,
                )
            )
        return contexts
    for requirement in requirements:
        metadata = requirement.metadata
        comparison = _optional_context_text(metadata, "comparison_scope")
        gap = _optional_context_text(metadata, "support_gap") or _optional_context_text(
            metadata, "gap"
        )
        unresolved: list[
            Literal["population_scope", "comparison_scope", "period", "support_gap"]
        ] = []
        if not requirement.population_scope:
            unresolved.append("population_scope")
        if comparison is None:
            unresolved.append("comparison_scope")
        if brief.time_window_start is None and brief.time_window_end is None:
            unresolved.append("period")
        if gap is None:
            unresolved.append("support_gap")
        contexts.append(
            QueryClaimContext(
                claim_id=requirement.claim_id,
                requirement_id=requirement.requirement_id,
                population_scope=requirement.population_scope or None,
                comparison_scope=comparison,
                period_start=brief.time_window_start,
                period_end=brief.time_window_end,
                support_gap=gap,
                context_basis="scholar_support_requirement",
                unresolved_dimensions=unresolved,
            )
        )
    return contexts


def _optional_context_text(metadata: object, key: str) -> str | None:
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _normalize_query_text(value: str) -> str:
    """Apply the versioned normalization without interpreting query operators."""
    normalized = unicodedata.normalize("NFC", value)
    return " ".join(normalized.split())


def _compose_query(
    question: str,
    *,
    jurisdiction: str | None,
    perspective: str | None,
    time_window_start: str | None,
    time_window_end: str | None,
    preferred_domains: Sequence[str] | None = None,
    source_hints: Sequence[str] | None = None,
    variant_index: int = 0,
) -> str:
    parts = [question.strip()]
    if jurisdiction:
        parts.append(jurisdiction.strip())
    if perspective:
        parts.append(perspective.strip())
    if time_window_start or time_window_end:
        if time_window_start and time_window_end:
            parts.append(f"{time_window_start}..{time_window_end}")
        elif time_window_start:
            parts.append(f"since {time_window_start}")
        elif time_window_end:
            parts.append(f"before {time_window_end}")
    if source_hints:
        parts.extend(hint.strip() for hint in source_hints if hint.strip())
    if preferred_domains and variant_index == 0:
        parts.extend(f"site:{domain}" for domain in preferred_domains if domain)
    if variant_index == 1:
        parts.append("report OR analysis")
    elif variant_index >= 2:
        parts.append("evidence OR evaluation")
    return " ".join(part for part in parts if part).strip()


def _reformulate_query(query: str, *, perspective: str, brief: ResearchBrief) -> list[str]:
    broad = re.sub(r"\bsite:[^\s]+\b", "", query, flags=re.IGNORECASE)
    broad = re.sub(r"\s+", " ", broad).strip()
    variants = [
        f"{broad} official report policy",
        f"{broad} evidence evaluation filetype:pdf",
    ]
    if brief.jurisdictions:
        variants.append(f"{brief.question} {' '.join(brief.jurisdictions)} {perspective}")
    if brief.seed_terms:
        variants.append(f"{' '.join(brief.seed_terms[:6])} {perspective}")
    return [variant.strip() for variant in variants if variant.strip()]


def _extract_seed_terms(question: str, *, limit: int = 12) -> list[str]:
    words = re.findall(r"[\w'-]+", question.lower())
    ordered: list[str] = []
    for word in words:
        if len(word) <= 2 or word in _STOPWORDS:
            continue
        if word not in ordered:
            ordered.append(word)
        if len(ordered) >= limit:
            break
    return ordered


def _infer_preferred_domains(domain: str, jurisdictions: Sequence[str]) -> list[str]:
    preferred = [".gov", ".edu", ".org", "oecd.org", "worldbank.org", "who.int"]
    if domain == "health":
        preferred.extend(["who.int", "cdc.gov", "nih.gov"])
    elif domain == "education":
        preferred.extend(["ed.gov", "oecd.org", "unesco.org"])
    elif domain == "labor":
        preferred.extend(["ilo.org", "dol.gov", "oecd.org"])
    elif domain == "fiscal":
        preferred.extend(["imf.org", "worldbank.org", "treasury.gov"])
    for jurisdiction in jurisdictions:
        key = jurisdiction.lower()
        if key in {"us", "usa", "united states"}:
            preferred.extend(["usa.gov", "cbo.gov", "congress.gov"])
        if key in {"uk", "united kingdom", "gb"}:
            preferred.extend(["gov.uk"])
        if key in {"eu", "european union"}:
            preferred.extend(["europa.eu"])
    return sorted(dict.fromkeys(preferred))


def _jurisdictions_or_none(jurisdictions: Sequence[str]) -> list[str | None]:
    values = [value for value in jurisdictions if value]
    return values or [None]


def _node_id(
    query: str,
    *,
    perspective: str,
    depth: int,
    parent_id: str | None,
    query_mode: str = "literal",
    claim_contexts: Sequence[QueryClaimContext] = (),
    identity_context: str | None = None,
) -> str:
    payload = {
        "query": _normalize_query_text(query),
        "perspective": perspective,
        "depth": depth,
        "parent_id": parent_id,
        "query_mode": query_mode,
        "claim_contexts": [
            context.model_dump(mode="json", exclude_none=True) for context in claim_contexts
        ],
    }
    if identity_context is not None:
        payload["identity_context"] = identity_context
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"qg.{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:24]}"


__all__ = [
    "apply_adaptive_query_reformulation",
    "bind_query_graph_replay_context",
    "build_research_brief",
    "plan_query_graph",
]
