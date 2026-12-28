"""Pydantic contracts for Scholar web search, page retrieval, and evidence bundles."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StrictStr,
    field_validator,
    model_validator,
)

from polisyos.core.artifacts import ArtifactRef  # Pydantic field type
from polisyos.scholar.search.limits import MAX_PROVIDER_SEARCH_CURSOR_CHARS
from polisyos.scholar.search.scoped import ScopedSearchRequest

SOURCE_FETCH_OMISSION_NOTE = "source_fetch_omitted_search_candidates"
SOURCE_FETCH_FAILURE_NOTE = "source_fetch_failed_candidates"
SOURCE_FETCH_FAILURE_WITHOUT_RETRIEVAL_NOTE = "source_fetch_failed_without_retrieval"
SOURCE_FETCH_HISTORY_UNQUANTIFIED_NOTE = "source_fetch_prior_invocations_unquantified"


class SearchBudgetControls(BaseModel):
    """Configured limits for one search invocation and its source-scoped inputs."""

    model_config = ConfigDict(extra="forbid")

    max_search_queries: int = Field(default=12, ge=1)
    max_search_pages: int = Field(default=48, ge=1)
    search_page_size: int = Field(default=10, ge=1)
    max_fetch_pages: int = Field(
        default=24,
        ge=1,
        description=(
            "Maximum source fetch attempts per invocation; blocked and failed attempts "
            "consume this budget."
        ),
    )
    max_scoped_owner_names: int = Field(default=32, ge=1)
    max_scoped_citations: int = Field(default=128, ge=1)
    max_parallel_queries: int = Field(default=3, ge=1, le=64)
    max_parallel_fetches: int = Field(default=8, ge=1, le=128)
    max_depth: int = Field(default=2, ge=0, le=8)
    max_wall_time_s: float = Field(default=60.0, ge=1.0, le=3600.0)
    per_page_max_bytes: int = Field(default=2_000_000, ge=1024, le=50_000_000)


class SearchConstraints(BaseModel):
    """Provider/runtime constraints applied to search and fetch operations."""

    model_config = ConfigDict(extra="forbid")

    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    source_types: list[str] = Field(default_factory=list)
    recency_days: int | None = Field(default=None, ge=1, le=3650)
    publication_date_start: date | None = None
    publication_date_end: date | None = None
    locale: str = "en-US"
    scoped_query: ScopedSearchRequest | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    user_location: str | None = None
    allow_private_networks: bool = False
    allowed_content_types: list[str] = Field(
        default_factory=lambda: ["text/html", "text/plain", "application/pdf"],
    )

    def require_web_search(self) -> None:
        """Prevent a fixed-corpus question or its annotations from leaving local search."""
        if self.scoped_query is not None:
            raise ValueError("scoped search is local only")

    @model_validator(mode="after")
    def _valid_publication_window(self) -> SearchConstraints:
        if (
            self.publication_date_start is not None
            and self.publication_date_end is not None
            and self.publication_date_start > self.publication_date_end
        ):
            raise ValueError("publication_date_window_inverted")
        return self

    @field_validator("allowed_domains", "blocked_domains", "source_types")
    @classmethod
    def _normalize_text_list(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            text = value.strip().lower()
            if text:
                cleaned.append(text)
        return sorted(dict.fromkeys(cleaned))


class ResearchBrief(BaseModel):
    """Normalized research task used to derive a query graph."""

    model_config = ConfigDict(extra="forbid")

    question: str
    domain: str = ""
    jurisdictions: list[str] = Field(default_factory=list)
    time_window_start: str | None = None
    time_window_end: str | None = None
    locale: str = "en-US"
    scoped_query: ScopedSearchRequest | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    perspectives: list[str] = Field(default_factory=list)
    required_source_types: list[str] = Field(default_factory=list)
    preferred_domains: list[str] = Field(default_factory=list)
    seed_terms: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class QueryClaimContext(BaseModel):
    """Caller-supplied claim scope that a candidate query is intended to inspect."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1)
    requirement_id: str | None = None
    population_scope: str | None = None
    comparison_scope: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    support_gap: str | None = None
    context_basis: Literal[
        "scholar_support_requirement",
        "scoped_search_request",
        "claim_text_input",
    ]
    context_status: Literal["consumer_asserted"] = "consumer_asserted"
    unresolved_dimensions: list[
        Literal["population_scope", "comparison_scope", "period", "support_gap"]
    ] = Field(default_factory=list, exclude_if=lambda values: not values)


