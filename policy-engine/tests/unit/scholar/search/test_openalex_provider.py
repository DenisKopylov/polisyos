"""Tests for the OpenAlex scholar provider and search traces."""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import duckdb
import pytest

from polisyos.data_forge.domains.academic.knowledge.skg_store import (
    ensure_skg_schema,
    ingest_openalex_no_hit_frontier,
)
from polisyos.scholar.search.limits import MAX_PROVIDER_SEARCH_CURSOR_CHARS
from polisyos.scholar.search.models import (
    QueryGraph,
    QueryNode,
    ResearchBrief,
    SearchBudgetControls,
    SearchConstraints,
)
from polisyos.scholar.search.providers import OpenAlexWorksProvider, ProviderFailoverPolicy
from polisyos.scholar.search.service import ScholarDeepSearchService

FIXTURE_DIR = Path(__file__).resolve().parents[3] / "fixtures" / "scholar" / "openalex"


def _fixture(name: str) -> dict[str, object]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_openalex_provider_normalizes_real_recorded_works_for_different_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads = {
        "loan guarantees SMEs firm survival impact evaluation": _fixture(
            "credit_guarantee_firm_survival.json"
        ),
        "minimum wage employment effect": _fixture("minimum_wage_employment.json"),
    }
    requested_urls: list[str] = []

    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        requested_urls.append(url)
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        query = params["search"][0]
        return json.dumps(payloads[query])

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )

    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works", mailto="ops@test")
    credit_hits = await provider.search(
        "loan guarantees SMEs firm survival impact evaluation",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=3,
        timeout_s=5,
    )
    wage_hits = await provider.search(
        "minimum wage employment effect",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=3,
        timeout_s=5,
    )

    assert credit_hits
    assert wage_hits
    assert credit_hits[0].provider == "openalex"
    assert credit_hits[0].source_type == "academic"
    assert str(credit_hits[0].url).startswith("https://openalex.org/W")
    assert "debt finance" in credit_hits[0].snippet
    assert "minimum wage" in wage_hits[0].title.lower()
    assert {str(hit.url) for hit in credit_hits} != {str(hit.url) for hit in wage_hits}
    assert all("filter=" in url and "has_abstract" in url for url in requested_urls)


@pytest.mark.asyncio
async def test_openalex_provider_uses_count_bound_page_continuations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _fixture("credit_guarantee_firm_survival.json")
    requested_pages: list[int] = []

    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        page_number = int(params["page"][0])
        page_size = int(params["per-page"][0])
        requested_pages.append(page_number)
        page_payload = dict(payload)
        page_payload["meta"] = {"count": 5, "page": page_number, "per_page": page_size}
        page_payload["results"] = payload["results"][
            (page_number - 1) * page_size : page_number * page_size
        ]
        return json.dumps(page_payload)

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )
    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")
    policy = ProviderFailoverPolicy([provider])

    first = await policy.search_page_with_attempts(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
    )
    second = await policy.search_page_with_attempts(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
        cursor=first.next_cursor,
        provider_name=first.provider,
    )

    assert requested_pages == [1, 2]
    assert first.search_reach == "partial"
    assert first.next_cursor == "openalex.page.v4:2:2:5:unknown"
    assert second.search_reach == "unknown"
    assert second.next_cursor == "openalex.page.v4:3:2:5:unknown"
    assert second.hits[0].rank == 3


