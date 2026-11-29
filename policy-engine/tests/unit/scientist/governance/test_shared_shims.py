from __future__ import annotations

import importlib
import sys

import pytest


def test_profiles_shim_points_to_core() -> None:
    from polisyos.core.governance.profiles import ValidationProfile as CoreValidationProfile
    from polisyos.scientist.governance.profiles import ValidationProfile as LegacyValidationProfile

    assert LegacyValidationProfile is CoreValidationProfile


def test_pass_facade_resolves_core_when_legacy_imports_are_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.governance.passes.base import PassContext
    from polisyos.core.governance.passes.legal_pass import LegalPass
    from polisyos.core.governance.passes.safety_pass import SafetyPass
    from polisyos.scientist.governance import passes

    for module in ("base", "legal_pass", "safety_pass"):
        monkeypatch.setitem(sys.modules, f"{passes.__name__}.{module}", None)

    assert passes.PassContext is PassContext
    assert passes.LegalPass is LegalPass
    assert passes.SafetyPass is SafetyPass


@pytest.mark.parametrize(
    "address",
    [
        "polisyos.scientist.evidence._shim",
        "polisyos.scientist.governance.passes.base",
        "polisyos.scientist.governance.passes.legal_pass",
        "polisyos.scientist.governance.passes.safety_pass",
    ],
)
def test_retired_internal_evidence_and_pass_addresses_are_missing(address: str) -> None:
    with pytest.raises(ModuleNotFoundError) as missing:
        importlib.import_module(address)

    assert missing.value.name == address


def test_legal_backend_shims_point_to_core() -> None:
    from polisyos.core.governance.legal.ast_policy import ASTPolicy as CoreASTPolicy
    from polisyos.core.governance.legal.backends.expr_ast import (
        ExpressionASTBackend as CoreExpressionASTBackend,
    )
    from polisyos.core.governance.legal.backends.stub import StubBackend as CoreStubBackend
    from polisyos.scientist.governance.legal.ast_policy import ASTPolicy as LegacyASTPolicy
    from polisyos.scientist.governance.legal.backends.expr_ast import (
        ExpressionASTBackend as LegacyExpressionASTBackend,
    )
    from polisyos.scientist.governance.legal.backends.stub import StubBackend as LegacyStubBackend

    assert LegacyASTPolicy is CoreASTPolicy
    assert LegacyExpressionASTBackend is CoreExpressionASTBackend
    assert LegacyStubBackend is CoreStubBackend