class QueryReplayContext(BaseModel):
    """Versioned inputs needed to distinguish query executions during replay."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    query_mode: Literal["literal", "template", "semantic", "not_established"]
    locale: str | None = None
    normalization_version: str
    index_version: str
    constraints_sha256: str
    search_budget: SearchBudgetControls
    threshold: float | None = None
    result_limit: int | None = Field(default=None, ge=1)
    replay_key: str | None = None


class QueryNode(BaseModel):
    """One query expansion node in the deep-research DAG."""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    query: str
    perspective: str
    depth: int = Field(default=0, ge=0)
    parent_id: str | None = None
    rationale: str = ""
    provider: str | None = None
    status: Literal["pending", "searched", "expanded", "failed"] = "pending"
    hit_count: int = Field(default=0, ge=0)
    search_page_cursor: str | None = Field(
        default=None, min_length=1, max_length=MAX_PROVIDER_SEARCH_CURSOR_CHARS
    )
    search_page_cursor_query_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    search_page_size: int | None = Field(default=None, ge=1)
    search_page_index: int = Field(default=0, ge=0)
    search_page_protocol_version: Literal["scholar.provider_search_page.v1"] = (
        "scholar.provider_search_page.v1"
    )
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"
    reformulations: list[str] = Field(default_factory=list)
    query_mode: Literal["literal", "template", "semantic", "not_established"] | None = None
    claim_contexts: list[QueryClaimContext] = Field(
        default_factory=list,
        exclude_if=lambda values: not values,
    )
    replay_context: QueryReplayContext | None = None

    @model_validator(mode="after")
    def _validate_search_continuation(self) -> QueryNode:
        """Keep incomplete provider pages resumable and never infer completion."""

        if self.search_reach == "partial" and self.search_page_cursor is None:
            raise ValueError("partial_query_search_requires_continuation")
        if self.search_reach == "complete" and self.search_page_cursor is not None:
            raise ValueError("complete_query_search_cannot_have_continuation")
        if self.search_page_cursor is not None and self.status not in {"pending", "expanded"}:
            raise ValueError("query_search_continuation_requires_pending_status")
        if self.search_page_cursor is not None and self.provider is None:
            raise ValueError("query_search_continuation_requires_provider")
        if self.search_page_cursor is not None:
            if self.search_page_size is None:
                raise ValueError("query_search_continuation_requires_page_size")
            expected_query_hash = hashlib.sha256(self.query.encode("utf-8")).hexdigest()
            if self.search_page_cursor_query_sha256 != expected_query_hash:
                raise ValueError("query_search_continuation_query_binding_mismatch")
        elif self.search_page_cursor_query_sha256 is not None:
            raise ValueError("query_search_cursor_binding_without_continuation")
        elif self.search_page_size is not None:
            raise ValueError("query_search_page_size_without_continuation")
        return self


class QueryGraph(BaseModel):
    """Search query DAG generated from a ``ResearchBrief``."""

    model_config = ConfigDict(extra="forbid")

    brief: ResearchBrief
    nodes: list[QueryNode] = Field(default_factory=list)
    root_node_ids: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def node_by_id(self, node_id: str) -> QueryNode:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        raise KeyError(node_id)


class WebSearchHit(BaseModel):
    """One search engine result before page fetching."""

    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    title: str = ""
    snippet: str = ""
    provider: str
    query: str
    rank: int = Field(default=0, ge=0)
    source_type: str = "web"
    published_at: datetime | None = None
    score: float = 0.0
    underlying_study_id: str | None = None
    dataset_ids: list[str] = Field(default_factory=list)
    author_names: list[str] = Field(default_factory=list)
    institution_names: list[str] = Field(default_factory=list)
    replication_of_source_id: str | None = None


class FetchResult(BaseModel):
    """Extracted page payload plus retrieval metadata."""

    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    final_url: str
    title: str = ""
    text: str = ""
    content_type: str = "application/octet-stream"
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: Literal["ok", "cached", "blocked", "error"] = "ok"
    content_sha256: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    redirect_chain: list[str] = Field(default_factory=list)
    paywalled: bool = False
    error: str | None = None
    source_type: str = "web"
    artifact_id: str | None = None
    raw_artifact_ref: ArtifactRef | None = None
    byte_size: int | None = Field(default=None, ge=0)
    license: str = "public-web"
    fetch_profile: dict[str, Any] = Field(default_factory=dict)
    lineage_parent_artifact_id: str | None = None
    refresh_reason: str | None = None


class SourceRelationship(BaseModel):
    """Candidate relationship to another source, grounded in one exact local citation span."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    relation_id: str = Field(min_length=1)
    relation_type: Literal[
        "official_record_of",
        "author_statement_about",
        "quotes",
        "summarizes",
        "reposts",
        "preprint_version_of",
        "correction_of",
        "supersedes",
    ]
    target_source_id: str = Field(min_length=1)
    basis_snippet_id: str = Field(min_length=1)
    asserted_by: Literal["source_text_candidate", "human_candidate", "llm_candidate"]
    assertion_status: Literal["candidate_unverified"] = "candidate_unverified"


