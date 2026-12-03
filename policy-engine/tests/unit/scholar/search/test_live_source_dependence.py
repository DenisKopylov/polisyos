"""Replay actual Scholar research checkpoints against exact fetched bytes."""

from __future__ import annotations

from hashlib import sha256
from urllib.parse import urlparse

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scholar._impl import evidence
from polisyos.scholar.api import ScholarService
from polisyos.scholar.search.fetcher import _extract_title_and_text
from polisyos.scholar.search.models import (
    FetchResult,
    SearchBudgetControls,
    SearchConstraints,
    WebSearchHit,
)
from polisyos.scholar.search.providers import ProviderFailoverPolicy
from polisyos.scholar.search.service import ScholarDeepSearchService

_CLAIM = "credit grants increased firm survival"
_ORIGINS = {
    "preprint": ("cohort-a",),
    "article": ("cohort-a", "cohort-b"),
    "reprint": ("cohort-b",),
    "next_version": ("cohort-b",),
    "independent": ("cohort-c",),
    "model_1": ("model-a",),
    "model_2": ("model-b",),
}


class _LocalPublicationIndex:
    name = "bounded-publication-index"

    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    async def search(self, query, *, constraints, max_results, timeout_s):
        return [
            WebSearchHit(
                url=f"https://research.example/{name}",
                title=name,
                provider=self.name,
                query=query,
                rank=idx,
                source_type="model_output" if name.startswith("model") else "academic",
                dataset_ids=list(_ORIGINS[name]),
            )
            for idx, name in enumerate(self.names[:max_results])
        ]


async def _fetch_local_publication(url, *, cache, source_type_hint, **_kwargs):
    name = urlparse(url).path.removeprefix("/")
    # Distinct bytes and publication IDs even for publications of the same study.
    raw = f"<article><h1>{name}</h1><p>{_CLAIM}. DOI example/{name}.</p></article>".encode()
    mime = "text/html"
    title, text = _extract_title_and_text(raw, mime=mime, final_url=url)
    result = FetchResult(
        url=url,
        final_url=url,
        title=title,
        text=text,
        content_type=mime,
        source_type=source_type_hint,
        content_sha256=sha256(raw).hexdigest(),
    )
    cache.put(result, raw_bytes=raw)
    return result


@pytest.mark.asyncio
async def test_stock_job_replays_source_clusters_and_unknown_ancestry(monkeypatch, tmp_path):
    monkeypatch.setattr("polisyos.scholar.search.service.fetch_open_page", _fetch_local_publication)
    cas = FileSystemCAS(tmp_path / "cas")

    def read(job_id):
        return ScholarService(fact_log_root=tmp_path / "events").read_current_support(
            FileSystemCAS(cas.root), job_id
        )

    async def run(names: tuple[str, ...]):
        provider = _LocalPublicationIndex(names)
        runner = ScholarService(
            fact_log_root=tmp_path / "events",
            web_search_service=ScholarDeepSearchService(
                provider_policy=ProviderFailoverPolicy([provider]), cas=cas
            ),
        )
        job_id = runner.submit(
            cas,
            question=_CLAIM,
            claim_texts=[_CLAIM],
            constraints=SearchConstraints(allowed_domains=["research.example"]),
            budgets=SearchBudgetControls(
                max_search_queries=1, max_fetch_pages=len(names), max_depth=1
            ),
        )
        status = await runner.wait(cas, job_id)
        assert status.status == "completed", status.error
        return job_id, read(job_id)

    cohort = ("preprint", "article", "reprint")
    _, base = await run(cohort)
    assert len(base["dependence_records"]) == 1
    assert base["dependence_records"][0]["raw_source_count"] == 3
    assert base["support_links"][0]["effective_support_count"] == 1

    _, repeated = await run((*cohort, "next_version", "model_1", "model_2"))
    assert repeated["support_links"][0]["raw_support_count"] == 6
    assert repeated["support_links"][0]["effective_support_count"] == 1
    assert (
        repeated["support_links"][0]["independence_status"]
        == base["support_links"][0]["independence_status"]
        == "declared_ancestry_resolved"
    )

    _, expanded = await run((*cohort, "independent"))
    assert expanded["support_links"][0]["effective_support_count"] == 2
    assert sorted(row["raw_source_count"] for row in expanded["dependence_records"]) == [1, 3]

    # Disable ancestry consumption, keeping provider metadata, raw bytes,
    # publication IDs and report schema unchanged.
    with monkeypatch.context() as removal:
        removal.setattr(evidence, "_has_study_ancestry", lambda _source: False)
        removed_job, removed = await run(cohort)
    assert {row["source_id"]: row["raw_artifact_ref"] for row in base["selected_sources"]} == {
        row["source_id"]: row["raw_artifact_ref"] for row in removed["selected_sources"]
    }
    assert [row["dataset_ids"] for row in base["selected_sources"]] == [
        row["dataset_ids"] for row in removed["selected_sources"]
    ]
    assert removed["support_links"][0]["raw_support_count"] == 3
    assert removed["support_links"][0]["effective_support_count"] == 0
    assert removed["support_links"][0]["independence_status"] == "overlap_unknown"
    assert all(row["ancestry_status"] == "unknown" for row in removed["dependence_records"])
    with pytest.raises(ValueError, match="scholar_support_dependency_replay_mismatch"):
        read(removed_job)
