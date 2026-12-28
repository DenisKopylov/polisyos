"""Canonical Scientist publishing package."""

from __future__ import annotations

import importlib
from typing import Any

__all__ = (
    "COMPILER_BACKED_DECISION_CARD_FLAG",
    "DECISION_GRADE_COMPILER_FLAG",
    "DECISION_GRADE_EXPORT_KIND",
    "DECISION_GRADE_EXPORT_SCHEMA_NAME",
    "DECISION_GRADE_EXPORT_SCHEMA_VERSION",
    "DECISION_GRADE_EXPORT_SEGMENT_INDEX_KIND",
    "DECISION_GRADE_EXPORT_SEGMENT_KIND",
    "FORBIDDEN_PUBLIC_EXPORT_TOKENS",
    "DecisionGradeExport",
    "HistoricalDecisionGradeExportMetadata",
    "OutputAudience",
    "OutputOmissionRecord",
    "assert_decision_grade_exports_consistent",
    "compile_decision_grade_export",
    "compile_decision_grade_exports",
    "apply_current_decision_grade_export",
    "apply_current_decision_grade_export_async",
    "decision_grade_export_inputs",
    "decision_grade_export_current_card_from_snapshot",
    "load_decision_grade_export",
    "load_historical_decision_grade_export_metadata",
    "persist_decision_grade_export",
    "publish_decision",
)


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module("polisyos.scientist.publishing.publisher"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
