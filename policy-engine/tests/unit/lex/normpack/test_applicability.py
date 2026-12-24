from __future__ import annotations

import pytest

from polisyos.ir.analytics.applicability import IdSelector, NormApplicability, TimeWindow
from polisyos.lex.normpack.applicability import applies_to_context


def _applicability(*, valid_from: str | None, valid_to: str | None) -> NormApplicability:
    return NormApplicability(
        jurisdiction=IdSelector(any_of=["ua"]),
        time=TimeWindow(valid_from=valid_from, valid_to=valid_to),
    )


def test_applicability_recomputes_both_bounds_for_the_requested_date() -> None:
    applicability = _applicability(valid_from="2025-01-01", valid_to="2025-12-31")

    assert not applies_to_context(
        applicability=applicability, jurisdiction_norm="ua", as_of_iso="2024-12-31"
    )
    assert applies_to_context(
        applicability=applicability, jurisdiction_norm="ua", as_of_iso="2025-01-01"
    )
    assert applies_to_context(
        applicability=applicability, jurisdiction_norm="ua", as_of_iso="2025-12-31"
    )
    assert not applies_to_context(
        applicability=applicability, jurisdiction_norm="ua", as_of_iso="2026-01-01"
    )
    assert not applies_to_context(
        applicability=applicability, jurisdiction_norm="other", as_of_iso="2025-06-01"
    )


@pytest.mark.parametrize(
    ("valid_from", "valid_to"),
    [("bad-start", None), (None, "2025-02-30"), ("2025-06-01", "2025-05-31")],
)
def test_applicability_refuses_malformed_or_inverted_bounds(
    valid_from: str | None, valid_to: str | None
) -> None:
    with pytest.raises(ValueError):
        applies_to_context(
            applicability=_applicability(valid_from=valid_from, valid_to=valid_to),
            jurisdiction_norm="ua",
            as_of_iso="2025-06-01",
        )


def test_applicability_refuses_malformed_as_of_and_keeps_only_explicit_open_end() -> None:
    with pytest.raises(ValueError, match="applicability_as_of_invalid"):
        applies_to_context(
            applicability=_applicability(valid_from=None, valid_to=None),
            jurisdiction_norm="ua",
            as_of_iso="2025-02-30",
        )

    assert applies_to_context(
        applicability=_applicability(valid_from="2025-01-01", valid_to=None),
        jurisdiction_norm="ua",
        as_of_iso="2026-01-01",
    )
