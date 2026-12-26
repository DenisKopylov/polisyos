"""Deep-search orchestration that produces citation-ready Scholar web evidence bundles."""

from __future__ import annotations

import asyncio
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
from polisyos.scholar.search.models import (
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
    SourceMetadata,
    SourceSnippet,
    WebEvidenceBundle,
    WebSearchHit,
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
        provider_name, hits, error = await self._provider_policy.search(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=self._search_timeout_s,
        )
        scored = [hit.model_copy(update={"score": score_search_hit(hit)}) for hit in hits]
        return {
            "provider": provider_name,
            "query": query,
            "error": error,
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
        query_result_limit = max(5, min(search_budgets.max_fetch_pages, 20))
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
                schema_version="1.2",
                bundle_id=_bundle_id(active_brief, graph),
                brief=active_brief,
                query_graph=graph,
            )
        )
        if resume_bundle is not None:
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

        deadline = time.monotonic() + search_budgets.max_wall_time_s
        seen_urls = {str(source.url) for source in bundle.sources}
        seen_by_hash = {
            source.content_sha256: source.source_id
            for source in bundle.sources
            if source.content_sha256
        }
        source_by_id = {source.source_id: source for source in bundle.sources}
        snippet_by_id = {snippet.snippet_id: snippet for snippet in bundle.snippets}
        fetch_semaphore = asyncio.Semaphore(search_budgets.max_parallel_fetches)
        searched_queries = len(bundle.query_traces)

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
            if searched_queries >= search_budgets.max_search_queries:
                bundle.uncertainty_notes.append("stopped:max_search_queries")
                break
            if len(source_by_id) >= search_budgets.max_fetch_pages:
                bundle.uncertainty_notes.append("stopped:max_fetch_pages")
                break
            if time.monotonic() >= deadline:
                bundle.partial = True
                bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                break

            remaining_query_budget = search_budgets.max_search_queries - searched_queries
            batch_size = min(
                max(1, search_budgets.max_parallel_queries),
                max(1, remaining_query_budget),
                len(queue),
            )
            batch_nodes: list[QueryNode] = []
            while queue and len(batch_nodes) < batch_size:
                node = bundle.query_graph.node_by_id(queue.pop(0))
                if node.status in {"pending", "expanded"}:
                    batch_nodes.append(node)
            if not batch_nodes:
                continue

            bind_query_graph_replay_context(
                bundle.query_graph,
                constraints=active_constraints,
                budgets=search_budgets,
                result_limit=query_result_limit,
            )
            search_results = await asyncio.gather(
                *[
                    self._provider_policy.search_with_attempts(
                        node.query,
                        constraints=active_constraints,
                        max_results=query_result_limit,
                        timeout_s=self._search_timeout_s,
                        deadline=deadline,
                    )
                    for node in batch_nodes
                ]
            )

            fetch_specs: list[tuple[WebSearchHit, QueryNode]] = []
            batch_seen_urls: set[str] = set()
            for node, (provider_name, hits, error, provider_attempts) in zip(
                batch_nodes, search_results, strict=False
            ):
                if error == "stopped:max_wall_time_s":
                    bundle.partial = True
                    bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                if not provider_attempts:
                    # A queued query can lose its budget before its first actual call.
                    # Leave it pending instead of fabricating a search/no-hit observation.
                    continue
                persisted_error = (
                    None
                    if hits
                    else next(
                        (attempt.error for attempt in reversed(provider_attempts) if attempt.error),
                        None,
                    )
                )
                node.provider = provider_name
                node.hit_count = len(hits)
                node.status = "failed" if persisted_error and not hits else "searched"
                query_trace = SearchQueryTrace(
                    query_node_id=node.node_id,
                    query=node.query,
                    perspective=node.perspective,
                    provider=provider_name,
                    hit_count=len(hits),
                    error=persisted_error,
                    provider_attempts=provider_attempts,
                    replay_context=node.replay_context,
                )
                bundle.query_traces.append(query_trace)
                if not hits:
                    frontier = NoHitFrontierRecord(
                        query_node_id=node.node_id,
                        query=node.query,
                        perspective=node.perspective,
                        provider=provider_name,
                        reason=(
                            "provider_error_no_hits"
                            if persisted_error
                            else "provider_returned_no_hits"
                        ),
                        searched_at=query_trace.searched_at,
                        error=persisted_error,
                    )
                    bundle.no_hit_frontier.append(frontier)
                    if self._no_hit_recorder is not None:
                        self._no_hit_recorder(query_trace, frontier)
                searched_queries += 1

                candidates = [
                    hit.model_copy(update={"score": score_search_hit(hit)})
                    for hit in hits
                    if str(hit.url) not in seen_urls and str(hit.url) not in batch_seen_urls
                ]
                candidates.sort(key=lambda hit: (-hit.score, hit.rank))
                remaining_fetch_budget = (
                    search_budgets.max_fetch_pages - len(source_by_id) - len(fetch_specs)
                )
                candidates = candidates[: max(0, remaining_fetch_budget)]
                for hit in candidates:
                    batch_seen_urls.add(str(hit.url))
                    fetch_specs.append((hit, node))

            if time.monotonic() >= deadline:
                bundle.partial = True
                bundle.uncertainty_notes.append("stopped:max_wall_time_s")
                fetch_specs = []

            fetch_tasks = [
                _fetch_hit(
                    hit,
                    node=node,
                    service=self,
                    constraints=active_constraints,
                    budgets=search_budgets,
                    semaphore=fetch_semaphore,
                )
                for hit, node in fetch_specs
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
                if (
                    node.hit_count < 2
                    and node.depth < search_budgets.max_depth
                    and searched_queries < search_budgets.max_search_queries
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

        bundle.claim_supports = _build_claim_supports(
            claim_texts=active_claim_texts or [active_brief.question],
            snippets=bundle.snippets,
            sources=bundle.sources,
            requirement_specs=scholar_requirements,
        )
        bundle.schema_version = "1.2"
        bundle = bundle._validated_schema_1_2_candidate()
        bundle.uncertainty_notes = sorted(dict.fromkeys(bundle.uncertainty_notes))
        bundle.partial = bundle.partial or any(
            node.status == "pending" for node in bundle.query_graph.nodes
        )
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
        persistable_bundle = (
            bundle._validated_schema_1_2_candidate()
            if bundle.schema_version == "1.2"
            else bundle._validated_schema_1_1_candidate()
        )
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
) -> list[ClaimSupportLink]:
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


__all__ = [
    "ScholarDeepSearchService",
]
