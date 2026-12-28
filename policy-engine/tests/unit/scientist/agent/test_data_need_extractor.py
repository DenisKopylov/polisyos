from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("jax")

from polisyos.fabric.catalog.contract import DataContract, DataContractCollection, DataType
from polisyos.scientist.agent import DataNeedExtractionResult, DataNeedRegistryCoverage
from polisyos.scientist.agent.data_need_extractor import (
    LLMDataNeedExtractorAgent,
    MockDataNeedExtractorAgent,
    data_need_source_reference_is_current,
)
from polisyos.scientist.agent.protocols import ProblemFrame
from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient


def _run(coro):
    return asyncio.run(coro)


def _problem_frame(
    *,
    problem_statement: str = "Improve employment outcomes in 2024",
    goals: tuple[str, ...] = ("Increase employment",),
    success_criteria: dict[str, object] | None = None,
    context: dict[str, object] | None = None,
) -> ProblemFrame:
    return ProblemFrame(
        frame_id="frame-1",
        domain="economic",
        problem_statement=problem_statement,
        goals=goals,
        constraints=("Budget neutral",),
        success_criteria=success_criteria or {},
        assumptions=(),
        context=context or {},
    )


def _allow_metrics(agent: LLMDataNeedExtractorAgent, *metric_ids: str) -> None:
    class _Registry:
        def list_all(self) -> list[str]:
            return list(metric_ids)

        def __contains__(self, metric_id: object) -> bool:
            return metric_id in metric_ids

        def __len__(self) -> int:
            return len(metric_ids)

        def metric_ids_page(self, *, offset: int, limit: int) -> tuple[str, ...]:
            return tuple(metric_ids[offset : offset + limit])

    agent._registry = _Registry()


def _agent_with_registry(
    llm_client: object,
    curated_dir: Path,
    metric_ids: tuple[str, ...],
    **kwargs: object,
) -> LLMDataNeedExtractorAgent:
    contracts = [
        DataContract(
            metric_id=metric_id,
            display_name=metric_id.rsplit(".", maxsplit=1)[-1],
            description=f"Synthetic contract for {metric_id}",
            dtype=DataType.FLOAT,
            source_system="test",
        )
        for metric_id in metric_ids
    ]
    collection = DataContractCollection(contracts=contracts)
    (curated_dir / "data_contracts.json").write_text(collection.model_dump_json(), encoding="utf-8")
    return LLMDataNeedExtractorAgent(llm_client, curated_dir=curated_dir, **kwargs)


def test_extract_data_needs_json_parse_assertion_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(content='{"data_needs": []}')

    def _boom(payload):
        del payload
        raise AssertionError("json parser invariant failed")

    monkeypatch.setattr(
        "polisyos.scientist.agent.data_need_extractor.extract_llm_json_object",
        _boom,
    )

    agent = LLMDataNeedExtractorAgent(_FakeLLM())

    with pytest.raises(AssertionError, match="json parser invariant failed"):
        _run(agent.extract_data_needs(_problem_frame()))


def test_extract_data_needs_parse_error_raises_when_fallback_disallowed() -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(content="not json")

    agent = LLMDataNeedExtractorAgent(_FakeLLM(), allow_fallback=False)

    with pytest.raises(ValueError, match="llm_data_need_extraction_failed"):
        _run(agent.extract_data_needs(_problem_frame()))


def test_extract_data_needs_parses_think_prefixed_json() -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(
                content=(
                    '<think>data-need reasoning</think>{"data_needs":['
                    '{"metric":"tertiary_enrollment","source_excerpt":"tertiary enrollment",'
                    '"quality_min":0.7}]}'
                )
            )

    agent = LLMDataNeedExtractorAgent(_FakeLLM(), allow_fallback=False)
    _allow_metrics(agent, "tertiary_enrollment")
    needs = _run(
        agent.extract_data_needs(
            _problem_frame(problem_statement="Support tertiary enrollment in 2024")
        )
    )

    assert [need.metric for need in needs] == ["tertiary_enrollment"]
    assert needs[0].source_ref is not None
    assert needs[0].source_ref.source_kind == "problem_statement"
    assert needs[0].source_ref.binds_to("Support tertiary enrollment in 2024")
    assert not hasattr(needs[0], "source_excerpt")


