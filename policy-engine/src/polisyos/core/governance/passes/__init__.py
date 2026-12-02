"""Exports base governance-pass interfaces plus lazily loaded legal and safety passes."""

from __future__ import annotations

from importlib import import_module as _import_module
from typing import TYPE_CHECKING, Any

from polisyos.core.contracts.lex import ComplianceIssue, IssueSeverity

from .base import PassContext, ValidatorPass

if TYPE_CHECKING:
    from .legal_pass import LegalPass
    from .safety_pass import SafetyPass

__all__ = [
    "ComplianceIssue",
    "IssueSeverity",
    "LegalPass",
    "PassContext",
    "SafetyPass",
    "ValidatorPass",
]

_LAZY_IMPORTS = {
    "LegalPass": "polisyos.core.governance.passes.legal_pass",
    "SafetyPass": "polisyos.core.governance.passes.safety_pass",
}


def __getattr__(name: str) -> Any:
    """Resolve the declared owner when a caller requests a governance pass."""
    if name not in _LAZY_IMPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    owner = _LAZY_IMPORTS[name]
    return getattr(_import_module(owner), name)