@pytest.mark.asyncio
async def test_openalex_equal_count_reordered_pages_do_not_claim_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _fixture("credit_guarantee_firm_survival.json")
    rows = list(payload["results"])
    assert len(rows) >= 2
    requested_pages: list[int] = []

    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        page_number = int(params["page"][0])
        requested_pages.append(page_number)
        page_rows = rows[:2] if page_number == 1 else [rows[1], rows[0]]
        return json.dumps(
            {
                "meta": {"count": 4, "page": page_number, "per_page": 2},
                "results": page_rows,
            }
        )

    monkeypatch.setattr("polisyos.scholar.search.providers._read_url_text", _fake_read_url_text)
    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")
    first = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
    )
    second = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
        cursor=first.next_cursor,
    )

    assert requested_pages == [1, 2]
    assert first.search_reach == "partial"
    assert first.next_cursor == "openalex.page.v4:2:2:4:unknown"
    assert second.search_reach == "unknown"
    assert second.next_cursor is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "page_number",
        "count",
        "page_size",
        "actual_rows",
        "returned_count",
        "reported_page_size",
        "expected_reach",
    ),
    [
        (1, 40, 50, 10, 40, 50, "unknown"),  # short final page must not be called complete
        (1, 5, 2, 1, 5, 2, "unknown"),  # short intermediate page retains continuation
        (1, 5, 2, 3, 5, 2, "unknown"),  # overfull page has inconsistent provider population
        (1, 5, 2, 2, 5, 3, "unknown"),  # provider reports another per-page size
        (2, 5, 2, 2, 6, 2, "unknown"),  # count changed after the first-page snapshot
    ],
)
async def test_openalex_inconsistent_page_population_never_claims_complete(
    monkeypatch: pytest.MonkeyPatch,
    page_number: int,
    count: int,
    page_size: int,
    actual_rows: int,
    returned_count: int,
    reported_page_size: int,
    expected_reach: str,
) -> None:
    payload = _fixture("credit_guarantee_firm_survival.json")
    rows = list(payload["results"])
    results = (rows * ((actual_rows + len(rows) - 1) // len(rows)))[:actual_rows]

    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        requested = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        assert int(requested["page"][0]) == page_number
        assert int(requested["per-page"][0]) == page_size
        return json.dumps(
            {
                "meta": {
                    "count": returned_count,
                    "page": page_number,
                    "per_page": reported_page_size,
                },
                "results": results,
            }
        )

    monkeypatch.setattr("polisyos.scholar.search.providers._read_url_text", _fake_read_url_text)
    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")
    cursor = f"openalex.page.v4:{page_number}:{page_size}:{count}:ok" if page_number > 1 else None
    result = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=page_size,
        timeout_s=5,
        cursor=cursor,
    )

    assert result.search_reach == expected_reach
    if (page_number - 1) * page_size + page_size < count:
        consistency = "unknown" if expected_reach == "unknown" else "ok"
        assert result.next_cursor == (
            f"openalex.page.v4:{page_number + 1}:{page_size}:{count}:{consistency}"
        )
    else:
        assert result.next_cursor is None


@pytest.mark.asyncio
async def test_openalex_unknown_count_snapshot_stays_unknown_on_later_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _fixture("credit_guarantee_firm_survival.json")

    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return json.dumps(
            {
                "meta": {
                    "count": 1,
                    "page": int(params["page"][0]),
                    "per_page": int(params["per-page"][0]),
                },
                "results": payload["results"][:2],
            }
        )

    monkeypatch.setattr("polisyos.scholar.search.providers._read_url_text", _fake_read_url_text)
    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")
    result = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
        cursor="openalex.page.v4:2:2:unknown:unknown",
    )

    assert result.search_reach == "unknown"
    assert result.next_cursor == "openalex.page.v4:3:2:unknown:unknown"


@pytest.mark.asyncio
async def test_openalex_continuation_rejects_a_changed_page_size() -> None:
    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")

    with pytest.raises(ValueError, match="openalex_search_cursor_page_size_changed"):
        await provider.search_with_works(
            "policy effects",
            constraints=SearchConstraints(source_types=["academic"]),
            max_results=3,
            timeout_s=5,
            cursor="openalex.page.v4:2:2:5:ok",
        )

    with pytest.raises(ValueError, match="openalex_search_cursor_invalid"):
        await provider.search_with_works(
            "policy effects",
            constraints=SearchConstraints(source_types=["academic"]),
            max_results=2,
            timeout_s=5,
            cursor="x" * (MAX_PROVIDER_SEARCH_CURSOR_CHARS + 1),
        )


@pytest.mark.asyncio
async def test_openalex_short_page_keeps_reach_unknown_after_later_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _fixture("credit_guarantee_firm_survival.json")
    requested_pages: list[int] = []

    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        page_number = int(params["page"][0])
        page_size = int(params["per-page"][0])
        requested_pages.append(page_number)
        rows = list(payload["results"])
        page_rows = (
            rows[:1]
            if page_number == 1
            else rows[(page_number - 1) * page_size : page_number * page_size]
        )
        return json.dumps(
            {
                "meta": {"count": 5, "page": page_number, "per_page": page_size},
                "results": page_rows,
            }
        )

    monkeypatch.setattr("polisyos.scholar.search.providers._read_url_text", _fake_read_url_text)
    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")
    page = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
    )
    assert page.search_reach == "unknown"
    assert page.next_cursor == "openalex.page.v4:2:2:5:unknown"

    page = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
        cursor=page.next_cursor,
    )
    assert page.search_reach == "unknown"
    assert page.next_cursor == "openalex.page.v4:3:2:5:unknown"

    page = await provider.search_with_works(
        "policy effects",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=2,
        timeout_s=5,
        cursor=page.next_cursor,
    )
    assert requested_pages == [1, 2, 3]
    assert page.search_reach == "unknown"
    assert page.next_cursor is None


