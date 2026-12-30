"""Exercise whole legal dates and chain ambiguity through the native Lex store."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

import duckdb
import pytest

from polisyos.lex.knowledge.store import LegalKnowledgeStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_DateValue = date | str | None
_Row = tuple[str, str, str, _DateValue]
_Column = Literal["VARCHAR", "DATE", "TIMESTAMP"]


@contextmanager
def _store(
    tmp_path: Path, rows: list[_Row], *, column: _Column = "VARCHAR"
) -> Iterator[LegalKnowledgeStore]:
    db_path = tmp_path / "amendments.duckdb"
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            f"""
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amendment_type VARCHAR,
                effective_from {column},
                amended_doc_id VARCHAR,
                target_anchor VARCHAR
            )
            """
        )
        connection.executemany(
            "INSERT INTO lex_amendments VALUES (?, 'changes', ?, ?, ?)",
            [(identity, start, document, anchor) for identity, document, anchor, start in rows],
        )
    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        yield store
    finally:
        store.close()


@pytest.mark.parametrize(
    ("start", "lookup"),
    [
        ("2026-04-01", "2026-04-15"),
        ("01.04.2026", "15.04.2026"),
        ("2026.04.01", "2026.04.15"),
    ],
)
def test_three_whole_date_forms_preserve_the_half_open_window(
    tmp_path: Path, start: str, lookup: str
) -> None:
    with _store(
        tmp_path,
        [
            ("current", "law-a", "article-1", start),
            ("other-document", " law-a", "article-1", "2026-04-04"),
            ("next", "law-a", "article-1", "2026.05.01"),
        ],
    ) as store:
        inside = store.resolve_amendment_temporal_competence(amendment_id="current", as_of=lookup)
        end = store.resolve_amendment_temporal_competence(
            amendment_id="current", as_of="01.05.2026"
        )

    assert (inside.status, inside.reason, inside.effective_from, inside.effective_to) == (
        "in_force",
        "amendment_in_force",
        "2026-04-01",
        "2026-05-01",
    )
    assert (end.status, end.reason, end.stale_after) == (
        "stale",
        "superseded_by_later_amendment",
        "2026-05-01",
    )


@pytest.mark.parametrize(
    ("column", "start", "next_start"),
    [
        ("DATE", date(2026, 4, 1), date(2026, 5, 1)),
        ("TIMESTAMP", datetime(2026, 4, 1, 13, 30), datetime(2026, 5, 1, 4, 30)),
    ],
)
def test_database_date_and_timestamp_values_keep_their_calendar_date(
    tmp_path: Path,
    column: _Column,
    start: _DateValue,
    next_start: _DateValue,
) -> None:
    with _store(
        tmp_path,
        [
            ("current", "law-a", "article-1", start),
            ("next", "law-a", "article-1", next_start),
        ],
        column=column,
    ) as store:
        current = store.resolve_amendment_temporal_competence(
            amendment_id="current", as_of="2026-04-30"
        )
        stale = store.resolve_amendment_temporal_competence(
            amendment_id="current", as_of="2026-05-01"
        )

    assert (current.status, current.effective_from, current.effective_to) == (
        "in_force",
        "2026-04-01",
        "2026-05-01",
    )
    assert (stale.status, stale.stale_after) == ("stale", "2026-05-01")


@pytest.mark.parametrize(
    ("start", "lookup", "reason"),
    [
        ("2026-04-01junk", "2026-04-15", "amendment_date_unparseable"),
        ("2026-04-01T12:00:00Z", "2026-04-15", "amendment_date_unparseable"),
        ("2026-04-01", "15.04.2026junk", "amendment_date_unparseable"),
        ("2026-4-1", "2026-04-15", "amendment_date_unparseable"),
        ("2026.04.31", "2026-05-01", "amendment_date_unparseable"),
        (None, "2026-04-15", "amendment_effective_from_missing"),
        ("", "2026-04-15", "amendment_effective_from_missing"),
    ],
)
def test_bad_selected_start_or_query_does_not_establish_temporal_competence(
    tmp_path: Path, start: _DateValue, lookup: str, reason: str
) -> None:
    with _store(tmp_path, [("current", "law-a", "article-1", start)]) as store:
        result = store.resolve_amendment_temporal_competence(amendment_id="current", as_of=lookup)

    assert (result.status, result.reason) == ("blocked", reason)
    assert not result.effective_to


@pytest.mark.parametrize(
    ("document", "anchor"),
    [("", "article-1"), ("law-a", "  "), ("law-a", "article-1")],
)
@pytest.mark.parametrize("lookup", ["2026-03-15", "2026-04-15"])
def test_current_amendment_requires_a_single_identified_target(
    tmp_path: Path, document: str, anchor: str, lookup: str
) -> None:
    rows: list[_Row] = [("current", document, anchor, "2026-04-01")]
    if document and anchor.strip():
        rows.append(("current", "law-b", "article-2", "2026-04-02"))
    with _store(tmp_path, rows) as store:
        result = store.resolve_amendment_temporal_competence(amendment_id="current", as_of=lookup)
    assert (result.status, result.reason) == ("blocked", "amendment_unresolved")


@pytest.mark.parametrize(
    "related_dates",
    [
        (None,),
        ("",),
        ("2026-05-01junk",),
        ("2026.04.31",),
        ("01.04.2026",),
        ("2026-05-01", "01.05.2026"),
    ],
    ids=[
        "null-start",
        "empty-start",
        "trailing-text",
        "invalid-calendar",
        "same-day",
        "same-day-in-later-revisions",
    ],
)
def test_ambiguous_chain_blocks_its_own_current_amendment_only(
    tmp_path: Path, related_dates: tuple[_DateValue, ...]
) -> None:
    rows: list[_Row] = [
        ("current", "law-a", "article-1", "2026-04-01"),
        ("other-anchor", "law-a", "article-2", "2026-04-01"),
        ("other-document", "law-b", "article-1", "2026-04-01"),
    ]
    rows.extend(
        (f"related-{index}", "law-a", "article-1", start)
        for index, start in enumerate(related_dates)
    )
    with _store(tmp_path, rows) as store:
        ambiguous = store.resolve_amendment_temporal_competence(
            amendment_id="current", as_of="2026-04-20"
        )
        neighbors = [
            store.resolve_amendment_temporal_competence(amendment_id=identity, as_of="2026-04-20")
            for identity in ("other-anchor", "other-document")
        ]

    assert (ambiguous.status, ambiguous.reason) == ("blocked", "amendment_unresolved")
    assert not ambiguous.effective_to
    assert [(row.status, row.reason, row.effective_to) for row in neighbors] == [
        ("in_force", "amendment_in_force", ""),
        ("in_force", "amendment_in_force", ""),
    ]
