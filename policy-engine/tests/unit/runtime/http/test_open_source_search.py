"""Exercise exact egress admission, bounded no-hits and mixed source coverage."""

from __future__ import annotations

import json
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.security import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.services.open_source_search import (
    OpenSourceCandidate,
    OpenSourceSearchRequest,
    OpenSourceSearchService,
    PublicSearchGrant,
)
from polisyos.scholar.search import providers, public_indexes

if TYPE_CHECKING:
    from pathlib import Path


def _access_scope() -> AccessScope:
    return AccessScope.for_service(
        tenant_id="search-tenant", cell_id="cell-a", spiffe_id="spiffe://test/reviewer"
    )


@pytest.mark.asyncio
async def test_exact_query_egress_mismatch_and_provider_disable_preserve_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, list[str]]]] = []

    async def _record(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        calls.append((parts.hostname or "", params))
        if params["search"] == ["coin cash rounding"]:
            return json.dumps(
                {
                    "results": [
                        {
                            "id": "https://openalex.org/W123",
                            "title": "Evidence on rounding",
                            "publication_date": "2022-01-01",
                        },
                        {
                            "id": "https://openalex.org/W456",
                            "title": "Outside requested publication window",
                            "publication_date": "2025-01-01",
                        },
                    ]
                }
            )
        return '{"results":[]}'

    monkeypatch.setattr(providers, "_read_strict_url_text", _record)
    scope = _access_scope()
    cas = FileSystemCAS(tmp_path)
    request = OpenSourceSearchRequest.model_validate(
        {
            "question": "private case must never be recorded or sent",
            "date_start": "2020-01-01",
            "date_end": "2024-03-01",
            "variants": [
                {"query": "coin cash rounding", "locale": "en", "families": ["academic", "web"]},
                {
                    "query": "alternate coin rounding",
                    "locale": "en",
                    "families": ["academic"],
                    "formulation": "counterevidence",
                },
                {"query": "private organization name", "locale": "en", "families": ["academic"]},
                {"query": "coin cash rounding", "locale": "fr", "families": ["academic"]},
            ],
        }
    )
    grants = tuple(
        PublicSearchGrant(
            family="academic",
            query=variant.query,
            locale=variant.locale,
            formulation=variant.formulation,
            date_start=date(2020, 1, 1),
            date_end=date(2024, 3, 1),
        )
        for variant in request.variants[:2]
    )
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        response = await OpenSourceSearchService(
            store=cas, scope=scope, public_grants=grants, enabled_external_families=("academic",)
        ).search(request)
        payload = cas.get_bytes(response.artifact_ref)
        manifest = cas.get_manifest(response.artifact_ref)

    assert [item.state for item in response.report.attempts] == [
        "hits",
        "unavailable",
        "bounded_no_hit",
        "forbidden",
        "forbidden",
    ]
    assert response.report.coverage == "partial"
    assert response.report.attempts[0].role == "empirical_literature"
    first = response.report.attempts[0]
    assert first.returned_count == 1
    assert first.provider_attempts[0].constraint_rejection_counts == {
        "publication_date_outside_window": 1,
    }
    assert response.report.attempts[2].formulation == "counterevidence"
    assert response.report.attempts[3].released_query is None
    assert "private" not in payload.decode()
    assert json.loads(payload) == response.report.model_dump(mode="json")
    assert manifest.tenant_context is not None
    assert manifest.tenant_context.tenant_id == scope.tenant_id
    assert manifest.tenant_context.cell_id == scope.cell_id
    assert sorted(host for host, _params in calls) == ["api.openalex.org", "api.openalex.org"]
    assert {params["search"][0] for _host, params in calls} == {
        "coin cash rounding",
        "alternate coin rounding",
    }
    assert all(
        "from_publication_date:2020-01-01,to_publication_date:2024-03-01" in params["filter"][0]
        for _host, params in calls
    )


@pytest.mark.asyncio
async def test_free_question_plans_locally_and_reads_an_exact_existing_source(
    tmp_path: Path,
) -> None:
    scope = _access_scope()
    cas = FileSystemCAS(tmp_path)
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        source_ref = cas.put_bytes(
            b"public source",
            ArtifactWriteOptions(kind="test.native_source", media_type="text/plain"),
        )

        def _lookup(source_id: str) -> OpenSourceCandidate | None:
            if source_id == "missing":
                return None
            return OpenSourceCandidate(
                source_id="supplied",
                title="Existing user source",
                source_ref=source_ref,
                reason="exact_native_binding",
            )

        response = await OpenSourceSearchService(
            store=cas, scope=scope, source_lookup=_lookup
        ).search(
            OpenSourceSearchRequest(
                question="How does cash rounding work?",
                families=("academic",),
                missing_variables=("household_cost",),
                added_source_ids=("supplied", "bad-alias", "missing"),
            )
        )

    assert response.report.missing_variable_count == 1
    assert [(attempt.formulation, attempt.state) for attempt in response.report.attempts] == [
        ("primary", "forbidden"),
        ("synonym", "forbidden"),
        ("counterevidence", "forbidden"),
        (None, "hits"),
        (None, "unavailable"),
        (None, "unavailable"),
    ]
    assert response.report.attempts[3].candidates[0].source_ref == source_ref
    assert all(attempt.released_query is None for attempt in response.report.attempts)


@pytest.mark.asyncio
async def test_fixed_search_recipient_never_follows_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual = httpx.AsyncClient
    destinations: list[str] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        destinations.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://outside.example/search"})

    def _client(**kwargs: object) -> httpx.AsyncClient:
        return actual(transport=httpx.MockTransport(_respond), **kwargs)

    monkeypatch.setattr(providers.httpx, "AsyncClient", _client)
    with pytest.raises(httpx.HTTPStatusError):
        await providers._read_strict_url_text(
            "https://api.openalex.org/works?search=public+query", headers={}, timeout_s=2.0
        )
    assert destinations == ["api.openalex.org"]


@pytest.mark.asyncio
async def test_public_news_and_discussion_keep_source_roles_and_minimize_social_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, dict[str, list[str]]] = {}

    async def _read(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        parts = urlsplit(url)
        calls[parts.netloc] = parse_qs(parts.query)
        if parts.netloc == "api.gdeltproject.org":
            return json.dumps(
                {"articles": [{"url": "https://news.example/story", "title": "Policy overview"}]}
            )
        return json.dumps(
            {
                "hits": [
                    {
                        "objectID": "21",
                        "created_at_i": 1735689600,
                        "title": "Discussion",
                        "author": "do-not-retain-author",
                        "story_text": "do-not-retain-story-text",
                    }
                ]
            }
        )

    monkeypatch.setattr(public_indexes, "_read_strict_url_text", _read)
    scope = _access_scope()
    cas = FileSystemCAS(tmp_path)
    query = '"Federal Reserve"'
    request = OpenSourceSearchRequest.model_validate(
        {
            "question": "How was the decision discussed?",
            "variants": [{"query": query, "locale": "en", "families": ["media", "social"]}],
        }
    )
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        response = await OpenSourceSearchService(
            store=cas,
            scope=scope,
            public_grants=(
                PublicSearchGrant(family="media", query=query, locale="en"),
                PublicSearchGrant(family="social", query=query, locale="en"),
            ),
        ).search(request)
        payload = cas.get_bytes(response.artifact_ref)

    assert [attempt.role for attempt in response.report.attempts] == [
        "media_report_candidate",
        "public_discussion_candidate",
    ]
    assert response.report.coverage == "bounded"
    assert calls["api.gdeltproject.org"]["query"] == ['"Federal Reserve" sourcelang:english']
    assert calls["hn.algolia.com"]["attributesToRetrieve"] == ["objectID,title,created_at_i"]
    assert calls["hn.algolia.com"]["restrictSearchableAttributes"] == ["title"]
    assert calls["hn.algolia.com"]["tags"] == ["story"]
    assert b"do-not-retain" not in payload
    assert str(response.report.attempts[1].candidates[0].url) == (
        "https://news.ycombinator.com/item?id=21"
    )


@pytest.mark.asyncio
async def test_media_grant_selects_one_recipient_and_preserves_exact_headline_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def _read(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        called.append(urlsplit(url).netloc)
        article = {
            "title": "Public article",
            "publisher": "An example publisher",
            "url": "https://example.net/public-article",
            "language": "en",
            "published_at": "2026-11-04T14:54:00Z",
            "rights": {"ai_use": "metadata_only"},
            "body": "unretained-publisher-content",
        }
        return json.dumps(
            {
                "results": [
                    {"id": 41, "articles": [article]},
                    {
                        "id": 42,
                        "articles": [article | {"url": "https://news.google.com/rss/alias"}],
                    },
                ]
            }
        )

    monkeypatch.setattr(public_indexes, "_read_strict_url_text", _read)
    scope = _access_scope()
    store = FileSystemCAS(tmp_path)
    grant = PublicSearchGrant(
        family="media", query="central bank", locale="en", media_provider="checknews"
    )
    request = OpenSourceSearchRequest.model_validate(
        {
            "question": "What is the coverage?",
            "variants": [{"query": "central bank", "locale": "en", "families": ["media"]}],
        }
    )
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        selected = await OpenSourceSearchService(
            store=store, scope=scope, public_grants=(grant,)
        ).search(request)
        result = selected.report.attempts[0]
        ambiguous = await OpenSourceSearchService(
            store=store,
            scope=scope,
            public_grants=(grant, grant.model_copy(update={"media_provider": None})),
        ).search(request)
        persisted = store.get_bytes(selected.artifact_ref)

    assert called == ["checknews.org"]
    assert ambiguous.report.attempts[0].reason == "public_query_recipient_ambiguous"
    assert result.state == "hits"
    assert result.returned_count == 1
    assert result.candidates[0].citation == (
        "An example publisher · https://checknews.org/historia.php?id=41"
    )
    assert b"unretained" not in persisted
    assert b"news.google.com" not in persisted
