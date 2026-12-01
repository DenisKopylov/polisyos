"""Shared deterministic SPO text helpers and their pattern definitions."""

from __future__ import annotations

import re
from collections.abc import Iterable

from polisyos.data_forge.domains.legal.batch.canonicalizers import (
    canonicalize_action,
    canonicalize_norm_type,
    extract_thresholds_from_text,
)
from polisyos.data_forge.domains.legal.contracts import SPOCandidate

_ARTICLE_PREFIX_RE = re.compile(
    r"^\s*(?:стаття|article)\s+[\dIVXLCА-Яа-яіїєґ.\-]+\s*[.)]?\s*",
    re.IGNORECASE,
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-ZА-ЯІЇЄҐ])")

_CLAUSE_SPLIT_RE = re.compile(r"\s*;\s+|\s*:\s+(?=[A-ZА-ЯІЇЄҐ])")

_INLINE_SUBCLAUSE_SPLIT_RE = re.compile(r"\s+(?=\d+\.\d+\.\s+)")

_ADVERSATIVE_CLAUSE_SPLIT_RE = re.compile(
    r"\s*,\s+(?=(?:а|але)\s+[^,]{2,180}\s+"
    r"(?:покрива(?:ється|ються)|віднос(?:иться|яться)|можна|необхідно|потрібно|слід|"
    r"повинен|повинна|повинні|має|мають|не\s+має|не\s+мають|зобов))",
    re.IGNORECASE,
)

_CONSTITUTIONAL_TITLE_RE = re.compile(r"конституц", re.IGNORECASE)

_CODE_TITLE_RE = re.compile(r"кодекс", re.IGNORECASE)

_BASIC_LAW_TITLE_RE = re.compile(r"основи\s+законодавства", re.IGNORECASE)

_APPLICATION_BULLET_RE = re.compile(
    r"^\s*(?:[-\u2013\u2014\u2022]|\d+[.)])?\s*"
    r"(?P<lemma>виконувати|забезпечувати|сплатити|сплачувати|подати|подавати|надати|надавати|"
    r"повідомити|повідомляти|дотримуватися|зберігати|здійснювати|використовувати|"
    r"одержати|одержувати)\s+"
    r"(?P<object>[^.;]{4,240})",
    re.IGNORECASE,
)

_APPLICATION_LEAD_RE = re.compile(
    r"^\s*(?:\d+[.)]\s*)?(?:заявник|заявники|заява|заяви|до\s+заяви|подається|подаються|"
    r"надається|надаються|додається|додаються|можна\s+подати|необхідно\s+(?:подати|надати|"
    r"вказати|зазначити)|слід\s+(?:подати|надати|зазначити))\b",
    re.IGNORECASE,
)

_APPLICATION_IMPERSONAL_REQUIRE_RE = re.compile(
    r"(?P<lemma>необхідно|потрібно|слід)\s+"
    r"(?P<object>(?:подати|надати|вказати|зазначити|пояснити|додати|підтвердити|"
    r"дотримуватися|сплатити|розкрити)[^.]{3,260})",
    re.IGNORECASE,
)

_APPLICATION_IMPERSONAL_PERMISSION_RE = re.compile(
    r"(?P<lemma>можна)\s+"
    r"(?P<object>(?:подати|подавати|надати|надавати|посилатись|посилатися|"
    r"зазначити|додати)[^.]{3,260})",
    re.IGNORECASE,
)

_FORM_SECTION_HEADER_RE = re.compile(
    r"^(?:вимоги\s+щодо|порядок\s+подання|перелік\s+документів|комплект\s+документів|"
    r"інформація\s+щодо|дані\s+про|відомості\s+про)\b",
    re.IGNORECASE,
)

_FORM_FIELD_LABEL_RE = re.compile(
    r"^(?:\(?[а-яіїєґa-z0-9]+\)?\s*[-–—.:])|(?:[А-ЯІЇЄҐA-Z][^.:]{1,80}:\s*)$",
    re.IGNORECASE,
)

_FORM_SCAFFOLD_LINE_RE = re.compile(
    r"(?:_{4,}|потрібне\s+підкреслити|непотрібне\s+закреслити|вноситься\s+потрібне|"
    r"телефон|телефакс|телекс|м\.\s*п\.|печатка|підпис|дата\s+заповнення|"
    r"ідентифікаційний\s+код|сума\s+літерами|призначення\s+платежу|рах\.\s*n)",
    re.IGNORECASE,
)