class SourceMetadata(BaseModel):
    """Normalized evidence source metadata for citation and ranking."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    url: HttpUrl
    title: str = ""
    domain: str
    source_type: str = "web"
    provider: str = ""
    search_query: str = ""
    search_rank: int = 0
    fetched_at: datetime | None = None
    published_at: datetime | None = None
    page_age_days: int | None = None
    fetch_status: str = "ok"
    content_type: str = "application/octet-stream"
    content_sha256: str | None = None
    artifact_id: str | None = None
    raw_artifact_ref: ArtifactRef | None = None
    byte_size: int | None = Field(default=None, ge=0)
    license: str = "public-web"
    fetch_profile: dict[str, Any] = Field(default_factory=dict)
    final_url: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    redirect_chain: list[str] = Field(default_factory=list)
    lineage_parent_artifact_id: str | None = None
    refresh_reason: str | None = None
    publication_tier: str | None = None
    underlying_study_id: str | None = None
    dataset_ids: list[str] = Field(default_factory=list)
    author_names: list[str] = Field(default_factory=list)
    institution_names: list[str] = Field(default_factory=list)
    citation_network_refs: list[str] = Field(default_factory=list)
    replication_of_source_id: str | None = None
    review_status: str | None = None
    quality_score: float = 0.0
    anti_seo_score: float = 0.0
    duplicate_of_source_id: str | None = None
    source_relationships: list[SourceRelationship] = Field(
        default_factory=list,
        exclude_if=lambda values: not values,
    )
    paywalled: bool = False
    error: str | None = None

    @model_validator(mode="after")
    def _derive_raw_artifact_id(self) -> SourceMetadata:
        """Bind the content-addressed raw artifact when the fetch supplied a digest."""
        if self.raw_artifact_ref is not None:
            selected_id = str(self.raw_artifact_ref.artifact_id)
            if self.artifact_id is not None and self.artifact_id != selected_id:
                raise ValueError("artifact_id must match raw_artifact_ref")
            self.artifact_id = selected_id
        if self.artifact_id is None and self.content_sha256:
            digest = self.content_sha256.strip().lower()
            if digest.startswith("sha256:"):
                digest = digest[7:]
            if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
                self.artifact_id = f"sha256:{digest}"
        return self


class SourceSnippet(BaseModel):
    """Citation-ready source span extracted from a fetched page."""

    model_config = ConfigDict(extra="forbid")

    snippet_id: str
    source_id: str
    url: HttpUrl
    query_node_id: str
    perspective: str
    text: str
    start_char: int = Field(default=0, ge=0)
    end_char: int = Field(default=0, ge=0)
    relevance_score: float = 0.0


_ProviderTraceCount = Annotated[int, Field(ge=0, strict=True)]
_ProviderTraceReason = Annotated[StrictStr, Field(min_length=1)]
_ProviderTraceErrorType = Literal[
    "http_status_error",
    "timeout_error",
    "connection_error",
    "request_error",
    "provider_contract_error",
    "provider_exception",
]
_PERSISTED_PROVIDER_ERROR_CATEGORIES = frozenset({"provider_error", "legacy_error_not_established"})
_LEGACY_PROVIDER_ERROR_CATEGORY = "legacy_error_not_established"


class ProviderAttemptTrace(BaseModel):
    """Observed outcome for one provider in one ordered query attempt."""

    model_config = ConfigDict(extra="forbid")

    attempt_index: _ProviderTraceCount
    provider: StrictStr = Field(min_length=1)
    outcome: Literal[
        "error",
        "returned_hits",
        "returned_no_hits",
        "all_candidates_filtered",
    ]
    reason: Literal[
        "provider_error",
        "provider_returned_hits",
        "provider_returned_no_hits",
        "all_candidates_filtered",
        "normalization_rejected_candidates",
        "not_established",
    ]
    raw_result_count: _ProviderTraceCount | None = None
    pre_filter_candidate_count: _ProviderTraceCount | None = None
    eligible_candidate_count: _ProviderTraceCount | None = None
    returned_hit_count: _ProviderTraceCount = 0
    normalization_rejection_counts: dict[_ProviderTraceReason, _ProviderTraceCount] = Field(
        default_factory=dict
    )
    constraint_rejection_counts: dict[_ProviderTraceReason, _ProviderTraceCount] = Field(
        default_factory=dict
    )
    error: Literal["provider_error"] | None = None
    error_type: _ProviderTraceErrorType | None = None

    @model_validator(mode="after")
    def _validate_observed_outcome(self) -> ProviderAttemptTrace:
        """Reject count and status combinations that the producer cannot emit."""
        normalization_total = sum(self.normalization_rejection_counts.values())
        constraint_total = sum(self.constraint_rejection_counts.values())

        if self.raw_result_count is not None:
            if normalization_total > self.raw_result_count:
                raise ValueError("normalization rejection counts exceed raw results")
            if self.pre_filter_candidate_count is not None and (
                self.raw_result_count != self.pre_filter_candidate_count + normalization_total
            ):
                raise ValueError("raw results must reconcile with normalized candidates")

        if self.pre_filter_candidate_count is None:
            if self.eligible_candidate_count is not None or constraint_total:
                raise ValueError("constraint counts require observed candidates")
        elif constraint_total > self.pre_filter_candidate_count:
            raise ValueError("constraint rejection counts exceed normalized candidates")

        if self.eligible_candidate_count is not None:
            if self.pre_filter_candidate_count is None:
                raise ValueError("eligible count requires a pre-filter candidate count")
            if self.pre_filter_candidate_count - self.eligible_candidate_count != constraint_total:
                raise ValueError("eligible candidates must reconcile with constraint rejections")

        upper_bound = (
            self.eligible_candidate_count
            if self.eligible_candidate_count is not None
            else self.pre_filter_candidate_count
        )
        if upper_bound is not None and self.returned_hit_count > upper_bound:
            raise ValueError("returned hits exceed observed eligible candidates")

        if self.outcome == "error":
            if (
                self.reason != "provider_error"
                or self.error != "provider_error"
                or self.error_type is None
            ):
                raise ValueError("error outcome requires a safe category and exception type")
            if (
                self.returned_hit_count
                or self.raw_result_count is not None
                or self.pre_filter_candidate_count is not None
                or self.eligible_candidate_count is not None
                or normalization_total
                or constraint_total
            ):
                raise ValueError("provider errors cannot assert response counts")
            return self

        if self.error is not None or self.error_type is not None:
            raise ValueError("non-error outcome cannot carry provider error diagnostics")
        if self.outcome == "returned_hits":
            if self.returned_hit_count == 0:
                raise ValueError("returned_hits outcome requires at least one hit")
            if self.reason == "provider_returned_hits":
                if (
                    self.pre_filter_candidate_count is None
                    or self.eligible_candidate_count is None
                    or self.eligible_candidate_count == 0
                ):
                    raise ValueError("observed hit outcome requires eligible-candidate counts")
            elif self.reason == "not_established":
                if (
                    self.raw_result_count is not None
                    or self.pre_filter_candidate_count is not None
                    or self.eligible_candidate_count is not None
                    or normalization_total
                    or constraint_total
                ):
                    raise ValueError("unknown hit outcome cannot carry established counts")
            else:
                raise ValueError("returned hits have an incompatible reason")
            return self

        if self.returned_hit_count != 0:
            raise ValueError("no-hit outcomes cannot report returned hits")
        if self.outcome == "all_candidates_filtered":
            if (
                self.reason != "all_candidates_filtered"
                or self.pre_filter_candidate_count is None
                or self.pre_filter_candidate_count == 0
                or self.eligible_candidate_count != 0
                or constraint_total == 0
            ):
                raise ValueError("filtered outcome requires observed candidate rejections")
            return self

        if self.reason == "normalization_rejected_candidates":
            if (
                (self.raw_result_count is not None and self.raw_result_count == 0)
                or self.pre_filter_candidate_count != 0
                or self.eligible_candidate_count != 0
                or normalization_total == 0
            ):
                raise ValueError("normalization outcome requires rejected raw candidates")
        elif self.reason == "provider_returned_no_hits":
            if (
                self.raw_result_count != 0
                or self.pre_filter_candidate_count != 0
                or self.eligible_candidate_count != 0
                or normalization_total
                or constraint_total
            ):
                raise ValueError("provider-empty outcome requires an observed empty response")
        elif self.reason == "all_candidates_filtered":
            raise ValueError("filtered reason requires all_candidates_filtered outcome")
        elif self.reason == "not_established":
            if (
                self.raw_result_count == 0
                or (self.pre_filter_candidate_count or 0) > 0
                or (self.eligible_candidate_count or 0) > 0
                or normalization_total
                or constraint_total
            ):
                raise ValueError("unknown no-hit outcome cannot contradict observed counts")
        else:
            raise ValueError("no-hit outcome has an incompatible reason")
        return self


class SearchQueryTrace(BaseModel):
    """Execution trace for one provider query."""

    model_config = ConfigDict(extra="forbid")

    query_node_id: str
    query: str
    perspective: str
    provider: str
    hit_count: _ProviderTraceCount = 0
    searched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    error: str | None = Field(default=None, min_length=1)
    provider_attempts: list[ProviderAttemptTrace] | None = None
    replay_context: QueryReplayContext | None = None
    page_index: int = Field(default=0, ge=0)
    page_protocol_version: Literal["scholar.provider_search_page.v1"] = (
        "scholar.provider_search_page.v1"
    )
    continuation_in: str | None = Field(
        default=None, min_length=1, max_length=MAX_PROVIDER_SEARCH_CURSOR_CHARS
    )
    continuation_out: str | None = Field(
        default=None, min_length=1, max_length=MAX_PROVIDER_SEARCH_CURSOR_CHARS
    )
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"

    @model_validator(mode="after")
    def _validate_page_continuation(self) -> SearchQueryTrace:
        """Keep unknown reach distinct from a known partial page with a cursor."""

        if self.continuation_out is not None and self.search_reach == "complete":
            raise ValueError("complete_query_page_cannot_have_continuation")
        if self.continuation_out is None and self.search_reach == "partial":
            raise ValueError("partial_query_page_requires_continuation")
        return self

    @model_validator(mode="after")
    def _validate_attempt_sequence(self) -> SearchQueryTrace:
        """Bind selected provider, hit count, and error to the observed attempts."""
        if self.provider_attempts is None:
            return self
        if not self.provider_attempts:
            raise ValueError("provider_attempts must contain at least one observed call")
        for expected_index, attempt in enumerate(self.provider_attempts):
            if attempt.attempt_index != expected_index:
                raise ValueError("provider attempt indexes must be ordered and contiguous")

        final_attempt = self.provider_attempts[-1]
        if self.provider != final_attempt.provider:
            raise ValueError("selected provider must match the final observed attempt")
        latest_error = next(
            (attempt.error for attempt in reversed(self.provider_attempts) if attempt.error),
            None,
        )
        if self.hit_count:
            if self.error is not None:
                raise ValueError("successful query trace cannot retain a provider error")
            if final_attempt.returned_hit_count != self.hit_count:
                raise ValueError("query hit count must match the selected provider attempt")
            if any(attempt.returned_hit_count for attempt in self.provider_attempts[:-1]):
                raise ValueError("provider failover stops after the first non-empty response")
        else:
            if any(attempt.returned_hit_count for attempt in self.provider_attempts):
                raise ValueError("no-hit query trace cannot contain returned hits")
            if self.error != latest_error:
                raise ValueError("query error must match the latest observed provider error")
        return self


class NoHitFrontierRecord(BaseModel):
    """Replayable no-hit, unavailable, or constraint-excluded provider page."""

    model_config = ConfigDict(extra="forbid")

    query_node_id: str
    query: str
    perspective: str
    provider: str
    reason: Literal[
        "provider_returned_no_hits",
        "provider_error_no_hits",
        "search_coverage_not_established",
        "all_candidates_filtered",
    ]
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"
    page_index: int = Field(default=0, ge=0)
    searched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    error: str | None = None


class ClaimSupportLink(BaseModel):
    """Link one claim to ranked evidence snippets and source URLs."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    claim_text: str
    snippet_ids: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    query_node_ids: list[str] = Field(default_factory=list, exclude_if=lambda values: not values)
    query_context_status: Literal["bound_from_snippets", "not_established"] | None = None
    source_relationship_ids: list[str] = Field(
        default_factory=list,
        exclude_if=lambda values: not values,
    )
    support_score: float = 0.0
    conflict_score: float = 0.0
    uncertainty_note: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_snippet_level_support(self) -> ClaimSupportLink:
        status = str(self.metadata.get("support_status", "")).strip().lower()
        if self.source_ids and not self.snippet_ids and status != "unsupported":
            raise ValueError(
                "ClaimSupportLink with source_ids must include snippet_ids or be marked unsupported"
            )
        if self.support_score > 0 and not self.snippet_ids and status != "unsupported":
            raise ValueError(
                "ClaimSupportLink with positive support_score must include snippet_ids"
            )
        return self


