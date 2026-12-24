"""Extract candidate source lineage from explicit links in bound fetched pages."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit, urlunsplit

from polisyos.core.canon import content_hash
from polisyos.scholar.search.models import SourceMetadata, SourceRelationship, SourceSnippet

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from polisyos.core.artifacts import ArtifactStore

_REPOST_MARKER = re.compile(
    r"(?:\b(?:reposts?|reposted|reprints?|reprinted|republished|syndicated)\s+from\b"
    r"|\b(?:republication|reprint|repost)\s+of\b"
    r"|\b(?:republicad[oa]s?|reimpres[oa]s?)\s+de\b"
    r"|\b(?:перепублікаці[яї]|перепублікован[о\u0456]|передрук(?:ано)?)\s+(?:матеріалу\s+)?(?:з|із)\b"
    r"|\b(?:перепечатк[аи]|перепечатан[оы])\s+с\b)",
    re.IGNORECASE,
)
_SUMMARY_MARKER = re.compile(
    r"(?:\b(?:summary|summar(?:izes|ised|ized|ising|izing)|overview)\s+of\b"
    r"|\bsummary\s+of\b"
    r"|\bresumen\s+(?:de|del|de la)\b"
    r"|\br[eé]sum[eé]\s+(?:de|du|de la)\b"
    r"|\b(?:короткий\s+виклад|підсумок)\s+(?:матеріалу|публікації|звіту|з|із)\b"
    r"|\b(?:краткое\s+изложение|резюме)\s+(?:материала|публикации|отчёта|отчета|из)\b)",
    re.IGNORECASE,
)
_RELATION_PATTERNS = (
    ("reposts", _REPOST_MARKER),
    ("summarizes", _SUMMARY_MARKER),
)
_CLOSING_PUNCTUATION = frozenset(".,;:!?…)]}\uff0c\u3002\uff01\uff1f\uff1b\uff1a\u3001")
_BLOCK_TAGS = frozenset({"blockquote", "figcaption", "li", "p"})
_SKIPPED_TAGS = frozenset({"noscript", "script", "style", "svg", "template"})


@dataclass(frozen=True, slots=True)
class _SourceLinkEvidence:
    href: str
    anchor_text: str
    context_text: str
    link_count: int


class _ExplicitSourceLinkParser(HTMLParser):
    """Capture visible link evidence from bounded HTML text blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.observations: list[_SourceLinkEvidence] = []
        self._skip_depth = 0
        self._block_tag: str | None = None
        self._block_parts: list[str] = []
        self._block_links: list[tuple[str, str]] = []
        self._anchor_href: str | None = None
        self._anchor_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized_tag = tag.lower()
        if normalized_tag in _SKIPPED_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if normalized_tag in _BLOCK_TAGS and self._block_tag is None:
            self._block_tag = normalized_tag
            self._block_parts = []
            self._block_links = []
        if normalized_tag == "a" and self._anchor_href is None:
            href = dict(attrs).get("href")
            if isinstance(href, str) and href.strip():
                self._anchor_href = href.strip()
                self._anchor_parts = []

    def handle_endtag(self, tag: str) -> None:
        normalized_tag = tag.lower()
        if normalized_tag in _SKIPPED_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if normalized_tag == "a" and self._anchor_href is not None:
            link = (self._anchor_href, "".join(self._anchor_parts))
            if self._block_tag is not None:
                self._block_links.append(link)
            else:
                self.observations.append(
                    _SourceLinkEvidence(
                        href=link[0],
                        anchor_text=link[1],
                        context_text=link[1],
                        link_count=1,
                    )
                )
            self._anchor_href = None
            self._anchor_parts = []
        if normalized_tag == self._block_tag and self._block_tag is not None:
            context = "".join(self._block_parts)
            link_count = len(self._block_links)
            if context.strip():
                for href, anchor_text in self._block_links:
                    self.observations.append(
                        _SourceLinkEvidence(
                            href=href,
                            anchor_text=anchor_text,
                            context_text=context,
                            link_count=link_count,
                        )
                    )
            self._block_tag = None
            self._block_parts = []
            self._block_links = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._block_tag is not None:
            self._block_parts.append(data)
        if self._anchor_href is not None:
            self._anchor_parts.append(data)


