"""Compatibility entrypoints for loading current Trinity bundles."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from polisyos.ir.trinity import TrinityBundle

type _PolicyPayload = TrinityBundle | Mapping[str, Any] | str | bytes


class PolicyLoadError(ValueError):
    """Raise when a payload cannot be parsed or validated as a current Trinity bundle."""

    pass


def load_policy(
    payload: _PolicyPayload,
    *,
    auto_migrate: bool = True,
    fmt: str = "auto",
) -> TrinityBundle:
    """Load a policy through the canonical current-version Trinity loader.

    Args:
        payload: Existing bundle, mapping, JSON/YAML string, or UTF-8 bytes.
        auto_migrate: Retained for call compatibility; runtime loading never migrates.
        fmt: JSON, YAML, or auto format hint.

    Returns:
        A validated current Trinity bundle.

    Raises:
        PolicyLoadError: If decoding, current-version admission, or validation fails.
    """
    bundle, _ = load_trinity_bundle(payload, fmt=fmt, auto_migrate=auto_migrate)
    return bundle


def load_trinity_bundle(
    payload: _PolicyPayload,
    *,
    fmt: str = "auto",
    auto_migrate: bool = True,
) -> tuple[TrinityBundle, None]:
    """Load through the canonical exact-version owner while preserving the tuple API.

    auto_migrate is retained only for the existing validation-error message
    contract. Schema transition is exclusively an explicit offline migration.
    """
    from polisyos.ir.trinity.loaders import (
        TrinityLoadError,
    )
    from polisyos.ir.trinity.loaders import (
        load_trinity_bundle as load_current_trinity_bundle,
    )

    try:
        bundle = load_current_trinity_bundle(payload, fmt=fmt)
    except ValidationError as exc:
        message = (
            "Payload is not a valid TrinityBundle."
            if auto_migrate
            else "Unsupported policy payload for TrinityBundle loader"
        )
        raise PolicyLoadError(message) from exc
    except TrinityLoadError as exc:
        if isinstance(exc.__cause__, UnicodeDecodeError):
            raise PolicyLoadError(str(exc)) from exc.__cause__
        raise PolicyLoadError(str(exc)) from exc
    return bundle, None


def load_trinity(payload: _PolicyPayload, *, fmt: str = "auto") -> TrinityBundle:
    """Convenience function to load a current Trinity bundle."""
    bundle, _ = load_trinity_bundle(payload, fmt=fmt)
    return bundle


__all__ = [
    "PolicyLoadError",
    "load_policy",
    "load_trinity",
    "load_trinity_bundle",
]
