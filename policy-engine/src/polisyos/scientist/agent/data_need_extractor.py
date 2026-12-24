"""DataNeedExtractor agent implementations (mock + LLM)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from polisyos.common.logger import get_logger
from polisyos.common.serialization import extract_llm_json_object
from polisyos.core.contracts import DataNeedSourceRefV1
from polisyos.fabric.catalog.registry import DataContractRegistry
from polisyos.scientist.agent.prompts import get_data_need_extractor_prompt
from polisyos.scientist.agent.protocols import DataNeedExtractorAgent, DataNeedSpec, ProblemFrame
from polisyos.scientist.orchestration.llm import TracedLLMClient

logger = get_logger(__name__)

_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_METRIC_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("nominal gross domestic product", "us.macro.gdp_nominal"),
    ("gross domestic product at current prices", "us.macro.gdp_nominal"),
    ("nominal gdp", "us.macro.gdp_nominal"),
    ("gdp at current prices", "us.macro.gdp_nominal"),
    ("номінальний ввп", "us.macro.gdp_nominal"),
    ("номинальный ввп", "us.macro.gdp_nominal"),
    ("ввп за поточними цінами", "us.macro.gdp_nominal"),
    ("unemployment rate", "us.macro.unemployment_rate"),
    ("rate of unemployment", "us.macro.unemployment_rate"),
    ("рівень безробіття", "us.macro.unemployment_rate"),
    ("уровень безработицы", "us.macro.unemployment_rate"),
    ("salary", "agent.income.salary"),
    ("wage", "agent.income.salary"),
    ("зарплата", "agent.income.salary"),
)
_DATA_NEED_PARSE_ERRORS = (
    json.JSONDecodeError,
    TypeError,
    ValueError,
)
_SCOPE_SENTENCE_BOUNDARY_RE = re.compile(r"[.!?;\r\n]+")
_SCOPE_CONNECTOR_RE = re.compile(
    r"\b(?:and|while|whereas|but|и|та|але|а|однако)\b",
    flags=re.IGNORECASE,
)
_SCOPE_GEO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "UKR",
        re.compile(r"\bukraine\b|украин(?:а|ы|е|у|ой)|україн(?:а|и|\u0456|у)", re.IGNORECASE),
    ),
    (
        "EU*",
        re.compile(
            r"\b(?:eu|european union|ес)\b|евросоюз|европейск(?:ий союз|о\u0433о союза)|"
            r"\bєс\b|європейськ(?:ий союз|о\u0433о союзу)",
            re.IGNORECASE,
        ),
    ),
    ("USA", re.compile(r"\b(?:usa|united states|u\.s\.)\b|\bсша\b", re.IGNORECASE)),
)
_SCOPE_GRANULARITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "annual",
        re.compile(
            r"\b(?:annual(?:ly)?|yearly|each year|per year)\b|ежегодн\w*|щорічн\w*",
            re.IGNORECASE,
        ),
    ),
    (
        "quarterly",
        re.compile(
            r"\b(?:quarterly|each quarter|per quarter)\b|ежеквартальн\w*|"
            r"щоквартальн\w*|поквартальн\w*",
            re.IGNORECASE,
        ),
    ),
    (
        "monthly",
        re.compile(
            r"\b(?:monthly|each month|per month)\b|ежемесячн\w*|щомісячн\w*",
            re.IGNORECASE,
        ),
    ),
    (
        "daily",
        re.compile(
            r"\b(?:daily|each day|per day)\b|ежедневн\w*|щоденн\w*",
            re.IGNORECASE,
        ),
    ),
)


def _problem_frame_source_texts(
    problem_frame: ProblemFrame,
) -> tuple[tuple[str, int | None, str], ...]:
    """Return source text owners in precedence order without flattening their roles."""

    provenance = problem_frame.context.get("nl_provenance")
    if isinstance(provenance, Mapping):
        raw_request = provenance.get("raw_request")
        if isinstance(raw_request, str) and raw_request.strip():
            return (("request_text", None, raw_request),)
    sources: list[tuple[str, int | None, str]] = [
        ("problem_statement", None, problem_frame.problem_statement)
    ]
    sources.extend(("goal", index, value) for index, value in enumerate(problem_frame.goals))
    sources.extend(
        ("constraint", index, value) for index, value in enumerate(problem_frame.constraints)
    )
    sources.extend(
        ("assumption", index, value) for index, value in enumerate(problem_frame.assumptions)
    )
    return tuple((kind, index, text) for kind, index, text in sources if text.strip())


def _source_ref_for_excerpt(
    problem_frame: ProblemFrame,
    source_excerpt: object,
) -> DataNeedSourceRefV1 | None:
    """Bind an exact quote to one source span and return no copied private text."""

    if not isinstance(source_excerpt, str) or not source_excerpt.strip():
        return None
    matches: list[tuple[str, int | None, str, int]] = []
    for source_kind, source_index, source_text in _problem_frame_source_texts(problem_frame):
        starts = [match.start() for match in re.finditer(re.escape(source_excerpt), source_text)]
        matches.extend((source_kind, source_index, source_text, start) for start in starts)
    if len(matches) != 1:
        return None
    source_kind, source_index, source_text, offset_start = matches[0]
    offset_end = offset_start + len(source_excerpt)
    return DataNeedSourceRefV1(
        source_kind=source_kind,
        source_index=source_index,
        source_sha256=f"sha256:{hashlib.sha256(source_text.encode('utf-8')).hexdigest()}",
        span_sha256=f"sha256:{hashlib.sha256(source_excerpt.encode('utf-8')).hexdigest()}",
        offset_start=offset_start,
        offset_end=offset_end,
    )


def _metric_source_anchor_spans(source_text: str) -> tuple[tuple[int, int, str], ...]:
    """Return metric mention spans, merging overlapping aliases for one metric."""

    spans = sorted(
        (match.start(), match.end(), metric_id)
        for keyword, metric_id in _METRIC_KEYWORDS
        for match in re.finditer(re.escape(keyword), source_text, flags=re.IGNORECASE)
    )
    merged: list[tuple[int, int, str]] = []
    for start, end, metric_id in spans:
        if merged and merged[-1][2] == metric_id and start <= merged[-1][1]:
            previous_start, previous_end, _ = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end), metric_id)
        else:
            merged.append((start, end, metric_id))
    return tuple(merged)


def _source_clause_for_ref(
    problem_frame: ProblemFrame,
    source_ref: DataNeedSourceRefV1,
) -> str | None:
    """Select only the source clause attached to one metric mention."""

    source_text = next(
        (
            text
            for source_kind, source_index, text in _problem_frame_source_texts(problem_frame)
            if (source_kind, source_index) == (source_ref.source_kind, source_ref.source_index)
            and source_ref.binds_to(text)
        ),
        None,
    )
    if source_text is None:
        return None

    sentence_start = max(
        (
            match.end()
            for match in _SCOPE_SENTENCE_BOUNDARY_RE.finditer(
                source_text, 0, source_ref.offset_start
            )
        ),
        default=0,
    )
    sentence_end_match = _SCOPE_SENTENCE_BOUNDARY_RE.search(source_text, source_ref.offset_end)
    sentence_end = (
        sentence_end_match.start() if sentence_end_match is not None else len(source_text)
    )
    anchors = tuple(
        span
        for span in _metric_source_anchor_spans(source_text)
        if span[0] >= sentence_start and span[1] <= sentence_end
    )
    target = next(
        (
            span
            for span in anchors
            if span[0] <= source_ref.offset_start and source_ref.offset_end <= span[1]
        ),
        None,
    )
    if target is None:
        return None

    previous = next((span for span in reversed(anchors) if span[1] <= target[0]), None)
    following = next((span for span in anchors if span[0] >= target[1]), None)
    clause_start = sentence_start
    if previous is not None:
        between = source_text[previous[1] : target[0]]
        connectors = tuple(_SCOPE_CONNECTOR_RE.finditer(between))
        commas = tuple(re.finditer(r",", between))
        clause_start = previous[1] + (
            connectors[-1].end() if connectors else commas[-1].end() if commas else 0
        )

    clause_end = sentence_end
    if following is not None:
        between = source_text[target[1] : following[0]]
        connectors = tuple(_SCOPE_CONNECTOR_RE.finditer(between))
        commas = tuple(re.finditer(r",", between))
        clause_end = target[1] + (
            connectors[0].start() if connectors else commas[-1].start() if commas else len(between)
        )

    return source_text[clause_start:clause_end].strip(" \t,:—–-") or None


def _source_bound_qualifiers(
    problem_frame: ProblemFrame,
    source_ref: DataNeedSourceRefV1,
) -> tuple[str | None, str | None, str | None, str]:
    """Resolve scope only from the metric's own source clause; leave ambiguity open."""

    clause = _source_clause_for_ref(problem_frame, source_ref)
    if clause is None:
        return None, None, None, "unspecified"

    geographies = {code for code, pattern in _SCOPE_GEO_PATTERNS if pattern.search(clause)}
    geography = next(iter(geographies)) if len(geographies) == 1 else None
    years = [int(match.group(0)) for match in _YEAR_RE.finditer(clause)]
    time_start = str(min(years)) if years else None
    time_end = str(max(years)) if years else None
    granularities = {
        granularity
        for granularity, pattern in _SCOPE_GRANULARITY_PATTERNS
        if pattern.search(clause)
    }
    granularity = next(iter(granularities)) if len(granularities) == 1 else "unspecified"
    return geography, time_start, time_end, granularity