class FetchSafetyEvent(BaseModel):
    """Machine-readable safety event emitted by safe fetch/extract stages."""

    model_config = ConfigDict(extra="forbid")

    event_id: str
    url: str
    event_type: Literal[
        "blocked_private_network",
        "blocked_domain",
        "blocked_content_type",
        "max_bytes_exceeded",
        "prompt_injection_suspected",
        "malformed_url",
        "robots_or_policy_block",
    ]
    severity: Literal["info", "warning", "block"]
    message: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceQualitySignal(BaseModel):
    """Deterministic heuristic source-quality signal for one source."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    authority_score: float = Field(ge=0.0, le=1.0)
    freshness_score: float = Field(ge=0.0, le=1.0)
    primary_source_score: float = Field(ge=0.0, le=1.0)
    anti_seo_score: float = Field(ge=0.0, le=1.0)
    duplicate_score: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)


class SourceFetchPageCoverage(BaseModel):
    """Fetch-budget evidence for one provider query page."""

    model_config = ConfigDict(extra="forbid")

    query_node_id: str = Field(min_length=1)
    page_index: int = Field(ge=0)
    started_fetch_count: int = Field(
        default=0,
        ge=0,
        description="Fetch operations started for unique candidates from this query page.",
    )
    successful_fetch_count: int = Field(
        default=0,
        ge=0,
        description="Started fetch operations that returned ok or cached content.",
    )
    failed_fetch_count: int = Field(
        default=0,
        ge=0,
        description="Started fetch operations that returned blocked or error.",
    )
    remaining_unique_omission_count: int = Field(
        default=0,
        ge=0,
        description=(
            "Unique candidate URLs on this page that were left unstarted by this "
            "invocation's fetch budget or deadline."
        ),
    )
    duplicate_candidate_hit_count: int = Field(
        default=0,
        ge=0,
        description="Hit occurrences skipped because their URL was already considered.",
    )

    @model_validator(mode="after")
    def _validate_counts(self) -> SourceFetchPageCoverage:
        if self.successful_fetch_count + self.failed_fetch_count > self.started_fetch_count:
            raise ValueError("source fetch page outcomes cannot exceed started attempts")
        return self


class SourceFetchCoverageInvocation(BaseModel):
    """Per-invocation totals reconciled against retained query-page evidence.

    Counts describe this invocation only. Separate observations are retained on
    resume; these values are not silently unioned across invocation boundaries.
    """

    model_config = ConfigDict(extra="forbid")

    observation_index: int = Field(ge=1)
    started_fetch_count: int = Field(default=0, ge=0)
    successful_fetch_count: int = Field(default=0, ge=0)
    failed_fetch_count: int = Field(default=0, ge=0)
    remaining_unique_omission_count: int = Field(
        default=0,
        ge=0,
        description=(
            "Unique candidates left unstarted in this invocation only; prior invocation "
            "counts remain separately scoped and are not unioned."
        ),
    )
    duplicate_candidate_hit_count: int = Field(default=0, ge=0)
    query_pages: list[SourceFetchPageCoverage] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_page_totals(self) -> SourceFetchCoverageInvocation:
        if self.started_fetch_count != sum(page.started_fetch_count for page in self.query_pages):
            raise ValueError("source fetch invocation started count must match query pages")
        if self.successful_fetch_count != sum(
            page.successful_fetch_count for page in self.query_pages
        ):
            raise ValueError("source fetch invocation success count must match query pages")
        if self.failed_fetch_count != sum(page.failed_fetch_count for page in self.query_pages):
            raise ValueError("source fetch invocation failed count must match query pages")
        if self.remaining_unique_omission_count != sum(
            page.remaining_unique_omission_count for page in self.query_pages
        ):
            raise ValueError("source fetch invocation omission count must match query pages")
        if self.duplicate_candidate_hit_count != sum(
            page.duplicate_candidate_hit_count for page in self.query_pages
        ):
            raise ValueError("source fetch invocation duplicate count must match query pages")
        page_keys = [(page.query_node_id, page.page_index) for page in self.query_pages]
        if len(set(page_keys)) != len(page_keys):
            raise ValueError("source fetch invocation query pages must be unique")
        return self


def derive_source_fetch_coverage_notes(
    history_status: Literal["complete", "prior_invocations_unquantified"] | None,
    invocations: list[SourceFetchCoverageInvocation] | None,
) -> tuple[str, ...]:
    """Derive the limitations that follow from retained source-fetch observations."""
    observations = invocations or ()
    notes: list[str] = []
    if history_status == "prior_invocations_unquantified":
        notes.append(SOURCE_FETCH_HISTORY_UNQUANTIFIED_NOTE)
    if any(observation.remaining_unique_omission_count > 0 for observation in observations):
        notes.append(SOURCE_FETCH_OMISSION_NOTE)
    successful_fetch_count = sum(observation.successful_fetch_count for observation in observations)
    failed_fetch_count = sum(observation.failed_fetch_count for observation in observations)
    if failed_fetch_count:
        notes.append(SOURCE_FETCH_FAILURE_NOTE)
        if successful_fetch_count == 0:
            notes.append(SOURCE_FETCH_FAILURE_WITHOUT_RETRIEVAL_NOTE)
    return tuple(notes)


class WebEvidenceBundle(BaseModel):
    """Final deep-search artifact with query traces, source metadata, snippets, and claim links."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1", "1.2", "1.3"] = "1.0"
    bundle_id: str
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"
    brief: ResearchBrief
    query_graph: QueryGraph
    query_traces: list[SearchQueryTrace] = Field(default_factory=list)
    no_hit_frontier: list[NoHitFrontierRecord] = Field(default_factory=list)
    sources: list[SourceMetadata] = Field(default_factory=list)
    snippets: list[SourceSnippet] = Field(default_factory=list)
    claim_supports: list[ClaimSupportLink] = Field(default_factory=list)
    fetch_safety_events: list[FetchSafetyEvent] = Field(default_factory=list)
    source_quality_signals: list[SourceQualitySignal] = Field(default_factory=list)
    fetch_coverage_history_status: Literal["complete", "prior_invocations_unquantified"] | None = (
        Field(
            default=None,
            description=(
                "Whether all fetch-budget history is measured or earlier invocations predate "
                "the typed coverage fields."
            ),
            exclude_if=lambda value: value is None,
        )
    )
    fetch_coverage_invocations: list[SourceFetchCoverageInvocation] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    uncertainty_notes: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    partial: bool = False
    checkpoint_artifact_id: str | None = None

    @property
    def is_scoped_discovery(self) -> bool:
        """Retain the candidate boundary even for incomplete, unvalidated copies."""
        return (
            self.brief.scoped_query is not None
            or self.query_graph.brief.scoped_query is not None
            or self.bundle_id.startswith("webkb.scoped.")
            or any("scoped_discovery" in link.metadata for link in self.claim_supports)
        )

    @model_validator(mode="after")
    def _validate_evidence_links(self) -> WebEvidenceBundle:
        if self.schema_version in {"1.2", "1.3"}:
            if self.partial or any(
                node.status == "pending" or node.search_reach == "partial"
                for node in self.query_graph.nodes
            ):
                expected_search_reach = "partial"
            elif self.query_graph.nodes and all(
                node.status in {"searched", "expanded"} and node.search_reach == "complete"
                for node in self.query_graph.nodes
            ):
                expected_search_reach = "complete"
            else:
                expected_search_reach = "unknown"
            if self.search_reach == "complete" and expected_search_reach != "complete":
                raise ValueError("web evidence search reach does not reconcile with query graph")
        if self.schema_version == "1.3":
            if (
                self.fetch_coverage_history_status is None
                or self.fetch_coverage_invocations is None
            ):
                raise ValueError("schema 1.3 requires source fetch coverage history")
            if self.fetch_coverage_history_status == "complete" and [
                observation.observation_index for observation in self.fetch_coverage_invocations
            ] != list(range(1, len(self.fetch_coverage_invocations) + 1)):
                raise ValueError("complete fetch coverage history must retain each observation")
            query_node_ids = {node.node_id for node in self.query_graph.nodes}
            trace_by_key = {
                (trace.query_node_id, trace.page_index): trace for trace in self.query_traces
            }
            coverage_pages = [
                page
                for observation in self.fetch_coverage_invocations
                for page in observation.query_pages
            ]
            coverage_page_keys = [(page.query_node_id, page.page_index) for page in coverage_pages]
            if any(page.query_node_id not in query_node_ids for page in coverage_pages):
                raise ValueError("source fetch coverage page references an unknown query node")
            if len(set(coverage_page_keys)) != len(coverage_page_keys):
                raise ValueError("source fetch coverage cannot repeat a query page")
            if self.fetch_coverage_history_status == "complete" and set(coverage_page_keys) != set(
                trace_by_key
            ):
                raise ValueError("complete fetch coverage history must match query results")
            for observation in self.fetch_coverage_invocations:
                for page in observation.query_pages:
                    trace = trace_by_key.get((page.query_node_id, page.page_index))
                    if trace is None or (
                        page.started_fetch_count
                        + page.remaining_unique_omission_count
                        + page.duplicate_candidate_hit_count
                        != trace.hit_count
                    ):
                        raise ValueError("source fetch coverage must reconcile with query hits")
            if self.fetch_coverage_history_status == "complete":
                successful_fetch_count = sum(
                    observation.successful_fetch_count
                    for observation in self.fetch_coverage_invocations
                )
                failed_fetch_count = sum(
                    observation.failed_fetch_count
                    for observation in self.fetch_coverage_invocations
                )
                successful_source_count = sum(
                    source.fetch_status in {"ok", "cached"} for source in self.sources
                )
                failed_source_count = sum(
                    source.fetch_status in {"blocked", "error"} for source in self.sources
                )
                if (
                    successful_fetch_count < successful_source_count
                    or failed_fetch_count < failed_source_count
                ):
                    raise ValueError(
                        "source fetch coverage outcomes must include retained source statuses"
                    )
            coverage_notes = derive_source_fetch_coverage_notes(
                self.fetch_coverage_history_status,
                self.fetch_coverage_invocations,
            )
            if coverage_notes:
                if not self.partial or self.search_reach != "partial":
                    raise ValueError("incomplete source fetch coverage requires a partial bundle")
                missing_bundle_notes = [
                    note for note in coverage_notes if note not in self.uncertainty_notes
                ]
                if missing_bundle_notes:
                    raise ValueError(
                        "incomplete source fetch coverage requires bundle uncertainty notes"
                    )
                for support in self.claim_supports:
                    support_status = str(support.metadata.get("support_status", "")).strip().lower()
                    if (
                        support.metadata.get("source_coverage_status") != "partial"
                        or support_status not in {"contested", "limited", "unsupported"}
                        or any(
                            note not in (support.uncertainty_note or "") for note in coverage_notes
                        )
                    ):
                        raise ValueError(
                            "claim support cannot overstate incomplete source fetch coverage"
                        )
        elif (
            self.fetch_coverage_history_status is not None
            or self.fetch_coverage_invocations is not None
        ):
            raise ValueError("source fetch coverage requires WebEvidenceBundle schema 1.3")
        request = self.brief.scoped_query
        if self.query_graph.brief.scoped_query != request:
            raise ValueError("scoped search brief mismatch")
        if request is not None:
            if (
                self.brief.question != request.original_question
                or self.brief != self.query_graph.brief
            ):
                raise ValueError("scoped search question mismatch")
            if len(self.claim_supports) != 1:
                raise ValueError("scoped search requires one open claim gap")
            link = self.claim_supports[0]
            discovery = link.metadata.get("scoped_discovery")
            if (
                not self.bundle_id.startswith("webkb.scoped.")
                or link.claim_id != request.claim_id
                or link.source_ids
                or link.snippet_ids
                or link.support_score != 0
                or link.conflict_score != 0
                or link.metadata.get("support_status") != "unsupported"
                or not isinstance(discovery, dict)
                or discovery.get("authority_purpose") != "candidate_discovery"
                or discovery.get("rule_version") != request.rule_version
                or discovery.get("gap") != request.gap
            ):
                raise ValueError("scoped discovery cannot establish claim support")
        elif self.is_scoped_discovery:
            raise ValueError("missing scoped search request")
        if self.schema_version == "1.0" and any(
            trace.provider_attempts is not None for trace in self.query_traces
        ):
            raise ValueError("provider attempts require WebEvidenceBundle schema 1.1")
        attempted_query_ids = {
            trace.query_node_id
            for trace in self.query_traces
            if trace.provider_attempts is not None
        }
        if self.schema_version in {"1.1", "1.2", "1.3"}:
            if any(
                trace.error not in _PERSISTED_PROVIDER_ERROR_CATEGORIES | {None}
                for trace in self.query_traces
            ):
                raise ValueError("schema 1.1 query errors must use a safe category")
            if any(
                record.error not in _PERSISTED_PROVIDER_ERROR_CATEGORIES | {None}
                for record in self.no_hit_frontier
            ):
                raise ValueError("schema 1.1 frontier errors must use a safe category")
            for frontier_record in self.no_hit_frontier:
                if (
                    frontier_record.query_node_id in attempted_query_ids
                    and frontier_record.error not in {None, "provider_error"}
                ):
                    raise ValueError(
                        "provider-attempt no-hit errors must use the safe provider category"
                    )
        source_ids = {source.source_id for source in self.sources}
        snippet_ids = {snippet.snippet_id for snippet in self.snippets}
        snippet_by_id = {snippet.snippet_id: snippet for snippet in self.snippets}
        query_nodes = {node.node_id: node for node in self.query_graph.nodes}
        duplicate_sources = len(source_ids) != len(self.sources)
        duplicate_snippets = len(snippet_ids) != len(self.snippets)
        duplicate_query_nodes = len(query_nodes) != len(self.query_graph.nodes)
        if duplicate_sources:
            raise ValueError("WebEvidenceBundle source_id values must be unique")
        if duplicate_snippets:
            raise ValueError("WebEvidenceBundle snippet_id values must be unique")
        if duplicate_query_nodes:
            raise ValueError("WebEvidenceBundle query node IDs must be unique")
        relationships: dict[str, tuple[SourceMetadata, SourceRelationship]] = {}
        for source in self.sources:
            for relation in source.source_relationships:
                if relation.relation_id in relationships:
                    raise ValueError("WebEvidenceBundle source relationship IDs must be unique")
                if relation.target_source_id not in source_ids:
                    raise ValueError(
                        f"source relationship references missing target source: "
                        f"{relation.target_source_id}"
                    )
                if relation.target_source_id == source.source_id:
                    raise ValueError("source relationship cannot target its own source")
                basis = snippet_by_id.get(relation.basis_snippet_id)
                if basis is None:
                    raise ValueError(
                        f"source relationship references missing basis snippet: "
                        f"{relation.basis_snippet_id}"
                    )
                if basis.source_id != source.source_id:
                    raise ValueError("source relationship basis must belong to asserting source")
                relationships[relation.relation_id] = (source, relation)
        for snippet in self.snippets:
            if source_ids and snippet.source_id not in source_ids:
                raise ValueError(f"snippet references missing source_id: {snippet.source_id}")
            if snippet.end_char and snippet.end_char < snippet.start_char:
                raise ValueError(f"snippet has invalid span: {snippet.snippet_id}")
        for support in self.claim_supports:
            missing_snippets = [item for item in support.snippet_ids if item not in snippet_ids]
            if missing_snippets:
                raise ValueError(
                    f"claim support references missing snippet_id: {missing_snippets[0]}"
                )
            missing_sources = [
                item for item in support.source_ids if source_ids and item not in source_ids
            ]
            if missing_sources:
                raise ValueError(
                    f"claim support references missing source_id: {missing_sources[0]}"
                )
            if self.schema_version in {"1.2", "1.3"} and support.snippet_ids:
                expected_nodes = {snippet_by_id[item].query_node_id for item in support.snippet_ids}
                expected_sources = {snippet_by_id[item].source_id for item in support.snippet_ids}
                if set(support.source_ids) != expected_sources:
                    raise ValueError("schema 1.2 claim support sources must match its snippets")
                if support.query_context_status == "bound_from_snippets":
                    if set(support.query_node_ids) != expected_nodes:
                        raise ValueError(
                            "schema 1.2 claim support query nodes must match its snippets"
                        )
                    if any(item not in query_nodes for item in expected_nodes):
                        raise ValueError("schema 1.2 claim support references missing query node")
                    for node_id in expected_nodes:
                        node_claim_ids = {
                            context.claim_id for context in query_nodes[node_id].claim_contexts
                        }
                        if node_claim_ids and support.claim_id not in node_claim_ids:
                            raise ValueError("schema 1.2 query node claim context mismatch")
                elif support.query_context_status == "not_established":
                    if support.query_node_ids:
                        raise ValueError(
                            "unestablished query context cannot carry bound query node IDs"
                        )
                else:
                    raise ValueError("schema 1.2 claim support requires query context status")
            for relation_id in support.source_relationship_ids:
                relation = relationships.get(relation_id)
                if relation is None:
                    raise ValueError(
                        f"claim support references missing source relationship: {relation_id}"
                    )
                owner, source_relationship = relation
                if owner.source_id not in support.source_ids or (
                    source_relationship.basis_snippet_id not in support.snippet_ids
                    and source_relationship.target_source_id not in support.source_ids
                ):
                    raise ValueError("claim support source relationship is not support-bound")
            if self.schema_version in {"1.2", "1.3"}:
                expected_relationship_ids = {
                    relation.relation_id
                    for owner in self.sources
                    if owner.source_id in support.source_ids
                    for relation in owner.source_relationships
                    if relation.basis_snippet_id in support.snippet_ids
                    or relation.target_source_id in support.source_ids
                }
                if set(support.source_relationship_ids) != expected_relationship_ids:
                    raise ValueError(
                        "schema 1.2 claim support source relationships must match its citations"
                    )
        for signal in self.source_quality_signals:
            if source_ids and signal.source_id not in source_ids:
                raise ValueError(f"quality signal references missing source_id: {signal.source_id}")
        return self

    def _validated_schema_1_2_candidate(self) -> WebEvidenceBundle:
        """Project a new candidate bundle while preserving unknown legacy provenance."""
        source = self._validated_schema_1_1_candidate()
        payload = source.model_dump(mode="python")
        payload["schema_version"] = "1.2"
        for support in payload["claim_supports"]:
            if not support.get("snippet_ids"):
                support["source_relationship_ids"] = []
                continue
            snippets_by_id = {row["snippet_id"]: row for row in payload["snippets"]}
            support["source_ids"] = sorted(
                {snippets_by_id[item]["source_id"] for item in support["snippet_ids"]}
            )
            support_source_ids = set(support["source_ids"])
            support_snippet_ids = set(support["snippet_ids"])
            support["source_relationship_ids"] = sorted(
                relation["relation_id"]
                for source in payload["sources"]
                if source["source_id"] in support_source_ids
                for relation in source.get("source_relationships", [])
                if relation["basis_snippet_id"] in support_snippet_ids
                or relation["target_source_id"] in support_source_ids
            )
            node_ids = {snippets_by_id[item]["query_node_id"] for item in support["snippet_ids"]}
            query_nodes = {
                node["node_id"]: node for node in payload["query_graph"].get("nodes", [])
            }
            claim_contexts_bound = bool(node_ids) and all(
                node_id in query_nodes
                and any(
                    context.get("claim_id") == support.get("claim_id")
                    for context in query_nodes[node_id].get("claim_contexts", [])
                )
                for node_id in node_ids
            )
            if node_ids <= set(query_nodes) and claim_contexts_bound:
                support["query_node_ids"] = sorted(node_ids)
                support["query_context_status"] = "bound_from_snippets"
            else:
                support["query_node_ids"] = []
                support["query_context_status"] = "not_established"
        return WebEvidenceBundle.model_validate(payload)

    def _validated_schema_1_3_candidate(self) -> WebEvidenceBundle:
        """Project a new bundle while keeping older unmeasured history explicit."""
        source = self._validated_schema_1_1_candidate()
        coverage_history_status = (
            source.fetch_coverage_history_status or "prior_invocations_unquantified"
        )
        coverage_invocations = source.fetch_coverage_invocations
        if source.schema_version == "1.3":
            base_payload = source.model_dump(mode="python")
            base_payload.pop("fetch_coverage_history_status", None)
            base_payload.pop("fetch_coverage_invocations", None)
            base_payload["schema_version"] = "1.2"
            base = WebEvidenceBundle.model_validate(base_payload)._validated_schema_1_2_candidate()
        else:
            base = source._validated_schema_1_2_candidate()
        payload = base.model_dump(mode="python")
        payload["schema_version"] = "1.3"
        payload["fetch_coverage_history_status"] = coverage_history_status
        payload["fetch_coverage_invocations"] = (
            coverage_invocations if coverage_invocations is not None else []
        )
        coverage_notes = derive_source_fetch_coverage_notes(
            coverage_history_status,
            coverage_invocations,
        )
        if coverage_notes:
            payload["partial"] = True
            payload["search_reach"] = "partial"
            uncertainty_notes = list(payload.get("uncertainty_notes", []))
            uncertainty_notes.extend(
                note for note in coverage_notes if note not in uncertainty_notes
            )
            payload["uncertainty_notes"] = uncertainty_notes
            for support in payload["claim_supports"]:
                metadata = support.setdefault("metadata", {})
                if metadata.get("support_status") not in {
                    "contested",
                    "limited",
                    "unsupported",
                }:
                    metadata["support_status"] = (
                        "unsupported" if not support.get("snippet_ids") else "limited"
                    )
                metadata["source_coverage_status"] = "partial"
                note = support.get("uncertainty_note")
                support_notes = list(
                    dict.fromkeys(
                        [
                            *(item for item in (note or "").split("; ") if item),
                            *coverage_notes,
                        ]
                    )
                )
                support["uncertainty_note"] = "; ".join(support_notes) or None
        return WebEvidenceBundle.model_validate(payload)

    def _validated_schema_1_1_candidate(self) -> WebEvidenceBundle:
        """Validate a new 1.1 write, projecting only legacy 1.0 errors.

        Historical 1.0 traces do not establish structured provider attempts. Their
        old free-text errors are therefore replaced in the new projection by an
        explicit unknown category; the original artifact is never rewritten.
        """
        source = WebEvidenceBundle.model_validate(self.model_dump(mode="python"))
        payload = source.model_dump(mode="python")
        if source.schema_version == "1.0":
            for trace in payload["query_traces"]:
                if trace["error"] is not None:
                    trace["error"] = _LEGACY_PROVIDER_ERROR_CATEGORY
            for frontier_record in payload["no_hit_frontier"]:
                if frontier_record["error"] is not None:
                    frontier_record["error"] = _LEGACY_PROVIDER_ERROR_CATEGORY
            payload["schema_version"] = "1.1"
        return WebEvidenceBundle.model_validate(payload)


