"""Check finite source type aliases in a plain current-source read."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from polisyos.runtime.quality import confidence_ledger as ledger

_CASES = (
    ("polisyos.core.contracts.method_input", "RegistrySlotId"),
    ("polisyos.ir.migrations.base", "MigrationFn"),
    ("polisyos.ir.kernel.values", "ParamValue"),
    ("polisyos.ir.kernel.numbers", "DecimalValue"),
    ("polisyos.ir.kernel.numbers", "NonNegativeDecimal"),
    ("polisyos.ir.governance.selector_expr", "SelectorValue"),
    ("polisyos.ir.governance.selector_expr", "SelectorExpr"),
    ("polisyos.ir.kernel.units", "UnitSpecType"),
    ("polisyos.pdc._impl.evaluation_safety", "Digest"),
    ("polisyos.pdc._impl.evaluation_safety", "NamespacedEvalSafetyId"),
)


def _project(
    module_name: str,
    export: str,
    *,
    ordinary: bool,
    candidate: object | None = None,
) -> tuple[object, object, bool]:
    root = Path(__file__).resolve().parents[4]
    module = importlib.import_module(module_name)
    relative = ledger._repository_module_source(root, module_name, directory_entries={})
    assert relative is not None
    analysis = ledger._IntegrityAnalysisContext()
    active_token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(analysis)
    ordinary_token = ledger._ORDINARY_SOURCE_READ.set(analysis) if ordinary else None
    try:
        tree = analysis.source_tree(root / relative)
        declaration = next(
            statement
            for statement in tree.body
            if isinstance(statement, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == export for target in statement.targets
            )
        )
        expected = ledger._source_type_expression_projection(
            declaration.value,
            repo_root=root,
            tree=tree,
            module=module,
            module_name=module_name,
            source_index=ledger._AuthorityImportClosureSourceIndex(
                {}, {}, source_closure_candidate=True
            ),
        )
        actual = vars(module)[export]
        selected = actual if candidate is None else candidate
        matched = bool(
            expected is not ledger._SOURCE_DERIVATION_FAILED
            and ledger._source_resolved_annotation_matches(
                selected, expected, selected_export=(module_name, export)
            )
        )
        return expected, actual, matched
    finally:
        if ordinary_token is not None:
            ledger._ORDINARY_SOURCE_READ.reset(ordinary_token)
        ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(active_token)


def test_ordinary_direct_aliases_match_their_source_profiles() -> None:
    """Bind finite aliases and Pydantic metadata without invoking providers."""
    for module_name, export in _CASES:
        expected, _actual, matched = _project(module_name, export, ordinary=True)
        assert ledger._ordinary_source_read_active() is False
        assert type(expected) is ledger._SourceResolvedAnnotation, (module_name, export)
        assert matched, (module_name, export)


def test_ordinary_direct_aliases_stay_unestablished_without_plain_read_scope() -> None:
    """A source candidate alone never authorizes ordinary-object matching."""
    for module_name, export in _CASES:
        expected, _actual, matched = _project(module_name, export, ordinary=False)
        assert expected is ledger._SOURCE_DERIVATION_FAILED, (module_name, export)
        assert not matched, (module_name, export)


def test_ordinary_direct_aliases_reject_a_rebound_runtime_export() -> None:
    """A structurally different runtime binding cannot match a source alias."""
    for module_name, export in _CASES:
        expected, _actual, matched = _project(
            module_name, export, ordinary=True, candidate=list[int]
        )
        assert type(expected) is ledger._SourceResolvedAnnotation, (module_name, export)
        assert not matched, (module_name, export)


def test_ordinary_pydantic_aliases_reject_changed_validator_constraint_and_pattern() -> None:
    """Each accepted metadata family rejects a source-distinct live value."""
    from decimal import Decimal
    from typing import Annotated

    from pydantic import BeforeValidator, Field, StringConstraints

    from polisyos.ir.kernel.base import reject_float

    def alternate_validator(value: object) -> object:
        return value

    candidates = (
        (
            "polisyos.ir.kernel.numbers",
            "DecimalValue",
            Annotated[Decimal, BeforeValidator(alternate_validator)],
        ),
        (
            "polisyos.ir.kernel.numbers",
            "NonNegativeDecimal",
            Annotated[Decimal, BeforeValidator(reject_float), Field(ge=1)],
        ),
        (
            "polisyos.pdc._impl.evaluation_safety",
            "Digest",
            Annotated[str, StringConstraints(pattern=r"^sha256:[A-F]{64}$")],
        ),
    )
    for module_name, export, candidate in candidates:
        expected, _actual, matched = _project(
            module_name, export, ordinary=True, candidate=candidate
        )
        assert type(expected) is ledger._SourceResolvedAnnotation, (module_name, export)
        assert not matched, (module_name, export)


def test_decimal_needs_stdlib_and_native_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    """An internally consistent path or facade alone cannot supply the native class."""
    import decimal
    import sys

    name = "polisyos.ir.kernel.numbers"
    assert _project(name, "DecimalValue", ordinary=True)[2]
    with monkeypatch.context() as change:
        change.delitem(sys.modules, "_decimal")
        assert not _project(name, "DecimalValue", ordinary=True)[2]
    with monkeypatch.context() as change:
        fake = str(Path(__file__).with_name("decimal.py"))
        change.setattr(decimal, "__file__", fake)
        change.setattr(decimal.__spec__, "origin", fake)
        change.setattr(decimal.__spec__.loader, "path", fake)
        assert not _project(name, "DecimalValue", ordinary=True)[2]


def test_current_registry_pattern_reconciles_its_literal_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An altered facade and consumer cannot collectively replace the declared pattern."""
    from typing import Annotated

    from pydantic import Field

    from polisyos.core.contracts import method_input
    from polisyos.ir import kernel
    from polisyos.ir.kernel import base

    name = method_input.__name__
    assert _project(name, "RegistrySlotId", ordinary=True)[2]
    replacement = ".*"
    other = Annotated[str, Field(pattern=replacement)]
    assert not _project(name, "RegistrySlotId", ordinary=True, candidate=other)[2]
    with monkeypatch.context() as change:
        for module in (kernel, method_input, base):
            change.setattr(module, "SLOT_ID_PATTERN", replacement)
        assert not _project(name, "RegistrySlotId", ordinary=True, candidate=other)[2]
