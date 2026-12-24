"""Public normpack applicability module API."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING

from polisyos.core.canon import content_hash
from polisyos.ir.analytics.applicability import IdSelector, NormApplicability, TimeWindow
from polisyos.ir.model_layer.canon import to_canonical_bytes

if TYPE_CHECKING:
    from polisyos.ir.world.claim import Claim


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def build_norm_applicability(*, claim: Claim, jurisdiction_norm: str) -> NormApplicability:
    """Build norm applicability."""
    valid_from = _iso_utc(claim.valid_from)
    valid_to = _iso_utc(claim.valid_to)
    return NormApplicability(
        jurisdiction=IdSelector(any_of=[jurisdiction_norm]),
        time=TimeWindow(valid_from=valid_from, valid_to=valid_to),
    )


def applicability_key(applicability: NormApplicability) -> str:
    """Applicability key helper."""
    payload = applicability.model_dump(mode="python")
    digest = content_hash(to_canonical_bytes(payload))
    return digest[:32]


def applies_to_context(
    *,
    applicability: NormApplicability,
    jurisdiction_norm: str,
    as_of_iso: str,
) -> bool:
    """Recompute a norm's temporal and jurisdictional applicability for one date.

    Malformed nonempty bounds are unresolved input and raise ``ValueError``. They are never
    treated as an open interval.
    """
    jurisdiction_any = applicability.jurisdiction.any_of
    if jurisdiction_any and jurisdiction_norm not in jurisdiction_any:
        return False

    try:
        as_of_date = date.fromisoformat(as_of_iso)
    except (TypeError, ValueError) as exc:
        raise ValueError("applicability_as_of_invalid") from exc
    if as_of_date.isoformat() != as_of_iso:
        raise ValueError("applicability_as_of_invalid")
    as_of = datetime.combine(as_of_date, time.min, UTC)

    def _parse_bound(value: str | None, *, field_name: str) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError(f"applicability_{field_name}_invalid")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"applicability_{field_name}_invalid") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    valid_from = _parse_bound(applicability.time.valid_from, field_name="valid_from")
    valid_to = _parse_bound(applicability.time.valid_to, field_name="valid_to")
    if valid_from is not None and valid_to is not None and valid_to < valid_from:
        raise ValueError("applicability_interval_invalid")
    if valid_from is not None and as_of < valid_from:
        return False
    return valid_to is None or as_of <= valid_to


__all__ = [
    "applicability_key",
    "applies_to_context",
    "build_norm_applicability",
]
