"""Lossless JSON representation of exact, nonnegative work-space counts."""

from __future__ import annotations

from polisyos.core.contracts.resource_policy import JSON_SAFE_INTEGER_MAX


def encode_exact_count(value: int) -> int | str:
    """Return a safe JSON number or the canonical hexadecimal form of a larger count.

    The string form needs no conversion through binary64, decimal-digit budgets,
    or process-wide parser settings. Byte admission remains the caller's job.
    """
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer count")
    return value if value <= JSON_SAFE_INTEGER_MAX else hex(value)


def decode_exact_count(value: object) -> int:
    """Decode a canonical count without accepting aliases or unsafe JSON numbers."""
    if type(value) is int and 0 <= value <= JSON_SAFE_INTEGER_MAX:
        return value
    if type(value) is str and value.startswith("0x"):
        try:
            parsed = int(value, 16)
        except ValueError:
            pass
        else:
            if encode_exact_count(parsed) == value:
                return parsed
    raise ValueError("expected a canonical exact count")
