"""Scholar web-search and deep-research package."""

from __future__ import annotations

from .cache import CachedPageRecord, UrlFetchCache
from .fetcher import (
    fetch_and_find_in_page,
    fetch_open_page,
    find_in_page,
    local_source_key_from_url_and_content,
)
from .jobs import DeepResearchJobManager
from .limits import MAX_PROVIDER_SEARCH_CURSOR_CHARS, MAX_PUBLIC_SEARCH_CURSOR_CHARS
from .models import (
    ClaimSupportLink,
    FetchResult,
    FetchSafetyEvent,
    NoHitFrontierRecord,
    ProviderAttemptTrace,
    QueryGraph,
    QueryNode,
    ResearchBrief,
    ResearchJobCheckpoint,
    ResearchJobStatus,
    ResearchProgressEvent,
    SearchBudgetControls,
    SearchConstraints,
    SearchQueryTrace,
    SourceFetchCoverageInvocation,
    SourceFetchPageCoverage,
    SourceMetadata,
    SourceQualitySignal,
    SourceSnippet,
    WebEvidenceBundle,
    WebSearchHit,
)
from .planner import (
    apply_adaptive_query_reformulation,
    build_research_brief,
    plan_query_graph,
)
from .providers import (
    BraveSearchProvider,
    DuckDuckGoHtmlSearchProvider,
    OpenAlexWorksProvider,
    ProviderFailoverPolicy,
    ProviderSearchPage,
    WebSearchProvider,
    WikipediaOpenSearchProvider,
    reconstruct_openalex_abstract,
)
from .public_indexes import CheckNewsHit, CheckNewsSearchProvider, PublicIndexSearchProvider
from .scoped import ScopedSearchRequest
from .scoring import (
    build_source_metadata,
    compress_page_to_snippets,
    detect_conflict_score,
    detect_duplicate_source_id,
    lexical_match_score,
    score_search_hit,
    search_spam_penalty,
    source_rank_key,
)
from .security import (
    detect_paywall,
    sanitize_untrusted_text,
    validate_content_type,
    validate_fetch_url,
)
from .service import ScholarDeepSearchService
from .source_binding import (
    SourceBindingResult,
    validate_source_snippet_spans,
    validate_web_evidence_source_binding,
)

__all__ = [
    "MAX_PROVIDER_SEARCH_CURSOR_CHARS",
    "MAX_PUBLIC_SEARCH_CURSOR_CHARS",
    "BraveSearchProvider",
    "CachedPageRecord",
    "CheckNewsHit",
    "CheckNewsSearchProvider",
    "ClaimSupportLink",
    "DeepResearchJobManager",
    "DuckDuckGoHtmlSearchProvider",
    "FetchResult",
    "FetchSafetyEvent",
    "NoHitFrontierRecord",
    "OpenAlexWorksProvider",
    "ProviderAttemptTrace",
    "ProviderFailoverPolicy",
    "ProviderSearchPage",
    "PublicIndexSearchProvider",
    "QueryGraph",
    "QueryNode",
    "ResearchBrief",
    "ResearchJobCheckpoint",
    "ResearchJobStatus",
    "ResearchProgressEvent",
    "ScholarDeepSearchService",
    "ScopedSearchRequest",
    "SearchBudgetControls",
    "SearchConstraints",
    "SearchQueryTrace",
    "SourceBindingResult",
    "SourceFetchCoverageInvocation",
    "SourceFetchPageCoverage",
    "SourceMetadata",
    "SourceQualitySignal",
    "SourceSnippet",
    "UrlFetchCache",
    "WebEvidenceBundle",
    "WebSearchHit",
    "WebSearchProvider",
    "WikipediaOpenSearchProvider",
    "apply_adaptive_query_reformulation",
    "build_research_brief",
    "build_source_metadata",
    "compress_page_to_snippets",
    "detect_conflict_score",
    "detect_duplicate_source_id",
    "detect_paywall",
    "fetch_and_find_in_page",
    "fetch_open_page",
    "find_in_page",
    "lexical_match_score",
    "local_source_key_from_url_and_content",
    "plan_query_graph",
    "reconstruct_openalex_abstract",
    "sanitize_untrusted_text",
    "score_search_hit",
    "search_spam_penalty",
    "source_rank_key",
    "validate_content_type",
    "validate_fetch_url",
    "validate_source_snippet_spans",
    "validate_web_evidence_source_binding",
]
