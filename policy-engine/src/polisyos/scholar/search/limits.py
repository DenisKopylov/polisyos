"""Operator-owned bounds for opaque provider and public search cursors.

The defaults preserve the original wire limits. Deployments may raise the
provider cursor and provider identity bounds with ``POLISYOS_SCHOLAR_PROVIDER_CURSOR_MAX_CHARS``
and ``POLISYOS_SCHOLAR_PROVIDER_NAME_MAX_CHARS``. They may set
``POLISYOS_SCHOLAR_PUBLIC_CURSOR_MAX_CHARS`` when they need an explicit public
ceiling. Request payloads never control these limits. The public default expands
automatically to cover worst-case encoded growth for the configured bounds.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

DEFAULT_PROVIDER_SEARCH_CURSOR_CHARS = 2_048
DEFAULT_PUBLIC_SEARCH_CURSOR_CHARS = 4_096
DEFAULT_PROVIDER_NAME_CHARS = 128
# The profile sets the resource budget. This check only rules out strings
# that the host cannot represent, including an expanded public envelope.
MAX_OPERATOR_CURSOR_CHARS = sys.maxsize
PROVIDER_SEARCH_CURSOR_LIMIT_ENV = "POLISYOS_SCHOLAR_PROVIDER_CURSOR_MAX_CHARS"
PUBLIC_SEARCH_CURSOR_LIMIT_ENV = "POLISYOS_SCHOLAR_PUBLIC_CURSOR_MAX_CHARS"
PROVIDER_NAME_LIMIT_ENV = "POLISYOS_SCHOLAR_PROVIDER_NAME_MAX_CHARS"


@dataclass(frozen=True, slots=True)
class ScholarSearchCursorLimits:
    """Resolved host-owned limits for upstream and public continuation tokens."""

    provider_chars: int
    public_chars: int
    provider_name_chars: int


def _read_limit(
    environ: Mapping[str, str],
    *,
    name: str,
    default: int,
) -> tuple[int, bool]:
    raw = environ.get(name)
    if raw is None:
        return default, False
    if not raw or not raw.isascii() or not raw.isdigit():
        raise ValueError(f"scholar_cursor_resource_profile_invalid:{name.lower()}")
    value = int(raw, 10)
    if value < 1 or value > MAX_OPERATOR_CURSOR_CHARS:
        raise ValueError(f"scholar_cursor_resource_profile_out_of_range:{name.lower()}")
    return value, True


def _encoded_public_capacity(provider_chars: int, provider_name_chars: int) -> int:
    """Return worst-case Base64URL length without allocating provider-sized strings."""
    payload = {
        "version": "scholar.search_cursor.v1",
        "query_sha256": "0" * 64,
        "constraints_sha256": "0" * 64,
        "page_size": 9_223_372_036_854_775_807,
        "provider": "",
        "provider_cursor": "",
    }
    fixed_bytes = len(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii"))
    worst_case_bytes = fixed_bytes + 12 * (provider_chars + provider_name_chars)
    return (4 * worst_case_bytes + 2) // 3


def resolve_search_cursor_limits(
    environ: Mapping[str, str] | None = None,
) -> ScholarSearchCursorLimits:
    """Resolve validated operator limits, including public cursor encoding growth.

    A larger provider token requires an explicitly larger public limit only when
    the operator set one. Otherwise the public limit grows to fit the provider
    ceiling and its encoded envelope. Both must be representable on this host.
    """
    selected = os.environ if environ is None else environ
    provider_chars, _ = _read_limit(
        selected,
        name=PROVIDER_SEARCH_CURSOR_LIMIT_ENV,
        default=DEFAULT_PROVIDER_SEARCH_CURSOR_CHARS,
    )
    provider_name_chars, _ = _read_limit(
        selected,
        name=PROVIDER_NAME_LIMIT_ENV,
        default=DEFAULT_PROVIDER_NAME_CHARS,
    )
    public_chars, public_explicit = _read_limit(
        selected,
        name=PUBLIC_SEARCH_CURSOR_LIMIT_ENV,
        default=DEFAULT_PUBLIC_SEARCH_CURSOR_CHARS,
    )
    encoded_capacity = _encoded_public_capacity(provider_chars, provider_name_chars)
    legacy_defaults_selected = (
        provider_chars == DEFAULT_PROVIDER_SEARCH_CURSOR_CHARS
        and provider_name_chars == DEFAULT_PROVIDER_NAME_CHARS
    )
    if legacy_defaults_selected:
        encoded_capacity = DEFAULT_PUBLIC_SEARCH_CURSOR_CHARS
    if public_explicit and public_chars < encoded_capacity:
        raise ValueError("scholar_cursor_resource_profile_public_limit_below_encoded_provider")
    if not public_explicit:
        public_chars = max(public_chars, encoded_capacity)
    if public_chars > MAX_OPERATOR_CURSOR_CHARS:
        raise ValueError("scholar_cursor_resource_profile_public_limit_out_of_range")
    return ScholarSearchCursorLimits(
        provider_chars=provider_chars,
        public_chars=public_chars,
        provider_name_chars=provider_name_chars,
    )


CURSOR_LIMITS = resolve_search_cursor_limits()
MAX_PROVIDER_SEARCH_CURSOR_CHARS = CURSOR_LIMITS.provider_chars
MAX_PUBLIC_SEARCH_CURSOR_CHARS = CURSOR_LIMITS.public_chars
MAX_PROVIDER_NAME_CHARS = CURSOR_LIMITS.provider_name_chars