def test_exact_registered_metric_after_first_prompt_page_is_resolved_against_registry(
    tmp_path: Path,
) -> None:
    metric_ids = tuple(f"catalog.metric_{index:03d}" for index in range(201))

    class _FakeLLM:
        async def generate(self, **kwargs):
            system = kwargs["system"]
            assert "Partial registry page: 1 of 201" in system
            assert "catalog.metric_200" not in system
            return SimpleNamespace(
                content=(
                    '{"data_needs":[{"metric":"catalog.metric_200","source_excerpt":"metric 200"}]}'
                )
            )

    agent = _agent_with_registry(
        _FakeLLM(),
        tmp_path,
        metric_ids,
        allow_fallback=False,
        metric_registry_page_size=1,
    )
    frame = _problem_frame(problem_statement="Use metric 200", goals=())

    result = _run(agent.extract_data_needs_with_coverage(frame))

    assert isinstance(result, DataNeedExtractionResult)
    assert [need.metric for need in result.needs] == [metric_ids[-1]]
    assert result.registry_coverage.status == "partial"
    assert result.registry_coverage.registry_count == 201
    assert result.registry_coverage.visible_count == 1


def test_extract_data_needs_rejects_a_metric_missing_from_the_real_registry(
    tmp_path: Path,
) -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(
                content=(
                    '{"data_needs":[{"metric":"catalog.metric_999","source_excerpt":"metric 999"}]}'
                )
            )

    agent = _agent_with_registry(
        _FakeLLM(),
        tmp_path,
        ("catalog.metric_000", "catalog.metric_001"),
        allow_fallback=False,
    )

    assert (
        _run(agent.extract_data_needs(_problem_frame(problem_statement="Use metric 999", goals=())))
        == []
    )


def test_extract_data_needs_reports_partial_inventory_under_small_request_budget(
    tmp_path: Path,
) -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            system = kwargs["system"]
            assert "Partial registry page: 1 of 3" in system
            assert "More registered IDs exist" in system
            return SimpleNamespace(content='{"data_needs":[]}')

    agent = _agent_with_registry(
        _FakeLLM(),
        tmp_path,
        ("catalog.metric_000", "catalog.metric_001", "catalog.metric_002"),
        allow_fallback=False,
    )
    frame = _problem_frame(
        problem_statement="Plan a metric review.",
        goals=(),
        context={"data_need_metric_registry_page_size": 1},
    )

    result = _run(agent.extract_data_needs_with_coverage(frame))

    assert result.needs == ()
    assert result.registry_coverage.status == "partial"
    assert result.registry_coverage.registry_count == 3
    assert result.registry_coverage.visible_count == 1
    assert result.registry_coverage.has_more
    assert result.registry_coverage.resource_limit is not None
    assert result.registry_coverage.resource_limit.effective == 1
    assert result.registry_coverage.resource_limit.limiting_sources == ("request",)
    overbudget_limit = result.registry_coverage.resource_limit.model_copy(update={"effective": 3})
    with pytest.raises(ValueError, match="data_need_registry_coverage_limit_invalid"):
        DataNeedRegistryCoverage(
            status="complete",
            registry_count=3,
            visible_count=3,
            resource_limit=overbudget_limit,
        )
    object.__setattr__(result.registry_coverage, "visible_count", 3)
    with pytest.raises(ValueError, match="partial_data_need_registry_coverage_mismatch"):
        result.registry_coverage.to_payload()


