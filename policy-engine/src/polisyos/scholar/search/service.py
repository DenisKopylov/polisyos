"""Deep-search orchestration that produces citation-ready Scholar web evidence bundles."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, cast

from polisyos.core.artifacts.manifest import ArtifactRef, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, content_hash
from polisyos.scholar.search._scoped_retrieval import (
    read_scoped_result,
    retrieve_scoped_candidates,
    verify_scoped_replay,
)
from polisyos.scholar.search.cache import UrlFetchCache
from polisyos.scholar.search.fetcher import (
    fetch_and_find_in_page,
    fetch_open_page,
    local_source_key_from_url_and_content,
)
from polisyos.scholar.search.limits import (
    MAX_PROVIDER_NAME_CHARS,
    MAX_PROVIDER_SEARCH_CURSOR_CHARS,
    MAX_PUBLIC_SEARCH_CURSOR_CHARS,
)
from polisyos.scholar.search.models import (
    SOURCE_FETCH_OMISSION_NOTE,
    ClaimSupportLink,
    FetchResult,
    NoHitFrontierRecord,
    QueryGraph,
    QueryNode,
    ResearchBrief,
    ResearchProgressEvent,
    SearchBudgetControls,
    SearchConstraints,
    SearchQueryTrace,
    SourceFetchCoverageInvocation,
    SourceFetchPageCoverage,
    SourceMetadata,
    SourceSnippet,
    WebEvidenceBundle,
    WebSearchHit,
    derive_source_fetch_coverage_notes,
)
from polisyos.scholar.search.planner import (
    apply_adaptive_query_reformulation,
    bind_query_graph_replay_context,
    build_research_brief,
    plan_query_graph,
)
from polisyos.scholar.search.providers import (
    DuckDuckGoHtmlSearchProvider,
    ProviderFailoverPolicy,
    WikipediaOpenSearchProvider,
)
from polisyos.scholar.search.scoring import (
    build_source_metadata,
    compress_page_to_snippets,
    detect_conflict_score,
    detect_duplicate_source_id,
    lexical_match_score,
    score_search_hit,
    source_rank_key,
)
from polisyos.scholar.search.source_binding import validate_web_evidence_source_binding
from polisyos.scholar.search.source_relations import build_candidate_source_relationships
from polisyos.scholar_requirement import (
    ScholarSupportRequirementSpec,
    normalize_scholar_support_requirement_specs,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.core.contracts.scholar import ResearchIntent
    from polisyos.scholar.search.scoped import ScopedCitation, ScopedSearchRequest

ProgressCallback = Callable[[ResearchProgressEvent, WebEvidenceBundle], Awaitable[None] | None]
NoHitRecorder = Callable[[SearchQueryTrace, NoHitFrontierRecord], None]


def _apply_source_fetch_coverage_projection(bundle: WebEvidenceBundle) -> list[str]:
    """Keep the bundle and every support link limited when fetch coverage is incomplete."""
    notes = list(
        derive_source_fetch_coverage_notes(
            bundle.fetch_coverage_history_status,
            bundle.fetch_coverage_invocations,
        )
    )
    if not notes:
        return notes
    bundle.partial = True
    bundle.search_reach = "partial"
    bundle.uncertainty_notes.extend(note for note in notes if note not in bundle.uncertainty_notes)
    for support in bundle.claim_supports:
        support.metadata["source_coverage_status"] = "partial"
        if support.metadata.get("support_status") in {"supported", "weakly_supported"}:
            support.metadata["support_status"] = "limited"
        existing_note = support.uncertainty_note
        support.uncertainty_note = "; ".join(
            dict.fromkeys(
                [
                    *(item for item in (existing_note or "").split("; ") if item),
                    *notes,
                ]
            )
        )
    return notes


def _reconcile_fetch_coverage_invocation(
    observation: SourceFetchCoverageInvocation,
) -> None:
    """Recompute invocation totals from retained query-page observations."""
    for page in observation.query_pages:
        if page.successful_fetch_count + page.failed_fetch_count > page.started_fetch_count:
            raise ValueError("source fetch page outcomes exceed started attempts")
    observation.started_fetch_count = sum(
        page.started_fetch_count for page in observation.query_pages
    )
    observation.successful_fetch_count = sum(
        page.successful_fetch_count for page in observation.query_pages
    )
    observation.failed_fetch_count = sum(
        page.failed_fetch_count for page in observation.query_pages
    )
    observation.remaining_unique_omission_count = sum(
        page.remaining_unique_omission_count for page in observation.query_pages
    )
    observation.duplicate_candidate_hit_count = sum(
        page.duplicate_candidate_hit_count for page in observation.query_pages
    )


class _PageFetchOptions(TypedDict):
    """One acquisition policy shared by the page and snippet tools."""

    constraints: SearchConstraints
    cache: UrlFetchCache
    timeout_s: float
    user_agent: str
    max_bytes: int
    source_type_hint: str


class ScholarDeepSearchService:
    """Plan, search, fetch, compress, score, and persist citation-ready web evidence."""

    def __init__(
        self,
        *,
        provider_policy: ProviderFailoverPolicy | None = None,
        cache: UrlFetchCache | None = None,
        cas: ArtifactStore | None = None,
        cache_index_root: Path | None = None,
        cache_ttl_seconds: int = 86_400,
        search_timeout_s: float = 10.0,
        fetch_timeout_s: float = 10.0,
        user_agent: str = "polisyos-scholar-search/1.0",
        no_hit_recorder: NoHitRecorder | None = None,
    ) -> None:
        self._provider_policy = provider_policy or ProviderFailoverPolicy(
            [DuckDuckGoHtmlSearchProvider(), WikipediaOpenSearchProvider()],
        )
        self._cas = cas
        if cache is not None:
            self._cache = cache
        elif cas is not None:
            self._cache = UrlFetchCache(
                index_path=_resolve_cache_index_path(cas, cache_index_root),
                cas=cas,
                ttl_seconds=cache_ttl_seconds,
            )
        else:
            self._cache = UrlFetchCache(ttl_seconds=cache_ttl_seconds)
        self._search_timeout_s = max(float(search_timeout_s), 1.0)
        self._fetch_timeout_s = max(float(fetch_timeout_s), 1.0)
        self._user_agent = user_agent
        self._no_hit_recorder = no_hit_recorder

    async def scholar_web_search(
        self,
        *,
        query: str,
        max_results: int = 10,
        cursor: str | None = None,
        provider_name: str | None = None,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
        source_types: list[str] | None = None,
        recency_days: int | None = None,
        locale: str = "en-US",
        user_location: str | None = None,
    ) -> dict[str, Any]:
        """Run one web search request with domain/source/recency controls."""
        constraints = SearchConstraints(
            allowed_domains=allowed_domains or [],
            blocked_domains=blocked_domains or [],
            source_types=source_types or [],
            recency_days=recency_days,
            locale=locale,
            user_location=user_location,
        )
        if type(max_results) is not int or max_results < 1:
            raise ValueError("scholar_search_page_size_must_be_positive")
        if provider_name is not None and (
            not isinstance(provider_name, str)
            or not provider_name
            or len(provider_name) > MAX_PROVIDER_NAME_CHARS
        ):
            raise ValueError("scholar_search_provider_identity_invalid")
        provider_cursor = None
        if cursor is not None:
            provider_name, provider_cursor = _decode_public_search_cursor(
                cursor,
                query=query,
                constraints=constraints,
                page_size=max_results,
                provider_name=provider_name,
            )
        page = await self._provider_policy.search_page_with_attempts(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=self._search_timeout_s,
            cursor=provider_cursor,
            provider_name=provider_name,
        )
        if not page.provider or len(page.provider) > MAX_PROVIDER_NAME_CHARS:
            raise ValueError("scholar_search_provider_identity_too_large")
        scored = [hit.model_copy(update={"score": score_search_hit(hit)}) for hit in page.hits]
        next_cursor = (
            _encode_public_search_cursor(
                provider_cursor=page.next_cursor,
                query=query,
                constraints=constraints,
                page_size=max_results,
                provider_name=page.provider,
            )
            if page.next_cursor is not None
            else None
        )
        return {
            "provider": page.provider,
            "query": query,
            "error": page.error,
            "search_reach": page.search_reach,
            "next_cursor": next_cursor,
            "provider_attempts": [attempt.model_dump(mode="json") for attempt in page.attempts],
            "results": [hit.model_dump(mode="json") for hit in scored],
        }

    def _page_fetch_options(
        self,
        *,
        allowed_domains: list[str] | None,
        blocked_domains: list[str] | None,
        source_types: list[str] | None,
        recency_days: int | None,
        locale: str,
        user_location: str | None,
        allow_private_networks: bool,
        max_bytes: int,
    ) -> _PageFetchOptions:
        return _PageFetchOptions(
            constraints=SearchConstraints(
                allowed_domains=allowed_domains or [],
                blocked_domains=blocked_domains or [],
                source_types=source_types or [],
                recency_days=recency_days,
                locale=locale,
                user_location=user_location,
                allow_private_networks=allow_private_networks,
            ),
            cache=self._cache,
            timeout_s=self._fetch_timeout_s,
            user_agent=self._user_agent,
            max_bytes=max_bytes,
            source_type_hint=(source_types or ["web"])[0],
        )

    async def scholar_fetch_open(
        self,
        *,
        url: str,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
        source_types: list[str] | None = None,
        recency_days: int | None = None,
        locale: str = "en-US",
        user_location: str | None = None,
        allow_private_networks: bool = False,
        max_bytes: int = 2_000_000,
    ) -> dict[str, Any]:
        """Fetch one web page with safety and cache guards."""
        fetched = await fetch_open_page(
            url,
            **self._page_fetch_options(
                allowed_domains=allowed_domains,
                blocked_domains=blocked_domains,
                source_types=source_types,
                recency_days=recency_days,
                locale=locale,
                user_location=user_location,
                allow_private_networks=allow_private_networks,
                max_bytes=max_bytes,
            ),
        )
        return cast("dict[str, Any]", fetched.model_dump(mode="json", exclude_none=True))

    async def scholar_find_in_page(
        self,
        *,
        url: str,
        pattern: str,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
        source_types: list[str] | None = None,
        recency_days: int | None = None,
        locale: str = "en-US",
        user_location: str | None = None,
        allow_private_networks: bool = False,
        max_bytes: int = 2_000_000,
        max_snippets: int = 5,
        window_chars: int = 400,
    ) -> dict[str, Any]:
        """Fetch one page and return stable text spans around a search pattern."""
        fetched, snippets = await fetch_and_find_in_page(
            url,
            pattern=pattern,
            max_snippets=max_snippets,
            window_chars=window_chars,
            **self._page_fetch_options(
                allowed_domains=allowed_domains,
                blocked_domains=blocked_domains,
                source_types=source_types,
                recency_days=recency_days,
                locale=locale,
                user_location=user_location,
                allow_private_networks=allow_private_networks,
                max_bytes=max_bytes,
            ),
        )
        return {
            "page": fetched.model_dump(mode="json", exclude_none=True),
            "snippets": [snippet.model_dump(mode="json") for snippet in snippets],
        }

    async def deep_search(
        self,
        *,
        question: str | None = None,
        intent: ResearchIntent | None = None,
        brief: ResearchBrief | None = None,
        query_graph: QueryGraph | None = None,
        claim_texts: Sequence[str] | None = None,
        requirement_specs: Sequence[ScholarSupportRequirementSpec | Mapping[str, Any]]
        | None = None,
        constraints: SearchConstraints | None = None,
        budgets: SearchBudgetControls | None = None,
        progress_callback: ProgressCallback | None = None,
        resume_bundle: WebEvidenceBundle | None = None,
    ) -> WebEvidenceBundle:
        """Run one resumable deep-search job and return a citation-ready bundle."""
        search_budgets = budgets or SearchBudgetControls()
        scholar_requirements = normalize_scholar_support_requirement_specs(requirement_specs)
        if (
            (constraints is not None and constraints.scoped_query is not None)
            or (brief is not None and brief.scoped_query is not None)
            or (query_graph is not None and query_graph.brief.scoped_query is not None)
            or (resume_bundle is not None and resume_bundle.is_scoped_discovery)
        ):
            if intent is not None:
                raise ValueError("scoped search requires the original question, not another intent")
            result = await asyncio.to_thread(
                retrieve_scoped_candidates,
                self._cas,
                question=question,
                brief=brief,
                constraints=constraints,
                budgets=search_budgets,
                requirements=scholar_requirements,
                claim_texts=claim_texts,
                graph=query_graph,
                resume=resume_bundle,
            )
            await _emit_progress(
                progress_callback,
                ResearchProgressEvent(
                    job_id=result.bundle_id,
                    phase="finalize",
                    message="Local candidates inspected. Claim gap remains open.",
                    progress=1.0,
                ),
                result,
            )
            return result
        active_claim_texts = (
            list(claim_texts)
            if claim_texts is not None
            else [requirement.claim_text for requirement in scholar_requirements]
        )
        active_brief = brief or build_research_brief(
            question=question,
            intent=intent,
            locale=constraints.locale
            if constraints is not None
            else (brief.locale if brief else "en-US"),
        )
        active_constraints = _resolve_constraints(
            active_brief,
            constraints,
            requirement_specs=scholar_requirements,
        )
        expected_graph = plan_query_graph(
            active_brief,
            max_depth=search_budgets.max_depth,
            requirement_specs=scholar_requirements,
            claim_texts=active_claim_texts or [active_brief.question],
        )
        graph = query_graph or expected_graph
        if query_graph is not None:
            expected_contexts = (
                expected_graph.nodes[0].claim_contexts if expected_graph.nodes else []
            )
            if any(
                node.claim_contexts and node.claim_contexts != expected_contexts
                for node in graph.nodes
            ):
                raise ValueError("query graph claim context mismatch; rebuild the query graph")
        query_result_limit = search_budgets.search_page_size
        graph = bind_query_graph_replay_context(
            graph,
            constraints=active_constraints,
            budgets=search_budgets,
            result_limit=query_result_limit,
        )

        bundle = (
            resume_bundle._validated_schema_1_1_candidate()
            if resume_bundle is not None
            else WebEvidenceBundle(
                schema_version="1.3",
                bundle_id=_bundle_id(active_brief, graph),
                brief=active_brief,
                query_graph=graph,
                fetch_coverage_history_status="complete",
                fetch_coverage_invocations=[],
            )
        )
        if bundle.schema_version != "1.3":
            bundle = bundle._validated_schema_1_3_candidate()
        if bundle.fetch_coverage_invocations is None:
            bundle.fetch_coverage_invocations = []
        if bundle.fetch_coverage_history_status is None:
            bundle.fetch_coverage_history_status = "prior_invocations_unquantified"
        if resume_bundle is not None:
            # Retryable run-level stop reasons describe the previous invocation.
            # Recompute them from this invocation instead of carrying stale limits
            # forward after a successful continuation. Search hits omitted because
            # they could not be fetched are not retained in the bundle and cannot
            # be resumed from a provider cursor, so preserve that limitation.
            bundle.uncertainty_notes = [
                note for note in bundle.uncertainty_notes if not note.startswith("stopped:")
            ]
            bundle.partial = False
            if bundle.brief != active_brief:
                raise ValueError("search resume brief changed; start a new bundle")
            if scholar_requirements:
                expected_claim_contexts = {
                    node.node_id: node.claim_contexts for node in graph.nodes
                }
                actual_claim_contexts = {
                    node.node_id: node.claim_contexts for node in bundle.query_graph.nodes
                }
                if any(
                    contexts and contexts != expected_claim_contexts.get(node_id, [])
                    for node_id, contexts in actual_claim_contexts.items()
                ):
                    raise ValueError("search resume claim context changed; start a new bundle")
            expected_nodes = {node.node_id: node for node in graph.nodes}
            for prior_node in bundle.query_graph.nodes:
                expected_node = expected_nodes.get(prior_node.node_id)
                if (
                    prior_node.replay_context is not None
                    and expected_node is not None
                    and expected_node.replay_context is not None
                    and prior_node.replay_context != expected_node.replay_context
                ):
                    raise ValueError("search resume replay context changed; start a new bundle")
            if query_graph is not None and bundle.query_graph != query_graph:
                raise ValueError("search resume query graph changed; start a new bundle")
        elif not bundle.query_graph.nodes:
            bundle.query_graph = graph
        if bundle.brief != active_brief:
            bundle.brief = active_brief
        _apply_source_fetch_coverage_projection(bundle)

        deadline = time.monotonic() + search_budgets.max_wall_time_s
        seen_urls = {str(source.url) for source in bundle.sources}
        seen_by_hash = {
            source.content_sha256: source.source_id
            for source in bundle.sources
            if source.content_sha256
        }
        source_by_id = {source.source_id: source for source in bundle.sources}
        snippet_by_id = {snippet.snippet_id: snippet for snippet in bundle.snippets}
        coverage_invocation = SourceFetchCoverageInvocation(
            observation_index=len(bundle.fetch_coverage_invocations) + 1,
        )
        bundle.fetch_coverage_invocations.append(coverage_invocation)
        fetch_semaphore = asyncio.Semaphore(search_budgets.max_parallel_fetches)
        searched_query_ids = {trace.query_node_id for trace in bundle.query_traces}
        # Page budgets apply per invocation so a checkpoint can continue with the
        # same declared profile. Query cardinality remains cumulative in the bundle.
        searched_pages = 0
        fetch_attempts = 0
        considered_candidate_urls = set(seen_urls)

        async def _fetch_with_coverage(
            hit: WebSearchHit,
            node: QueryNode,
            page_coverage: SourceFetchPageCoverage,
        ) -> tuple[WebSearchHit, FetchResult, list[SourceSnippet]]:
            nonlocal fetch_attempts
            # Record on coroutine entry so a merely queued, never-started task is
            # not mistaken for an attempted fetch.
            page_coverage.started_fetch_count += 1
            fetch_attempts += 1
            try:
                result = await _fetch_hit(
                    hit,
                    node=node,
                    service=self,
                    constraints=active_constraints,
                    budgets=search_budgets,
                    semaphore=fetch_semaphore,
                )
            except Exception:
                page_coverage.failed_fetch_count += 1
                raise
            if result[1].status in {"ok", "cached"}:
                page_coverage.successful_fetch_count += 1
            else:
                page_coverage.failed_fetch_count += 1
            return result

        await _emit_progress(
            progress_callback,
            ResearchProgressEvent(
                job_id=bundle.bundle_id,
                phase="planning",
                message="query graph initialized",
                progress=0.02,
            ),
            bundle,
        )

        queue = [node.node_id for node in bundle.query_graph.nodes if node.status == "pending"]
        while queue:
            can_continue_existing = any(node_id in searched_query_ids for node_id in queue)
            if (
                len(searched_query_ids) >= search_budgets.max_search_queries
                and not can_continue_existing
            ):
                bundle.uncertainty_notes.append("stopped:max_search_queries")
                break
            if searched_pages >= search_budgets.max_search_pages:
                bundle.uncertainty_notes.append("stopped:max_search_pages")
                break
            if time.monotonic() >= deadline:
                bundle.partial = True
                bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                break

            remaining_page_budget = search_budgets.max_search_pages - searched_pages
            batch_size = min(
                max(1, search_budgets.max_parallel_queries),
                max(1, remaining_page_budget),
                len(queue),
            )
            batch_nodes: list[QueryNode] = []
            scan_budget = len(queue)
            scanned = 0
            while queue and len(batch_nodes) < batch_size and scanned < scan_budget:
                node = bundle.query_graph.node_by_id(queue.pop(0))
                scanned += 1
                if node.status in {"pending", "expanded"}:
                    if (
                        node.node_id not in searched_query_ids
                        and len(searched_query_ids) + len(batch_nodes)
                        >= search_budgets.max_search_queries
                    ):
                        queue.append(node.node_id)
                        continue
                    batch_nodes.append(node)
            if not batch_nodes:
                continue

            if any(
                node.search_page_cursor is not None and node.search_page_size != query_result_limit
                for node in batch_nodes
            ):
                raise ValueError("search resume page size changed; start a new bundle")
            bind_query_graph_replay_context(
                bundle.query_graph,
                constraints=active_constraints,
                budgets=search_budgets,
                result_limit=query_result_limit,
            )
            search_results = await asyncio.gather(
                *[
                    self._provider_policy.search_page_with_attempts(
                        node.query,
                        constraints=active_constraints,
                        max_results=query_result_limit,
                        timeout_s=self._search_timeout_s,
                        deadline=deadline,
                        cursor=node.search_page_cursor,
                        provider_name=(
                            node.provider if node.search_page_cursor is not None else None
                        ),
                    )
                    for node in batch_nodes
                ]
            )

            fetch_specs: list[tuple[WebSearchHit, QueryNode, SourceFetchPageCoverage]] = []
            for node, page_result in zip(batch_nodes, search_results, strict=False):
                provider_name = page_result.provider
                hits = page_result.hits
                error = page_result.error
                provider_attempts = page_result.attempts
                continuation_in = node.search_page_cursor
                if error == "stopped:max_wall_time_s":
                    bundle.partial = True
                    bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                if not provider_attempts:
                    # A queued query can lose its budget before its first actual call.
                    # Leave it pending instead of fabricating a search/no-hit observation.
                    continue
                page_coverage = SourceFetchPageCoverage(
                    query_node_id=node.node_id,
                    page_index=node.search_page_index,
                )
                coverage_invocation.query_pages.append(page_coverage)
                page_next_cursor = page_result.next_cursor
                page_reach = page_result.search_reach
                consumed_cursors = {
                    trace.continuation_in
                    for trace in bundle.query_traces
                    if trace.query_node_id == node.node_id
                    and trace.continuation_in is not None
                    and trace.error is None
                }
                if (
                    error is None
                    and page_next_cursor is not None
                    and page_next_cursor in consumed_cursors
                ):
                    # The provider has returned to a continuation already used
                    # successfully by this query. Stop before another request can
                    # repeat pages or inflate the cumulative hit count.
                    page_next_cursor = None
                    page_reach = "unknown"
                    if "search_continuation_cycle_detected" not in bundle.uncertainty_notes:
                        bundle.uncertainty_notes.append("search_continuation_cycle_detected")
                persisted_error = (
                    None
                    if hits
                    else next(
                        (attempt.error for attempt in reversed(provider_attempts) if attempt.error),
                        None,
                    )
                )
                node.provider = provider_name
                node.hit_count += len(hits)
                node.search_page_cursor = page_next_cursor
                node.search_page_cursor_query_sha256 = (
                    hashlib.sha256(node.query.encode("utf-8")).hexdigest()
                    if page_next_cursor is not None
                    else None
                )
                node.search_page_size = query_result_limit if page_next_cursor is not None else None
                node.search_reach = page_reach
                node.status = (
                    "pending"
                    if page_next_cursor is not None or (persisted_error and continuation_in)
                    else "failed"
                    if persisted_error and not hits
                    else "searched"
                )
                query_trace = SearchQueryTrace(
                    query_node_id=node.node_id,
                    query=node.query,
                    perspective=node.perspective,
                    provider=provider_name,
                    hit_count=len(hits),
                    error=persisted_error,
                    provider_attempts=provider_attempts,
                    replay_context=node.replay_context,
                    page_index=node.search_page_index,
                    continuation_in=continuation_in,
                    continuation_out=page_next_cursor,
                    search_reach=page_reach,
                )
                bundle.query_traces.append(query_trace)
                node.search_page_index += 1
                searched_pages += 1
                searched_query_ids.add(node.node_id)
                if (
                    not hits
                    and node.hit_count == 0
                    and (page_next_cursor is None or persisted_error is not None)
                ):
                    final_attempt = provider_attempts[-1]
                    if persisted_error:
                        frontier_reason = "provider_error_no_hits"
                    elif final_attempt.outcome == "all_candidates_filtered":
                        frontier_reason = "all_candidates_filtered"
                    elif page_reach == "complete":
                        frontier_reason = "provider_returned_no_hits"
                    else:
                        frontier_reason = "search_coverage_not_established"
                    frontier = NoHitFrontierRecord(
                        query_node_id=node.node_id,
                        query=node.query,
                        perspective=node.perspective,
                        provider=provider_name,
                        reason=frontier_reason,
                        search_reach=page_reach,
                        page_index=query_trace.page_index,
                        searched_at=query_trace.searched_at,
                        error=persisted_error,
                    )
                    bundle.no_hit_frontier.append(frontier)
                    if self._no_hit_recorder is not None and frontier_reason in {
                        "provider_returned_no_hits",
                        "provider_error_no_hits",
                    }:
                        self._no_hit_recorder(query_trace, frontier)
                candidates: list[WebSearchHit] = []
                for hit in hits:
                    url = str(hit.url)
                    if url in considered_candidate_urls:
                        page_coverage.duplicate_candidate_hit_count += 1
                        continue
                    considered_candidate_urls.add(url)
                    candidates.append(hit.model_copy(update={"score": score_search_hit(hit)}))
                candidates.sort(key=lambda hit: (-hit.score, hit.rank))
                remaining_fetch_budget = (
                    search_budgets.max_fetch_pages - fetch_attempts - len(fetch_specs)
                )
                selected_candidates = candidates[: max(0, remaining_fetch_budget)]
                page_coverage.remaining_unique_omission_count += len(
                    candidates[len(selected_candidates) :]
                )
                fetch_specs.extend((hit, node, page_coverage) for hit in selected_candidates)

            if time.monotonic() >= deadline:
                bundle.partial = True
                bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                for _, _, page_coverage in fetch_specs:
                    page_coverage.remaining_unique_omission_count += 1
                fetch_specs = []

            fetch_tasks = [
                _fetch_with_coverage(hit, node, page_coverage)
                for hit, node, page_coverage in fetch_specs
            ]
            for hit, fetch_result, snippets in await asyncio.gather(*fetch_tasks):
                seen_urls.add(str(hit.url))
                source_id = local_source_key_from_url_and_content(
                    fetch_result.final_url,
                    fetch_result.content_sha256,
                )
                duplicate_of = detect_duplicate_source_id(
                    seen_by_hash=seen_by_hash,
                    fetch=fetch_result,
                )
                if fetch_result.content_sha256 and duplicate_of is None:
                    seen_by_hash[fetch_result.content_sha256] = source_id
                source_metadata = build_source_metadata(
                    source_id=source_id,
                    hit=hit,
                    fetch=fetch_result,
                    duplicate_of_source_id=duplicate_of,
                )
                source_by_id[source_id] = source_metadata
                for snippet in snippets:
                    snippet_by_id[snippet.snippet_id] = snippet

            _reconcile_fetch_coverage_invocation(coverage_invocation)
            _apply_source_fetch_coverage_projection(bundle)

            bundle.sources = sorted(source_by_id.values(), key=source_rank_key)
            bundle.snippets = sorted(
                snippet_by_id.values(),
                key=lambda snippet: (
                    -snippet.relevance_score,
                    snippet.source_id,
                    snippet.snippet_id,
                ),
            )

            if time.monotonic() >= deadline:
                bundle.partial = True
                bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                break

            for node in batch_nodes:
                if node.search_page_cursor is not None:
                    queue.append(node.node_id)
                    await _emit_progress(
                        progress_callback,
                        ResearchProgressEvent(
                            job_id=bundle.bundle_id,
                            phase="search",
                            message=f"continued {node.query}",
                            progress=min(
                                0.98,
                                0.05
                                + len(searched_query_ids)
                                / max(len(bundle.query_graph.nodes), 1)
                                * 0.9,
                            ),
                        ),
                        bundle,
                    )
                    continue
                if (
                    node.hit_count < 2
                    and node.depth < search_budgets.max_depth
                    and len(searched_query_ids) < search_budgets.max_search_queries
                ):
                    children = apply_adaptive_query_reformulation(
                        bundle.query_graph,
                        node_id=node.node_id,
                        min_hit_count=2,
                        max_children=2,
                    )
                    bind_query_graph_replay_context(
                        bundle.query_graph,
                        constraints=active_constraints,
                        budgets=search_budgets,
                        result_limit=query_result_limit,
                    )
                    queue.extend(child.node_id for child in children)

                done_queries = sum(
                    1 for item in bundle.query_graph.nodes if item.status in {"searched", "failed"}
                )
                progress = min(
                    0.98,
                    0.05 + done_queries / max(len(bundle.query_graph.nodes), 1) * 0.9,
                )
                await _emit_progress(
                    progress_callback,
                    ResearchProgressEvent(
                        job_id=bundle.bundle_id,
                        phase="search",
                        message=f"searched {node.query}",
                        progress=progress,
                    ),
                    bundle,
                )

        if bundle.sources:
            if self._cas is None:
                bundle.uncertainty_notes.append(
                    "candidate_source_relationships_not_checked:raw_page_cas_unavailable"
                )
            else:
                binding = validate_web_evidence_source_binding(
                    bundle,
                    cas=self._cas,
                    require_all_sources=True,
                )
                if binding.passed:
                    bundle.sources = build_candidate_source_relationships(
                        sources=bundle.sources,
                        snippets=bundle.snippets,
                        source_text_by_id=binding.source_text_by_id,
                        cas=self._cas,
                    )
                else:
                    bundle.uncertainty_notes.append(
                        "candidate_source_relationships_not_checked:source_binding_unavailable"
                    )

        _reconcile_fetch_coverage_invocation(coverage_invocation)
        source_coverage_notes = _apply_source_fetch_coverage_projection(bundle)

        bundle.claim_supports = _build_claim_supports(
            claim_texts=active_claim_texts or [active_brief.question],
            snippets=bundle.snippets,
            sources=bundle.sources,
            requirement_specs=scholar_requirements,
            source_coverage_notes=source_coverage_notes,
        )
        bundle.schema_version = "1.3"
        bundle.partial = bundle.partial or any(
            node.status == "pending" for node in bundle.query_graph.nodes
        )
        nodes = bundle.query_graph.nodes
        if bundle.partial or any(
            node.status == "pending" or node.search_reach == "partial" for node in nodes
        ):
            bundle.search_reach = "partial"
        elif nodes and all(
            node.status in {"searched", "expanded"} and node.search_reach == "complete"
            for node in nodes
        ):
            bundle.search_reach = "complete"
        else:
            bundle.search_reach = "unknown"
        if bundle.search_reach == "unknown" or (
            not any(node.status == "pending" for node in nodes)
            and any(node.search_reach == "unknown" for node in nodes)
        ):
            bundle.uncertainty_notes.append("search_coverage_not_established")
        bundle = bundle._validated_schema_1_3_candidate()
        bundle.uncertainty_notes = sorted(dict.fromkeys(bundle.uncertainty_notes))
        bundle.bundle_id = _bundle_id(
            bundle.brief, bundle.query_graph, bundle.sources, bundle.snippets
        )

        await _emit_progress(
            progress_callback,
            ResearchProgressEvent(
                job_id=bundle.bundle_id,
                phase="finalize",
                message="evidence bundle ready",
                progress=1.0,
            ),
            bundle,
        )
        return bundle

    def load_scoped_result(
        self,
        ref: ArtifactRef,
        *,
        request: ScopedSearchRequest,
    ) -> tuple[WebEvidenceBundle, tuple[ScopedCitation, ...]]:
        """Load the replayed scoped result and its candidate-only citations.

        Args:
            ref: Exact selected artifact view of the persisted Scholar result.
            request: Independently supplied request whose full scope must match the result.

        Returns:
            The persisted result and only its matched citations, in result order.

        Raises:
            ValueError: If the artifact, request, corpus replay, or source binding is invalid.
        """
        if self._cas is None:
            raise ValueError("load_scoped_result requires a CAS-backed ScholarDeepSearchService")
        return read_scoped_result(self._cas, ref, request=request)

    def persist_bundle(self, bundle: WebEvidenceBundle) -> ArtifactRef:
        """Persist a `WebEvidenceBundle` into CAS."""
        if self._cas is None:
            raise ValueError("persist_bundle requires a CAS-backed ScholarDeepSearchService")
        if bundle.schema_version == "1.3":
            persistable_bundle = bundle._validated_schema_1_3_candidate()
        elif bundle.schema_version == "1.2":
            persistable_bundle = bundle._validated_schema_1_2_candidate()
        else:
            persistable_bundle = bundle._validated_schema_1_1_candidate()
        if persistable_bundle.brief.scoped_query is not None:
            verify_scoped_replay(self._cas, persistable_bundle)
        return self._cas.put_json(
            persistable_bundle.model_dump(mode="json", exclude_none=True),
            ArtifactWriteOptions(
                kind="scholar.web_evidence_bundle",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scholar.web_evidence_bundle",
                    version=persistable_bundle.schema_version,
                ),
                producer=ProducerInfo(component="polisyos.scholar.search.service", version="1.0.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    async def fetch_and_rank_hit(
        self,
        hit: WebSearchHit,
        *,
        node: QueryNode,
        constraints: SearchConstraints,
        budgets: SearchBudgetControls,
    ) -> tuple[WebSearchHit, FetchResult, list[SourceSnippet]]:
        """Fetch one search hit and compress the page text into snippets."""
        fetch_result = await fetch_open_page(
            str(hit.url),
            constraints=constraints,
            cache=self._cache,
            timeout_s=self._fetch_timeout_s,
            user_agent=self._user_agent,
            max_bytes=budgets.per_page_max_bytes,
            source_type_hint=hit.source_type,
        )
        snippets = []
        if fetch_result.status not in {"error", "blocked"}:
            snippets = compress_page_to_snippets(
                source_id=local_source_key_from_url_and_content(
                    fetch_result.final_url,
                    fetch_result.content_sha256,
                ),
                url=str(hit.url),
                text=fetch_result.text,
                query_node_id=node.node_id,
                perspective=node.perspective,
                query_terms=_query_terms(node.query),
                max_snippets=3,
                window_chars=480,
            )
        return hit, fetch_result, snippets


def _resolve_cache_index_path(
    store: ArtifactStore,
    cache_index_root: Path | None,
) -> Path:
    if cache_index_root is not None:
        base_root = cache_index_root
    else:
        root_value = getattr(store, "root", None)
        if isinstance(root_value, Path):
            base_root = root_value
        elif isinstance(root_value, str):
            base_root = Path(root_value)
        else:
            base_root = Path.cwd() / ".polisyos" / "scholar_cache"
    return base_root / "scholar_web_cache" / "index.json"


def _query_terms(query: str) -> list[str]:
    terms = [
        token.lower()
        for token in re_split_words(query)
        if len(token) >= 3 and not token.lower().startswith("site:")
    ]
    return terms or [query]


def re_split_words(text: str) -> list[str]:
    import re

    return re.findall(r"[\w'.:-]+", text)


async def _fetch_hit(
    hit: WebSearchHit,
    *,
    node: QueryNode,
    service: ScholarDeepSearchService,
    constraints: SearchConstraints,
    budgets: SearchBudgetControls,
    semaphore: asyncio.Semaphore,
) -> tuple[WebSearchHit, FetchResult, list[SourceSnippet]]:
    async with semaphore:
        return await service.fetch_and_rank_hit(
            hit,
            node=node,
            constraints=constraints,
            budgets=budgets,
        )


def _build_claim_supports(
    *,
    claim_texts: Sequence[str],
    snippets: Sequence[SourceSnippet],
    sources: Sequence[SourceMetadata],
    requirement_specs: Sequence[ScholarSupportRequirementSpec] | None = None,
    incomplete_source_coverage: bool = False,
    source_coverage_notes: Sequence[str] | None = None,
) -> list[ClaimSupportLink]:
    coverage_notes = list(dict.fromkeys(source_coverage_notes or ()))
    if incomplete_source_coverage and SOURCE_FETCH_OMISSION_NOTE not in coverage_notes:
        coverage_notes.append(SOURCE_FETCH_OMISSION_NOTE)
    supports: list[ClaimSupportLink] = []
    source_by_id = {source.source_id: source for source in sources}
    requirements = list(requirement_specs or ())
    claim_rows: list[tuple[str, str, ScholarSupportRequirementSpec | None]] = []
    if requirements:
        claim_rows.extend(
            (requirement.claim_id, requirement.claim_text, requirement)
            for requirement in requirements
        )
    else:
        claim_rows.extend(
            (f"claim.{index + 1}", claim_text, None) for index, claim_text in enumerate(claim_texts)
        )
    for _index, (claim_id, claim_text, requirement) in enumerate(claim_rows):
        ranked = sorted(
            ((lexical_match_score(claim_text, snippet.text), snippet) for snippet in snippets),
            key=lambda item: (-item[0], item[1].source_id, item[1].snippet_id),
        )
        selected = [(score, snippet) for score, snippet in ranked if score > 0][:8]
        snippet_ids = [snippet.snippet_id for _, snippet in selected]
        source_ids = sorted(dict.fromkeys(snippet.source_id for _, snippet in selected))
        snippet_id_set = set(snippet_ids)
        source_id_set = set(source_ids)
        query_node_ids = sorted(dict.fromkeys(snippet.query_node_id for _, snippet in selected))
        source_relationship_ids = sorted(
            {
                relation.relation_id
                for source_id in source_ids
                if (source := source_by_id.get(source_id)) is not None
                for relation in source.source_relationships
                if relation.basis_snippet_id in snippet_id_set
                or relation.target_source_id in source_id_set
            }
        )
        support_score = sum(score for score, _ in selected) / max(len(selected), 1)
        conflict_score, uncertainty_note = detect_conflict_score(
            claim_text,
            [snippet.text for _, snippet in selected],
        )
        support_status = _claim_support_status(
            support_score=support_score,
            conflict_score=conflict_score,
            snippet_count=len(snippet_ids),
        )
        if coverage_notes and support_status in {"supported", "weakly_supported"}:
            support_status = "limited"
        if coverage_notes:
            uncertainty_note = "; ".join(
                [item for item in [uncertainty_note, *coverage_notes] if item]
            )
        supports.append(
            ClaimSupportLink(
                claim_id=claim_id,
                claim_text=claim_text,
                snippet_ids=snippet_ids,
                source_ids=source_ids,
                query_node_ids=query_node_ids,
                query_context_status="bound_from_snippets",
                source_relationship_ids=source_relationship_ids,
                support_score=round(support_score, 6),
                conflict_score=round(conflict_score, 6),
                uncertainty_note=uncertainty_note,
                metadata={
                    "claim_id_namespace": "legacy_local",
                    "support_status": support_status,
                    **({"source_coverage_status": "partial"} if coverage_notes else {}),
                    **_requirement_support_metadata(requirement),
                },
            )
        )
    return supports


def _claim_support_status(
    *,
    support_score: float,
    conflict_score: float,
    snippet_count: int,
) -> str:
    if snippet_count <= 0 or support_score <= 0:
        return "unsupported"
    if conflict_score >= 0.5:
        return "contested"
    if support_score >= 0.12:
        return "supported"
    return "weakly_supported"


def _resolve_constraints(
    brief: ResearchBrief,
    constraints: SearchConstraints | None,
    *,
    requirement_specs: Sequence[ScholarSupportRequirementSpec] | None = None,
) -> SearchConstraints:
    """Merge planner-derived defaults with explicit runtime constraints."""
    requirements = list(requirement_specs or ())
    if constraints is None:
        resolved = SearchConstraints(
            allowed_domains=brief.preferred_domains,
            source_types=brief.required_source_types,
            locale=brief.locale,
        )
    else:
        resolved = constraints.model_copy(
            update={
                "allowed_domains": constraints.allowed_domains or brief.preferred_domains,
                "source_types": constraints.source_types or brief.required_source_types,
                "locale": constraints.locale or brief.locale,
            }
        )
    if not requirements:
        return resolved
    recency_days = min(requirement.recency_days for requirement in requirements)
    source_types = sorted(
        dict.fromkeys(
            [
                *resolved.source_types,
                *(
                    _source_type_for_publication_tier(requirement.required_publication_tier)
                    for requirement in requirements
                ),
            ]
        )
    )
    return resolved.model_copy(
        update={
            "recency_days": resolved.recency_days or recency_days,
            "source_types": source_types,
        }
    )


def _requirement_support_metadata(
    requirement: ScholarSupportRequirementSpec | None,
) -> dict[str, Any]:
    if requirement is None:
        return {}
    return {
        "requirement_id": requirement.requirement_id,
        "claim_use_requested": requirement.participation_claim_use_requested,
        "claim_use_allowed": requirement.participation_claim_use_allowed,
        "authority_level": requirement.authority_level,
        "population_scope": requirement.population_scope,
        "required_publication_tier": requirement.required_publication_tier,
        "required_recency_days": requirement.recency_days,
        "required_replication_count": requirement.required_replication_count,
        "required_independence_breadth": requirement.required_independence_breadth,
        "required_citation_network_depth": requirement.required_citation_network_depth,
    }


def _source_type_for_publication_tier(tier: str) -> str:
    if tier in {"peer_reviewed", "systematic_review", "working_paper"}:
        return "academic"
    if tier == "government_report":
        return "government"
    return "grey_literature"


async def _emit_progress(
    progress_callback: ProgressCallback | None,
    event: ResearchProgressEvent,
    bundle: WebEvidenceBundle,
) -> None:
    if progress_callback is None:
        return
    outcome = progress_callback(event, bundle)
    if asyncio.iscoroutine(outcome):
        await outcome


def _bundle_id(
    brief: ResearchBrief,
    query_graph: QueryGraph,
    sources: Sequence[SourceMetadata] | None = None,
    snippets: Sequence[SourceSnippet] | None = None,
) -> str:
    payload = {
        "brief": brief.model_dump(mode="json", exclude_none=True),
        "query_graph": query_graph.model_dump(mode="json", exclude_none=True),
        "sources": [
            source.model_dump(mode="json", exclude_none=True) for source in (sources or [])
        ],
        "snippets": [
            snippet.model_dump(mode="json", exclude_none=True) for snippet in (snippets or [])
        ],
    }
    digest = content_hash(repr(payload).encode("utf-8"))
    return f"webkb.{digest[:24]}"


def _search_constraints_digest(constraints: SearchConstraints) -> str:
    payload = json.dumps(
        constraints.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _encode_public_search_cursor(
    *,
    provider_cursor: str,
    query: str,
    constraints: SearchConstraints,
    page_size: int,
    provider_name: str,
) -> str:
    """Bind provider continuation to the exact public search request."""

    if not isinstance(provider_name, str) or not provider_name:
        raise ValueError("scholar_search_provider_identity_invalid")
    if len(provider_name) > MAX_PROVIDER_NAME_CHARS:
        raise ValueError("scholar_search_provider_identity_too_large")
    if not provider_cursor or len(provider_cursor) > MAX_PROVIDER_SEARCH_CURSOR_CHARS:
        raise ValueError("provider_search_cursor_invalid")
    payload = {
        "version": "scholar.search_cursor.v1",
        "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
        "constraints_sha256": _search_constraints_digest(constraints),
        "page_size": page_size,
        "provider": provider_name,
        "provider_cursor": provider_cursor,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    cursor = base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")
    if len(cursor) > MAX_PUBLIC_SEARCH_CURSOR_CHARS:
        raise ValueError("scholar_search_cursor_too_large")
    return cursor


def _decode_public_search_cursor(
    cursor: str,
    *,
    query: str,
    constraints: SearchConstraints,
    page_size: int,
    provider_name: str | None,
) -> tuple[str, str]:
    """Reject provider cursors from a different query, filter, or page size."""

    if provider_name is not None and (
        not isinstance(provider_name, str)
        or not provider_name
        or len(provider_name) > MAX_PROVIDER_NAME_CHARS
    ):
        raise ValueError("scholar_search_cursor_provider_invalid")
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_PUBLIC_SEARCH_CURSOR_CHARS:
        raise ValueError("scholar_search_cursor_invalid")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        payload = json.loads(raw)
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("scholar_search_cursor_invalid") from exc
    expected_keys = {
        "version",
        "query_sha256",
        "constraints_sha256",
        "page_size",
        "provider",
        "provider_cursor",
    }
    if type(payload) is not dict or set(payload) != expected_keys:
        raise ValueError("scholar_search_cursor_invalid")
    if payload["version"] != "scholar.search_cursor.v1":
        raise ValueError("scholar_search_cursor_version_unsupported")
    if payload["query_sha256"] != hashlib.sha256(query.encode("utf-8")).hexdigest():
        raise ValueError("scholar_search_cursor_query_changed")
    if payload["constraints_sha256"] != _search_constraints_digest(constraints):
        raise ValueError("scholar_search_cursor_constraints_changed")
    if type(payload["page_size"]) is not int or payload["page_size"] != page_size:
        raise ValueError("scholar_search_cursor_page_size_changed")
    selected_provider = payload["provider"]
    provider_cursor = payload["provider_cursor"]
    if (
        not isinstance(selected_provider, str)
        or not selected_provider
        or len(selected_provider) > MAX_PROVIDER_NAME_CHARS
    ):
        raise ValueError("scholar_search_cursor_invalid")
    if (
        not isinstance(provider_cursor, str)
        or not provider_cursor
        or len(provider_cursor) > MAX_PROVIDER_SEARCH_CURSOR_CHARS
    ):
        raise ValueError("scholar_search_cursor_invalid")
    if provider_name is not None and provider_name != selected_provider:
        raise ValueError("scholar_search_cursor_provider_changed")
    return selected_provider, provider_cursor


__all__ = [
    "ScholarDeepSearchService",
]
