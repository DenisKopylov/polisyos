"""Parse HTTP dates without choosing a version or a retrieval time."""

from __future__ import annotations

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from polisyos.common import logger as _logger_owner

logger = _logger_owner.get_logger(__name__)


def parse_http_datetime(value: str | None) -> datetime | None:
    """Preserve a supplied offset and assume UTC for a date without a zone."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        logger.debug(
            "Failed to parse HTTP datetime value %r",
            value,
            exc_info=True,
        )
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed
