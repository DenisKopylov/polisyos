"""Preserve reads through the historical selected-artifact import path.

The canonical reader distinguishes an absent selector from an expected
read failure after selection. The latter raises a typed refusal.
"""

from __future__ import annotations

from polisyos.common.canonical_profile import (
    CanonicalProfileRefusalError,
    read_optional_selected_artifact,
)

__all__ = ["CanonicalProfileRefusalError", "read_optional_selected_artifact"]
