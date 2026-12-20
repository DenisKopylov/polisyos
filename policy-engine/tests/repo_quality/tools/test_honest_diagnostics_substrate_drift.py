# ruff: noqa: S101

from __future__ import annotations

from pathlib import Path

from tools.quality.validation import check_substrate_drift as drift

REPO_ROOT = Path(__file__).resolve().parents[3]
REQUIRED_ANTI_DRIFT_FIELDS = {
    "xfail_strict_count",
    "xfail_non_strict_count",
    "skip_count_substrate_tests",
    "allow_fallback_count",
    "fixture_serious_consumption_count",
    "warn_closeout_acceptance_count",
    "adr_softening_findings",
    "non_goal_violations",
    "ci_tier_violations",
    "ci_tier_dynamic_selector_files",
    "ci_tier_default_parameter_id_unresolved_files",
    "ci_tier_unresolved_by_construction",
    "temporary_exception_violations",
    "violations",
    "status",
}


def test_honest_diagnostics_substrate_drift_current_scope_passes() -> None:
    payload = drift.build_substrate_drift_payload(repo_root=REPO_ROOT)

    assert payload["status"] == "pass"
    assert set(payload) >= REQUIRED_ANTI_DRIFT_FIELDS
    assert payload["xfail_strict_count"] == 0
    assert payload["xfail_non_strict_count"] == 0
    assert payload["skip_count_substrate_tests"] == 0
    assert payload["fixture_serious_consumption_count"] == 0
    assert payload["warn_closeout_acceptance_count"] == 0
    assert payload["non_goal_violations"] == []
    assert payload["ci_tier_violations"] == []
    assert payload["temporary_exception_violations"] == []


def test_honest_diagnostics_substrate_drift_scans_archived_wave6_plan() -> None:
    payload = drift.build_substrate_drift_payload(repo_root=REPO_ROOT)

    assert (
        "docs/plans/archive/2026-05-16-policyos-honest-diagnostics-substrate-implementation-plan.md"
        in payload["scan_paths"]
    )
    assert "docs/plans/active/POLICYOS_HONEST_DIAGNOSTICS_SUBSTRATE_IMPLEMENTATION_PLAN.md" not in {
        violation["path"] for violation in payload["violations"]
    }


