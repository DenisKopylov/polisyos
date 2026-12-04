"""Read a declared language from one unambiguous authored citation."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}", re.ASCII)


def read_declared_language(value: object) -> str | None:
    """Accept a bounded language tag without guessing from text."""
    if isinstance(value, str) and _LANGUAGE.fullmatch(value):
        return value
    return None


def citation_source_language(block: Mapping[str, object]) -> str | None:
    """Read the language declared on the sole source of a citation block."""
    if block.get("author") != "citation":
        return None
    sources = block.get("sources")
    if not isinstance(sources, list) or len(sources) != 1:
        return None
    source = sources[0]
    if not isinstance(source, dict):
        return None
    ref = source.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        return None
    return read_declared_language(source.get("language"))