def build_candidate_source_relationships(
    *,
    sources: Sequence[SourceMetadata],
    snippets: Sequence[SourceSnippet],
    source_text_by_id: Mapping[str, str],
    cas: ArtifactStore,
) -> list[SourceMetadata]:
    """Attach candidate lineage relations with exact fetched-page and citation evidence.

    A relation requires an explicit repost or summary phrase in visible HTML,
    an href resolving to exactly one other selected page, and a source-bound
    citation snippet covering the phrase and link text. Every emitted relation
    remains candidate_unverified.
    """
    sources_by_url: dict[str, set[str]] = {}
    for source in sources:
        for value in (str(source.url), source.final_url):
            if value is None:
                continue
            key = _canonical_http_url(value)
            if key is not None:
                sources_by_url.setdefault(key, set()).add(source.source_id)

    snippets_by_source: dict[str, list[SourceSnippet]] = {}
    for snippet in snippets:
        snippets_by_source.setdefault(snippet.source_id, []).append(snippet)

    updated: list[SourceMetadata] = []
    for source in sources:
        if (
            source.source_id not in source_text_by_id
            or source.fetch_status not in {"ok", "cached"}
            or source.paywalled
            or source.error
            or source.raw_artifact_ref is None
            or source.content_type.split(";", 1)[0].strip().lower()
            not in {"text/html", "application/xhtml+xml"}
        ):
            updated.append(source)
            continue

        try:
            raw_bytes = cas.get_bytes(source.raw_artifact_ref)
        except Exception:
            updated.append(source)
            continue
        if not source.content_sha256 or content_hash(raw_bytes) != source.content_sha256:
            updated.append(source)
            continue

        parser = _ExplicitSourceLinkParser()
        try:
            parser.feed(raw_bytes.decode("utf-8", errors="replace"))
            parser.close()
        except Exception:
            updated.append(source)
            continue

        existing_keys = {
            (item.relation_type, item.target_source_id, item.basis_snippet_id)
            for item in source.source_relationships
        }
        relations = list(source.source_relationships)
        source_text = source_text_by_id[source.source_id]
        for observation in parser.observations:
            relation_type = _relation_type(observation)
            if relation_type is None:
                continue
            target_url = _canonical_http_url(
                urljoin(source.final_url or str(source.url), observation.href)
            )
            target_ids = sources_by_url.get(target_url or "", set())
            if len(target_ids) != 1 or source.source_id in target_ids:
                continue
            target_source_id = next(iter(target_ids))
            span = _find_unique_text_span(source_text, observation.context_text)
            if span is None:
                continue
            start, end = span
            basis = next(
                (
                    snippet
                    for snippet in sorted(
                        snippets_by_source.get(source.source_id, []),
                        key=lambda item: (item.end_char - item.start_char, item.snippet_id),
                    )
                    if snippet.start_char <= start
                    and snippet.end_char >= end
                    and source_text[snippet.start_char : snippet.end_char] == snippet.text
                ),
                None,
            )
            if basis is None:
                continue
            relation_key = (relation_type, target_source_id, basis.snippet_id)
            if relation_key in existing_keys:
                continue
            identity = "\0".join(
                (source.source_id, relation_type, target_source_id, basis.snippet_id)
            )
            relation_id = (
                "relationship:explicit-source-link:"
                + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
            )
            relation = SourceRelationship(
                relation_id=relation_id,
                relation_type=relation_type,
                target_source_id=target_source_id,
                basis_snippet_id=basis.snippet_id,
                asserted_by="source_text_candidate",
            )
            relations.append(relation)
            existing_keys.add(relation_key)
        updated.append(
            source.model_copy(
                update={
                    "source_relationships": sorted(
                        relations,
                        key=lambda item: item.relation_id,
                    )
                }
            )
        )
    return updated


def _relation_type(observation: _SourceLinkEvidence) -> str | None:
    anchor_type = _marked_relation_type(observation.anchor_text)
    if anchor_type is not None:
        return anchor_type
    if observation.link_count != 1:
        return None
    return _marked_relation_type(observation.context_text)


def _marked_relation_type(text: str) -> str | None:
    matches = [name for name, pattern in _RELATION_PATTERNS if pattern.search(text)]
    return matches[0] if len(matches) == 1 else None


def _find_unique_text_span(text: str, phrase: str) -> tuple[int, int] | None:
    normalized, positions = _normalize_with_positions(text)
    needle = " ".join(phrase.split())
    if not needle:
        return None
    start = normalized.find(needle)
    if start < 0 or normalized.find(needle, start + 1) >= 0:
        return None
    end = start + len(needle) - 1
    return positions[start][0], positions[end][1]


def _normalize_with_positions(text: str) -> tuple[str, list[tuple[int, int]]]:
    characters: list[str] = []
    positions: list[tuple[int, int]] = []
    pending_space: int | None = None
    for index, character in enumerate(text):
        if character.isspace():
            if characters and characters[-1] != " " and pending_space is None:
                pending_space = index
            continue
        if character in _CLOSING_PUNCTUATION and pending_space is not None:
            pending_space = None
        elif character in _CLOSING_PUNCTUATION and characters and characters[-1] == " ":
            characters.pop()
            positions.pop()
        elif pending_space is not None and characters:
            characters.append(" ")
            positions.append((pending_space, index))
        pending_space = None
        characters.append(character)
        positions.append((index, index + 1))
    return "".join(characters), positions


def _canonical_http_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return None
    try:
        normalized_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = normalized_host if port is None or default_port else f"{normalized_host}:{port}"
    return urlunsplit((scheme, netloc, parsed.path or "/", parsed.query, ""))
