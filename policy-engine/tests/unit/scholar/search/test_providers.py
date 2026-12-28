"""Tests for web search providers and failover routing."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse

import pytest

from polisyos.scholar.search import providers as provider_module
from polisyos.scholar.search.models import SearchConstraints, WebSearchHit
from polisyos.scholar.search.providers import (
    BraveSearchProvider,
    DuckDuckGoHtmlSearchProvider,
    ProviderFailoverPolicy,
    ProviderSearchPage,
    WikipediaOpenSearchProvider,
)


class _FailingProvider:
    name = "failing"

    async def search(self, query, *, constraints, max_results, timeout_s):
        del query, constraints, max_results, timeout_s
        raise RuntimeError("boom")


class _WorkingProvider:
    name = "working"

    async def search(self, query, *, constraints, max_results, timeout_s):
        del constraints, timeout_s
        return [
            WebSearchHit(
                url="https://example.gov/report",
                title="Official report",
                snippet="Fiscal impact summary",
                provider=self.name,
                query=query,
                rank=1,
                source_type="government",
            )
        ][:max_results]


class _EmptyProvider:
    name = "empty"

    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    async def search(self, query, *, constraints, max_results, timeout_s):
        del query, constraints, max_results, timeout_s
        self._calls.append(self.name)
        return []


class _RecordingWorkingProvider(_WorkingProvider):
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    async def search(self, query, *, constraints, max_results, timeout_s):
        self._calls.append(self.name)
        return await super().search(
            query,
            constraints=constraints,
            max_results=max_results,
            timeout_s=timeout_s,
        )


@pytest.mark.asyncio
async def test_provider_failover_policy_returns_secondary_hits():
    policy = ProviderFailoverPolicy([_FailingProvider(), _WorkingProvider()])

    provider_name, hits, error = await policy.search(
        "minimum wage",
        constraints=SearchConstraints(source_types=["government"]),
        max_results=5,
        timeout_s=5,
    )

    assert provider_name == "working"
    assert error is None
    assert len(hits) == 1
    assert str(hits[0].url) == "https://example.gov/report"


@pytest.mark.asyncio
async def test_provider_failover_policy_continues_after_empty_response():
    calls: list[str] = []
    policy = ProviderFailoverPolicy(
        [_EmptyProvider(calls), _RecordingWorkingProvider(calls)],
    )

    provider_name, hits, error = await policy.search(
        "minimum wage",
        constraints=SearchConstraints(source_types=["government"]),
        max_results=5,
        timeout_s=5,
    )

    assert calls == ["empty", "working"]
    assert provider_name == "working"
    assert error is None
    assert len(hits) == 1


@pytest.mark.asyncio
async def test_provider_failover_does_not_upgrade_mixed_empty_page_coverage() -> None:
    class _EmptyPageProvider:
        def __init__(self, name: str, reach: str) -> None:
            self.name = name
            self._reach = reach

        async def search_page(
            self,
            query,
            *,
            constraints,
            max_results,
            timeout_s,
            cursor=None,
        ) -> ProviderSearchPage:
            del query, constraints, max_results, timeout_s, cursor
            return ProviderSearchPage(hits=(), search_reach=self._reach)  # type: ignore[arg-type]

    policy = ProviderFailoverPolicy(
        [
            _EmptyPageProvider("unknown-empty", "unknown"),
            _EmptyPageProvider("complete-empty", "complete"),
        ]
    )

    result = await policy.search_page_with_attempts(
        "policy effects",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
    )

    assert result.provider == "complete-empty"
    assert result.hits == []
    assert result.error is None
    assert result.search_reach == "unknown"
    assert [attempt.outcome for attempt in result.attempts] == [
        "returned_no_hits",
        "returned_no_hits",
    ]


@pytest.mark.asyncio
async def test_provider_page_rejects_nonadvancing_continuation_without_retry() -> None:
    calls: list[str | None] = []

    class _NonadvancingProvider:
        name = "nonadvancing"

        async def search_page(
            self,
            query,
            *,
            constraints,
            max_results,
            timeout_s,
            cursor=None,
        ) -> ProviderSearchPage:
            del query, constraints, max_results, timeout_s
            calls.append(cursor)
            assert cursor == "page-two"
            return ProviderSearchPage(hits=(), next_cursor=cursor, search_reach="partial")

    result = await ProviderFailoverPolicy([_NonadvancingProvider()]).search_page_with_attempts(
        "policy effects",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
        cursor="page-two",
        provider_name="nonadvancing",
    )

    assert calls == ["page-two"]
    assert result.error is not None
    assert "provider_search_cursor_did_not_advance" in result.error
    assert result.next_cursor is None
    assert result.search_reach == "unknown"
    assert len(result.attempts) == 1
    assert result.attempts[0].error_type == "provider_contract_error"


@pytest.mark.asyncio
async def test_duckduckgo_html_provider_parses_and_filters(monkeypatch):
    async def _fake_read_url_text(url, *, headers, timeout_s):
        del url, headers, timeout_s
        return """
        <a class="result__a" href="https://example.gov/report">Gov Report</a>
        <a class="result__snippet">Official evidence</a>
        <a class="result__a" href="https://spam.example/buy">Buy Now</a>
        <a class="result__snippet">Coupon page</a>
        """

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )

    provider = DuckDuckGoHtmlSearchProvider(endpoint="https://ddg.test/html/")
    hits = await provider.search(
        "housing vouchers",
        constraints=SearchConstraints(allowed_domains=["example.gov"]),
        max_results=10,
        timeout_s=5,
    )

    assert [hit.title for hit in hits] == ["Gov Report"]
    assert hits[0].source_type == "government"


@pytest.mark.asyncio
async def test_wikipedia_provider_parses_results(monkeypatch):
    async def _fake_read_url_text(url, *, headers, timeout_s):
        del url, headers, timeout_s
        return json.dumps(
            {
                "query": {
                    "search": [
                        {
                            "pageid": 42,
                            "title": "Minimum wage",
                            "snippet": "<span>Labor</span> policy",
                        }
                    ]
                }
            }
        )

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )

    provider = WikipediaOpenSearchProvider(endpoint="https://wiki.test/api.php")
    hits = await provider.search(
        "minimum wage",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
    )

    assert len(hits) == 1
    assert hits[0].title == "Minimum wage"
    assert "Labor policy" in hits[0].snippet
    assert str(hits[0].url) == "https://en.wikipedia.org/wiki/Minimum_wage"


@pytest.mark.asyncio
async def test_wikipedia_search_preserves_and_resumes_api_continuation(monkeypatch):
    requested: list[dict[str, list[str]]] = []
    responses = [
        {
            "continue": {"sroffset": 2, "continue": "-||"},
            "query": {"search": [{"pageid": 42, "title": "First page"}]},
        },
        {"query": {"search": [{"pageid": 43, "title": "Second page"}]}},
    ]

    async def _fake_read_url_text(url, *, headers, timeout_s):
        del headers, timeout_s
        requested.append(urllib.parse.parse_qs(urllib.parse.urlparse(url).query))
        return json.dumps(responses[len(requested) - 1])

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )
    policy = ProviderFailoverPolicy(
        [WikipediaOpenSearchProvider(endpoint="https://wiki.test/api.php")]
    )

    first = await policy.search_page_with_attempts(
        "policy effects",
        constraints=SearchConstraints(),
        max_results=2,
    )
    second = await policy.search_page_with_attempts(
        "policy effects",
        constraints=SearchConstraints(),
        max_results=2,
        cursor=first.next_cursor,
        provider_name=first.provider,
    )

    assert first.search_reach == "partial"
    assert first.next_cursor is not None
    assert requested[1]["sroffset"] == ["2"]
    assert requested[1]["continue"] == ["-||"]
    assert second.search_reach == "complete"
    assert second.next_cursor is None
    assert second.hits[0].title == "Second page"


@pytest.mark.asyncio
async def test_brave_provider_parses_json_results(monkeypatch):
    async def _fake_read_url_text(url, *, headers, timeout_s):
        assert "freshness=pw" in url
        assert headers["X-Subscription-Token"] == "secret"
        del timeout_s
        return json.dumps(
            {
                "web": {
                    "results": [
                        {
                            "url": "https://agency.gov/policy",
                            "title": "Agency policy",
                            "description": "Official guidance",
                        }
                    ]
                }
            }
        )

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )

    provider = BraveSearchProvider(api_key="secret", endpoint="https://brave.test/search")
    hits = await provider.search(
        "child tax credit",
        constraints=SearchConstraints(recency_days=7),
        max_results=5,
        timeout_s=5,
    )

    assert len(hits) == 1
    assert hits[0].provider == "brave"
    assert hits[0].source_type == "government"


@pytest.mark.asyncio
async def test_read_url_text_uses_shared_executor_bridge(monkeypatch):
    calls: list[tuple[object, float | None]] = []

    async def _fake_run_blocking_async(func, /, *args, timeout_seconds=None, **kwargs):
        del args, kwargs
        calls.append((func, timeout_seconds))
        return '{"ok": true}'

    monkeypatch.setattr(
        "polisyos.scholar.search.providers.run_blocking_async",
        _fake_run_blocking_async,
    )

    body = await provider_module._read_url_text(
        "https://example.gov/report",
        headers={"User-Agent": "test"},
        timeout_s=7,
    )

    assert body == '{"ok": true}'
    assert calls
    assert calls[0][1] == 7


@pytest.mark.asyncio
async def test_failover_trace_marks_legacy_empty_reason_not_established():
    calls: list[str] = []
    policy = ProviderFailoverPolicy(
        [_EmptyProvider(calls), _RecordingWorkingProvider(calls)],
    )

    provider_name, hits, error, attempts = await policy.search_with_attempts(
        "minimum wage",
        constraints=SearchConstraints(source_types=["government"]),
        max_results=5,
        timeout_s=5,
    )

    assert calls == ["empty", "working"]
    assert provider_name == "working"
    assert error is None
    assert len(hits) == 1
    assert [(item.attempt_index, item.provider, item.outcome) for item in attempts] == [
        (0, "empty", "returned_no_hits"),
        (1, "working", "returned_hits"),
    ]
    assert attempts[0].reason == "not_established"
    assert attempts[0].pre_filter_candidate_count is None
    assert attempts[0].returned_hit_count == 0
    assert attempts[1].reason == "not_established"
    assert attempts[1].returned_hit_count == 1


@pytest.mark.asyncio
async def test_failover_trace_counts_real_constraint_filtering_before_next_provider(
    monkeypatch,
):
    async def _fake_read_url_text(url, *, headers, timeout_s):
        del url, headers, timeout_s
        return """
        <a class="result__a" href="https://example.gov/report">Gov Report</a>
        <a class="result__snippet">Official evidence</a>
        <a class="result__a" href="https://spam.example/buy">Buy Now</a>
        <a class="result__snippet">Coupon page</a>
        """

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )
    calls: list[str] = []
    policy = ProviderFailoverPolicy(
        [
            DuckDuckGoHtmlSearchProvider(endpoint="https://ddg.test/html/"),
            _RecordingWorkingProvider(calls),
        ],
    )

    provider_name, hits, error, attempts = await policy.search_with_attempts(
        "housing vouchers",
        constraints=SearchConstraints(allowed_domains=["elsewhere.gov"]),
        max_results=10,
        timeout_s=5,
    )

    assert calls == ["working"]
    assert provider_name == "working"
    assert error is None
    assert len(hits) == 1
    assert attempts[0].outcome == "all_candidates_filtered"
    assert attempts[0].reason == "all_candidates_filtered"
    assert attempts[0].raw_result_count is None
    assert attempts[0].pre_filter_candidate_count == 2
    assert attempts[0].eligible_candidate_count == 0
    assert attempts[0].returned_hit_count == 0
    assert attempts[0].constraint_rejection_counts == {"allowed_domain_mismatch": 2}
    assert attempts[1].reason == "not_established"


@pytest.mark.asyncio
async def test_failover_trace_preserves_exception_before_success():
    policy = ProviderFailoverPolicy([_FailingProvider(), _WorkingProvider()])

    provider_name, hits, error, attempts = await policy.search_with_attempts(
        "minimum wage",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
    )

    assert provider_name == "working"
    assert len(hits) == 1
    assert error is None
    assert [(item.provider, item.reason) for item in attempts] == [
        ("failing", "provider_error"),
        ("working", "not_established"),
    ]
    assert attempts[0].error == "provider_error"
    assert attempts[0].error_type == "provider_exception"


@pytest.mark.asyncio
async def test_failover_trace_preserves_normalization_rejection_before_next_provider(
    monkeypatch,
):
    async def _fake_read_url_text(url, *, headers, timeout_s):
        del url, headers, timeout_s
        return json.dumps({"web": {"results": [{"url": "javascript:unsafe"}]}})

    monkeypatch.setattr(
        "polisyos.scholar.search.providers._read_url_text",
        _fake_read_url_text,
    )
    calls: list[str] = []
    policy = ProviderFailoverPolicy(
        [
            BraveSearchProvider(api_key="test", endpoint="https://brave.test/search"),
            _RecordingWorkingProvider(calls),
        ],
    )

    provider_name, hits, error, attempts = await policy.search_with_attempts(
        "minimum wage",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
    )

    assert calls == ["working"]
    assert provider_name == "working"
    assert error is None
    assert len(hits) == 1
    assert attempts[0].outcome == "returned_no_hits"
    assert attempts[0].reason == "normalization_rejected_candidates"
    assert attempts[0].raw_result_count == 1
    assert attempts[0].pre_filter_candidate_count == 0
    assert attempts[0].normalization_rejection_counts == {"result_url_invalid": 1}
    assert attempts[1].reason == "not_established"


@pytest.mark.asyncio
async def test_legacy_search_keeps_public_provider_error_text():
    policy = ProviderFailoverPolicy([_FailingProvider()])

    provider_name, hits, error = await policy.search(
        "minimum wage",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
    )

    assert provider_name == "failing"
    assert hits == []
    assert error == "failing: boom"


class _DeadlineClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed", [0.25, 1.0, 2.0])
async def test_failover_checks_absolute_deadline_before_every_provider(monkeypatch, elapsed):
    clock = _DeadlineClock()
    calls: list[tuple[str, float]] = []

    class _First:
        name = "first"

        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append((self.name, timeout_s))
            clock.now += elapsed
            return []

    class _Second(_WorkingProvider):
        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append((self.name, timeout_s))
            return await super().search(
                query, constraints=constraints, max_results=max_results, timeout_s=timeout_s
            )

    monkeypatch.setattr(provider_module, "monotonic", clock, raising=False)
    policy = ProviderFailoverPolicy([_First(), _Second()])
    provider, hits, error, attempts = await policy.search_with_attempts(
        "minimum wage",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
        deadline=101.0,
    )

    if elapsed < 1.0:
        assert calls == [("first", 1.0), ("working", 0.75)]
        assert provider == "working"
        assert len(hits) == 1
        assert error is None
        assert [item.provider for item in attempts] == ["first", "working"]
    else:
        assert calls == [("first", 1.0)]
        assert provider == "first"
        assert hits == []
        assert error == "stopped:max_wall_time_s"
        assert [item.provider for item in attempts] == ["first"]
        assert attempts[0].reason == "not_established"


@pytest.mark.asyncio
async def test_failover_expired_deadline_does_not_fabricate_an_attempt(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(provider_module, "monotonic", lambda: 100.0, raising=False)
    policy = ProviderFailoverPolicy([_EmptyProvider(calls)])
    provider, hits, error, attempts = await policy.search_with_attempts(
        "minimum wage",
        constraints=SearchConstraints(),
        max_results=5,
        timeout_s=5,
        deadline=100.0,
    )
    assert provider == "empty"
    assert calls == []
    assert hits == []
    assert attempts == []
    assert error == "stopped:max_wall_time_s"


@pytest.mark.asyncio
@pytest.mark.parametrize("wall_budget", [0.01, 0.5])
async def test_failover_hard_timeout_cancels_attempt_and_keeps_allowed_fallback(wall_budget):
    cancelled: list[str] = []

    class _HangingProvider:
        name = "hanging"

        async def search(self, query, *, constraints, max_results, timeout_s):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(self.name)

    policy = ProviderFailoverPolicy([_HangingProvider(), _WorkingProvider()])
    async with asyncio.timeout(1):
        provider, hits, error, attempts = await policy.search_with_attempts(
            "minimum wage",
            constraints=SearchConstraints(),
            max_results=5,
            timeout_s=0.01,
            deadline=time.monotonic() + wall_budget,
        )
    assert cancelled == ["hanging"]
    assert attempts[0].outcome == "error"
    assert attempts[0].error_type == "timeout_error"
    if wall_budget == 0.5:
        assert provider == "working"
        assert len(hits) == 1
        assert error is None
        assert attempts[1].outcome == "returned_hits"
    else:
        assert provider == "hanging"
        assert hits == []
        assert error == "stopped:max_wall_time_s"
        assert len(attempts) == 1


@pytest.mark.asyncio
async def test_failover_caller_cancellation_does_not_start_fallback():
    started = asyncio.Event()
    calls: list[str] = []

    class _HangingProvider:
        name = "hanging"

        async def search(self, query, *, constraints, max_results, timeout_s):
            calls.append(self.name)
            started.set()
            await asyncio.Event().wait()

    policy = ProviderFailoverPolicy([_HangingProvider(), _RecordingWorkingProvider(calls)])
    task = asyncio.create_task(
        policy.search_with_attempts(
            "minimum wage",
            constraints=SearchConstraints(),
            max_results=5,
            timeout_s=5,
            deadline=time.monotonic() + 10,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["hanging"]
