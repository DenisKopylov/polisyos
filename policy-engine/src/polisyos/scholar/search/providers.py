"""Search provider interfaces, concrete web providers, and failover routing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from time import monotonic
from typing import TYPE_CHECKING, Literal, Protocol

import httpx

from polisyos.common.async_tools import run_blocking_async
from polisyos.fabric.connectors import RateLimiter, RetryPolicy
from polisyos.scholar.search.limits import MAX_PROVIDER_SEARCH_CURSOR_CHARS
from polisyos.scholar.search.models import (
    ProviderAttemptTrace,
    SearchConstraints,
    WebSearchHit,
    _ProviderTraceErrorType,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from polisyos.ir.analytics.literature import OpenAlexWorkText


class WebSearchProvider(Protocol):
    """Async interface for one search backend."""

    name: str

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        """Run one provider query and return normalized search hits."""


@dataclass(frozen=True)
class _ProviderSearchOutcome:
    """Concrete adapter observations kept separate from the public list ABI."""

    hits: tuple[WebSearchHit, ...]
    raw_result_count: int | None
    pre_filter_candidate_count: int | None
    eligible_candidate_count: int | None
    normalization_rejection_counts: tuple[tuple[str, int], ...]
    constraint_rejection_counts: tuple[tuple[str, int], ...]
    diagnostics_available: bool = True
    next_cursor: str | None = None
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"


@dataclass(frozen=True)
class ProviderSearchPage:
    """One provider page and the explicit reach or continuation it establishes."""

    hits: tuple[WebSearchHit, ...]
    next_cursor: str | None = None
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"

    def __post_init__(self) -> None:
        if self.search_reach not in {"complete", "partial", "unknown"}:
            raise ValueError("provider_search_reach_invalid")
        if self.next_cursor is not None and (
            not isinstance(self.next_cursor, str)
            or not self.next_cursor
            or len(self.next_cursor) > MAX_PROVIDER_SEARCH_CURSOR_CHARS
        ):
            raise ValueError("provider_search_cursor_invalid")
        if self.next_cursor is not None and self.search_reach == "complete":
            raise ValueError("complete_provider_page_cannot_have_continuation")
        if self.search_reach == "partial" and self.next_cursor is None:
            raise ValueError("partial_provider_page_requires_continuation")


@dataclass(frozen=True)
class ProviderPageResult:
    """Selected provider page, ordered attempts, and continuation outcome."""

    provider: str
    hits: list[WebSearchHit]
    error: str | None
    attempts: list[ProviderAttemptTrace]
    next_cursor: str | None = None
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"


class OpenAlexRateLimiter:
    """OpenAlex-specific wrapper around the shared connector rate limiter."""

    def __init__(self, *, rate_limit_rps: float = 9.0) -> None:
        self._limiter = RateLimiter(
            rate_limit_rps=rate_limit_rps,
            limiter_id="scholar.openalex",
        )

    async def acquire(self) -> None:
        await self._limiter.acquire()


def _provider_error_type(exc: Exception) -> _ProviderTraceErrorType:
    """Return a fixed, value-free category for one provider exception."""
    if isinstance(exc, httpx.HTTPStatusError):
        return "http_status_error"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout_error"
    if isinstance(exc, httpx.ConnectError):
        return "connection_error"
    if isinstance(exc, httpx.RequestError):
        return "request_error"
    if isinstance(exc, (TypeError, ValueError)):
        return "provider_contract_error"
    return "provider_exception"


class ProviderFailoverPolicy:
    """Try providers in priority order and retain each observed attempt."""

    def __init__(self, providers: Sequence[WebSearchProvider]) -> None:
        if not providers:
            raise ValueError("at least one WebSearchProvider is required")
        self._providers = list(providers)

    @property
    def provider_names(self) -> list[str]:
        return [provider.name for provider in self._providers]

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float = 10.0,
    ) -> tuple[str, list[WebSearchHit], str | None]:
        """Keep the legacy ``(provider_name, hits, error)`` result shape."""
        provider_name, hits, error, _attempts = await self.search_with_attempts(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )
        return provider_name, hits, error

    async def search_with_attempts(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float = 10.0,
        deadline: float | None = None,
    ) -> tuple[str, list[WebSearchHit], str | None, list[ProviderAttemptTrace]]:
        """Keep the four-field legacy result while delegating to page search."""

        result = await self.search_page_with_attempts(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
            deadline=deadline,
        )
        return result.provider, result.hits, result.error, result.attempts

    async def search_page_with_attempts(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float = 10.0,
        deadline: float | None = None,
        cursor: str | None = None,
        provider_name: str | None = None,
    ) -> ProviderPageResult:
        """Read one page, preserving provider scope and any resumable cursor.

        Legacy providers still serve an initial page. They cannot resume a
        continuation unless they implement ``search_page``. A cursor is bound to
        its provider, so a failed continuation does not switch data sources.
        """
        constraints.require_web_search()
        last_error: str | None = None
        attempts: list[ProviderAttemptTrace] = []
        all_empty_pages_complete = True
        providers = (
            [provider for provider in self._providers if provider.name == provider_name]
            if provider_name is not None
            else list(self._providers)
        )
        if provider_name is not None and not providers:
            attempt = ProviderAttemptTrace(
                attempt_index=0,
                provider=provider_name,
                outcome="error",
                reason="provider_error",
                error="provider_error",
                error_type="provider_contract_error",
            )
            return ProviderPageResult(
                provider=provider_name,
                hits=[],
                error=f"{provider_name}: selected provider is unavailable",
                attempts=[attempt],
                next_cursor=cursor,
                search_reach="partial" if cursor is not None else "unknown",
            )

        for provider in providers:
            attempt_timeout_s = timeout_s
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    selected = attempts[-1].provider if attempts else self._providers[0].name
                    return ProviderPageResult(
                        provider=selected,
                        hits=[],
                        error="stopped:max_wall_time_s",
                        attempts=attempts,
                    )
                attempt_timeout_s = min(timeout_s, remaining)
            try:
                page_search = getattr(provider, "search_page", None)
                page_diagnostic_search = getattr(provider, "search_page_with_diagnostics", None)
                diagnostic_search = getattr(provider, "search_with_diagnostics", None)
                next_cursor: str | None = None
                search_reach: Literal["complete", "partial", "unknown"] = "unknown"
                if callable(page_diagnostic_search):
                    async with asyncio.timeout(attempt_timeout_s):
                        observed = await page_diagnostic_search(
                            query,
                            constraints=constraints,
                            max_results=max_results,
                            timeout_s=attempt_timeout_s,
                            cursor=cursor,
                        )
                    if not isinstance(observed, _ProviderSearchOutcome):
                        raise TypeError("provider page diagnostics have an invalid shape")
                    hits = list(observed.hits)
                    next_cursor = observed.next_cursor
                    search_reach = observed.search_reach
                    if not observed.diagnostics_available:
                        outcome = "returned_hits" if hits else "returned_no_hits"
                        reason = "not_established"
                        raw_result_count = None
                        candidate_count = None
                        eligible_count = None
                        normalization_rejections = {}
                        constraint_rejections = {}
                    else:
                        raw_result_count = observed.raw_result_count
                        candidate_count = observed.pre_filter_candidate_count
                        eligible_count = observed.eligible_candidate_count
                        normalization_rejections = dict(observed.normalization_rejection_counts)
                        constraint_rejections = dict(observed.constraint_rejection_counts)
                        if hits:
                            outcome = "returned_hits"
                            reason = "provider_returned_hits"
                        elif candidate_count and eligible_count == 0:
                            outcome = "all_candidates_filtered"
                            reason = "all_candidates_filtered"
                        elif normalization_rejections:
                            outcome = "returned_no_hits"
                            reason = "normalization_rejected_candidates"
                        elif raw_result_count is None and not candidate_count:
                            outcome = "returned_no_hits"
                            reason = "not_established"
                        else:
                            outcome = "returned_no_hits"
                            reason = "provider_returned_no_hits"
                elif callable(page_search):
                    async with asyncio.timeout(attempt_timeout_s):
                        observed_page = await page_search(
                            query,
                            constraints=constraints,
                            max_results=max_results,
                            timeout_s=attempt_timeout_s,
                            cursor=cursor,
                        )
                    if not isinstance(observed_page, ProviderSearchPage):
                        raise TypeError("provider search page has an invalid shape")
                    hits = list(observed_page.hits)
                    next_cursor = observed_page.next_cursor
                    search_reach = observed_page.search_reach
                    raw_result_count = None
                    candidate_count = None
                    eligible_count = None
                    normalization_rejections: dict[str, int] = {}
                    constraint_rejections: dict[str, int] = {}
                    reason = "not_established"
                    if hits:
                        outcome = "returned_hits"
                    elif next_cursor is not None:
                        outcome = "returned_no_hits"
                    else:
                        outcome = "returned_no_hits"
                elif cursor is not None:
                    raise TypeError("provider does not implement resumable search pages")
                elif callable(diagnostic_search):
                    async with asyncio.timeout(attempt_timeout_s):
                        observed = await diagnostic_search(
                            query,
                            constraints=constraints,
                            max_results=max_results,
                            timeout_s=attempt_timeout_s,
                        )
                    if not isinstance(observed, _ProviderSearchOutcome):
                        raise TypeError("provider search diagnostics have an invalid shape")
                    hits = list(observed.hits)
                    next_cursor = observed.next_cursor
                    search_reach = observed.search_reach
                    if not observed.diagnostics_available:
                        outcome = "returned_hits" if hits else "returned_no_hits"
                        reason = "not_established"
                        raw_result_count = None
                        candidate_count = None
                        eligible_count = None
                        normalization_rejections: dict[str, int] = {}
                        constraint_rejections: dict[str, int] = {}
                    else:
                        raw_result_count = observed.raw_result_count
                        candidate_count = observed.pre_filter_candidate_count
                        eligible_count = observed.eligible_candidate_count
                        normalization_rejections = dict(observed.normalization_rejection_counts)
                        constraint_rejections = dict(observed.constraint_rejection_counts)
                        if hits:
                            outcome = "returned_hits"
                            reason = "provider_returned_hits"
                        elif candidate_count and eligible_count == 0:
                            outcome = "all_candidates_filtered"
                            reason = "all_candidates_filtered"
                        elif normalization_rejections:
                            outcome = "returned_no_hits"
                            reason = "normalization_rejected_candidates"
                        elif raw_result_count is None and not candidate_count:
                            outcome = "returned_no_hits"
                            reason = "not_established"
                        else:
                            outcome = "returned_no_hits"
                            reason = "provider_returned_no_hits"
                else:
                    async with asyncio.timeout(attempt_timeout_s):
                        hits = await provider.search(
                            query,
                            constraints=constraints,
                            max_results=max_results,
                            timeout_s=attempt_timeout_s,
                        )
                    outcome = "returned_hits" if hits else "returned_no_hits"
                    reason = "not_established"
                    raw_result_count = None
                    candidate_count = None
                    eligible_count = None
                    normalization_rejections = {}
                    constraint_rejections = {}

                if next_cursor is not None and (
                    not isinstance(next_cursor, str)
                    or not next_cursor
                    or len(next_cursor) > MAX_PROVIDER_SEARCH_CURSOR_CHARS
                ):
                    raise ValueError("provider_search_cursor_invalid")
                if next_cursor is not None and search_reach == "complete":
                    raise TypeError("complete provider search page returned a continuation")
                elif next_cursor is None and search_reach == "partial":
                    raise TypeError("partial provider search page omitted its continuation")
                elif cursor is not None and next_cursor == cursor:
                    raise ValueError("provider_search_cursor_did_not_advance")

                attempts.append(
                    ProviderAttemptTrace(
                        attempt_index=len(attempts),
                        provider=provider.name,
                        outcome=outcome,
                        reason=reason,
                        raw_result_count=raw_result_count,
                        pre_filter_candidate_count=candidate_count,
                        eligible_candidate_count=eligible_count,
                        returned_hit_count=len(hits),
                        normalization_rejection_counts=normalization_rejections,
                        constraint_rejection_counts=constraint_rejections,
                    )
                )
                if not hits and next_cursor is None and provider_name is None:
                    all_empty_pages_complete = (
                        all_empty_pages_complete and search_reach == "complete"
                    )
                    continue
                return ProviderPageResult(
                    provider=provider.name,
                    hits=hits,
                    error=None,
                    attempts=attempts,
                    next_cursor=next_cursor,
                    search_reach=search_reach,
                )
            except Exception as exc:
                last_error = f"{provider.name}: {exc}"
                cursor_did_not_advance = str(exc) == "provider_search_cursor_did_not_advance"
                attempts.append(
                    ProviderAttemptTrace(
                        attempt_index=len(attempts),
                        provider=provider.name,
                        outcome="error",
                        reason="provider_error",
                        error="provider_error",
                        error_type=_provider_error_type(exc),
                    )
                )
                if cursor is not None or provider_name is not None:
                    return ProviderPageResult(
                        provider=provider.name,
                        hits=[],
                        error=last_error,
                        attempts=attempts,
                        next_cursor=None if cursor_did_not_advance else cursor,
                    )
                continue
        if deadline is not None and monotonic() >= deadline:
            return ProviderPageResult(
                provider=attempts[-1].provider,
                hits=[],
                error="stopped:max_wall_time_s",
                attempts=attempts,
            )
        return ProviderPageResult(
            provider=providers[-1].name,
            hits=[],
            error=last_error,
            attempts=attempts,
            search_reach=(
                "complete"
                if attempts and last_error is None and all_empty_pages_complete
                else "unknown"
            ),
        )


class BraveSearchProvider:
    """Query Brave Search's JSON API."""

    name = "brave"

    def __init__(
        self,
        *,
        api_key: str,
        endpoint: str = "https://api.search.brave.com/res/v1/web/search",
        user_agent: str = "polisyos-scholar-search/1.0",
    ) -> None:
        if not api_key.strip():
            raise ValueError("BraveSearchProvider requires api_key")
        self._api_key = api_key.strip()
        self._endpoint = endpoint.rstrip("/")
        self._user_agent = user_agent

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        outcome = await self.search_with_diagnostics(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )
        return list(outcome.hits)

    async def search_with_diagnostics(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> _ProviderSearchOutcome:
        constraints.require_web_search()
        params = {
            "q": _apply_constraint_query_terms(query, constraints),
            "count": str(max(1, min(int(max_results), 20))),
            "safesearch": "moderate",
            "spellcheck": "1",
        }
        if constraints.locale:
            params["search_lang"] = constraints.locale.split("-", 1)[0].lower()
        if constraints.recency_days is not None:
            params["freshness"] = _brave_freshness(constraints.recency_days)

        url = f"{self._endpoint}?{urllib.parse.urlencode(params)}"
        headers = {
            "Accept": "application/json",
            "User-Agent": self._user_agent,
            "X-Subscription-Token": self._api_key,
        }
        payload = await _read_url_text(url, headers=headers, timeout_s=timeout_s)
        decoded = json.loads(payload or "{}")
        results = decoded.get("web", {}).get("results", []) if isinstance(decoded, dict) else []
        raw_result_count = len(results) if isinstance(results, list) else None
        normalization_rejections: Counter[str] = Counter()
        hits: list[WebSearchHit] = []
        for rank, item in enumerate(results, start=1):
            if not isinstance(item, dict):
                normalization_rejections["result_not_object"] += 1
                continue
            target_url = _coerce_http_url(item.get("url"))
            if target_url is None:
                normalization_rejections["result_url_invalid"] += 1
                continue
            hits.append(
                WebSearchHit(
                    url=target_url,
                    title=str(item.get("title") or ""),
                    snippet=str(item.get("description") or ""),
                    provider=self.name,
                    query=query,
                    rank=rank,
                    source_type=_infer_source_type(
                        target_url,
                        str(item.get("title") or ""),
                        str(item.get("description") or ""),
                    ),
                )
            )
        return _filter_hits_with_diagnostics(
            hits,
            constraints=constraints,
            max_results=max_results,
            raw_result_count=raw_result_count,
            normalization_rejection_counts=dict(normalization_rejections),
        )


@dataclass(frozen=True)
class OpenAlexWorksResult:
    """One actual full provider response with filtered hits and source work custody."""

    query: str
    hits: tuple[WebSearchHit, ...]
    works: tuple[OpenAlexWorkText, ...]
    raw_response: dict[str, object]
    response_sha256: str
    excluded_results: tuple[tuple[int, str], ...]
    raw_result_count: int | None = None
    pre_filter_hit_count: int | None = None
    filter_rejection_counts: tuple[tuple[str, int], ...] = ()
    diagnostics_available: bool = True
    next_cursor: str | None = None
    search_reach: Literal["complete", "partial", "unknown"] = "unknown"


class OpenAlexWorksProvider:
    """Query the public OpenAlex works API and normalize works as academic search hits."""

    name = "openalex"

    def __init__(
        self,
        *,
        endpoint: str = "https://api.openalex.org/works",
        mailto: str = "",
        user_agent: str = "polisyos-scholar-search/1.0",
        rate_limiter: OpenAlexRateLimiter | None = None,
        retry_policy: RetryPolicy | None = None,
        strict_recipient: bool = False,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._mailto = mailto.strip()
        self._user_agent = user_agent
        self._rate_limiter = rate_limiter or OpenAlexRateLimiter()
        self._strict_recipient = strict_recipient
        self._retry_policy = retry_policy or RetryPolicy(
            max_attempts=3,
            base_delay=0.25,
            backoff_factor=2.0,
            jitter_max=0.1,
            max_delay=2.0,
        )

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        """Project ordinary search hits from the same complete provider response."""

        result = await self.search_with_works(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )
        return list(result.hits)

    async def search_with_diagnostics(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
        cursor: str | None = None,
    ) -> _ProviderSearchOutcome:
        """Project one actual OpenAlex response into list-ABI diagnostics."""
        result = await self.search_with_works(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
            cursor=cursor,
        )
        return self._diagnostics_from_result(result)

    async def search_page_with_diagnostics(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
        cursor: str | None,
    ) -> _ProviderSearchOutcome:
        """Return one OpenAlex page with an exact count-backed continuation."""

        result = await self.search_with_works(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
            cursor=cursor,
        )
        return self._diagnostics_from_result(result)

    def _diagnostics_from_result(
        self,
        result: OpenAlexWorksResult,
    ) -> _ProviderSearchOutcome:
        """Project one OpenAlex page into the provider failover trace contract."""
        normalization_rejections = Counter(reason for _rank, reason in result.excluded_results)
        eligible_count = (
            result.pre_filter_hit_count - sum(dict(result.filter_rejection_counts).values())
            if result.pre_filter_hit_count is not None
            else None
        )
        return _ProviderSearchOutcome(
            hits=result.hits,
            raw_result_count=result.raw_result_count,
            pre_filter_candidate_count=result.pre_filter_hit_count,
            eligible_candidate_count=eligible_count,
            normalization_rejection_counts=tuple(sorted(normalization_rejections.items())),
            constraint_rejection_counts=result.filter_rejection_counts,
            diagnostics_available=result.diagnostics_available,
            next_cursor=result.next_cursor,
            search_reach=result.search_reach,
        )

    async def search_with_works(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
        cursor: str | None = None,
    ) -> OpenAlexWorksResult:
        """Fetch once and preserve complete work content for candidate consumers."""

        constraints.require_web_search()
        from polisyos.ir.analytics.literature import OpenAlexWorkText

        if constraints.source_types and "academic" not in constraints.source_types:
            return OpenAlexWorksResult(
                query,
                (),
                (),
                {},
                hashlib.sha256(b"{}").hexdigest(),
                (),
                diagnostics_available=False,
            )
        search_query = query.strip()
        if not search_query:
            return OpenAlexWorksResult(
                query,
                (),
                (),
                {},
                hashlib.sha256(b"{}").hexdigest(),
                (),
                diagnostics_available=False,
            )
        page_size = max(1, min(int(max_results), 50))
        page_number, cursor_page_size, cursor_count, prior_pages_consistent = _openalex_page_cursor(
            cursor
        )
        if cursor_page_size is not None and cursor_page_size != page_size:
            raise ValueError("openalex_search_cursor_page_size_changed")
        if cursor_count is not None and (page_number - 1) * page_size >= cursor_count:
            raise ValueError("openalex_search_cursor_exceeds_expected_count")
        params = {
            "search": search_query,
            "filter": ",".join(_openalex_filters(constraints)),
            "per-page": str(page_size),
            "page": str(page_number),
            "select": ",".join(_OPENALEX_SELECT_FIELDS),
        }
        if self._mailto:
            params["mailto"] = self._mailto
        url = f"{self._endpoint}?{urllib.parse.urlencode(params)}"
        headers = {
            "Accept": "application/json",
            "User-Agent": _openalex_user_agent(self._user_agent, self._mailto),
        }
        read = _read_strict_openalex_url_text if self._strict_recipient else _read_openalex_url_text
        payload = await read(
            url,
            headers=headers,
            timeout_s=timeout_s,
            rate_limiter=self._rate_limiter,
            retry_policy=self._retry_policy,
        )
        decoded = json.loads(payload or "{}")
        if not isinstance(decoded, dict) or not isinstance(decoded.get("results"), list):
            raise ValueError("openalex_provider_result_population_invalid")
        results = decoded["results"]
        metadata = decoded.get("meta")
        total_count = metadata.get("count") if isinstance(metadata, dict) else None
        metadata_page = metadata.get("page") if isinstance(metadata, dict) else None
        metadata_page_size = metadata.get("per_page") if isinstance(metadata, dict) else None
        next_cursor: str | None = None
        baseline_count = total_count if cursor is None else cursor_count
        count_is_valid = type(total_count) is int and total_count >= 0
        count_is_stable = count_is_valid and (
            cursor is None or (cursor_count is not None and total_count == cursor_count)
        )
        page_metadata_matches = metadata_page == page_number and metadata_page_size == page_size
        expected_rows = (
            min(page_size, max(0, baseline_count - (page_number - 1) * page_size))
            if type(baseline_count) is int and baseline_count >= 0
            else None
        )
        population_matches = expected_rows is not None and len(results) == expected_rows
        page_is_consistent = (
            cursor is None
            and prior_pages_consistent
            and count_is_stable
            and page_metadata_matches
            and population_matches
        )
        more_expected_pages = (
            page_number * page_size < baseline_count
            if type(baseline_count) is int
            else len(results) == page_size
        )
        if more_expected_pages:
            count_token = str(baseline_count) if type(baseline_count) is int else "unknown"
            # OpenAlex gives a count and page number, but no snapshot identity.
            # A valid first page establishes that more results remain; it cannot
            # bind later page populations to the same ordered snapshot.
            next_cursor = f"openalex.page.v4:{page_number + 1}:{page_size}:{count_token}:unknown"
        reach: Literal["complete", "partial", "unknown"] = (
            "unknown"
            if not page_is_consistent
            else "partial"
            if next_cursor is not None
            else "complete"
        )
        works = []
        excluded = []
        hits: list[WebSearchHit] = []
        for page_rank, item in enumerate(results, start=1):
            rank = (page_number - 1) * page_size + page_rank
            if not isinstance(item, dict):
                excluded.append((rank - 1, "result_not_object"))
                continue
            work_url = _coerce_http_url(item.get("id"))
            if work_url is None:
                excluded.append((rank - 1, "work_id_invalid"))
                continue
            if (
                self._strict_recipient
                and re.fullmatch(r"https://openalex\.org/W[0-9]+", work_url) is None
            ):
                excluded.append((rank - 1, "work_id_not_canonical"))
                continue
            title = str(item.get("display_name") or item.get("title") or "").strip()
            abstract = reconstruct_openalex_abstract(item.get("abstract_inverted_index"))
            if not title and not abstract:
                excluded.append((rank - 1, "source_text_missing"))
                continue
            works.append(OpenAlexWorkText.from_openalex_work(item))
            hits.append(
                WebSearchHit(
                    url=work_url,
                    title=title,
                    snippet=abstract[:900],
                    provider=self.name,
                    query=query,
                    rank=rank,
                    source_type="academic",
                    published_at=_openalex_published_at(item),
                    score=_openalex_score(item),
                )
            )
        filter_outcome = _filter_hits_with_diagnostics(
            hits,
            constraints=constraints,
            max_results=max_results,
            raw_result_count=len(results),
            normalization_rejection_counts=dict(Counter(reason for _rank, reason in excluded)),
        )
        return OpenAlexWorksResult(
            query=query,
            hits=filter_outcome.hits,
            works=tuple(works),
            raw_response=decoded,
            response_sha256=hashlib.sha256(payload.encode()).hexdigest(),
            excluded_results=tuple(excluded),
            raw_result_count=len(results),
            pre_filter_hit_count=len(hits),
            filter_rejection_counts=filter_outcome.constraint_rejection_counts,
            next_cursor=next_cursor,
            search_reach=reach,
        )


class DuckDuckGoHtmlSearchProvider:
    """Scrape DuckDuckGo's HTML endpoint and normalize result links/snippets."""

    name = "duckduckgo_html"

    def __init__(
        self,
        *,
        endpoint: str = "https://html.duckduckgo.com/html/",
        user_agent: str = "polisyos-scholar-search/1.0",
    ) -> None:
        self._endpoint = endpoint
        self._user_agent = user_agent

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        outcome = await self.search_with_diagnostics(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )
        return list(outcome.hits)

    async def search_with_diagnostics(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> _ProviderSearchOutcome:
        constraints.require_web_search()
        params = {"q": _apply_constraint_query_terms(query, constraints)}
        url = f"{self._endpoint}?{urllib.parse.urlencode(params)}"
        payload = await _read_url_text(
            url,
            headers={"User-Agent": self._user_agent},
            timeout_s=timeout_s,
        )
        parser = _DuckDuckGoParser(query=query)
        parser.feed(payload)
        return _filter_hits_with_diagnostics(
            parser.hits,
            constraints=constraints,
            max_results=max_results,
            raw_result_count=None,
        )


class WikipediaOpenSearchProvider:
    """Query the public Wikipedia search API as a fallback source of policy background links."""

    name = "wikipedia"

    def __init__(
        self,
        *,
        endpoint: str = "https://en.wikipedia.org/w/api.php",
        user_agent: str = "polisyos-scholar-search/1.0",
        strict_recipient: bool = False,
    ) -> None:
        self._endpoint = endpoint
        self._user_agent = user_agent
        self._strict_recipient = strict_recipient

    async def search(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
    ) -> list[WebSearchHit]:
        outcome = await self.search_with_diagnostics(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )
        return list(outcome.hits)

    async def search_with_diagnostics(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
        cursor: str | None = None,
    ) -> _ProviderSearchOutcome:
        constraints.require_web_search()
        params = {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": str(max(1, min(int(max_results), 50))),
            "format": "json",
            "utf8": "1",
        }
        continuation = _wikipedia_search_cursor(cursor)
        if continuation is not None:
            params.update(continuation)
        read = _read_strict_url_text if self._strict_recipient else _read_url_text
        payload = await read(
            f"{self._endpoint}?{urllib.parse.urlencode(params)}",
            headers={"User-Agent": self._user_agent},
            timeout_s=timeout_s,
        )
        decoded = json.loads(payload or "{}")
        query_payload = decoded.get("query") if isinstance(decoded, dict) else None
        search_hits = query_payload.get("search") if isinstance(query_payload, dict) else None
        if not isinstance(search_hits, list):
            raise ValueError("wikipedia_provider_result_population_invalid")
        next_cursor = _wikipedia_next_cursor(decoded)
        search_reach: Literal["complete", "partial", "unknown"] = (
            "partial" if next_cursor is not None else "complete"
        )
        raw_result_count = len(search_hits)
        endpoint = urllib.parse.urlsplit(self._endpoint)
        normalization_rejections: Counter[str] = Counter()
        hits: list[WebSearchHit] = []
        for rank, item in enumerate(search_hits, start=1):
            if not isinstance(item, dict):
                normalization_rejections["result_not_object"] += 1
                continue
            page_id = item.get("pageid")
            title = str(item.get("title") or "")
            if page_id is None or not title:
                normalization_rejections["result_missing_page_id_or_title"] += 1
                continue
            if self._strict_recipient:
                if type(page_id) is not int or page_id <= 0:
                    normalization_rejections["result_page_id_invalid"] += 1
                    continue
                target_url = f"{endpoint.scheme}://{endpoint.netloc}/?curid={page_id}"
            else:
                target_url = (
                    f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                )
            hits.append(
                WebSearchHit(
                    url=target_url,
                    title=title,
                    snippet=re.sub(r"<[^>]+>", "", str(item.get("snippet") or "")),
                    provider=self.name,
                    query=query,
                    rank=rank,
                    source_type="reference",
                )
            )
        outcome = _filter_hits_with_diagnostics(
            hits,
            constraints=constraints,
            max_results=max_results,
            raw_result_count=raw_result_count,
            normalization_rejection_counts=dict(normalization_rejections),
        )
        return _ProviderSearchOutcome(
            hits=outcome.hits,
            raw_result_count=outcome.raw_result_count,
            pre_filter_candidate_count=outcome.pre_filter_candidate_count,
            eligible_candidate_count=outcome.eligible_candidate_count,
            normalization_rejection_counts=outcome.normalization_rejection_counts,
            constraint_rejection_counts=outcome.constraint_rejection_counts,
            diagnostics_available=outcome.diagnostics_available,
            next_cursor=next_cursor,
            search_reach=search_reach,
        )

    async def search_page_with_diagnostics(
        self,
        query: str,
        *,
        constraints: SearchConstraints,
        max_results: int,
        timeout_s: float,
        cursor: str | None,
    ) -> _ProviderSearchOutcome:
        """Return one Wikipedia API page with its server-issued continuation."""

        return await self.search_with_diagnostics(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
            cursor=cursor,
        )


def _wikipedia_search_cursor(cursor: str | None) -> dict[str, str] | None:
    """Decode one cursor produced by the MediaWiki search API."""

    if cursor is None:
        return None
    prefix = "wikipedia.search.v1:"
    if not cursor.startswith(prefix) or len(cursor) > MAX_PROVIDER_SEARCH_CURSOR_CHARS:
        raise ValueError("wikipedia_search_cursor_invalid")
    try:
        state = json.loads(cursor.removeprefix(prefix))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("wikipedia_search_cursor_invalid") from exc
    if type(state) is not dict or set(state) not in (
        {"sroffset"},
        {"sroffset", "continue"},
    ):
        raise ValueError("wikipedia_search_cursor_invalid")
    if type(state["sroffset"]) is not int or state["sroffset"] < 0:
        raise ValueError("wikipedia_search_cursor_invalid")
    params = {"sroffset": str(state["sroffset"])}
    if "continue" in state:
        if not isinstance(state["continue"], str):
            raise ValueError("wikipedia_search_cursor_invalid")
        params["continue"] = state["continue"]
    return params


def _wikipedia_next_cursor(payload: object) -> str | None:
    """Return the provider's continuation only when MediaWiki supplies it."""

    continuation = payload.get("continue") if isinstance(payload, dict) else None
    if not isinstance(continuation, dict):
        return None
    offset = continuation.get("sroffset")
    if type(offset) is not int or offset < 0:
        return None
    state: dict[str, str | int] = {"sroffset": offset}
    token = continuation.get("continue")
    if token is not None:
        if not isinstance(token, str):
            return None
        state["continue"] = token
    return "wikipedia.search.v1:" + json.dumps(state, sort_keys=True, separators=(",", ":"))


class _DuckDuckGoParser(HTMLParser):
    def __init__(self, *, query: str) -> None:
        super().__init__()
        self._query = query
        self._capture_title = False
        self._capture_snippet = False
        self._current_href: str | None = None
        self._current_title_parts: list[str] = []
        self._current_snippet_parts: list[str] = []
        self._pending_hit: WebSearchHit | None = None
        self.hits: list[WebSearchHit] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key: value or "" for key, value in attrs}
        css_class = attr_map.get("class", "")
        if tag == "a" and "result__a" in css_class:
            self._capture_title = True
            self._current_href = _decode_duckduckgo_url(attr_map.get("href", ""))
            self._current_title_parts = []
        elif tag in {"a", "div", "span"} and (
            "result__snippet" in css_class or "result-snippet" in css_class
        ):
            self._capture_snippet = True
            self._current_snippet_parts = []

    def handle_data(self, data: str) -> None:
        if self._capture_title:
            self._current_title_parts.append(data)
        if self._capture_snippet:
            self._current_snippet_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._capture_title:
            self._capture_title = False
            if self._current_href:
                title = " ".join(part.strip() for part in self._current_title_parts if part.strip())
                self._pending_hit = WebSearchHit(
                    url=self._current_href,
                    title=title,
                    snippet="",
                    provider="duckduckgo_html",
                    query=self._query,
                    rank=len(self.hits) + 1,
                    source_type=_infer_source_type(self._current_href, title, ""),
                )
            self._current_href = None
            self._current_title_parts = []
        if tag in {"a", "div", "span"} and self._capture_snippet:
            self._capture_snippet = False
            snippet = " ".join(part.strip() for part in self._current_snippet_parts if part.strip())
            if self._pending_hit is not None:
                self.hits.append(
                    self._pending_hit.model_copy(
                        update={
                            "snippet": snippet,
                            "source_type": _infer_source_type(
                                str(self._pending_hit.url),
                                self._pending_hit.title,
                                snippet,
                            ),
                        }
                    )
                )
                self._pending_hit = None
            self._current_snippet_parts = []


def _apply_constraint_query_terms(query: str, constraints: SearchConstraints) -> str:
    terms = [query.strip()]
    if constraints.allowed_domains:
        terms.extend(f"site:{domain}" for domain in constraints.allowed_domains)
    if constraints.source_types:
        terms.extend(constraints.source_types)
    return " ".join(term for term in terms if term).strip()


def _filter_hits(
    hits: Sequence[WebSearchHit],
    *,
    constraints: SearchConstraints,
    max_results: int,
) -> list[WebSearchHit]:
    """Keep the historical list result while sharing its exact constraint rules."""
    return list(
        _filter_hits_with_diagnostics(
            hits,
            constraints=constraints,
            max_results=max_results,
            raw_result_count=None,
        ).hits
    )


def _filter_hits_with_diagnostics(
    hits: Sequence[WebSearchHit],
    *,
    constraints: SearchConstraints,
    max_results: int,
    raw_result_count: int | None,
    normalization_rejection_counts: dict[str, int] | None = None,
) -> _ProviderSearchOutcome:
    """Apply the existing filter and count each first actual rejection reason."""
    eligible: list[WebSearchHit] = []
    rejections: Counter[str] = Counter()
    for hit in hits:
        domain = urllib.parse.urlparse(str(hit.url)).hostname or ""
        if constraints.allowed_domains and not any(
            _domain_matches(domain, allowed) for allowed in constraints.allowed_domains
        ):
            rejections["allowed_domain_mismatch"] += 1
            continue
        if constraints.blocked_domains and any(
            _domain_matches(domain, blocked) for blocked in constraints.blocked_domains
        ):
            rejections["blocked_domain"] += 1
            continue
        if constraints.source_types and hit.source_type not in constraints.source_types:
            rejections["source_type_not_allowed"] += 1
            continue
        start, end = constraints.publication_date_start, constraints.publication_date_end
        if start is not None or end is not None:
            if hit.published_at is None:
                rejections["publication_date_unknown"] += 1
                continue
            published = hit.published_at.date()
            if (start is not None and published < start) or (end is not None and published > end):
                rejections["publication_date_outside_window"] += 1
                continue
        eligible.append(hit)

    # The legacy loop returns at most max_results hits; for zero/negative limits
    # it returns its first eligible hit because the first append satisfies len>=limit.
    returned = eligible[:max_results] if max_results > 0 else eligible[:1]
    return _ProviderSearchOutcome(
        hits=tuple(returned),
        raw_result_count=raw_result_count,
        pre_filter_candidate_count=len(hits),
        eligible_candidate_count=len(eligible),
        normalization_rejection_counts=tuple(
            sorted((normalization_rejection_counts or {}).items())
        ),
        constraint_rejection_counts=tuple(sorted(rejections.items())),
    )


def _decode_duckduckgo_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.endswith("duckduckgo.com"):
        query = urllib.parse.parse_qs(parsed.query)
        target = query.get("uddg", [""])[0]
        return _coerce_http_url(target)
    return _coerce_http_url(url)


def _coerce_http_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return text


def _infer_source_type(url: str, title: str, snippet: str) -> str:
    text = f"{url} {title} {snippet}".lower()
    host = urllib.parse.urlparse(url).hostname or ""
    if host.endswith(".gov") or "government" in text or "ministry" in text:
        return "government"
    if host.endswith(".edu") or "journal" in text or "doi" in text:
        return "academic"
    if "law" in text or "regulation" in text or "directive" in text:
        return "law"
    if host.endswith(".org"):
        return "organization"
    return "web"


_OPENALEX_SELECT_FIELDS = (
    "id",
    "doi",
    "display_name",
    "title",
    "abstract_inverted_index",
    "publication_year",
    "publication_date",
    "cited_by_count",
    "type",
    "is_retracted",
    "language",
    "open_access",
    "primary_location",
    "authorships",
)


def reconstruct_openalex_abstract(value: object) -> str:
    """Reconstruct an OpenAlex inverted-index abstract into source-text order."""

    if not isinstance(value, dict):
        return ""
    positions: list[tuple[int, str]] = []
    for word, raw_positions in value.items():
        if not isinstance(raw_positions, list):
            continue
        for position in raw_positions:
            if isinstance(position, int):
                positions.append((position, str(word)))
    positions.sort(key=lambda item: item[0])
    return " ".join(word for _, word in positions)


def _openalex_page_cursor(cursor: str | None) -> tuple[int, int | None, int | None, bool]:
    """Decode page size, count snapshot, and sticky consistency from prior pages."""

    if cursor is None:
        return 1, None, None, True
    if len(cursor) > MAX_PROVIDER_SEARCH_CURSOR_CHARS:
        raise ValueError("openalex_search_cursor_invalid")
    if cursor.startswith("openalex.page.v1:"):
        page_value = cursor.removeprefix("openalex.page.v1:")
        if page_value.isdecimal() and int(page_value) >= 2:
            return int(page_value), None, None, False
        raise ValueError("openalex_search_cursor_invalid")
    if cursor.startswith("openalex.page.v2:"):
        parts = cursor.removeprefix("openalex.page.v2:").split(":", maxsplit=1)
        if len(parts) != 2 or not parts[0].isdecimal() or int(parts[0]) < 2:
            raise ValueError("openalex_search_cursor_invalid")
        page_number = int(parts[0])
        count_value = parts[1]
        if count_value == "unknown":
            return page_number, None, None, False
        if not count_value.isdecimal():
            raise ValueError("openalex_search_cursor_invalid")
        return page_number, None, int(count_value), False
    if cursor.startswith("openalex.page.v3:"):
        parts = cursor.removeprefix("openalex.page.v3:").split(":")
        if len(parts) != 3 or not parts[0].isdecimal() or int(parts[0]) < 2:
            raise ValueError("openalex_search_cursor_invalid")
        if parts[1] == "unknown":
            count_value = None
        elif parts[1].isdecimal():
            count_value = int(parts[1])
        else:
            raise ValueError("openalex_search_cursor_invalid")
        if parts[2] not in {"ok", "unknown"}:
            raise ValueError("openalex_search_cursor_invalid")
        return int(parts[0]), None, count_value, False
    prefix = "openalex.page.v4:"
    if not cursor.startswith(prefix):
        raise ValueError("openalex_search_cursor_invalid")
    parts = cursor.removeprefix(prefix).split(":")
    if (
        len(parts) != 4
        or not parts[0].isdecimal()
        or int(parts[0]) < 2
        or not parts[1].isdecimal()
        or int(parts[1]) < 1
    ):
        raise ValueError("openalex_search_cursor_invalid")
    if parts[2] == "unknown":
        count_value = None
    elif parts[2].isdecimal():
        count_value = int(parts[2])
    else:
        raise ValueError("openalex_search_cursor_invalid")
    if parts[3] not in {"ok", "unknown"}:
        raise ValueError("openalex_search_cursor_invalid")
    return int(parts[0]), int(parts[1]), count_value, parts[3] == "ok"


def _openalex_filters(constraints: SearchConstraints) -> list[str]:
    filters = ["has_abstract:true", "is_retracted:false"]
    language = constraints.locale.split("-", 1)[0].strip().lower()
    if language:
        filters.append(f"language:{language}")
    start = constraints.publication_date_start
    if constraints.recency_days is not None:
        since = (datetime.now(UTC) - timedelta(days=int(constraints.recency_days))).date()
        start = max(start, since) if start is not None else since
    if start is not None:
        filters.append(f"from_publication_date:{start.isoformat()}")
    if constraints.publication_date_end is not None:
        filters.append(f"to_publication_date:{constraints.publication_date_end.isoformat()}")
    return filters


def _openalex_user_agent(user_agent: str, mailto: str) -> str:
    if mailto:
        return f"{user_agent} (mailto:{mailto})"
    return user_agent


def _openalex_published_at(item: dict[str, object]) -> datetime | None:
    published = str(item.get("publication_date") or "").strip()
    if published:
        try:
            return datetime.fromisoformat(published).replace(tzinfo=UTC)
        except ValueError:
            pass
    year = item.get("publication_year")
    if isinstance(year, int) and year > 0:
        return datetime(year, 1, 1, tzinfo=UTC)
    return None


def _openalex_score(item: dict[str, object]) -> float:
    cited_by = item.get("cited_by_count")
    try:
        return min(1.0, max(0.0, float(cited_by or 0.0) / 500.0))
    except (TypeError, ValueError):
        return 0.0


def _domain_matches(domain: str, pattern: str) -> bool:
    domain = domain.lower().strip(".")
    pattern = pattern.lower().strip(".")
    return (
        domain == pattern
        or domain.endswith(f".{pattern}")
        or (pattern.startswith(".") and domain.endswith(pattern.strip(".")))
    )


def _brave_freshness(recency_days: int) -> str:
    if recency_days <= 1:
        return "pd"
    if recency_days <= 7:
        return "pw"
    if recency_days <= 31:
        return "pm"
    return "py"


async def _read_url_text(
    url: str,
    *,
    headers: dict[str, str],
    timeout_s: float,
) -> str:
    def _read() -> str:
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=True,
            headers=headers,
        ) as client:
            response = client.get(url)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                exc.status_code = exc.response.status_code
                retry_after = _retry_after_seconds(exc.response.headers.get("Retry-After"))
                if retry_after is not None:
                    exc.retry_after_seconds = retry_after
                raise
            return response.text

    return await run_blocking_async(_read, timeout_seconds=timeout_s)


async def _read_openalex_url_text(
    url: str,
    *,
    headers: dict[str, str],
    timeout_s: float,
    rate_limiter: OpenAlexRateLimiter,
    retry_policy: RetryPolicy,
) -> str:
    async def _read_once() -> str:
        await rate_limiter.acquire()
        return await _read_url_text(url, headers=headers, timeout_s=timeout_s)

    return await retry_policy.execute(_read_once)


async def _read_strict_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
    async with (
        httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
            trust_env=False,
            headers=headers,
        ) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        async for part in response.aiter_bytes(chunk_size=65_536):
            if len(body) + len(part) > 2_000_000:
                raise ValueError("search_provider_response_exceeds_limit")
            body.extend(part)
        return body.decode("utf-8")


async def _read_strict_openalex_url_text(
    url: str,
    *,
    headers: dict[str, str],
    timeout_s: float,
    rate_limiter: OpenAlexRateLimiter,
    retry_policy: RetryPolicy,
) -> str:
    async def _read_once() -> str:
        await rate_limiter.acquire()
        return await _read_strict_url_text(url, headers=headers, timeout_s=timeout_s)

    return await retry_policy.execute(_read_once)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed >= 0.0 else None


__all__ = [
    "BraveSearchProvider",
    "DuckDuckGoHtmlSearchProvider",
    "OpenAlexRateLimiter",
    "OpenAlexWorksProvider",
    "ProviderFailoverPolicy",
    "WebSearchProvider",
    "WikipediaOpenSearchProvider",
    "reconstruct_openalex_abstract",
]