def test_full_prompt_page_stops_before_scanning_more_request_or_registry() -> None:
    class _Registry:
        def __len__(self) -> int:
            return 2

        def __contains__(self, metric_id: object) -> bool:
            if metric_id == "catalog.metric_202":
                raise AssertionError("request_scan_continued_after_prompt_page_filled")
            return metric_id == "catalog.metric_201"

        def metric_ids_page(self, *, offset: int, limit: int) -> tuple[str, ...]:
            del offset, limit
            raise AssertionError("registry_page_read_after_prompt_page_filled")

    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(content='{"data_needs":[]}')

    agent = LLMDataNeedExtractorAgent(_FakeLLM(), allow_fallback=False, metric_registry_page_size=1)
    agent._registry = _Registry()
    frame = _problem_frame(
        problem_statement="Use catalog.metric_201 and catalog.metric_202.", goals=()
    )

    result = _run(agent.extract_data_needs_with_coverage(frame))

    assert result.registry_coverage.status == "partial"
    assert result.registry_coverage.visible_count == 1


def test_extract_data_needs_empty_result_is_an_unresolved_candidate_set() -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(content='{"data_needs": []}')

    agent = LLMDataNeedExtractorAgent(_FakeLLM(), allow_fallback=False)

    assert _run(agent.extract_data_needs(_problem_frame())) == []


def test_extract_data_needs_missing_llm_raises_when_fallback_disallowed() -> None:
    agent = LLMDataNeedExtractorAgent(None, allow_fallback=False)

    with pytest.raises(RuntimeError, match="data_need_extractor_llm_unavailable"):
        _run(agent.extract_data_needs(_problem_frame()))


def test_mock_extractor_maps_explicit_english_and_russian_metrics_without_defaulting() -> None:
    english_text = "Nominal GDP at current prices in 2024"
    english = _run(
        MockDataNeedExtractorAgent().extract_data_needs(
            _problem_frame(problem_statement=english_text, goals=())
        )
    )
    russian_text = "Рівень безробіття в Україні у 2024 році"
    russian = _run(
        MockDataNeedExtractorAgent().extract_data_needs(
            _problem_frame(problem_statement=russian_text, goals=())
        )
    )
    ambiguous = _run(
        MockDataNeedExtractorAgent().extract_data_needs(
            _problem_frame(
                problem_statement="From a 40% baseline, increase the outcome by 10%",
                goals=(),
            )
        )
    )

    assert [need.metric for need in english] == ["us.macro.gdp_nominal"]
    assert [need.metric for need in russian] == ["us.macro.unemployment_rate"]
    assert all(need.source_ref is not None for need in (*english, *russian))
    assert english[0].source_ref is not None
    assert english[0].source_ref.binds_to(english_text)
    assert russian[0].source_ref is not None
    assert russian[0].source_ref.binds_to(russian_text)
    assert ambiguous == []


@pytest.mark.parametrize(
    ("source", "metric_excerpts"),
    [
        (
            "Nominal GDP in Ukraine from 2010 to 2020 and unemployment rate in EU "
            "from 2021 to 2024, quarterly.",
            ("Nominal GDP", "unemployment rate"),
        ),
        (
            "Номинальный ВВП в Украине с 2010 по 2020 год, а уровень безработицы в \u0415\u0421 "
            "с 2021 по 2024 год, ежеквартально.",
            ("Номинальный ВВП", "уровень безработицы"),
        ),
    ],
)
def test_mock_extractor_keeps_scope_modifiers_with_each_metric_clause(
    source: str,
    metric_excerpts: tuple[str, str],
) -> None:
    needs = _run(
        MockDataNeedExtractorAgent().extract_data_needs(
            _problem_frame(
                problem_statement=source,
                goals=(),
                context={"nl_provenance": {"raw_request": source}},
            )
        )
    )

    assert [
        (need.metric, need.geography, need.time_start, need.time_end, need.granularity)
        for need in needs
    ] == [
        ("us.macro.gdp_nominal", "UKR", "2010", "2020", "unspecified"),
        ("us.macro.unemployment_rate", "EU*", "2021", "2024", "quarterly"),
    ]
    assert all(need.source_ref is not None for need in needs)
    assert all(need.source_ref is not None and need.source_ref.binds_to(source) for need in needs)
    assert [excerpt for excerpt in metric_excerpts if excerpt in source] == list(metric_excerpts)