@pytest.mark.asyncio
async def test_openalex_no_hit_query_records_trace_and_frontier(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def _fake_read_url_text(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del url, headers, timeout_s
        return json.dumps(_fixture("no_hits.json"))

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )
    con = duckdb.connect(str(tmp_path / "skg.duckdb"))
    ensure_skg_schema(con)

    def _record_no_hit(trace, frontier) -> None:
        assert frontier.reason == "provider_returned_no_hits"
        ingest_openalex_no_hit_frontier(con, query_trace=trace)

    provider = OpenAlexWorksProvider(endpoint="https://openalex.test/works")
    service = ScholarDeepSearchService(
        provider_policy=ProviderFailoverPolicy([provider]),
        search_timeout_s=5,
        fetch_timeout_s=5,
        no_hit_recorder=_record_no_hit,
    )
    brief = ResearchBrief(question="zzzxxy policyos nonexistent phrase qwertyuiopasdfgh 123456789")
    graph = QueryGraph(
        brief=brief,
        nodes=[
            QueryNode(
                node_id="q0",
                query=brief.question,
                perspective="root",
            )
        ],
        root_node_ids=["q0"],
    )

    bundle = await service.deep_search(
        brief=brief,
        query_graph=graph,
        constraints=SearchConstraints(source_types=["academic"]),
        budgets=SearchBudgetControls(
            max_search_queries=1,
            search_page_size=5,
            max_fetch_pages=1,
            max_depth=0,
            max_wall_time_s=5,
        ),
    )

    assert bundle.query_traces[0].provider == "openalex"
    assert bundle.query_traces[0].hit_count == 0
    assert bundle.no_hit_frontier
    assert bundle.no_hit_frontier[0].provider == "openalex"
    assert bundle.no_hit_frontier[0].reason == "provider_returned_no_hits"
    rows = con.execute("SELECT query, provider, reason FROM ac_skg_no_hit_frontier").fetchall()
    assert rows == [(brief.question, "openalex", "provider_returned_no_hits")]
    con.close()


@pytest.mark.asyncio
async def test_openalex_provider_exposes_complete_raw_work_population_from_actual_fetch(
    monkeypatch,
) -> None:
    import hashlib

    from polisyos.scholar.search import providers

    payload = _fixture("credit_guarantee_firm_survival.json")
    body = json.dumps(payload)
    calls = []

    async def recorded(url, *, headers, timeout_s):
        calls.append(url)
        return body

    monkeypatch.setattr(providers, "_read_url_text", recorded)
    provider = providers.OpenAlexWorksProvider()
    result = await provider.search_with_works(
        "loan guarantees SMEs firm survival impact evaluation",
        constraints=SearchConstraints(source_types=["academic"]),
        max_results=5,
        timeout_s=5,
    )
    assert len(calls) == 1
    assert result.raw_response == payload
    assert result.response_sha256 == hashlib.sha256(body.encode()).hexdigest()
    assert {work.openalex_id for work in result.works} == {row["id"] for row in payload["results"]}
    assert {str(hit.url) for hit in result.hits} == {row["id"] for row in payload["results"]}
    assert all(
        work.raw_work == row for work, row in zip(result.works, payload["results"], strict=True)
    )


@pytest.mark.asyncio
async def test_openalex_attempt_trace_counts_actual_response_and_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _fixture("credit_guarantee_firm_survival.json")
    body = json.dumps(payload)
    calls: list[str] = []

    async def _fake_read_url_text(
        url: str,
        *,
        headers: dict[str, str],
        timeout_s: float,
    ) -> str:
        del headers, timeout_s
        calls.append(url)
        return body

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )
    policy = ProviderFailoverPolicy([OpenAlexWorksProvider(endpoint="https://openalex.test/works")])

    provider_name, hits, error, attempts = await policy.search_with_attempts(
        "loan guarantees SMEs firm survival impact evaluation",
        constraints=SearchConstraints(
            source_types=["academic"],
            allowed_domains=["unrelated.example"],
        ),
        max_results=5,
        timeout_s=5,
    )

    assert len(calls) == 1
    assert provider_name == "openalex"
    assert hits == []
    assert error is None
    assert len(attempts) == 1
    attempt = attempts[0]
    assert attempt.outcome == "all_candidates_filtered"
    assert attempt.reason == "all_candidates_filtered"
    assert attempt.raw_result_count == len(payload["results"])
    assert attempt.pre_filter_candidate_count == len(payload["results"])
    assert attempt.eligible_candidate_count == 0
    assert attempt.returned_hit_count == 0
    assert attempt.constraint_rejection_counts == {
        "allowed_domain_mismatch": len(payload["results"])
    }
