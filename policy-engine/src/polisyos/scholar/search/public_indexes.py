"""Bounded discovery in public news and discussion indexes."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, datetime, time
from typing import Literal
from urllib.parse import urlencode, urlsplit

from pydantic import ValidationError

from polisyos.scholar.search.models import SearchConstraints, WebSearchHit
from polisyos.scholar.search.providers import (
    _filter_hits_with_diagnostics,
    _ProviderSearchOutcome,
    _read_strict_url_text,
)

_GDELT_ENDPOINT = "https://api.gdeltproject.org/api/v2/doc/doc"
_HN_ENDPOINT = "https://hn.algolia.com/api/v1/search"
_CHECKNEWS_ENDPOINT = "https://checknews.org/api/v1/search.php"
_CHECKNEWS_RIGHTS = {"allowed", "headline_link", "metadata_only", "unknown"}


class PublicIndexSearchProvider:
    """Search public locator metadata using one fixed, non-redirecting origin."""

    def __init__(self, family: Literal["media", "social"]) -> None:
        self._family = family
        self.name = "gdelt_doc" if family == "media" else "hacker_news_algolia"

    async def search(
        self, query: str, *, constraints: SearchConstraints, max_results: int, timeout_s: float
    ) -> list[WebSearchHit]:
        """Return only normalized public source locators."""
        outcome = await self.search_with_diagnostics(
            query, constraints=constraints, max_results=max_results, timeout_s=timeout_s
        )
        return list(outcome.hits)

    async def search_with_diagnostics(
        self, query: str, *, constraints: SearchConstraints, max_results: int, timeout_s: float
    ) -> _ProviderSearchOutcome:
        """Count the actual bounded page and normalize source-specific identifiers."""
        constraints.require_web_search()
        if self._family == "media":
            endpoint, population_key = _GDELT_ENDPOINT, "articles"
            # DOC indexes English terms. The original source language is applied separately.
            params = {
                "query": f"{query} sourcelang:english",
                "mode": "artlist",
                "format": "json",
                "maxrecords": str(min(max_results, 12)),
            }
            start, end = constraints.publication_date_start, constraints.publication_date_end
            if start is not None and end is not None:
                params["startdatetime"] = start.strftime("%Y%m%d") + "000000"
                params["enddatetime"] = end.strftime("%Y%m%d") + "235959"
            else:
                params["timespan"] = "1week"
        else:
            endpoint, population_key = _HN_ENDPOINT, "hits"
            params = {
                "query": query,
                "tags": "story",
                "hitsPerPage": str(min(max_results, 12)),
                "attributesToRetrieve": "objectID,title,created_at_i",
                "attributesToHighlight": "",
                "restrictSearchableAttributes": "title",
            }
            filters = []
            if constraints.publication_date_start is not None:
                start_at = datetime.combine(constraints.publication_date_start, time.min, UTC)
                filters.append(f"created_at_i>={int(start_at.timestamp())}")
            if constraints.publication_date_end is not None:
                end_at = datetime.combine(constraints.publication_date_end, time.max, UTC)
                filters.append(f"created_at_i<={int(end_at.timestamp())}")
            if filters:
                params["numericFilters"] = ",".join(filters)

        payload = await _read_strict_url_text(
            f"{endpoint}?{urlencode(params)}",
            headers={"Accept": "application/json", "User-Agent": "polisyos-scholar-search/1.0"},
            timeout_s=timeout_s,
        )
        decoded = json.loads(payload)
        population = decoded.get(population_key) if isinstance(decoded, dict) else None
        if not isinstance(population, list):
            raise ValueError("public_search_index_population_invalid")

        hits = []
        rejected: Counter[str] = Counter()
        for rank, row in enumerate(population, start=1):
            if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                rejected["source_title_missing"] += 1
                continue
            title = row["title"].strip()
            if not title:
                rejected["source_title_missing"] += 1
                continue
            locator: str
            published_at = None
            if self._family == "media":
                news_url = row.get("url")
                if not isinstance(news_url, str) or len(news_url) > 512:
                    rejected["media_url_missing_or_excessive"] += 1
                    continue
                try:
                    parts = urlsplit(news_url)
                except ValueError:
                    rejected["media_url_invalid"] += 1
                    continue
                if (
                    parts.scheme not in {"http", "https"}
                    or not parts.hostname
                    or parts.username is not None
                ):
                    rejected["media_url_invalid"] += 1
                    continue
                locator = news_url
            else:
                story_id = row.get("objectID")
                created_at = row.get("created_at_i")
                if not isinstance(story_id, str) or not re.fullmatch(r"[1-9][0-9]{0,11}", story_id):
                    rejected["public_discussion_id_invalid"] += 1
                    continue
                if type(created_at) is not int or not 0 < created_at < 253402300799:
                    rejected["public_discussion_date_invalid"] += 1
                    continue
                locator = f"https://news.ycombinator.com/item?id={story_id}"
                published_at = datetime.fromtimestamp(created_at, UTC)
            try:
                hit = WebSearchHit(
                    url=locator,
                    title=title[:500],
                    provider=self.name,
                    query=query,
                    rank=rank,
                    source_type=self._family,
                    published_at=published_at,
                )
            except ValidationError:
                rejected["public_source_locator_invalid"] += 1
                continue
            if len(str(hit.url)) > 512:
                rejected["public_source_locator_excessive"] += 1
                continue
            hits.append(hit)
        # The GDELT window applies to index observations, not the publication clock.
        candidate_constraints = (
            constraints.model_copy(
                update={"publication_date_start": None, "publication_date_end": None}
            )
            if self._family == "media"
            else constraints
        )
        return _filter_hits_with_diagnostics(
            hits,
            constraints=candidate_constraints,
            max_results=max_results,
            raw_result_count=len(population),
            normalization_rejection_counts=dict(rejected),
        )


class CheckNewsHit(WebSearchHit):
    """Article locator with the two attribution coordinates of its index."""

    publisher: str
    index_story_url: str


class CheckNewsSearchProvider:
    """Query the public CheckNews locator API without opening article pages."""

    name = "checknews"

    async def search(
        self, query: str, *, constraints: SearchConstraints, max_results: int, timeout_s: float
    ) -> list[WebSearchHit]:
        """Return bounded original article locators."""
        outcome = await self.search_with_diagnostics(
            query, constraints=constraints, max_results=max_results, timeout_s=timeout_s
        )
        return list(outcome.hits)

    async def search_with_diagnostics(
        self, query: str, *, constraints: SearchConstraints, max_results: int, timeout_s: float
    ) -> _ProviderSearchOutcome:
        """Keep publisher headlines and typed locators without article contents."""
        constraints.require_web_search()
        locale = constraints.locale.split("-")[0]
        params = {
            "q": query,
            "language": locale,
            "coverage": "0",
            "limit": str(min(max_results, 12)),
            "max_articles": "1",
            "sort": "recent",
        }
        if constraints.publication_date_start is not None:
            params["from"] = constraints.publication_date_start.isoformat()
        if constraints.publication_date_end is not None:
            params["to"] = constraints.publication_date_end.isoformat()
        payload = await _read_strict_url_text(
            f"{_CHECKNEWS_ENDPOINT}?{urlencode(params)}",
            headers={"Accept": "application/json", "X-Agent-Name": "PolicyOS candidate discovery"},
            timeout_s=timeout_s,
        )
        decoded = json.loads(payload)
        stories = decoded.get("results") if isinstance(decoded, dict) else None
        if not isinstance(stories, list):
            raise ValueError("checknews_result_population_invalid")

        hits: list[WebSearchHit] = []
        rejected: Counter[str] = Counter()
        seen: set[str] = set()
        for rank, story in enumerate(stories, start=1):
            row = _checknews_headline(story, locale)
            if row is None:
                rejected["checknews_original_locator_or_metadata_unavailable"] += 1
                continue
            story_id, title, publisher, locator, published_at = row
            if locator in seen:
                rejected["checknews_repeated_publisher_locator"] += 1
                continue
            seen.add(locator)
            try:
                hits.append(
                    CheckNewsHit(
                        url=locator,
                        title=title,
                        provider=self.name,
                        query=query,
                        rank=rank,
                        source_type="media",
                        published_at=published_at,
                        publisher=publisher,
                        index_story_url=f"https://checknews.org/historia.php?id={story_id}",
                    )
                )
            except ValidationError:
                rejected["checknews_original_locator_or_metadata_unavailable"] += 1
        return _filter_hits_with_diagnostics(
            hits,
            constraints=constraints,
            max_results=max_results,
            raw_result_count=len(stories),
            normalization_rejection_counts=dict(rejected),
        )


def _checknews_headline(
    story: object, locale: str
) -> tuple[int, str, str, str, datetime | None] | None:
    if not isinstance(story, dict) or type(story.get("id")) is not int or story["id"] <= 0:
        return None
    articles = story.get("articles")
    if not isinstance(articles, list) or len(articles) != 1 or not isinstance(articles[0], dict):
        return None
    article = articles[0]
    title, publisher, locator = (article.get(key) for key in ("title", "publisher", "url"))
    if not all(isinstance(value, str) and value.strip() for value in (title, publisher, locator)):
        return None
    if len(locator) > 500 or article.get("language") != locale:
        return None
    rights = article.get("rights")
    if not isinstance(rights, dict) or rights.get("ai_use") not in _CHECKNEWS_RIGHTS:
        return None
    try:
        url_parts = urlsplit(locator)
        raw_date = article.get("published_at")
        published_at = datetime.fromisoformat(raw_date) if isinstance(raw_date, str) else None
    except ValueError:
        return None
    if (
        url_parts.scheme not in {"http", "https"}
        or not url_parts.hostname
        or url_parts.hostname in {"news.google.com", "checknews.org", "www.checknews.org"}
        or url_parts.username is not None
        or url_parts.password is not None
    ):
        return None
    if published_at is not None:
        if published_at.utcoffset() is None:
            return None
        published_at = published_at.astimezone(UTC)
    return story["id"], title.strip()[:500], publisher.strip()[:200], locator, published_at
