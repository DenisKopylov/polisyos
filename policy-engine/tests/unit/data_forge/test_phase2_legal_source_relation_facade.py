from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

import pytest

import polisyos.lex as lex
from polisyos.data_forge.read_api import legal

if TYPE_CHECKING:
    from pathlib import Path


def test_legal_read_api_exports_canonical_source_relation_contracts() -> None:
    canonical = import_module("polisyos.data_forge.domains.legal.source_relation")

    assert set(canonical.__all__).issubset(legal.__all__)
    for name in canonical.__all__:
        assert getattr(legal, name) is getattr(canonical, name)

    assert lex.LegalSourceRelationRefusal is legal.LegalSourceRelationRefusal
    assert (
        lex.LegalSourceRelationVerificationMissingError
        is legal.LegalSourceRelationVerificationMissingError
    )


def test_legal_read_api_preserves_candidate_disposition_and_refuses_authority() -> None:
    disposition = legal.current_legal_source_relation_disposition()

    assert disposition is legal.CURRENT_LEGAL_SOURCE_RELATION_DISPOSITION
    assert disposition.trust_tier == "search_candidate"
    assert disposition.refusal == legal.LEGAL_SOURCE_RELATION_REFUSAL
    assert disposition.refusal.status == "verification_missing"

    with pytest.raises(legal.LegalSourceRelationVerificationMissingError) as caught:
        legal.require_legal_source_relation_verification()

    assert caught.value.refusal is legal.LEGAL_SOURCE_RELATION_REFUSAL
    assert caught.value.refusal.to_payload() == {
        "code": "legal_source_relation_verification_not_established",
        "status": "verification_missing",
    }


@pytest.mark.parametrize("rebind", [False, True], ids=["missing", "replaced"])
def test_legal_search_refusal_does_not_depend_on_the_public_export_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebind: bool
) -> None:
    canonical = import_module("polisyos.data_forge.domains.legal.source_relation")
    verifier = "require_legal_source_relation_verification"
    assert getattr(legal, verifier) is getattr(canonical, verifier)
    if rebind:
        monkeypatch.setitem(
            legal._EXPORTS,
            verifier,
            (canonical.__name__, "current_legal_source_relation_disposition"),
        )
        monkeypatch.setitem(vars(legal), verifier, lambda: None)
    else:
        monkeypatch.delitem(legal._EXPORTS, verifier)
        monkeypatch.delitem(vars(legal), verifier)

    def reject_path_access(_path: Path) -> None:
        pytest.fail("Legal search reached the output path before source relation verification")

    monkeypatch.setattr(legal, "Path", reject_path_access)

    with pytest.raises(canonical.LegalSourceRelationVerificationMissingError) as caught:
        legal.search_legal_knowledge_graph(output_dir=tmp_path, query="procurement", top_k=1)

    assert caught.value.refusal is canonical.LEGAL_SOURCE_RELATION_REFUSAL