_FORM_CHECKBOX_RE = re.compile(r"(?:\[[ xX]?\]|\([ xX]?\)|□|☐)")

_FORM_CONTINUATION_RE = re.compile(
    r"^(?:та|і|або|а\s+також|зокрема|у\s+разі|за\s+умови|за\s+наявності|"
    r"який|яка|яке|які|що|для|з\s+метою|відповідно\s+до|згідно\s+з)\b",
    re.IGNORECASE,
)

_FORM_LABEL_ONLY_RE = re.compile(
    r"^(?:назва|інформація\s+про|прізвище|ім['’`ʼ]я|по\s+батькові|"
    r"місце(?:\s+здійснення)?|участь|наявність|вид\s+діяльності|"
    r"ідентифікаційний\s+код|адреса|телефон|дата|контактна\s+особа)\b",
    re.IGNORECASE,
)


def _build_candidate(
    *,
    subject_uk: str,
    predicate: str,
    object_uk: str,
    norm_type: str,
    fact_text: str,
    quote: str,
    confidence: float,
    thresholds_text: str | None = None,
) -> SPOCandidate:
    action_canon, _ = canonicalize_action(predicate)
    norm_canon, _ = canonicalize_norm_type(norm_type)
    thresholds = extract_thresholds_from_text(thresholds_text or quote, applies_to=object_uk)
    return SPOCandidate.model_validate(
        {
            "subject_en": subject_uk,
            "subject_uk": subject_uk,
            "predicate": predicate,
            "object_en": object_uk,
            "object_uk": object_uk,
            "fact_text": fact_text,
            "confidence": max(0.0, min(1.0, confidence)),
            "norm_type": norm_type,
            "action_raw": predicate,
            "action_canon": action_canon,
            "norm_type_raw": norm_type,
            "norm_type_canon": norm_canon,
            "source_quote_uk": quote[:500],
            "thresholds": [threshold.model_dump(mode="json") for threshold in thresholds],
        }
    )


def _clip_text(text: str, size: int = 220) -> str:
    chunk = " ".join(text.strip().split())
    if len(chunk) <= size:
        return chunk
    return f"{chunk[: size - 1]}…"


def _strip_article_prefix(text: str) -> str:
    return _ARTICLE_PREFIX_RE.sub("", text.strip(), count=1)


def _iter_sentences(text: str, *, split_newlines: bool = False) -> Iterable[str]:
    stripped = _strip_article_prefix(text)
    # For threshold/table provisions, newlines separate distinct rows
    if split_newlines:
        for line in stripped.split("\n"):
            line = line.strip()
            if line:
                yield line
        return
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(stripped) if part.strip()]
    if not parts:
        yield stripped
        return
    for part in parts:
        subparts = [
            chunk.strip() for chunk in _INLINE_SUBCLAUSE_SPLIT_RE.split(part) if chunk.strip()
        ]
        if not subparts:
            yield part
            continue
        yield from subparts


def _iter_semantic_clauses(text: str) -> Iterable[str]:
    emitted = False
    for clause in _CLAUSE_SPLIT_RE.split(text):
        for subclause in _ADVERSATIVE_CLAUSE_SPLIT_RE.split(clause):
            stripped = subclause.strip()
            if not stripped:
                continue
            emitted = True
            yield stripped
    if not emitted:
        yield text.strip()


def _iter_list_items(text: str) -> Iterable[str]:
    for raw in re.split(r"\s*;\s+|\s*\n+\s*", text):
        item = raw.strip(" -\u2013\u2014\u2022\t\r\n")
        if len(item) >= 4:
            yield item


def _iter_distinct_chunks(text: str) -> Iterable[str]:
    seen: set[str] = set()
    sources = [text]
    sources.extend(list(_iter_sentences(text)))
    for source in list(sources):
        sources.extend(list(_iter_semantic_clauses(source)))
    sources.extend(list(_iter_list_items(text)))
    sources.extend(
        part.strip() for part in re.split(r"(?=(?:\d+\.\d+|\d+[.)])\s+)", text) if part.strip()
    )
    for raw in sources:
        compact = " ".join(str(raw).split())
        if len(compact) < 8 or compact in seen:
            continue
        seen.add(compact)
        yield compact


