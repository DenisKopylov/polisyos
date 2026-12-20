from __future__ import annotations

from pathlib import Path

import pytest

from tools.lib.fs import measure_file_reads
from tools.quality.diagnostics import check_state_reads as checker


def _source_roots(source_root: Path) -> tuple[Path, Path]:
    nodes = source_root / "polisyos/scientist/nodes/builtins"
    engine = source_root / "polisyos/scientist/orchestration/engine/builtins"
    nodes.mkdir(parents=True)
    engine.mkdir(parents=True)
    return nodes, engine


def _evaluate_selection(source_root: Path):
    with measure_file_reads(source_root.parent) as measurement:
        selection = checker._iter_node_files(source_root, measurement)
        result = checker._check_files(
            selection.selected,
            source_root=source_root,
            measurement=measurement,
        )
        unresolved = tuple(dict.fromkeys((*selection.unresolved, *result.unresolved)))
        verdict = "UNRUN" if unresolved else result.verdict
        if unresolved != result.unresolved or verdict != result.verdict:
            result = checker.ReadCheckResult(
                verdict,
                result.findings,
                unresolved,
                result.contract_files,
            )
        receipt = measurement.snapshot(complete_verdict=verdict != "UNRUN")
    return selection, result, receipt


def test_node_spec_subclasses_and_imported_source_paths_are_resolved(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    constants = source_root / "polisyos/scientist/validation/currentness.py"
    constants.parent.mkdir(parents=True)
    constants.write_text(
        'SOURCE_READS = ("run_id", "inputs", "artifacts_index", "params")\n'
        'INPUT_POLICY_BUNDLE = "policy_bundle"\n',
        encoding="utf-8",
    )
    (nodes / "output_node.py").write_text(
        "from polisyos.scientist.validation.currentness import SOURCE_READS\n"
        "_SPEC = OutputAwareNodeSpec(state_reads=list(SOURCE_READS))\n"
        "def execute(ctx, state):\n"
        "    return state.run_id, state.inputs.get('candidate')\n",
        encoding="utf-8",
    )
    (nodes / "input_node.py").write_text(
        "from polisyos.scientist.validation.currentness import INPUT_POLICY_BUNDLE\n"
        "_SPEC = InputAwareNodeSpec(state_reads=[f'inputs.policy_bundle'])\n"
        "def execute(ctx, state):\n"
        "    return state.inputs.get(INPUT_POLICY_BUNDLE)\n",
        encoding="utf-8",
    )
    outside = source_root / "polisyos/scientist/validation/outside.py"
    outside.write_text(
        "_SPEC = NodeSpec(state_reads=[])\n"
        "def execute(ctx, state):\n"
        "    return state.artifacts_index.get('unselected')\n",
        encoding="utf-8",
    )

    selection, result, receipt = _evaluate_selection(source_root)

    assert result.verdict == "PASS", result
    assert outside not in selection.denominator
    assert constants.relative_to(tmp_path).as_posix() in {
        item["path"] for item in receipt["inputs"]
    }
    assert (nodes / "output_node.py").relative_to(tmp_path).as_posix() in {
        item["path"] for item in receipt["inputs"]
    }


def test_changed_declaration_is_content_bound_and_removal_still_fails(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    node = nodes / "sample.py"
    node.write_text(
        "_SPEC = NodeSpec(state_reads=['inputs.message'])\n"
        "def execute(ctx, state):\n"
        "    return state.inputs.get('message')\n",
        encoding="utf-8",
    )

    _, accepted, before = _evaluate_selection(source_root)
    assert accepted.verdict == "PASS"
    before_read = next(
        item
        for item in before["inputs"]
        if item["path"].endswith("sample.py") and item["operation"] == "read_text"
    )

    node.write_text(
        "_SPEC = NodeSpec(state_reads=[])\n"
        "def execute(ctx, state):\n"
        "    return state.inputs.get('message')\n",
        encoding="utf-8",
    )
    _, rejected, after = _evaluate_selection(source_root)
    after_read = next(
        item
        for item in after["inputs"]
        if item["path"].endswith("sample.py") and item["operation"] == "read_text"
    )

    assert rejected.verdict == "FAIL"
    assert any(
        "missing state_reads path 'inputs.message'" in finding for finding in rejected.findings
    )
    assert before_read["text_sha256"] != after_read["text_sha256"]


def test_unreadable_and_absent_selected_members_are_unrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    node = nodes / "sample.py"
    node.write_text(
        "_SPEC = NodeSpec(state_reads=['inputs.message'])\n"
        "def execute(ctx, state):\n"
        "    return state.inputs.get('message')\n",
        encoding="utf-8",
    )
    original_read_text = Path.read_text

    def denied(path: Path, *args, **kwargs) -> str:
        if path == node:
            raise PermissionError("synthetic unreadable selected source")
        return original_read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch, measure_file_reads(tmp_path) as measurement:
        patch.setattr(Path, "read_text", denied)
        unreadable = checker._check_files([node], source_root=source_root, measurement=measurement)
        unreadable_receipt = measurement.snapshot(complete_verdict=False)
    assert unreadable.verdict == "UNRUN"
    assert any("unreadable" in issue for issue in unreadable.unresolved)
    assert any(
        item.get("status") == "unreadable"
        for item in unreadable_receipt["inputs"]
        if item["path"].endswith("sample.py")
    )

    node.unlink()
    with measure_file_reads(tmp_path) as measurement:
        absent = checker._check_files([node], source_root=source_root, measurement=measurement)
        absent_receipt = measurement.snapshot(complete_verdict=False)
    assert absent.verdict == "UNRUN"
    assert any("absent" in issue for issue in absent.unresolved)
    assert any(
        item.get("status") == "absent"
        for item in absent_receipt["inputs"]
        if item["path"].endswith("sample.py")
    )


def test_leaf_read_does_not_cover_sibling_or_dynamic_bucket(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    node = nodes / "sample.py"
    node.write_text(
        "_SPEC = NodeSpec(state_reads=['params.foo'])\n"
        "def execute(ctx, state):\n"
        "    return state.params.get('bar')\n",
        encoding="utf-8",
    )

    _, sibling, _ = _evaluate_selection(source_root)
    assert sibling.verdict == "FAIL"
    assert any("missing state_reads path 'params.bar'" in finding for finding in sibling.findings)

    node.write_text(
        "_SPEC = NodeSpec(state_reads=['params.foo'])\n"
        "def execute(ctx, state):\n"
        "    return state.params.get(ctx.dynamic_key)\n",
        encoding="utf-8",
    )
    _, dynamic, _ = _evaluate_selection(source_root)
    assert dynamic.verdict == "FAIL"
    assert any("missing state_reads prefix 'params'" in finding for finding in dynamic.findings)

    node.write_text(
        "_SPEC = NodeSpec(state_reads=['params'])\n"
        "def execute(ctx, state):\n"
        "    return state.params.get(ctx.dynamic_key)\n",
        encoding="utf-8",
    )
    _, bucket, _ = _evaluate_selection(source_root)
    assert bucket.verdict == "PASS"


def test_container_alias_and_imported_literal_key_are_exact(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    constants = source_root / "polisyos/scientist/validation/keys.py"
    constants.parent.mkdir(parents=True)
    constants.write_text('FIELD = "foo"\n', encoding="utf-8")
    node = nodes / "sample.py"
    node.write_text(
        "from polisyos.scientist.validation.keys import FIELD\n"
        "_SPEC = NodeSpec(state_reads=['params.foo'])\n"
        "def execute(ctx, state):\n"
        "    params = dict(state.params)\n"
        "    key = FIELD\n"
        "    return params.get(key)\n",
        encoding="utf-8",
    )

    _, exact, _ = _evaluate_selection(source_root)
    assert exact.verdict == "PASS", exact

    constants.write_text('FIELD = "bar"\n', encoding="utf-8")
    _, changed_key, _ = _evaluate_selection(source_root)
    assert changed_key.verdict == "FAIL"
    assert any("missing state_reads path 'params.bar'" in item for item in changed_key.findings)


def test_required_selector_root_absence_is_unrun(tmp_path: Path) -> None:
    source_root = tmp_path / "missing-src"

    selection, result, _ = _evaluate_selection(source_root)

    assert len(selection.absent_roots) == 2
    assert result.verdict == "UNRUN"
    assert any("required selector root is absent" in issue for issue in result.unresolved)


def test_set_state_spec_declaration_is_recognized(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    _, engine = _source_roots(source_root)
    node = engine / "set_state.py"
    node.write_text(
        "_SET_STATE_SPEC = NodeSpec(state_reads=['params.value'])\n"
        "def execute(ctx, state):\n"
        "    return state.params.get('value')\n",
        encoding="utf-8",
    )

    _, result, _ = _evaluate_selection(source_root)

    assert result.verdict == "PASS", result


def test_direct_static_loop_keys_remain_exact_state_paths(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    flags = source_root / "polisyos/scientist/validation/feature_flags.py"
    flags.parent.mkdir(parents=True)
    flags.write_text('FLAG = "some.feature.flag"\n', encoding="utf-8")
    node = nodes / "sample.py"
    node.write_text(
        "from polisyos.scientist.validation.feature_flags import FLAG\n"
        "_SPEC = NodeSpec(state_reads=['params.some.feature.flag'])\n"
        "def execute(ctx, state):\n"
        "    for key in (FLAG, FLAG.replace('.', '_')):\n"
        "        if key in state.params:\n"
        "            return state.params[key]\n"
        "    return None\n",
        encoding="utf-8",
    )

    _, missing_alias, _ = _evaluate_selection(source_root)
    assert missing_alias.verdict == "FAIL"
    assert any(
        "missing state_reads path 'params.some_feature_flag'" in finding
        for finding in missing_alias.findings
    )
    assert not any(
        "missing state_reads prefix 'params'" in finding for finding in missing_alias.findings
    )

    node.write_text(
        "from polisyos.scientist.validation.feature_flags import FLAG\n"
        "_SPEC = NodeSpec(state_reads=['params.some.feature.flag', 'params.some_feature_flag'])\n"
        "def execute(ctx, state):\n"
        "    for key in (FLAG, FLAG.replace('.', '_')):\n"
        "        if key in state.params:\n"
        "            return state.params[key]\n"
        "    return None\n",
        encoding="utf-8",
    )
    _, complete, _ = _evaluate_selection(source_root)
    assert complete.verdict == "PASS", complete


def test_execute_read_without_node_spec_is_not_ignored(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    nodes, _ = _source_roots(source_root)
    node = nodes / "sample.py"
    node.write_text(
        "def execute(ctx, state):\n    return state.params.get('value')\n",
        encoding="utf-8",
    )

    _, result, _ = _evaluate_selection(source_root)

    assert result.verdict == "FAIL"
    assert any("missing state_reads path 'params.value'" in finding for finding in result.findings)