def test_honest_diagnostics_substrate_drift_rejects_non_strict_xfail(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_non_strict_xfail.py"
    target.write_text(
        "\n".join(
            [
                "import pytest",
                "",
                "@pytest.mark.xfail(reason='temporary')",
                "def test_hds_control():",
                "    assert False",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert payload["xfail_non_strict_count"] == 1
    assert _codes(payload) == {"hds_non_strict_xfail"}


def test_honest_diagnostics_substrate_drift_rejects_permanent_skip(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_skip.py"
    target.write_text(
        "\n".join(
            [
                "import pytest",
                "",
                "@pytest.mark.skip(reason='do not run')",
                "def test_hds_control():",
                "    assert False",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert payload["skip_count_substrate_tests"] == 1
    assert _codes(payload) == {"hds_permanent_skip"}


def test_honest_diagnostics_substrate_drift_rejects_module_level_skip(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_module_skip.py"
    target.write_text(
        "\n".join(
            [
                "import pytest",
                "",
                "pytestmark = pytest.mark.skip(reason='broad skip')",
                "",
                "def test_hds_control():",
                "    assert False",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert payload["skip_count_substrate_tests"] == 1
    assert _codes(payload) == {"hds_permanent_skip"}


def test_hds_reports_profile_prerequisites_without_treating_them_as_executed(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_profile.py"
    target.write_text(
        "import os, pytest\n"
        "from pytest import skip as defer\n"
        "@pytest.mark.skipif(not os.environ.get('PROFILE'), reason='needs launcher')\n"
        "def test_profile():\n"
        "    if os.name != 'posix':\n"
        "        defer('needs posix')\n"
        "    assert True\n"
    )
    report = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])
    assert report["source_audit_status"] == "pass"
    assert report["status"] == "fail"
    assert _codes(report) == {"hds_conditional_skip_execution_not_established"}
    assert report["skip_count_substrate_tests"] == 0
    assert report["skip_site_count"] == 2
    assert report["conditional_skip_execution"] == "not_established"
    gates = report["conditional_skip_sites"]
    assert [(row["path"], row["line"], row["reason"]) for row in gates] == [
        ("test_profile.py", 3, "needs launcher"),
        ("test_profile.py", 6, "needs posix"),
    ]
    assert "PROFILE" in gates[0]["condition"]
    assert "posix" in gates[1]["condition"]
    rendered = drift.render_text(report)
    assert "not_established" in rendered and "test_profile.py:6" in rendered


def test_hds_rejects_permanent_runtime_and_module_wide_skip_controls(tmp_path: Path) -> None:
    target = tmp_path / "test_omission.py"
    for source in (
        "@pytest.mark.skipif(True, reason='permanent')\ndef test_case(): pass",
        "@pytest.mark.skip\ndef test_case(): pass",
        "def test_case(): pytest.skip('permanent')",
        "defer = pytest.skip\ndef test_case(): defer('always')",
        "def test_case():\n    if True: pytest.skip('always')",
        "if os.name == 'posix': pytest.skip('broad', allow_module_level=True)",
        "pytestmark = pytest.mark.skipif(os.name == 'posix', reason='broad')",
        "gate = pytest.mark.skipif(os.name == 'posix', reason='broad')\npytestmark = [gate]",
    ):
        target.write_text("import os, pytest\n" + source + "\n")
        report = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])
        assert report["status"] == "fail", source
        assert report["skip_count_substrate_tests"] == 1
        assert _codes(report) == {"hds_permanent_skip"}


def test_honest_diagnostics_substrate_drift_rejects_fixture_serious_consumption(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_fixture_consumption.py"
    target.write_text(
        "FIXTURE_SERIOUS_CONSUMPTION_ALLOWED = True\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert payload["fixture_serious_consumption_count"] == 1
    assert _codes(payload) == {"hds_fixture_serious_consumption"}


def test_honest_diagnostics_substrate_drift_rejects_warn_closeout_acceptance(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_warn_acceptance.py"
    target.write_text(
        "WARN_CLOSEOUT_ACCEPTANCE_ALLOWED = True\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert payload["warn_closeout_acceptance_count"] == 1
    assert _codes(payload) == {"hds_warn_closeout_acceptance"}


def test_honest_diagnostics_substrate_drift_rejects_adr_softening(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_adr_softening.py"
    target.write_text(
        "ADR_SOFTENING_ALLOWED = True\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert _codes(payload) == {"hds_adr_softening"}
    assert payload["adr_softening_findings"] != []


def test_honest_diagnostics_substrate_drift_rejects_non_goal_violation(
    tmp_path: Path,
) -> None:
    target = tmp_path / "test_hds_non_goal.py"
    target.write_text(
        "HDS_NON_GOAL_VIOLATION = True\n",
        encoding="utf-8",
    )

    payload = drift.build_substrate_drift_payload(repo_root=tmp_path, scan_paths=[target])

    assert payload["status"] == "fail"
    assert _codes(payload) == {"hds_non_goal_violation"}
    assert payload["non_goal_violations"] != []


def test_honest_diagnostics_substrate_drift_rejects_duplicate_tier_declaration(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_duplicate_tier.py"
    target.parent.mkdir(parents=True)
    target.write_text("def test_hds_control():\n    assert True\n", encoding="utf-8")
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(
        ci_tiers,
        tests=[
            {"path": "tests/test_hds_duplicate_tier.py", "tier": "fast-pr"},
            {"path": "tests/test_hds_duplicate_tier.py", "tier": "nightly"},
        ],
    )
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(tmp_path / "invariants.toml")

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert "hds_test_tier_duplicate" in _codes(payload)


def test_honest_diagnostics_substrate_drift_rejects_slow_test_without_tier(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_slow_without_tier.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "\n".join(
            [
                "import pytest",
                "",
                "@pytest.mark.slow",
                "def test_hds_control():",
                "    assert True",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(ci_tiers, tests=[])
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(tmp_path / "invariants.toml")

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert _codes(payload) >= {"hds_test_tier_missing", "hds_slow_test_tier_missing"}


def test_honest_diagnostics_substrate_drift_requires_non_fast_tier_for_mixed_files(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_mixed.py"
    target.parent.mkdir(parents=True)
    tiers = tmp_path / "tiers.toml"
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    registry = _write_invariant_registry(tmp_path / "invariants.toml")

    def codes(tier: str) -> set[str]:
        _write_ci_tiers(tiers, tests=[{"path": "tests/test_mixed.py", "tier": tier}])
        payload = drift.build_substrate_drift_payload(
            repo_root=tmp_path,
            scan_paths=[target],
            ci_tiers_path=tiers,
            decision_log_path=decision_log,
            invariant_registry_path=registry,
        )
        assert _codes(payload) == {issue["code"] for issue in payload["ci_tier_violations"]}
        return _codes(payload)

    for marker in (
        "@pytest.mark.slow",
        "@pytest.mark.integration",
        "pytestmark = pytest.mark.performance",
        "@pytest.mark.parametrize('x', [1, pytest.param(2, marks=pytest.mark.integration)])",
        "from pytest import mark as pm\n@pm.integration",
        "import pytest as pt\n@pt.mark.performance",
        "from pytest import mark\n@mark.slow",
    ):
        target.write_text(f"import pytest\n{marker}\ndef test_mixed(x):\n    assert x\n")
        assert codes("fast-pr") == {"hds_slow_test_tier_fast"}
        assert codes("integration-pr") == set()
    target.write_text('def test_text():\n    assert "pytest.mark.integration"\n')
    assert codes("fast-pr") == set()


def test_honest_diagnostics_substrate_drift_reads_literal_slow_parameter_ids(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_parameter_ids.py"
    target.parent.mkdir(parents=True)
    tiers = tmp_path / "tiers.toml"
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    registry = _write_invariant_registry(tmp_path / "invariants.toml")
    sources = (
        "import pytest\n"
        "@pytest.mark.parametrize('value', [1, 2], ids=['ordinary', 'slow-case'])\n"
        "def test_id(value):\n    assert value\n",
        "from pytest import mark as pm, param as case\n"
        "IDS = ('ordinary', 'slow-alias')\n"
        "@pm.parametrize('value', [1, 2], ids=IDS)\n"
        "def test_id_alias(value):\n    assert value\n"
        "SLOW_ID = 'slow-row'\n"
        "@pm.parametrize('value', [case(3, id=SLOW_ID)])\n"
        "def test_param_alias(value):\n    assert value\n"
        "@pm.parametrize('value', [case('slow-default')])\n"
        "def test_param_value_alias(value):\n    assert value\n",
        "import pytest\n"
        "@pytest.fixture(params=[1, 2], ids=['ordinary', 'slow-fixture'])\n"
        "def value(request):\n    return request.param\n"
        "def test_fixture_id(value):\n    assert value\n",
        "import pytest as pt\n"
        "@pt.fixture(params=['ordinary', 'slow-default'])\n"
        "def value(request):\n    return request.param\n"
        "def test_fixture_default(value):\n    assert value\n",
        "import pytest\n"
        "@pytest.mark.parametrize('a,b', [[1, 'slow-default']])\n"
        "def test_pair(a, b):\n    assert a and b\n",
        "import pytest\n"
        "@pytest.mark.parametrize('n', [1, 2], False, ['regular', 'slow-by-position'])\n"
        "def test_positional(n):\n    assert n\n",
        "import pytest\n"
        "ID = 'slow-case'\n"
        "@pytest.mark.parametrize('value', [ID], ids=[None])\n"
        "def test_named(value):\n    assert value\n",
        "from pytest import fixture as fx\n"
        "@fx(params=[1, 2], ids=['ordinary', 'slow-fixture'])\n"
        "def value(request):\n    return request.param\n"
        "def test_fixture_id(value):\n    assert value\n",
    )
    for source in sources:
        target.write_text(source, encoding="utf-8")
        for tier, expected in (("fast-pr", "hds_slow_test_tier_fast"), ("integration-pr", None)):
            _write_ci_tiers(tiers, tests=[{"path": "tests/test_parameter_ids.py", "tier": tier}])
            payload = drift.build_substrate_drift_payload(
                repo_root=tmp_path,
                scan_paths=[target],
                ci_tiers_path=tiers,
                decision_log_path=decision_log,
                invariant_registry_path=registry,
            )
            if expected is None:
                assert _codes(payload) == set()
            else:
                assert expected in _codes(payload)

    target.write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', ['ordinary'])\n"
        "def test_text(value):\n    assert 'slow is ordinary text'\n"
        "@pytest.fixture(params=['slow-label'], ids=['ordinary'])\n"
        "def ready(request):\n    return request.param\n"
        "def test_ordinary(ready):\n    assert ready\n"
        "@pytest.mark.parametrize('value', [pytest.param('x', id='clean')], ids=['slow'])\n"
        "def test_override(value):\n    assert value\n",
        encoding="utf-8",
    )
    _write_ci_tiers(tiers, tests=[{"path": "tests/test_parameter_ids.py", "tier": "fast-pr"}])
    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=tiers,
        decision_log_path=decision_log,
        invariant_registry_path=registry,
    )
    assert _codes(payload) == set()


def test_honest_diagnostics_substrate_drift_discloses_dynamic_parameter_ids(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_dynamic_parameter_ids.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', values, ids=parameter_ids)\n"
        "def test_dynamic_id(value):\n    assert value\n",
        encoding="utf-8",
    )
    tiers = tmp_path / "tiers.toml"
    _write_ci_tiers(
        tiers,
        tests=[{"path": "tests/test_dynamic_parameter_ids.py", "tier": "fast-pr"}],
    )
    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=tiers,
        decision_log_path=_write_decision_log(tmp_path / "decision-log.md"),
        invariant_registry_path=_write_invariant_registry(tmp_path / "invariants.toml"),
    )

    assert payload["status"] == "fail"
    assert _codes(payload) == {"hds_slow_test_tier_unresolved"}
    assert payload["ci_tier_dynamic_selector_files"] == ["tests/test_dynamic_parameter_ids.py"]
    assert "unresolved_by_construction" in drift.render_text(payload)

    _write_ci_tiers(
        tiers,
        tests=[{"path": "tests/test_dynamic_parameter_ids.py", "tier": "integration-pr"}],
    )
    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=tiers,
        decision_log_path=tmp_path / "decision-log.md",
        invariant_registry_path=tmp_path / "invariants.toml",
    )
    assert _codes(payload) == set()

    target.write_text(
        "def pytest_collection_modifyitems(config, items):\n    pass\n"
        "def test_hook_id():\n    assert True\n",
        encoding="utf-8",
    )
    _write_ci_tiers(
        tiers,
        tests=[{"path": "tests/test_dynamic_parameter_ids.py", "tier": "fast-pr"}],
    )
    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=tiers,
        decision_log_path=tmp_path / "decision-log.md",
        invariant_registry_path=tmp_path / "invariants.toml",
    )
    assert _codes(payload) == {"hds_slow_test_tier_unresolved"}


def test_honest_diagnostics_substrate_drift_reports_dynamic_default_parameter_ids(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_dynamic_default_ids.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "from pytest import fixture as fx, mark as pm\n"
        "def generated_values():\n    return ['ordinary', 'possibly-slow']\n"
        "@pm.parametrize('value', generated_values())\n"
        "def test_parametrize_default(value):\n    assert value\n"
        "@fx(params=generated_values())\n"
        "def generated_fixture(request):\n    return request.param\n"
        "def test_fixture_default(generated_fixture):\n    assert generated_fixture\n",
        encoding="utf-8",
    )
    tiers = tmp_path / "tiers.toml"
    _write_ci_tiers(tiers, tests=[{"path": "tests/test_dynamic_default_ids.py", "tier": "fast-pr"}])
    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=tiers,
        decision_log_path=_write_decision_log(tmp_path / "decision-log.md"),
        invariant_registry_path=_write_invariant_registry(tmp_path / "invariants.toml"),
    )

    assert payload["ci_tier_violations"] == []
    assert payload["ci_tier_default_parameter_id_unresolved_files"] == [
        "tests/test_dynamic_default_ids.py"
    ]
    assert payload["ci_tier_dynamic_selector_files"] == []
    assert payload["status"] == "pass"
    assert "tests/test_dynamic_default_ids.py" in drift.render_text(payload)


def test_honest_diagnostics_substrate_drift_uses_pytest_test_file_patterns(
    tmp_path: Path,
) -> None:
    quality_tests = tmp_path / "tests" / "unit" / "runtime" / "quality"
    quality_tests.mkdir(parents=True)
    test_prefix = quality_tests / "test_hds_unregistered.py"
    test_suffix = quality_tests / "local_data_only_test.py"
    both_patterns = quality_tests / "test_local_data_only_test.py"
    helper = quality_tests / "adapter_registry_test_support.py"
    test_content = "def test_control():\n    assert True\n"
    test_prefix.write_text(test_content, encoding="utf-8")
    test_suffix.write_text(test_content, encoding="utf-8")
    both_patterns.write_text(test_content, encoding="utf-8")
    helper.write_text("def build_test_fixture():\n    return object()\n", encoding="utf-8")
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(ci_tiers, tests=[])
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(tmp_path / "invariants.toml")

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[quality_tests],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert {
        violation["path"]
        for violation in payload["ci_tier_violations"]
        if violation["code"] == "hds_test_tier_missing"
    } == {
        "tests/unit/runtime/quality/test_hds_unregistered.py",
        "tests/unit/runtime/quality/local_data_only_test.py",
        "tests/unit/runtime/quality/test_local_data_only_test.py",
    }


def test_honest_diagnostics_substrate_drift_rejects_unregistered_strict_xfail(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_new_xfail.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "\n".join(
            [
                "import pytest",
                "",
                "HDS_RED_XFAIL = pytest.mark.xfail(strict=True, reason='temporary')",
                "",
                "@HDS_RED_XFAIL",
                "def test_hds_control():",
                "    assert False",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(
        ci_tiers,
        tests=[{"path": "tests/test_hds_new_xfail.py", "tier": "fast-pr"}],
        xfail_strict_count=0,
    )
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(tmp_path / "invariants.toml")

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert "hds_strict_xfail_unregistered" in _codes(payload)


def test_honest_diagnostics_substrate_drift_requires_decision_log_for_temporary_exception(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_registered_xfail.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "\n".join(
            [
                "import pytest",
                "",
                "HDS_RED_XFAIL = pytest.mark.xfail(strict=True, reason='temporary')",
                "",
                "@HDS_RED_XFAIL",
                "def test_hds_control():",
                "    assert False",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(
        ci_tiers,
        tests=[{"path": "tests/test_hds_registered_xfail.py", "tier": "fast-pr"}],
        xfail_strict_count=1,
        exceptions=[
            {
                "exception_id": "HDS-XFAIL-TEST",
                "kind": "strict_xfail",
                "invariant_id": "HDS-MCG-TEST",
                "decision_id": "DL-HDS-9999",
                "max_count": 1,
                "path_globs": ["tests/test_hds_registered_xfail.py"],
            }
        ],
    )
    decision_log = _write_decision_log(
        tmp_path / "decision-log.md",
        owner="",
        invariant="",
        revisit_wave="",
    )
    invariant_registry = _write_invariant_registry(
        tmp_path / "invariants.toml",
        temporary_exception_ids=["HDS-XFAIL-TEST"],
    )

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert "hds_decision_log_exception_incomplete" in _codes(payload)


def test_honest_diagnostics_substrate_drift_rejects_fallback_without_permission(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_fallback.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "POLICY = {'allow_mock_fallback': True}\n",
        encoding="utf-8",
    )
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(
        ci_tiers,
        tests=[{"path": "tests/test_hds_fallback.py", "tier": "fast-pr"}],
    )
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(tmp_path / "invariants.toml")

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert "hds_fallback_allowance_without_registry" in _codes(payload)


def test_honest_diagnostics_substrate_drift_rejects_fallback_without_invariant_permission(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_registered_fallback.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "POLICY = {'allow_mock_fallback': True}\n",
        encoding="utf-8",
    )
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(
        ci_tiers,
        tests=[{"path": "tests/test_hds_registered_fallback.py", "tier": "fast-pr"}],
        exceptions=[
            {
                "exception_id": "HDS-FALLBACK-TEST",
                "kind": "fallback_allowance",
                "invariant_id": "HDS-MCG-TEST",
                "decision_id": "DL-HDS-9999",
                "max_count": 1,
                "path_globs": ["tests/test_hds_registered_fallback.py"],
                "fallback_flags": ["allow_mock_fallback"],
            }
        ],
    )
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(
        tmp_path / "invariants.toml",
        temporary_exception_ids=[],
    )

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "fail"
    assert "hds_temporary_exception_invariant_permission_missing" in _codes(payload)


def test_honest_diagnostics_substrate_drift_allows_registered_fallback_exception(
    tmp_path: Path,
) -> None:
    target = tmp_path / "tests" / "test_hds_registered_fallback.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "POLICY = {'allow_mock_fallback': True}\n",
        encoding="utf-8",
    )
    ci_tiers = tmp_path / "ci_tiers.toml"
    _write_ci_tiers(
        ci_tiers,
        tests=[{"path": "tests/test_hds_registered_fallback.py", "tier": "fast-pr"}],
        exceptions=[
            {
                "exception_id": "HDS-FALLBACK-TEST",
                "kind": "fallback_allowance",
                "invariant_id": "HDS-MCG-TEST",
                "decision_id": "DL-HDS-9999",
                "max_count": 1,
                "path_globs": ["tests/test_hds_registered_fallback.py"],
                "fallback_flags": ["allow_mock_fallback"],
            }
        ],
    )
    decision_log = _write_decision_log(tmp_path / "decision-log.md")
    invariant_registry = _write_invariant_registry(
        tmp_path / "invariants.toml",
        temporary_exception_ids=["HDS-FALLBACK-TEST"],
    )

    payload = drift.build_substrate_drift_payload(
        repo_root=tmp_path,
        scan_paths=[target],
        ci_tiers_path=ci_tiers,
        decision_log_path=decision_log,
        invariant_registry_path=invariant_registry,
    )

    assert payload["status"] == "pass"
    assert payload["allow_fallback_count"] == 1
    assert payload["violations"] == []


def _write_ci_tiers(
    path: Path,
    *,
    tests: list[dict[str, str]],
    exceptions: list[dict[str, object]] | None = None,
    xfail_strict_count: int = 0,
) -> None:
    lines = [
        'schema_version = "policyos.hds_ci_tiers.v1"',
        'allowed_tiers = ["fast-pr", "integration-pr", "nightly", "weekly-closeout"]',
        "",
        "[anti_drift_baseline]",
        f"xfail_strict_count = {xfail_strict_count}",
        "",
    ]
    for row in tests:
        lines.extend(
            [
                "[[tests]]",
                f'path = "{row["path"]}"',
                f'tier = "{row["tier"]}"',
                'owner = "team-runtime-quality"',
                "",
            ]
        )
    for row in exceptions or []:
        lines.extend(
            [
                "[[temporary_exceptions]]",
                f'exception_id = "{row["exception_id"]}"',
                f'kind = "{row["kind"]}"',
                f'invariant_id = "{row["invariant_id"]}"',
                f'decision_id = "{row["decision_id"]}"',
                f"max_count = {row.get('max_count', 1)}",
                "path_globs = [" + ", ".join(f'"{item}"' for item in row["path_globs"]) + "]",
            ]
        )
        if "fallback_flags" in row:
            lines.append(
                "fallback_flags = ["
                + ", ".join(f'"{item}"' for item in row["fallback_flags"])
                + "]"
            )
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_invariant_registry(
    path: Path,
    *,
    temporary_exception_ids: list[str] | None = None,
) -> Path:
    exception_ids = temporary_exception_ids or []
    path.write_text(
        "\n".join(
            [
                "[[invariants]]",
                'invariant_id = "HDS-MCG-TEST"',
                "temporary_exception_ids = ["
                + ", ".join(f'"{item}"' for item in exception_ids)
                + "]",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _write_decision_log(
    path: Path,
    *,
    decision_id: str = "DL-HDS-9999",
    owner: str = "team-runtime-quality",
    invariant: str = "HDS-MCG-TEST",
    revisit_wave: str = "after Wave 2",
) -> Path:
    path.write_text(
        "\n".join(
            [
                "# Decision Log",
                "",
                "## Entries",
                "",
                f"### {decision_id} - temporary exception test",
                "",
                "- **Date**: 2026-05-15",
                "- **Context**: Test-only temporary exception context.",
                "- **Decision**: Test-only temporary exception decision.",
                "- **Affected ADR**: ADR-0149, ADR-0155",
                f"- **Affected invariant id or phase id**: {invariant}",
                f"- **Owner**: {owner}",
                "- **Reversibility**: reversible",
                "- **Revisit trigger**: Test trigger.",
                f"- **Revisit wave**: {revisit_wave}",
                "- **Promotion status**: log_only_pending_revisit",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _codes(payload: dict[str, object]) -> set[str]:
    violations = payload["violations"]
    assert isinstance(violations, list)
    return {str(row["code"]) for row in violations if isinstance(row, dict)}
