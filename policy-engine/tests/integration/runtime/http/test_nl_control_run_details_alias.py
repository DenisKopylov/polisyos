"""Serve a completed NL Control alias through its verified Core run owner."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.runtime.http import resource_binding
from polisyos.runtime.http.errors import RuntimeHTTPError
from tests._helpers.runtime_http import (
    build_runtime_api_env,
    close_runtime_api_env,
    submit_ordinary_nl_post,
)


def test_completed_nl_alias_reads_exact_core_owner_and_refuses_unverified_source(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served alias follows one completed job, never an unverified progress hint."""
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")

    def _forbid_gateway(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("simulated NL run must not construct a real gateway")

    monkeypatch.setattr(
        "polisyos.scientist.orchestration.llm.factory.GatewayLLMClient",
        _forbid_gateway,
    )
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.llm.factory.FallbackRouter",
        _forbid_gateway,
    )
    env = build_runtime_api_env(tmp_path, include_test_client=True)
    client = env["client"]
    assert client is not None
    try:
        with client:
            owner = submit_ordinary_nl_post(env)
            alias = str(owner["launch"]["run_id"])
            core_run_id = str(owner["run_id"])
            job_id = str(owner["job_id"])
            assert alias != core_run_id

            service = client.app.state._control_service
            context = owner["runtime_context"]
            with monkeypatch.context() as scoped:
                scoped.setattr(
                    resource_binding, "resolve_control_service", lambda _request: service
                )
                selected_alias, selected_tenant, selected_binding = (
                    resource_binding._resolve_completed_nl_control_alias(
                        object(),
                        context,
                        SimpleNamespace(tenant_id=env["tenant_a"], cell_id=env["cell_a"]),
                        control_run_id=alias,
                    )
                )
            assert selected_alias == alias
            assert selected_tenant == env["tenant_a"]
            assert selected_binding.core_run_id == core_run_id
            assert selected_binding.control_job_id == job_id

            read = client.get(f"/api/v1/runs/{alias}")
            assert read.status_code == 200, read.text
            served = read.json()["run"]
            assert served["run_id"] == core_run_id
            assert served["control_job_id"] == job_id
            assert served["tenant_id"] == env["tenant_a"]
            assert served["cell_id"] == env["cell_a"]
            assert served["method_execution_selection"]["status"] == "withheld"
            assert f'</api/v1/runs/{core_run_id}>; rel="self"' in read.headers["link"]

            with monkeypatch.context() as scoped:
                scoped.setattr(
                    resource_binding, "resolve_control_service", lambda _request: service
                )
                for tenant_id, cell_id in (
                    (env["tenant_b"], env["cell_a"]),
                    (env["tenant_a"], "other-cell"),
                ):
                    with pytest.raises(RuntimeHTTPError) as refusal:
                        resource_binding._resolve_completed_nl_control_alias(
                            object(),
                            context,
                            SimpleNamespace(tenant_id=tenant_id, cell_id=cell_id),
                            control_run_id=alias,
                        )
                    assert refusal.value.code == "authorization_binding_run_unresolved"

            def _missing_source(*_args: object, **_kwargs: object) -> None:
                raise ValueError("selected Core source removed")

            with monkeypatch.context() as removed:
                removed.setattr(
                    service, "resolve_completed_control_job_core_run_source", _missing_source
                )
                denied = client.get(f"/api/v1/runs/{alias}")
                assert denied.status_code == 403, denied.text
                assert denied.json()["code"] == "authorization_binding_run_unresolved"
                still_concrete = client.get(f"/api/v1/runs/{core_run_id}")
                assert still_concrete.status_code == 200, still_concrete.text
    finally:
        close_runtime_api_env(env)
