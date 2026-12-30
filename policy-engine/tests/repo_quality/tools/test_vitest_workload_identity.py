from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.quality.testing.vitest_workload_identity import (
    VitestIdentityError,
    canonical_vitest_cases,
    vitest_identity_digest,
)

UI_ROOT = (Path.cwd() / "apps/runtime-dashboard").resolve()
MUTATION_HOOKS = "src/api/hooks/mutationHooks.test.tsx"
SOURCE = UI_ROOT / MUTATION_HOOKS
TITLE = "mutation hooks > refuses a caller scope inconsistent with the verified NL actor"


def _row(name: str, file: str = MUTATION_HOOKS) -> dict[str, str]:
    return {"file": str(UI_ROOT / file), "projectName": "unit", "name": name}


def _collect(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    return canonical_vitest_cases(rows, ui_root=UI_ROOT, expected_files=[MUTATION_HOOKS])


def test_parameter_values_make_duplicate_titles_distinct_and_stable() -> None:
    rows = [
        _row(TITLE + ' ({"userId":"another-user"})'),
        _row(TITLE + ' ({"controlActorRef":"sha256:bbbb"})'),
    ]
    cases = _collect(rows)
    assert len(cases) == 2
    assert cases[0]["node_id"] != cases[1]["node_id"]
    assert cases == _collect(list(reversed(rows)))
    assert vitest_identity_digest(cases) == vitest_identity_digest(_collect(list(reversed(rows))))


def test_removal_and_same_count_replacement_change_identity_digest() -> None:
    rows = [
        _row(TITLE + ' ({"userId":"another-user"})'),
        _row(TITLE + ' ({"controlActorRef":"sha256:bbbb"})'),
    ]
    baseline = vitest_identity_digest(_collect(rows))
    removed = vitest_identity_digest(_collect(rows[:1]))
    replaced = vitest_identity_digest(
        _collect([rows[0], _row(TITLE + ' ({"controlActorRef":"sha256:cccc"})')])
    )
    assert baseline != removed
    assert baseline != replaced


def test_duplicate_case_identity_fails_closed() -> None:
    row = _row(TITLE)
    with pytest.raises(VitestIdentityError, match="duplicate Vitest case identity"):
        _collect([row, dict(row)])


def test_same_count_title_without_parameters_is_not_disambiguated_by_order() -> None:
    row = _row(TITLE)
    with pytest.raises(VitestIdentityError, match="duplicate Vitest case identity"):
        _collect([row, dict(row)])


def test_missing_or_foreign_file_fails_closed() -> None:
    second = "src/features/runs/api/useHumanDecisions.test.tsx"
    with pytest.raises(VitestIdentityError, match="file set mismatch"):
        canonical_vitest_cases(
            [_row("some test")], ui_root=UI_ROOT, expected_files=[MUTATION_HOOKS, second]
        )
    with pytest.raises(VitestIdentityError, match="outside the selected file set"):
        _collect([_row("some test", file="src/unselected/other.test.ts")])


def test_fresh_source_preserves_mutation_hook_parameters_in_case_titles() -> None:
    source = SOURCE.read_text(encoding="utf-8")
    assert '"refuses a caller scope inconsistent with the verified NL actor (%j)"' in source


def test_case_id_encoding_is_unambiguous_json() -> None:
    case = _collect([_row('case with "quotes" and 雪')])[0]
    assert json.loads(case["node_id"]) == ["unit", MUTATION_HOOKS, 'case with "quotes" and 雪']
