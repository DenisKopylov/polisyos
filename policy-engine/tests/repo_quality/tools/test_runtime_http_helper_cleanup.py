"""Verify Runtime fixture custody through the stock pytest teardown hook."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_PROBE = """\
import sys
from importlib import import_module

import pytest

names = ("_helpers.runtime_http", "tests._helpers.runtime_http")
assert all(name not in sys.modules for name in names)
first = import_module(FIRST_IMPORT)

import tests._helpers.runtime_http
import _helpers.runtime_http

pytest_plugins = ("tests._helpers.runtime_http",)
short = _helpers.runtime_http
long = tests._helpers.runtime_http
environments = {}
service_closes = []


def open_runtime(helper, name, tmp_path, pytestconfig):
    env = helper._build_runtime_api_env_for_fixture_data(
        {},
        cas_root=tmp_path / ".polisyos",
        core_run_id="R_str03_runtime_cleanup",
        tenant_a="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        cell_a="cell-a",
        include_test_client=True,
        app_kwargs={"repo_root": pytestconfig.rootpath},
    )
    client = env["client"]
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert not client.is_closed
    service = env["app"].state._control_service
    original_close = service.close

    def close():
        original_close()
        service_closes.append(name)

    service.close = close
    environments[name] = env
    return env


def test_live_runtime_then_ordinary_teardown(tmp_path, pytestconfig):
    open_runtime(long, "ordinary", tmp_path, pytestconfig)


class ExpectedSetupFailure(Exception):
    pass


@pytest.fixture
def failed_setup(tmp_path, pytestconfig):
    open_runtime(long, "failed_setup", tmp_path, pytestconfig)
    raise ExpectedSetupFailure


@pytest.mark.xfail(raises=ExpectedSetupFailure, strict=True)
def test_failed_setup_still_runs_teardown(failed_setup):
    pytest.fail("the deliberately failed setup reached the test body")


def test_all_resources_closed_and_explicit_close_is_idempotent():
    assert set(environments) == {"ordinary", "failed_setup"}
    for env in environments.values():
        assert env["client"].is_closed
        assert env["_runtime_api_env_closed"] is True
        with pytest.raises(RuntimeError, match="client has been closed"):
            env["client"].get("/health")
        short.close_runtime_api_env(env)
    assert service_closes == ["ordinary", "failed_setup"]


def test_all_import_spellings_share_the_fixture_owner():
    legacy = import_module("polisyos_tests_runtime_http_conftest")
    assert first is short is long is legacy
"""


@pytest.mark.parametrize("first_import", ["_helpers.runtime_http", "tests._helpers.runtime_http"])
def test_runtime_http_teardown_across_import_spellings(tmp_path: Path, first_import: str) -> None:
    """Both real import orders close clients and services in the standard teardown."""
    root = Path(__file__).resolve().parents[3]
    probe = tmp_path / "test_runtime_http_cleanup_probe.py"
    probe.write_text(_PROBE.replace("FIRST_IMPORT", repr(first_import)), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "tests.conftest",
            "-c",
            str(root / "pytest.ini"),
            "--basetemp",
            str(tmp_path / "child"),
            "--tb=short",
            str(probe),
        ],
        cwd=root,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(map(str, (root / "src", root, root / "tests"))),
            "PYTEST_ADDOPTS": "",
            "PYTEST_PLUGINS": "",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=130,
    )
    assert result.returncode == 0, result.stdout
    assert "3 passed, 1 xfailed" in result.stdout, result.stdout