@pytest.mark.parametrize(
    ("source", "metric_excerpts"),
    [
        (
            "Nominal GDP in Ukraine from 2010 to 2020 and unemployment rate in EU "
            "from 2021 to 2024, quarterly.",
            ("Nominal GDP", "unemployment rate"),
        ),
        (
            "Номинальный ВВП в Украине с 2010 по 2020 год, а уровень безработицы в \u0415\u0421 "
            "с 2021 по 2024 год, ежеквартально.",
            ("Номинальный ВВП", "уровень безработицы"),
        ),
    ],
)
def test_llm_scope_guesses_are_replaced_by_each_metric_source_clause(
    source: str,
    metric_excerpts: tuple[str, str],
) -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "data_needs": [
                            {
                                "metric": "us.macro.gdp_nominal",
                                "source_excerpt": metric_excerpts[0],
                                "geography": "EU*",
                                "time_start": "2021",
                                "time_end": "2024",
                                "granularity": "quarterly",
                            },
                            {
                                "metric": "us.macro.unemployment_rate",
                                "source_excerpt": metric_excerpts[1],
                                "geography": "UKR",
                                "time_start": "2010",
                                "time_end": "2020",
                                "granularity": "monthly",
                            },
                        ]
                    }
                )
            )

    agent = LLMDataNeedExtractorAgent(_FakeLLM(), allow_fallback=False)
    _allow_metrics(agent, "us.macro.gdp_nominal", "us.macro.unemployment_rate")
    needs = _run(
        agent.extract_data_needs(
            _problem_frame(
                problem_statement=source,
                goals=(),
                context={"nl_provenance": {"raw_request": source}},
            )
        )
    )

    assert [
        (need.metric, need.geography, need.time_start, need.time_end, need.granularity)
        for need in needs
    ] == [
        ("us.macro.gdp_nominal", "UKR", "2010", "2020", "unspecified"),
        ("us.macro.unemployment_rate", "EU*", "2021", "2024", "quarterly"),
    ]


def test_llm_extractor_preserves_conflicting_goals_and_returns_only_bound_shared_need() -> None:
    source = "Unemployment rate is 40%. Increase by 10%."
    goals = (
        "Increase the unemployment rate by 10% relative to baseline.",
        "Increase the unemployment rate by 10 percentage points.",
    )

    class _FakeLLM:
        calls: list[dict[str, object]] = []

        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                content=(
                    '{"data_needs":[{"metric":"us.macro.unemployment_rate",'
                    '"source_excerpt":"Unemployment rate","quality_min":0.42,'
                    '"purpose":"compare both candidate interpretations"}]}'
                )
            )

    llm = _FakeLLM()
    agent = LLMDataNeedExtractorAgent(llm, allow_fallback=False)
    _allow_metrics(agent, "us.macro.unemployment_rate")
    frame = _problem_frame(
        problem_statement="Unemployment rate is 40%.",
        goals=goals,
        success_criteria={
            "unresolved_interpretation": {
                "relative_target": "44%",
                "percentage_point_target": "50%",
                "selected": None,
            }
        },
        context={"nl_provenance": {"raw_request": source}},
    )

    needs = _run(agent.extract_data_needs(frame))

    assert len(needs) == 1
    assert needs[0].metric == "us.macro.unemployment_rate"
    assert needs[0].quality_min == 0.6
    assert needs[0].source_ref is not None
    assert needs[0].source_ref.source_kind == "request_text"
    assert needs[0].source_ref.binds_to(source)
    assert not hasattr(needs[0], "source_excerpt")
    payload = json.loads(llm.calls[0]["user"])
    assert payload["goals"] == list(goals)
    assert payload["success_criteria"]["unresolved_interpretation"]["selected"] is None
    assert "Return no data need" in llm.calls[0]["system"]
    assert "choose the closest metric" not in llm.calls[0]["system"]


