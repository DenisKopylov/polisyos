"""Trinity migration helpers."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from polisyos.ir.trinity import TrinityBundle

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)


def as_problem_policy_model_bundle(payload: TrinityBundle | Mapping[str, Any]) -> TrinityBundle:
    """Split to bundle helper."""
    if isinstance(payload, TrinityBundle):
        return payload
    return TrinityBundle.model_validate(payload)


def is_trinity_migrated(data: dict[str, object]) -> bool:
    """Return whether is trinity migrated."""
    try:
        TrinityBundle.model_validate(data)
        return True
    except ValidationError:
        return False
    except (TypeError, ValueError) as exc:
        logger.warning("Unexpected Trinity migration probe failure: %s", exc)
        return False


__all__ = [
    "as_problem_policy_model_bundle",
    "is_trinity_migrated",
]
