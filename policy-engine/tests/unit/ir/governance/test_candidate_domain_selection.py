"""One neutral owner selects candidate domain names for all consumers."""

from __future__ import annotations

import pytest

from polisyos.ir import PolicyDomainIdentity
from polisyos.ir.governance import candidate_domain_name, select_candidate_domain


@pytest.mark.parametrize("value", [None, "", "  ", "custom", " Unknown ", "UNSPECIFIED"])
def test_absent_or_reserved_domain_is_unknown(value: str | None) -> None:
    assert candidate_domain_name(value) is None
    selected = select_candidate_domain(value, None)
    assert (selected.name, selected.status, selected.source) == ("custom", "unknown", "unresolved")


def test_explicit_hint_and_model_candidate_remain_distinct() -> None:
    selection = select_candidate_domain(" river services ", "education")
    assert (selection.name, selection.status, selection.source) == (
        "river services",
        "contested",
        "user_hint",
    )
    same = select_candidate_domain("SERVICES", "services")
    assert (same.name, same.status, same.source) == ("SERVICES", "candidate", "user_hint")
    novel = select_candidate_domain(None, "coastal logistics")
    assert (novel.name, novel.status, novel.source) == (
        "coastal logistics",
        "candidate",
        "llm_candidate",
    )


def test_nontext_input_is_not_coerced_to_a_domain() -> None:
    with pytest.raises(TypeError):
        candidate_domain_name(42)  # type: ignore[arg-type]


def test_long_scoped_identity_is_preserved_without_fixed_name_caps() -> None:
    identity = PolicyDomainIdentity(name="n" * 1025, namespace="s" * 1025, revision="v" * 257)
    reopened = PolicyDomainIdentity.model_validate(identity.model_dump(mode="json"))
    assert reopened == identity
    assert reopened.candidate_ref() == identity.candidate_ref()