def _metric_supported_by_excerpt(metric_id: str, source_excerpt: str) -> bool:
    """Require a canonical metric phrase or a known explicit alias in the quote."""

    normalized_excerpt = " ".join(re.sub(r"[^\w]+", " ", source_excerpt.casefold()).split())
    for keyword, candidate_id in _METRIC_KEYWORDS:
        if candidate_id == metric_id:
            normalized_keyword = " ".join(re.sub(r"[^\w]+", " ", keyword.casefold()).split())
            if normalized_keyword in normalized_excerpt:
                return True
    metric_phrase = metric_id.rsplit(".", 1)[-1].replace("_", " ").casefold()
    return bool(metric_phrase and metric_phrase in normalized_excerpt)


def data_need_source_reference_is_current(
    problem_frame: ProblemFrame,
    source_ref: DataNeedSourceRefV1 | None,
) -> bool:
    """Check a need locator against the exact currently held ProblemFrame text."""

    if source_ref is None:
        return False
    for source_kind, source_index, source_text in _problem_frame_source_texts(problem_frame):
        if (source_kind, source_index) == (source_ref.source_kind, source_ref.source_index):
            return source_ref.binds_to(source_text)
    return False


class MockDataNeedExtractorAgent:
    """Deterministic extractor that emits only explicit metric candidates."""

    async def extract_data_needs(self, problem_frame: ProblemFrame) -> list[DataNeedSpec]:
        needs: list[DataNeedSpec] = []
        seen_metrics: set[str] = set()
        for keyword, metric_id in _METRIC_KEYWORDS:
            if metric_id in seen_metrics:
                continue
            source_ref = _source_ref_for_keyword(problem_frame, keyword)
            if source_ref is None:
                continue
            seen_metrics.add(metric_id)
            geography, time_start, time_end, granularity = _source_bound_qualifiers(
                problem_frame, source_ref
            )
            needs.append(
                DataNeedSpec(
                    metric=metric_id,
                    source_ref=source_ref,
                    geography=geography,
                    time_start=time_start,
                    time_end=time_end,
                    granularity=granularity,
                    quality_min=0.6,
                    purpose="policy_drafting",
                )
            )
        return needs


