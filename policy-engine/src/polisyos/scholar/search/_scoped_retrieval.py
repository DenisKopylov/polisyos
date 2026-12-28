"""Replay exact, local name lookup against a selected Scholar bundle and its raw pages."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import artifact_manifest_profile_sha256, load_core_json_artifact
from polisyos.core.canon import content_hash
from polisyos.scholar.search.models import (
    ClaimSupportLink,
    QueryGraph,
    ResearchBrief,
    SearchBudgetControls,
    SearchConstraints,
    SearchQueryTrace,
    SourceMetadata,
    SourceSnippet,
    WebEvidenceBundle,
    WebSearchHit,
)
from polisyos.scholar.search.planner import bind_query_graph_replay_context, plan_query_graph
from polisyos.scholar.search.providers import _filter_hits_with_diagnostics
from polisyos.scholar.search.security import _validate_fetch_url_offline, validate_content_type
from polisyos.scholar.search.source_binding import validate_web_evidence_source_binding
from polisyos.scholar_requirement import ScholarSupportRequirementSpec

if TYPE_CHECKING:
    from collections.abc import Sequence

    from polisyos.core.artifacts import ArtifactRef, ArtifactStore
    from polisyos.scholar.search.scoped import ScopedCitation, ScopedSearchRequest

_LOCAL = "scholar.fixed_corpus"
_NOTE = "Candidate discovery only. The evidence gap remains open."


class ScopedCorpusUnavailableError(ValueError):
    """The selected corpus or a referenced raw page could not be reopened."""

    def __init__(self) -> None:
        super().__init__("scoped search corpus unavailable")


class _ScopedArtifactUnavailableError(ValueError):
    """A selected Scholar bundle could not be reopened from its artifact view."""


class _Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    snippet_id: str
    scope_id: str
    quote_locale: str | None
    query: str | None
    locale: str | None
    node_id: str | None
    reasons: tuple[str, ...]


class _Discovery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    authority_purpose: Literal["candidate_discovery"] = "candidate_discovery"
    annotation_basis: Literal["consumer_asserted"] = "consumer_asserted"
    rule_version: str
    gap: str
    candidates: tuple[_Observation, ...]
    excluded: tuple[_Observation, ...]
    filters: SearchConstraints
    budgets: SearchBudgetControls
    requirement: ScholarSupportRequirementSpec | None


def _read_profiled_bundle(
    cas: ArtifactStore,
    ref: ArtifactRef,
    *,
    role: Literal["corpus", "result"],
) -> WebEvidenceBundle:
    """Read one strictly selected Scholar bundle view from CAS."""
    try:
        manifest = cas.get_manifest(ref)
        raw = cas.get_bytes(ref)
    except Exception as exc:
        raise _ScopedArtifactUnavailableError(f"scoped search {role} unavailable") from exc
    schema = manifest.artifact_schema
    producer = manifest.producer
    digest = content_hash(raw)
    if not (
        manifest.artifact_id == ref.artifact_id
        and manifest.byte_size == len(raw)
        and manifest.integrity.sha256 == digest == ref.artifact_id.hex
        and manifest.kind == ref.kind == "scholar.web_evidence_bundle"
        and manifest.media_type == ref.media_type == "application/json"
        and schema is not None
        and schema.name == "polisyos.scholar.web_evidence_bundle"
        and schema.version in {"1.1", "1.2", "1.3"}
        and producer is not None
        and producer.component == "polisyos.scholar.search.service"
        and producer.version == "1.0.0"
        and ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(manifest)
    ):
        raise ValueError(f"scoped search {role} manifest mismatch")
    bundle = WebEvidenceBundle.model_validate(
        load_core_json_artifact(cas, ref, raw_payload_bytes=raw)
    )
    if bundle.schema_version != schema.version:
        raise ValueError(f"scoped search {role} schema mismatch")
    return bundle


def _read_corpus(cas: ArtifactStore, request: ScopedSearchRequest) -> WebEvidenceBundle:
    try:
        corpus = _read_profiled_bundle(cas, request.corpus_ref, role="corpus")
    except _ScopedArtifactUnavailableError as exc:
        raise ScopedCorpusUnavailableError() from exc
    if corpus.brief.scoped_query is not None:
        raise ValueError("scoped search requires an original Scholar corpus")
    return corpus


def _source_reasons(
    source: SourceMetadata,
    constraints: SearchConstraints,
    observed: datetime,
) -> tuple[str, ...]:
    try:
        validate_content_type(source.content_type, constraints)
    except ValueError:
        return ("content_type_not_allowed",)
    # Keep publication time distinct from when the program was applicable.
    if constraints.recency_days is not None:
        published = source.published_at
        if (
            published is None
            or published.tzinfo is None
            or not (observed - timedelta(days=constraints.recency_days) <= published <= observed)
        ):
            return ("publication_recency_unknown_or_outside_window",)
    for url in dict.fromkeys(
        (str(source.url), *source.redirect_chain, source.final_url or str(source.url))
    ):
        hit = WebSearchHit(
            url=url,
            provider=_LOCAL,
            query="",
            source_type=source.source_type,
            published_at=source.published_at,
        )
        outcome = _filter_hits_with_diagnostics(
            [hit], constraints=constraints, max_results=1, raw_result_count=1
        )
        if not outcome.hits:
            return tuple(reason for reason, _ in outcome.constraint_rejection_counts)
        try:
            _validate_fetch_url_offline(url, constraints)
        except ValueError:
            return ("source_url_not_allowed",)
    return ()


def _bound_citations(
    cas: ArtifactStore,
    request: ScopedSearchRequest,
    corpus: WebEvidenceBundle,
    budgets: SearchBudgetControls,
) -> tuple[dict[str, SourceMetadata], dict[str, SourceSnippet]]:
    sources = {s.source_id: s for s in corpus.sources}
    snippets = {s.snippet_id: s for s in corpus.snippets}
    selected: dict[str, SourceMetadata] = {}
    spans = []
    for item in request.citations:
        snippet = snippets.get(item.snippet_id)
        source = sources.get(item.source_id)
        if source is None or snippet is None or snippet.source_id != source.source_id:
            raise ValueError("scoped search citation missing from selected corpus")
        if (
            not source.raw_artifact_ref
            or not source.raw_artifact_ref.manifest_profile_sha256
            or source.byte_size is None
        ):
            raise ValueError("scoped search requires a raw source reference and size")
        if source.byte_size > budgets.per_page_max_bytes:
            raise ValueError("scoped search page exceeds byte limit")
        selected[source.source_id] = source
        spans.append(snippet)
    if len(selected) > budgets.max_fetch_pages:
        raise ValueError("scoped search corpus exceeds page limit")
    # A sub-selection keeps the source IDs, URLs and offsets from the original
    # bundle. No lexical claim score or provider verdict is copied.
    binding = validate_web_evidence_source_binding(
        corpus.model_copy(
            update={"sources": list(selected.values()), "snippets": spans, "claim_supports": []}
        ),
        cas=cas,
    )
    if not binding.passed:
        unavailable = {
            reason.removeprefix("source_artifact_unavailable:")
            for reason in binding.violations
            if reason.startswith("source_artifact_unavailable:")
        }
        if unavailable and set(binding.violations) == {
            f"{reason}:{key}"
            for key in unavailable
            for reason in ("source_artifact_unavailable", "missing_source_text")
        }:
            raise ScopedCorpusUnavailableError()
        raise ValueError(f"scoped search source binding failed: {binding.violations}")
    return selected, snippets


def _lookup(
    *,
    graph: QueryGraph,
    request: ScopedSearchRequest,
    sources: dict[str, SourceMetadata],
    snippets: dict[str, SourceSnippet],
    filters: SearchConstraints,
    budgets: SearchBudgetControls,
    observed: datetime,
    blocked_urls: set[str],
    deadline: float,
) -> tuple[list[_Observation], list[_Observation], list[SearchQueryTrace]]:
    candidates: list[_Observation] = []
    excluded: list[_Observation] = []
    variants = list(
        islice(
            zip(graph.nodes, request.iter_variants(), strict=True),
            budgets.max_search_queries,
        )
    )
    for node, _variant in variants:
        node.provider = _LOCAL
        node.status = "searched"
        node.search_reach = "complete"
    for citation in request.citations:
        source = sources[citation.source_id]
        snippet = snippets[citation.snippet_id]
        filters_failed = _source_reasons(source, filters, observed)
        if str(source.url) in blocked_urls or source.final_url in blocked_urls:
            filters_failed = (*filters_failed, "archived_source_block")
        applied = None
        reasons = ("name_not_in_quote",) if variants else ("no_applicable_owner_name",)
        for node, variant in variants:
            if time.monotonic() > deadline:
                raise TimeoutError("scoped search time budget exceeded")
            mismatches = request.match(citation, text=snippet.text, variant=variant)
            if "name_not_in_quote" in mismatches:
                continue
            if not mismatches and not filters_failed:
                node.hit_count += 1
            if applied is None or len(mismatches) < len(reasons):
                applied = (node, variant)
                reasons = mismatches
        reasons = (*reasons, *filters_failed)
        row = _Observation(
            source_id=source.source_id,
            snippet_id=snippet.snippet_id,
            scope_id=citation.entity.scope_id,
            quote_locale=citation.quote_locale,
            query=applied[1].query if applied else None,
            locale=applied[1].locale if applied else None,
            node_id=applied[0].node_id if applied else None,
            reasons=reasons,
        )
        (excluded if reasons else candidates).append(row)
    traces = [
        SearchQueryTrace(
            query_node_id=node.node_id,
            query=node.query,
            perspective=node.perspective,
            provider=_LOCAL,
            searched_at=observed,
            hit_count=node.hit_count,
            replay_context=node.replay_context,
            page_index=0,
            search_reach="complete",
        )
        for node, _variant in variants
    ]
    return candidates, excluded, traces


def _search(
    cas: ArtifactStore,
    constraints: SearchConstraints,
    budgets: SearchBudgetControls,
    requirement: ScholarSupportRequirementSpec | None,
    observed: datetime,
) -> WebEvidenceBundle:
    deadline = time.monotonic() + budgets.max_wall_time_s
    request = constraints.scoped_query
    if request is None:
        raise ValueError("missing scoped search request")
    if len(request.owner_names) > budgets.max_scoped_owner_names:
        raise ValueError("scoped_search_owner_name_budget_exceeded")
    if len(request.citations) > budgets.max_scoped_citations:
        raise ValueError("scoped_search_citation_budget_exceeded")
    if requirement is not None and (
        requirement.claim_id != request.claim_id
        or requirement.population_scope != request.population_scope
    ):
        raise ValueError("scoped search requirement mismatch")
    filters = constraints.model_copy(update={"scoped_query": None})
    brief = ResearchBrief(
        question=request.original_question,
        locale=constraints.locale,
        scoped_query=request,
        jurisdictions=[request.jurisdiction],
    )
    graph = plan_query_graph(brief, requirement_specs=[requirement] if requirement else None)
    graph.generated_at = observed
    corpus = _read_corpus(cas, request)
    bind_query_graph_replay_context(
        graph,
        constraints=constraints,
        budgets=budgets,
        result_limit=None,
        index_version=(
            f"cas:{request.corpus_ref.artifact_id}:"
            f"{request.corpus_ref.manifest_profile_sha256 or 'not_established'}"
        ),
    )
    sources, snippets = _bound_citations(cas, request, corpus, budgets)
    accepted, excluded, traces = _lookup(
        graph=graph,
        request=request,
        sources=sources,
        snippets=snippets,
        filters=filters,
        budgets=budgets,
        observed=observed,
        blocked_urls={
            event.url for event in corpus.fetch_safety_events if event.severity == "block"
        },
        deadline=deadline,
    )
    if time.monotonic() > deadline:
        raise TimeoutError("scoped search time budget exceeded")
    discovery = _Discovery(
        rule_version=request.rule_version,
        gap=request.gap,
        candidates=tuple(accepted),
        excluded=tuple(excluded),
        filters=filters,
        budgets=budgets,
        requirement=requirement,
    )
    support = ClaimSupportLink(
        claim_id=request.claim_id,
        claim_text=requirement.claim_text if requirement else request.original_question,
        uncertainty_note=_NOTE,
        metadata={
            "support_status": "unsupported",
            "scoped_discovery": discovery.model_dump(mode="json"),
        },
    )
    # Resolve source spans once. Multiple equivalent translations can find the
    # same quote, but cannot increase the number of sources or the support score.
    picked = [
        snippets[row.snippet_id].model_copy(
            update={
                "query_node_id": row.node_id,
                "perspective": f"exact:{row.locale}",
            }
        )
        for row in accepted
    ]
    selected_source_ids = list(dict.fromkeys(row.source_id for row in accepted))
    corpus_sources = {source.source_id: source for source in corpus.sources}
    corpus_snippets = {snippet.snippet_id: snippet for snippet in corpus.snippets}
    bundle_sources = {source_id: sources[source_id] for source_id in selected_source_ids}
    bundle_snippets = {snippet.snippet_id: snippet for snippet in picked}
    pending_relationships = [
        relation
        for source_id in selected_source_ids
        for relation in bundle_sources[source_id].source_relationships
    ]
    while pending_relationships:
        relation = pending_relationships.pop()
        target = corpus_sources.get(relation.target_source_id)
        if target is not None and target.source_id not in bundle_sources:
            bundle_sources[target.source_id] = target
            pending_relationships.extend(target.source_relationships)
        basis = corpus_snippets.get(relation.basis_snippet_id)
        if basis is not None:
            bundle_snippets.setdefault(basis.snippet_id, basis)
    inspected_urls = {
        url for source in sources.values() for url in (str(source.url), source.final_url) if url
    }
    key = json.dumps(
        [brief.model_dump(mode="json"), discovery.model_dump(mode="json")],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    partial = corpus.partial or not graph.nodes or len(traces) < len(graph.nodes)
    return WebEvidenceBundle(
        schema_version="1.2",
        bundle_id=f"webkb.scoped.{content_hash(key)[:24]}",
        search_reach="partial" if partial else "complete",
        brief=brief,
        query_graph=graph,
        query_traces=traces,
        sources=list(bundle_sources.values()),
        snippets=list(bundle_snippets.values()),
        fetch_safety_events=[e for e in corpus.fetch_safety_events if e.url in inspected_urls],
        source_quality_signals=[
            signal for signal in corpus.source_quality_signals if signal.source_id in bundle_sources
        ],
        claim_supports=[support],
        uncertainty_notes=[_NOTE],
        created_at=observed,
        partial=partial,
    )


def retrieve_scoped_candidates(
    cas: ArtifactStore | None,
    *,
    question: str | None,
    brief: ResearchBrief | None,
    constraints: SearchConstraints | None,
    budgets: SearchBudgetControls,
    requirements: Sequence[ScholarSupportRequirementSpec],
    claim_texts: Sequence[str] | None,
    graph: QueryGraph | None,
    resume: WebEvidenceBundle | None,
) -> WebEvidenceBundle:
    """Repeat local selection from the original corpus, never from an earlier score."""
    if cas is None or constraints is None or constraints.scoped_query is None:
        raise ValueError("scoped search requires CAS and explicit scoped constraints")
    checked = SearchConstraints.model_validate(constraints.model_dump(mode="python"))
    request = checked.scoped_query
    if request is None or len(requirements) > 1:
        raise ValueError("scoped search requires one named gap")
    expected_claim = requirements[0].claim_text if requirements else request.original_question
    if claim_texts is not None and list(claim_texts) != [expected_claim]:
        raise ValueError("scoped search claim must match the single requested gap")
    if question is not None and question != request.original_question:
        raise ValueError("scoped search question mismatch")
    for prior in (brief, graph.brief if graph else None, resume.brief if resume else None):
        if prior is None:
            continue
        if (
            prior.scoped_query != request
            or prior.question != request.original_question
            or prior.locale != checked.locale
        ):
            raise ValueError("scoped search cannot reuse a different query")
    if resume is not None:
        verify_scoped_replay(cas, resume)
    return _search(
        cas, checked, budgets, requirements[0] if requirements else None, datetime.now(UTC)
    )


def verify_scoped_replay(cas: ArtifactStore, bundle: WebEvidenceBundle) -> None:
    """Recompute the claim, nodes, corpus selection and diagnostic reasons before reuse."""
    observed = bundle.created_at
    if observed.tzinfo is None or len(bundle.claim_supports) != 1:
        raise ValueError("invalid scoped search replay")
    discovery = _Discovery.model_validate(bundle.claim_supports[0].metadata.get("scoped_discovery"))
    if discovery.filters.scoped_query is not None:
        raise ValueError("unexpected nested scoped search")
    constraints = discovery.filters.model_copy(update={"scoped_query": bundle.brief.scoped_query})
    replay = _search(cas, constraints, discovery.budgets, discovery.requirement, observed)
    if replay != bundle:
        raise ValueError("scoped search replay mismatch")


def read_scoped_result(
    cas: ArtifactStore,
    ref: ArtifactRef,
    *,
    request: ScopedSearchRequest,
) -> tuple[WebEvidenceBundle, tuple[ScopedCitation, ...]]:
    """Reopen a scoped result and pair it with its exact candidate citations.

    The request is an independent input and must equal the request embedded in
    the selected result. Replay reopens the original corpus and raw source pages;
    a returned citation remains candidate discovery, not claim support or authority.
    """
    try:
        bundle = _read_profiled_bundle(cas, ref, role="result")
    except _ScopedArtifactUnavailableError as exc:
        raise ValueError("scoped search result unavailable") from exc

    stored_request = bundle.brief.scoped_query
    if stored_request is None or not bundle.is_scoped_discovery:
        raise ValueError("selected Scholar result is not scoped discovery")
    if stored_request != request:
        raise ValueError("scoped search result request mismatch")

    verify_scoped_replay(cas, bundle)
    discovery = _Discovery.model_validate(bundle.claim_supports[0].metadata.get("scoped_discovery"))
    if (
        discovery.authority_purpose != "candidate_discovery"
        or discovery.annotation_basis != "consumer_asserted"
        or bundle.claim_supports[0].metadata.get("support_status") != "unsupported"
    ):
        raise ValueError("scoped search result crossed the candidate boundary")

    # The request makes citation pairs unique. The replay above already bound
    # their source bytes, text spans, filters, query nodes and selected scopes.
    citations = {(c.source_id, c.snippet_id): c for c in stored_request.citations}
    variants = stored_request.variants()
    matched: list[ScopedCitation] = []
    for observation in discovery.candidates:
        owners = [
            variant
            for variant in variants
            if variant.query == observation.query
            and variant.locale == observation.locale
            and variant.scope_id == observation.scope_id
        ]
        if len(owners) != 1:
            raise ValueError("scoped search candidate owner is ambiguous")
        citation = citations.get((observation.source_id, observation.snippet_id))
        if (
            citation is None
            or observation.reasons
            or citation.entity.scope_id != observation.scope_id
            or citation.quote_locale != observation.quote_locale
        ):
            raise ValueError("scoped search candidate does not match its citation scope")
        matched.append(citation)
    return bundle, tuple(matched)