class ResearchProgressEvent(BaseModel):
    """One resumable research progress event."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    phase: str
    message: str
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    checkpoint_artifact_id: str | None = None


class ResearchJobCheckpoint(BaseModel):
    """Persisted resumable state for background deep-search jobs."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: Literal["pending", "running", "completed", "failed"]
    retryable_read: Literal["scoped_corpus"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    brief: ResearchBrief
    query_graph: QueryGraph
    constraints: SearchConstraints | None = None
    budgets: SearchBudgetControls | None = None
    requirement_specs: list[dict[str, Any]] = Field(default_factory=list)
    bundle: WebEvidenceBundle
    progress_events: list[ResearchProgressEvent] = Field(default_factory=list)
    error: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ResearchJobStatus(BaseModel):
    """Current status of an in-memory or resumed deep-search job."""

    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: Literal["pending", "running", "completed", "failed", "escalated"]
    checkpoint_artifact_id: str | None = None
    scholar_academic_evidence_artifact_id: str | None = None
    latest_event: ResearchProgressEvent | None = None
    result_bundle: WebEvidenceBundle | None = None
    error: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


__all__ = [
    "ClaimSupportLink",
    "FetchResult",
    "FetchSafetyEvent",
    "NoHitFrontierRecord",
    "ProviderAttemptTrace",
    "QueryGraph",
    "QueryNode",
    "ResearchBrief",
    "ResearchJobCheckpoint",
    "ResearchJobStatus",
    "ResearchProgressEvent",
    "SearchBudgetControls",
    "SearchConstraints",
    "SearchQueryTrace",
    "SourceFetchCoverageInvocation",
    "SourceFetchPageCoverage",
    "SourceMetadata",
    "SourceQualitySignal",
    "SourceSnippet",
    "WebEvidenceBundle",
    "WebSearchHit",
]
