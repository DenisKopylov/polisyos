"""Namespace-aware Ukraine entity identity lookup shared by ingestion and builders."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import pandas as pd

_IDENTITY_NAMESPACES = frozenset({"agent", "registration_code", "tax_id", "edrpou"})


def _normalize_identity_key(value: object) -> str:
    """Normalize punctuation and case without dropping its declared namespace."""
    text = str(value).strip().lower()
    return "".join(ch for ch in text if ch.isalnum())


def _identity_value_text(value: object) -> str | None:
    """Canonicalize scalar identifiers without turning invalid numerics into codes."""
    if not isinstance(value, (str, int, float, np.integer, np.floating)):
        return None
    if isinstance(value, (bool, np.bool_)):
        return None
    if isinstance(value, (int, np.integer)):
        numeric = int(value)
        return str(numeric) if numeric >= 0 else None
    if isinstance(value, (float, np.floating)):
        numeric = float(value)
        if not np.isfinite(numeric) or not numeric.is_integer() or numeric < 0 or numeric >= 10**10:
            return None
        return str(int(numeric))
    text = str(value).strip()
    if not text or re.fullmatch(r"[+-]\d+(?:\.\d+)?|\d+\.\d+", text):
        return None
    return text


def _numeric_identity_aliases(normalized: str) -> set[str]:
    """Return the established short, eight-digit, and ten-digit code aliases."""
    aliases = {normalized}
    if normalized.isdigit():
        for width in (8, 10):
            if len(normalized) <= width:
                aliases.add(normalized.zfill(width))
    return aliases


def _resolve_agent_lookup(agent_registry: pd.DataFrame) -> dict[str, str]:
    """Build collision-safe lookup maps for each registered identity namespace."""
    if "agent_id" not in agent_registry.columns:
        return {}
    targets_by_key: dict[str, set[str]] = {}

    for namespace in ("agent", "registration_code", "tax_id", "edrpou"):
        column = "agent_id" if namespace == "agent" else namespace
        if column not in agent_registry.columns:
            continue
        subset = agent_registry[[column, "agent_id"]].dropna()
        for raw_key, raw_agent_id in subset.itertuples(index=False):
            agent_id = _identity_value_text(raw_agent_id)
            raw_text = _identity_value_text(raw_key)
            if raw_text is None:
                continue
            if namespace == "agent" and raw_text.lower().startswith("agent::"):
                raw_text = raw_text.split("::", 1)[1]
            normalized = _normalize_identity_key(raw_text)
            if not normalized or not agent_id:
                continue
            aliases = (
                {normalized} if namespace == "agent" else _numeric_identity_aliases(normalized)
            )
            for alias in aliases:
                namespaced_key = f"{namespace}::{alias}"
                targets_by_key.setdefault(namespaced_key, set()).add(agent_id)

    return {
        key: next(iter(agent_ids)) if len(agent_ids) == 1 else ""
        for key, agent_ids in targets_by_key.items()
    }


def _unique_lookup_target(keys: list[str], lookup: dict[str, str]) -> str | None:
    """Return the one registered target for these aliases, or fail closed."""
    known = [lookup[key] for key in keys if key in lookup]
    if not known or any(not target for target in known):
        return None
    targets = set(known)
    return next(iter(targets)) if len(targets) == 1 else None


def _resolve_agent_id(
    value: object,
    lookup: dict[str, str],
    *,
    identity_namespace: str | None = None,
) -> str | None:
    """Resolve a typed identity or a bare value under its declared namespace."""
    text = _identity_value_text(value)
    if text is None:
        return None
    if identity_namespace is not None and identity_namespace not in _IDENTITY_NAMESPACES:
        return None

    if "::" in text:
        namespace, raw_identity = text.split("::", 1)
        namespace = namespace.strip().lower()
        if (
            namespace not in _IDENTITY_NAMESPACES
            or (identity_namespace is not None and namespace != identity_namespace)
            or not raw_identity
            or raw_identity.startswith(":")
        ):
            return None
        raw_identity_text = _identity_value_text(raw_identity)
        if raw_identity_text is None:
            return None
        normalized = _normalize_identity_key(raw_identity_text)
        if not normalized:
            return None
        aliases = {normalized} if namespace == "agent" else _numeric_identity_aliases(normalized)
        return _unique_lookup_target(
            [f"{namespace}::{alias}" for alias in aliases],
            lookup,
        )

    if identity_namespace is None or identity_namespace == "agent":
        return None
    if ":" in text or re.match(
        r"^(?:agent|registration[_-]code|tax[_-]id|edrpou)[-_]",
        text,
        flags=re.IGNORECASE,
    ):
        return None
    normalized = _normalize_identity_key(text)
    if not normalized:
        return None
    aliases = _numeric_identity_aliases(normalized)
    return _unique_lookup_target(
        [f"{identity_namespace}::{alias}" for alias in aliases],
        lookup,
    )