def _combine_with_context(text: str, context_prefix: str = "") -> str:
    compact_text = " ".join(text.split()).strip()
    compact_context = " ".join(str(context_prefix or "").split()).strip()
    if not compact_context:
        return compact_text
    if compact_text.startswith(compact_context) or compact_context in compact_text:
        return compact_text
    return f"{compact_context}. {compact_text}".strip()


def _looks_like_form_scaffold_line(text: str) -> bool:
    compact = " ".join(text.split()).strip()
    if not compact:
        return True
    if _FORM_SCAFFOLD_LINE_RE.search(compact):
        return True
    return bool(_FORM_CHECKBOX_RE.search(compact) and len(compact) <= 64)


def _normalize_inherited_list_item(text: str) -> str:
    compact = " ".join(text.split()).strip()
    compact = re.sub(
        r"^(?:(?:[-\u2013\u2014\u2022\"'«»]+)|(?:\"\s*-\s*\")|(?:-\s*\"\s*-\s*\")|(?:-\s*\")|(?:\"\s*-\s*))+"
        r"\s*",
        "",
        compact,
    )
    compact = re.sub(r"^(?:[-\u2013\u2014\u2022]+\s*)+", "", compact)
    compact = re.sub(r"^[^0-9A-Za-zА-Яа-яІіЇїЄєҐґ]+", "", compact)
    compact = compact.strip(" \"'«»")
    return compact


def _looks_like_form_label(text: str) -> bool:
    compact = " ".join(text.split()).strip()
    if not compact or len(compact.split()) > 18:
        return False
    if compact.endswith((".", ";", ":")):
        return False
    return bool(_FORM_LABEL_ONLY_RE.match(compact))


def _iter_form_blocks(text: str, *, context_prefix: str = "") -> Iterable[tuple[str, str]]:
    section_context = " ".join(str(context_prefix or "").split()).strip()
    current: list[str] = []

    def _flush() -> tuple[str, str] | None:
        nonlocal current
        if not current:
            return None
        block_text = " ".join(part.strip() for part in current if part.strip()).strip()
        current = []
        if len(block_text) < 8:
            return None
        return (_combine_with_context(block_text, section_context), block_text)

    for raw_line in text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            flushed = _flush()
            if flushed is not None:
                yield flushed
            continue
        if _looks_like_form_scaffold_line(line):
            flushed = _flush()
            if flushed is not None:
                yield flushed
            continue
        if _FORM_SECTION_HEADER_RE.match(line):
            flushed = _flush()
            if flushed is not None:
                yield flushed
            section_context = _combine_with_context(line, context_prefix)
            continue
        if not current:
            current.append(line)
            continue
        previous = current[-1]
        starts_new = bool(
            _APPLICATION_BULLET_RE.match(line)
            or _APPLICATION_LEAD_RE.match(line)
            or _FORM_FIELD_LABEL_RE.match(line)
            or _APPLICATION_IMPERSONAL_REQUIRE_RE.search(line)
            or _APPLICATION_IMPERSONAL_PERMISSION_RE.search(line)
        )
        continues = bool(
            _FORM_CONTINUATION_RE.match(line)
            or line[:1].islower()
            or line.startswith(("(", ",", ";"))
            or previous.endswith(":")
        )
        if starts_new and not continues:
            flushed = _flush()
            if flushed is not None:
                yield flushed
            current.append(line)
            continue
        current.append(line)

    flushed = _flush()
    if flushed is not None:
        yield flushed


def _is_basic_article_context(*, doc_title: str, citation_label: str) -> bool:
    title = doc_title or ""
    citation = citation_label or ""
    return bool(
        _CONSTITUTIONAL_TITLE_RE.search(title)
        or _CODE_TITLE_RE.search(title)
        or _BASIC_LAW_TITLE_RE.search(title)
        or citation.lower().startswith("стаття")
    )


def _token_count(text: str) -> int:
    return len([part for part in text.split() if part])


def _is_compact_clause(*, subject: str, object_text: str, sentence: str) -> bool:
    object_lower = object_text.lower()
    if (
        any(marker in object_lower for marker in (", який", ", яка", ", яке", ", що", ";"))
        and _token_count(object_text) > 14
    ):
        return False
    return (
        len(sentence) <= 280
        and _token_count(sentence) <= 40
        and len(subject) <= 160
        and len(object_text) <= 180
        and _token_count(subject) <= 16
        and _token_count(object_text) <= 24
    )