def _source_ref_for_keyword(
    problem_frame: ProblemFrame,
    keyword: str,
) -> DataNeedSourceRefV1 | None:
    """Resolve one deterministic keyword to a unique exact source excerpt."""

    occurrences: list[str] = []
    for _, _, source_text in _problem_frame_source_texts(problem_frame):
        for match in re.finditer(re.escape(keyword), source_text, flags=re.IGNORECASE):
            occurrences.append(source_text[match.start() : match.end()])
    if len(occurrences) != 1:
        return None
    return _source_ref_for_excerpt(problem_frame, occurrences[0])


class LLMDataNeedExtractorAgent:
    """LLM-backed extractor with strict JSON output contract."""

    def __init__(
        self,
        llm_client: Any,
        *,
        model_name: str | None = None,
        curated_dir: Path = Path("data/curated"),
        dataset_catalog: object | None = None,
        allow_fallback: bool = True,
    ) -> None:
        if llm_client is not None and not isinstance(llm_client, TracedLLMClient):
            self._llm = TracedLLMClient(llm_client, model_name=model_name)
        else:
            self._llm = llm_client
        self._fallback = MockDataNeedExtractorAgent()
        self._allow_fallback = allow_fallback
        self._registry = DataContractRegistry(curated_dir=curated_dir, strict=False)
        del dataset_catalog  # Retained for callers; catalog hits are not request evidence.

    async def extract_data_needs(self, problem_frame: ProblemFrame) -> list[DataNeedSpec]:
        if self._llm is None:
            if not self._allow_fallback:
                raise RuntimeError("data_need_extractor_llm_unavailable")
            fallback = await self._fallback.extract_data_needs(problem_frame)
            return self._filter_registered_metrics(fallback)

        metric_ids = self._registry.list_all()[:200]
        allowed_metric_ids = set(metric_ids)
        prompt = get_data_need_extractor_prompt(metric_ids=metric_ids)
        payload = {
            "frame_id": problem_frame.frame_id,
            "domain": problem_frame.domain,
            "problem_statement": problem_frame.problem_statement,
            "goals": list(problem_frame.goals),
            "constraints": list(problem_frame.constraints),
            "success_criteria": problem_frame.success_criteria,
            "assumptions": list(problem_frame.assumptions),
            "context": problem_frame.context,
        }
        response = await self._llm.generate(
            system=prompt,
            user=json.dumps(payload, ensure_ascii=True, indent=2),
            response_format={"type": "json_object"},
        )
        content = response.content if hasattr(response, "content") else str(response)
        try:
            data = extract_llm_json_object(content)
            rows = data.get("data_needs")
            if not isinstance(rows, list):
                raise ValueError("`data_needs` must be a list")
            needs: list[DataNeedSpec] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                metric = str(row.get("metric", "")).strip()
                source_excerpt = row.get("source_excerpt")
                source_ref = _source_ref_for_excerpt(problem_frame, source_excerpt)
                if (
                    not metric
                    or metric not in allowed_metric_ids
                    or source_ref is None
                    or not isinstance(source_excerpt, str)
                    or not _metric_supported_by_excerpt(metric, source_excerpt)
                ):
                    continue
                geography, time_start, time_end, granularity = _source_bound_qualifiers(
                    problem_frame, source_ref
                )
                needs.append(
                    DataNeedSpec(
                        metric=metric,
                        source_ref=source_ref,
                        geography=geography,
                        time_start=time_start,
                        time_end=time_end,
                        granularity=granularity,
                        quality_min=0.6,
                        purpose=_opt_string(row.get("purpose")) or "policy_drafting",
                    )
                )
            if needs:
                return needs
            if not self._allow_fallback:
                return []
        except _DATA_NEED_PARSE_ERRORS as exc:
            if not self._allow_fallback:
                raise ValueError("llm_data_need_extraction_failed") from exc
            logger.debug("Falling back to mock data-need extraction after parse error: %s", exc)
        if not self._allow_fallback:
            return []
        fallback = await self._fallback.extract_data_needs(problem_frame)
        return self._filter_registered_metrics(fallback)

    def _filter_registered_metrics(self, needs: list[DataNeedSpec]) -> list[DataNeedSpec]:
        """Keep fallback suggestions that resolve to a registered metric contract."""

        allowed_metric_ids = set(self._registry.list_all())
        return [need for need in needs if need.metric in allowed_metric_ids]


def _opt_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _verify_protocol() -> None:
    agent = MockDataNeedExtractorAgent()
    if not isinstance(agent, DataNeedExtractorAgent):
        raise TypeError("MockDataNeedExtractorAgent does not implement DataNeedExtractorAgent")


_verify_protocol()


__all__ = [
    "LLMDataNeedExtractorAgent",
    "MockDataNeedExtractorAgent",
    "data_need_source_reference_is_current",
]