@pytest.mark.parametrize(
    "source",
    [
        "Nominal GDP is 40%.",
        "Номинальный ВВП составляет 40%.",
    ],
)
def test_false_quote_cannot_create_a_need_for_an_unrelated_registered_metric(source: str) -> None:
    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(
                content=(
                    '{"data_needs":[{"metric":"us.macro.gdp_nominal",'
                    '"source_excerpt":"40%","quality_min":0.6}]}'
                )
            )

    frame = _problem_frame(
        problem_statement=source,
        goals=(),
        context={"nl_provenance": {"raw_request": source}},
    )
    agent = LLMDataNeedExtractorAgent(_FakeLLM(), allow_fallback=False)
    _allow_metrics(agent, "us.macro.gdp_nominal")

    assert _run(agent.extract_data_needs(frame)) == []


def test_simulated_gateway_uses_only_explicit_metric_phrases() -> None:
    source = "Nominal GDP in Ukraine in 2024"
    simulator = SimulatedGatewayLLMClient(model="simulated-qwen")
    agent = LLMDataNeedExtractorAgent(simulator, allow_fallback=False)
    _allow_metrics(agent, "us.macro.gdp_nominal", "agent.income.salary")
    frame = _problem_frame(
        problem_statement=source,
        goals=(),
        context={"nl_provenance": {"raw_request": source}},
    )

    needs = _run(agent.extract_data_needs(frame))
    unresolved = _run(
        agent.extract_data_needs(
            _problem_frame(
                problem_statement="Design a resilient MSME support policy.",
                goals=(),
                context={
                    "nl_provenance": {"raw_request": "Design a resilient MSME support policy."}
                },
            )
        )
    )

    assert [need.metric for need in needs] == ["us.macro.gdp_nominal"]
    assert needs[0].source_ref is not None and needs[0].source_ref.binds_to(source)
    assert needs[0].geography == "UKR"
    assert needs[0].time_start == needs[0].time_end == "2024"
    assert unresolved == []


def test_source_reference_is_rechecked_against_the_current_frame() -> None:
    source = "Nominal GDP in 2024"
    frame = _problem_frame(
        problem_statement=source,
        goals=(),
        context={"nl_provenance": {"raw_request": source}},
    )
    spec = _run(MockDataNeedExtractorAgent().extract_data_needs(frame))[0]
    assert spec.source_ref is not None
    assert data_need_source_reference_is_current(frame, spec.source_ref)

    changed_frame = replace(
        frame,
        context={"nl_provenance": {"raw_request": "Real GDP in 2024"}},
    )

    assert not data_need_source_reference_is_current(changed_frame, spec.source_ref)


def test_catalog_match_does_not_raise_the_requested_quality_threshold() -> None:
    class _CatalogThatMustNotPromote:
        def find_by_polisyos_metric(self, metric, *, top_k):
            del metric, top_k
            raise AssertionError("catalog presence is not source support")

    class _FakeLLM:
        async def generate(self, **kwargs):
            del kwargs
            return SimpleNamespace(
                content=(
                    '{"data_needs":[{"metric":"us.macro.unemployment_rate",'
                    '"source_excerpt":"Unemployment rate","quality_min":0.42}]}'
                )
            )

    agent = LLMDataNeedExtractorAgent(
        _FakeLLM(),
        dataset_catalog=_CatalogThatMustNotPromote(),
        allow_fallback=False,
    )
    _allow_metrics(agent, "us.macro.unemployment_rate")

    needs = _run(
        agent.extract_data_needs(_problem_frame(problem_statement="Unemployment rate in 2024"))
    )

    assert [need.quality_min for need in needs] == [0.6]
