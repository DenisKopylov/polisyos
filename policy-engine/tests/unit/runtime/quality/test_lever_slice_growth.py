"""The N4 prompt makes its catalogue scope and selection limits explicit."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from polisyos.runtime.quality import design_generation as dg


def _problem() -> SimpleNamespace:
    return SimpleNamespace(
        design_problem_id="small_case",
        domain="general",
        problem_statement="improve services",
        outcome_of_interest=SimpleNamespace(target_variable="outcome", metric_id="coverage"),
        objectives=(),
        constraints=(),
        stakeholders=(),
        candidate_lever_space=SimpleNamespace(candidate_levers=()),
    )


@dataclass(frozen=True)
class _Frame:
    success_criteria: dict[str, object] = field(default_factory=dict)
    context: dict[str, object] = field(default_factory=dict)
    assumptions: tuple[str, ...] = ()


def test_ninth_value_is_available_with_a_larger_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    values = [f"choice_{i}" for i in range(9)]
    _, default, _ = dg._compact_parameter_facts({"values": values}, {})
    assert len(default["allowed_values"]) == 8
    assert default["allowed_values_total"] == 9
    assert default["allowed_values_complete"] is False

    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_VALUES", "9")
    _, expanded, _ = dg._compact_parameter_facts({"values": values}, {})
    assert expanded["allowed_values"][-1] == "choice_8"
    assert len(expanded["allowed_values"]) == 9
    assert "allowed_values_complete" not in expanded

    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_VALUES", "0")
    _, exhausted, _ = dg._compact_parameter_facts({"values": values}, {})
    assert exhausted["allowed_values"] == ()
    assert exhausted["allowed_values_complete"] is False
    assert exhausted["allowed_values_total"] == 9
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_VALUES", "invalid")
    _, unknown, _ = dg._compact_parameter_facts({"values": values}, {})
    assert unknown["allowed_values"] == ()
    assert unknown["allowed_values_limit_unavailable"] is True


def test_twenty_first_entry_and_exact_character_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = tuple(dg.LeverSpaceSliceEntry(operator_kind=f"operator_{i:02d}") for i in range(21))
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS", "100000")
    assert len(dg._cap_lever_space_entries(entries, design_problem=_problem())) == 20
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_TOP_K", "21")
    selected = dg._cap_lever_space_entries(entries, design_problem=_problem())
    assert len(selected) == 21
    assert {row.operator_kind for row in selected} == {row.operator_kind for row in entries}

    payload = [dg._compact_slice_entry_payload(entry) for entry in selected]
    exact_chars = len(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS", str(exact_chars))
    assert len(dg._cap_lever_space_entries(entries, design_problem=_problem())) == 21
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS", str(exact_chars - 1))
    assert len(dg._cap_lever_space_entries(entries, design_problem=_problem())) == 20
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS", "1")
    assert not dg._cap_lever_space_entries(entries, design_problem=_problem())
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS", "100000")
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_TOP_K", "0")
    assert not dg._cap_lever_space_entries(entries, design_problem=_problem())
    monkeypatch.setenv("POLISYOS_GY_N4_LEVER_SLICE_TOP_K", "not-a-number")
    assert not dg._cap_lever_space_entries(entries, design_problem=_problem())


def test_prompt_exposes_unknown_catalogue_coverage() -> None:
    slice_ = dg.LeverSpacePromptSlice(
        status="derived",
        content_hash="sha256:" + "a" * 64,
        entries=(dg.LeverSpaceSliceEntry(operator_kind="declared_operation"),),
    )
    frame = dg._with_lever_space_prompt_slice(_Frame(), lever_space_prompt_slice=slice_)
    payload = frame.success_criteria["lever_space_prompt_slice"]
    assert isinstance(payload, dict)
    assert payload["catalog_coverage"] == "not_established"
    assert payload["non_constraining"] is True
