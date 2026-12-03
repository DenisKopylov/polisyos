"""Run bounded candidate search across the configured native source routes."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Literal, Self
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.scholar.search import (
    CheckNewsHit,
    CheckNewsSearchProvider,
    OpenAlexWorksProvider,
    ProviderAttemptTrace,
    ProviderFailoverPolicy,
    PublicIndexSearchProvider,
    SearchConstraints,
    WikipediaOpenSearchProvider,
    build_research_brief,
    plan_query_graph,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from polisyos.core.artifacts import CoreJSONArtifactStore
    from polisyos.core.contracts import CapabilityDiscoveryResponse
    from polisyos.core.security import AccessScope
    from polisyos.scholar.search import WebSearchProvider


_RULE_VERSION = "policyos.runtime.open_source_search.v1"
_Role = Literal[
    "empirical_literature",
    "background_reference",
    "dataset_discovery",
    "legal_text_candidate",
    "media_report_candidate",
    "public_discussion_candidate",
    "user_supplied_reference",
]
_ROLE: dict[str, _Role] = {
    "academic": "empirical_literature",
    "web": "background_reference",
    "catalog": "dataset_discovery",
    "legal": "legal_text_candidate",
    "media": "media_report_candidate",
    "social": "public_discussion_candidate",
    "user_source": "user_supplied_reference",
}
_WIKIPEDIA_ENDPOINT = {
    "en": "https://en.wikipedia.org/w/api.php",
    "uk": "https://uk.wikipedia.org/w/api.php",
    "fr": "https://fr.wikipedia.org/w/api.php",
    "es": "https://es.wikipedia.org/w/api.php",
    "de": "https://de.wikipedia.org/w/api.php",
}

_Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
_Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
_Locale = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]
_Token = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")]
_Country = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
_SearchFamily = Literal["academic", "web", "catalog", "legal", "media", "social"]
PublicSearchFamily = Literal["academic", "web", "catalog", "media", "social"]
DEFAULT_PUBLIC_SEARCH_FAMILIES: tuple[PublicSearchFamily, ...] = (
    "academic",
    "web",
    "catalog",
    "media",
    "social",
)
_Family = Literal["academic", "web", "catalog", "legal", "media", "social", "user_source"]
_Formulation = Literal["primary", "synonym", "translation", "counterevidence"]
_State = Literal["hits", "bounded_no_hit", "incomplete", "forbidden", "unavailable"]


class _SearchModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _SearchWindow(_SearchModel):
    jurisdiction: _Country | None = None
    date_start: date | None = None
    date_end: date | None = None

    @model_validator(mode="after")
    def _chronological(self) -> Self:
        if self.date_start and self.date_end and self.date_end < self.date_start:
            raise ValueError("source_search_date_window_inverted")
        return self


class OpenSourceSearchVariant(_SearchModel):
    """One selected search projection with a declared relationship to the question."""

    query: _Query
    locale: _Locale
    formulation: _Formulation = "primary"
    families: tuple[_SearchFamily, ...] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def _unique_families(self) -> Self:
        if len(set(self.families)) != len(self.families):
            raise ValueError("source_search_repeated_family")
        return self


class OpenSourceSearchRequest(_SearchWindow):
    """Local research question and separately selected source-search variants."""

    question: _Question
    variants: tuple[OpenSourceSearchVariant, ...] = Field(default=(), max_length=8)
    locale: _Locale = "en"
    families: tuple[_SearchFamily, ...] = Field(
        default=("academic", "web", "catalog", "legal", "media", "social"),
        min_length=1,
        max_length=6,
    )
    missing_variables: tuple[_Token, ...] = Field(default=(), max_length=12)
    added_source_ids: tuple[_Token, ...] = Field(default=(), max_length=8)
    max_results: int = Field(default=5, ge=1, le=12)

    @model_validator(mode="after")
    def _bounded_route_count(self) -> Self:
        keys = [(v.query, v.locale, v.formulation, f) for v in self.variants for f in v.families]
        if len(keys) > 16 or len(keys) != len(set(keys)):
            raise ValueError("source_search_duplicate_or_excessive_attempts")
        if len(self.added_source_ids) != len(set(self.added_source_ids)):
            raise ValueError("source_search_repeated_user_sources")
        if len(self.families) != len(set(self.families)):
            raise ValueError("source_search_repeated_family")
        return self


class PublicSearchGrant(_SearchWindow):
    """Trusted deployment approval for one exact public query and fixed provider."""

    family: PublicSearchFamily
    query: _Query
    locale: _Locale
    formulation: _Formulation = "primary"
    media_provider: Literal["checknews"] | None = None

    @model_validator(mode="after")
    def _provider_matches_family(self) -> Self:
        if self.media_provider is not None and self.family != "media":
            raise ValueError("public_search_provider_requires_media_family")
        return self


class OpenSourceCandidate(_SearchModel):
    """Traceable candidate locator and provider-assigned evidence type."""

    source_id: str = Field(min_length=1, max_length=512)
    title: str = Field(min_length=1, max_length=500)
    url: HttpUrl | None = None
    edition_id: str | None = None
    citation: str | None = None
    observed_date: date | None = None
    source_ref: ArtifactRef | None = None
    reason: str = Field(min_length=1)


class OpenSourceAttempt(_SearchWindow):
    """Observation from a specific route, or an explicit unexecuted state."""

    family: _Family
    role: _Role
    route: str
    query_index: int | None
    locale: _Locale | None
    formulation: _Formulation | None
    released_query: str | None = None
    observed_at: AwareDatetime
    search_limit: int = Field(ge=1)
    state: _State
    reason: str
    returned_count: int | None = Field(default=None, ge=0)
    candidates: tuple[OpenSourceCandidate, ...] = ()
    provider_attempts: tuple[ProviderAttemptTrace, ...] = ()

    @model_validator(mode="after")
    def _counts_match_the_observation(self) -> Self:
        if self.state == "bounded_no_hit" and (self.returned_count != 0 or self.candidates):
            raise ValueError("source_search_bounded_no_hit_requires_an_observed_empty_result")
        if self.state == "hits" and not self.candidates:
            raise ValueError("source_search_hits_require_candidates")
        if self.state in {"forbidden", "unavailable"} and (
            self.returned_count is not None or self.candidates
        ):
            raise ValueError("source_search_unexecuted_attempt_cannot_report_results")
        if self.returned_count is not None and self.returned_count < len(self.candidates):
            raise ValueError("source_search_candidate_count_exceeds_observed_population")
        return self


class OpenSourceSearchReport(_SearchModel):
    """Tenant-scoped, candidate-only search coverage and provenance record."""

    schema_version: Literal["policyos.runtime.open_source_search.v1"] = _RULE_VERSION
    report_id: str
    tenant_id: str
    cell_id: str | None
    observed_at: AwareDatetime
    authority_purpose: Literal["candidate_discovery"] = "candidate_discovery"
    coverage: Literal["bounded", "partial", "unobserved"]
    missing_variable_count: int
    attempts: tuple[OpenSourceAttempt, ...]


class OpenSourceSearchResponse(_SearchModel):
    """The exact persisted report returned to the authenticated search caller."""

    artifact_ref: ArtifactRef
    report: OpenSourceSearchReport


def _planned_variants(request: OpenSourceSearchRequest) -> tuple[OpenSourceSearchVariant, ...]:
    if request.variants:
        return request.variants

    question = " ".join(request.question.split())[:240]
    facet = " ".join(request.missing_variables).replace("_", " ")
    focused_question = " ".join(part for part in (question, facet) if part)
    brief = build_research_brief(question=focused_question, locale=request.locale)
    graph = plan_query_graph(brief, max_depth=1, per_perspective_queries=1)
    # Keep the original formulation available for exact grants and local text lookup.
    variants = [
        OpenSourceSearchVariant(
            query=question, locale=request.locale, formulation="primary", families=request.families
        )
    ]
    query_families = tuple(family for family in request.families if family != "legal")
    if query_families:
        focused_query = graph.nodes[0].query[:240].strip()
        counterevidence_suffix = (
            "відсутність ефекту"
            if request.locale.split("-")[0] == "uk"
            else "null or adverse effects"
        )
        counterevidence_prefix = focused_question[: 239 - len(counterevidence_suffix)].strip()
        if focused_query != question:
            variants.append(
                OpenSourceSearchVariant(
                    query=focused_query,
                    locale=request.locale,
                    formulation="synonym",
                    families=query_families,
                )
            )
        variants.append(
            OpenSourceSearchVariant(
                query=f"{counterevidence_prefix} {counterevidence_suffix}",
                locale=request.locale,
                formulation="counterevidence",
                families=query_families,
            )
        )
    return tuple(variants)


class OpenSourceSearchService:
    """Compose native source search without granting capture or evidence authority."""

    def __init__(
        self,
        *,
        store: CoreJSONArtifactStore,
        scope: AccessScope,
        public_grants: tuple[PublicSearchGrant, ...] = (),
        lex_graph_path: Path | None = None,
        catalog_lookup: Callable[[str, str | None, int], CapabilityDiscoveryResponse] | None = None,
        source_lookup: Callable[[str], OpenSourceCandidate | None] | None = None,
        enabled_external_families: tuple[PublicSearchFamily, ...] = DEFAULT_PUBLIC_SEARCH_FAMILIES,
    ) -> None:
        self._store = store
        self._scope = scope
        self._public_grants = public_grants
        self._lex_graph_path = lex_graph_path
        self._catalog_lookup = catalog_lookup
        self._source_lookup = source_lookup
        self._enabled_external_families = enabled_external_families

    async def search(self, request: OpenSourceSearchRequest) -> OpenSourceSearchResponse:
        """Search exact eligible routes and persist their separate coverage outcomes."""
        semaphore = asyncio.Semaphore(3)

        async def search_route(
            query_index: int, variant: OpenSourceSearchVariant, family: _SearchFamily
        ) -> OpenSourceAttempt:
            async with semaphore:
                return await self._attempt(request, query_index, variant, family)

        attempts = await asyncio.gather(
            *(
                search_route(index, variant, family)
                for index, variant in enumerate(_planned_variants(request))
                for family in variant.families
            )
        )
        attempts.extend(
            self._user_source(request, source_id) for source_id in request.added_source_ids
        )
        coverage: Literal["bounded", "partial", "unobserved"] = "unobserved"
        good_states = {"hits", "bounded_no_hit"}
        if all(attempt.state in good_states for attempt in attempts):
            coverage = "bounded"
        elif any(
            attempt.state in good_states or attempt.returned_count is not None
            for attempt in attempts
        ):
            coverage = "partial"
        report = OpenSourceSearchReport(
            report_id=uuid4().hex,
            tenant_id=self._scope.tenant_id,
            cell_id=self._scope.cell_id,
            observed_at=datetime.now(UTC),
            coverage=coverage,
            missing_variable_count=len(request.missing_variables),
            attempts=tuple(attempts),
        )
        ref = self._store.put_json(
            report.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="runtime.open_source_search",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.runtime.open_source_search", version="1.0.0"),
                producer=ProducerInfo(component=__name__, version="1.0.0"),
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=self._scope.tenant_id, cell_id=self._scope.cell_id
                ),
            ),
            return_selected_profile=True,
        )
        return OpenSourceSearchResponse(artifact_ref=ref, report=report)

    async def _attempt(
        self,
        request: OpenSourceSearchRequest,
        query_index: int,
        variant: OpenSourceSearchVariant,
        family: _SearchFamily,
    ) -> OpenSourceAttempt:
        endpoint = _WIKIPEDIA_ENDPOINT.get(variant.locale.split("-")[0])
        route = {
            "academic": "scholar.openalex",
            "web": "scholar.wikipedia",
            "catalog": "data_forge.fabric_catalog",
            "legal": "lex.text_search",
            "media": "scholar.gdelt_doc_artlist",
            "social": "scholar.hacker_news_public_story_index",
        }[family]

        def observation(
            state: _State,
            reason: str,
            *,
            count: int | None = None,
            candidates: tuple[OpenSourceCandidate, ...] = (),
            provider_attempts: tuple[ProviderAttemptTrace, ...] = (),
            released_query: str | None = None,
        ) -> OpenSourceAttempt:
            return OpenSourceAttempt(
                family=family,
                role=_ROLE[family],
                route=route,
                query_index=query_index,
                locale=variant.locale,
                formulation=variant.formulation,
                date_start=request.date_start,
                date_end=request.date_end,
                jurisdiction=request.jurisdiction,
                state=state,
                reason=reason,
                returned_count=count,
                candidates=candidates,
                search_limit=request.max_results,
                provider_attempts=provider_attempts,
                released_query=released_query,
                observed_at=datetime.now(UTC),
            )

        if family == "legal":
            if self._lex_graph_path is None or not self._lex_graph_path.is_file():
                return observation("unavailable", "lex_graph_unavailable")
            if (
                request.jurisdiction != "UA"
                or request.date_end is None
                or variant.locale.split("-")[0] != "uk"
            ):
                return observation("incomplete", "lex_route_requires_ua_uk_and_as_of")
            if any(marker in variant.query for marker in ("%", "_", "://")):
                return observation("forbidden", "lex_query_contains_unscoped_selector")
            try:
                candidates = await asyncio.to_thread(self._search_lex, request, variant.query)
            except (OSError, RuntimeError, ValueError):
                return observation("unavailable", "lex_search_failed")
            return observation(
                "hits" if candidates else "bounded_no_hit",
                "lex_effective_at_window_end" if candidates else "no_match_in_configured_lex_index",
                count=len(candidates),
                candidates=candidates,
            )

        if family not in self._enabled_external_families:
            return observation("unavailable", "search_family_disabled")
        if any(url_marker in variant.query for url_marker in ("://", "\\", "@")):
            return observation("forbidden", "query_is_not_a_public_search_projection")
        grant = PublicSearchGrant(
            family=family,
            query=variant.query,
            locale=variant.locale,
            formulation=variant.formulation,
            jurisdiction=request.jurisdiction,
            date_start=request.date_start,
            date_end=request.date_end,
        )
        possible_grants = (
            (grant, grant.model_copy(update={"media_provider": "checknews"}))
            if family == "media"
            else (grant,)
        )
        admitted = tuple(item for item in possible_grants if item in self._public_grants)
        if not admitted:
            return observation("forbidden", "exact_public_query_grant_missing")
        if len(admitted) != 1:
            return observation("forbidden", "public_query_recipient_ambiguous")
        grant = admitted[0]
        if grant.media_provider == "checknews":
            route = "scholar.checknews_original_headlines"

        if family == "catalog":
            if self._catalog_lookup is None:
                return observation("unavailable", "catalog_owner_unbound")
            try:
                outcome = await asyncio.to_thread(
                    self._catalog_lookup, grant.query, grant.jurisdiction, request.max_results
                )
            except (OSError, RuntimeError, ValueError):
                return observation("unavailable", "native_catalog_lookup_failed")
            candidates = tuple(
                OpenSourceCandidate(
                    source_id=row.capability_ref,
                    title=row.label[:500],
                    edition_id=row.content_digest,
                    reason="native_dataset_catalog_match",
                )
                for row in outcome.results
            )
            return observation(
                "incomplete",
                "native_catalog_temporal_or_index_coverage_not_established",
                count=len(candidates),
                candidates=candidates,
                released_query=grant.query,
            )

        provider: WebSearchProvider
        if family == "academic":
            provider = OpenAlexWorksProvider(strict_recipient=True)
        elif grant.media_provider == "checknews":
            if len(grant.locale.split("-")[0]) != 2:
                return observation("incomplete", "public_index_query_language_not_configured")
            provider = CheckNewsSearchProvider()
        elif family in {"media", "social"}:
            if grant.locale.split("-")[0] != "en":
                return observation("incomplete", "public_index_query_language_not_configured")
            if family == "media" and (grant.date_start is not None or grant.date_end is not None):
                today = datetime.now(UTC).date()
                if (
                    grant.date_start is None
                    or grant.date_end is None
                    or grant.date_start < today - timedelta(days=89)
                    or grant.date_end > today
                ):
                    return observation("incomplete", "gdelt_index_date_window_not_supported")
            provider = PublicIndexSearchProvider(family)
        else:
            if endpoint is None:
                return observation("incomplete", "web_locale_not_configured")
            provider = WikipediaOpenSearchProvider(endpoint=endpoint, strict_recipient=True)
        policy = ProviderFailoverPolicy([provider])
        _, hits, _, attempts = await policy.search_with_attempts(
            grant.query,
            constraints=SearchConstraints(
                locale=grant.locale,
                publication_date_start=grant.date_start if family != "web" else None,
                publication_date_end=grant.date_end if family != "web" else None,
            ),
            max_results=request.max_results,
            timeout_s=12.0 if family == "media" else 5.0,
        )
        last = attempts[-1]
        if last.outcome == "error":
            return observation(
                "unavailable",
                "search_provider_failed",
                provider_attempts=tuple(attempts),
                released_query=grant.query,
            )
        candidates = tuple(
            OpenSourceCandidate(
                source_id=str(hit.url),
                url=hit.url,
                title=(hit.title or str(hit.url))[:500],
                observed_date=hit.published_at.date() if hit.published_at else None,
                citation=(
                    f"{hit.publisher} · {hit.index_story_url}"
                    if isinstance(hit, CheckNewsHit)
                    else None
                ),
                reason=(
                    "checknews_publisher_headline_and_locator"
                    if isinstance(hit, CheckNewsHit)
                    else "provider_keyword_match"
                ),
            )
            for hit in hits
        )
        state: _State
        if family == "web" and (grant.date_start is not None or grant.date_end is not None):
            state, reason = "incomplete", "web_search_did_not_apply_requested_temporal_window"
        elif (
            family == "media"
            and grant.media_provider is None
            and (grant.date_start is not None or grant.date_end is not None)
        ):
            state, reason = "incomplete", "gdelt_index_time_differs_from_publication_time"
        elif grant.jurisdiction is not None:
            state, reason = "incomplete", "provider_did_not_apply_geographic_scope"
        elif candidates:
            state, reason = "hits", "provider_candidates_returned"
        elif last.outcome == "returned_no_hits" and last.raw_result_count == 0:
            state, reason = "bounded_no_hit", "provider_returned_empty_page_in_selected_scope"
        else:
            state, reason = "incomplete", "provider_empty_population_not_established"
        return observation(
            state,
            reason,
            count=len(candidates),
            candidates=candidates,
            provider_attempts=tuple(attempts),
            released_query=grant.query,
        )

    def _search_lex(
        self, request: OpenSourceSearchRequest, query: str
    ) -> tuple[OpenSourceCandidate, ...]:
        from duckdb import Error as DuckDBError

        from polisyos.lex import LegalKnowledgeGraph

        path = self._lex_graph_path
        if path is None or request.date_end is None:
            raise ValueError("lex_path_or_temporal_selector_missing")
        try:
            graph = LegalKnowledgeGraph(db_path=path, index_dir=path.parent)
            try:
                results = graph.text_search(
                    query,
                    top_k=request.max_results,
                    as_of=request.date_end.isoformat(),
                    jurisdiction=request.jurisdiction,
                    trust_tier="search_candidate",
                    include_candidates=True,
                )
            finally:
                graph.close()
        except DuckDBError:
            raise RuntimeError("lex_candidate_lookup_failed") from None
        return tuple(
            OpenSourceCandidate(
                source_id=f"lex:{row.doc_id}:{row.fact_id}",
                title=(row.doc_name or row.provision_citation or row.fact_id)[:500],
                edition_id=row.version_id or None,
                citation=row.provision_citation or None,
                reason="local_lex_fact_candidate_at_requested_date",
            )
            for row in results
        )

    def _user_source(self, request: OpenSourceSearchRequest, source_id: str) -> OpenSourceAttempt:
        try:
            candidate = self._source_lookup(source_id) if self._source_lookup else None
        except (OSError, RuntimeError, ValueError):
            candidate = None
        if candidate and (candidate.source_id != source_id or candidate.source_ref is None):
            candidate = None
        return OpenSourceAttempt(
            family="user_source",
            role="user_supplied_reference",
            route="fabric.document_library",
            query_index=None,
            locale=None,
            formulation=None,
            observed_at=datetime.now(UTC),
            jurisdiction=request.jurisdiction,
            date_start=request.date_start,
            date_end=request.date_end,
            search_limit=1,
            state="hits" if candidate else "unavailable",
            reason="native_source_lookup_match" if candidate else "exact_user_source_unavailable",
            returned_count=1 if candidate else None,
            candidates=(candidate,) if candidate else (),
        )
