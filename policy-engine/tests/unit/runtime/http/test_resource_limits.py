"""Exercise the advertised and enforced sizes with deployment overrides."""

import asyncio

import pytest
from starlette.requests import Request

from polisyos.core.contracts import (
    CONSTRAINT_STORE_CAPACITY_DEFAULT,
    CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
    JSON_SAFE_INTEGER_MAX,
    NL_RESOURCE_EDITION_APPROVED_V2,
    NL_RESOURCE_EDITION_V1,
    NaturalLanguageRunRequest,
    resolve_constraint_store_capacity,
    verify_limit,
)
from polisyos.runtime.http.authz_middleware import _capture_and_replay_body
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.resource_binding import _resolve_body_ceiling
from polisyos.runtime.http.resource_limits import (
    authorization_body_limit,
    constraint_store_capacity_profile,
    nl_execution_limits,
    nl_execution_profile,
    nl_resource_edition,
    nl_resume_audit_read_profile,
    require_nl_request_within_edition,
    runtime_constraints,
)
from polisyos.runtime.http.services.artifact_inspector import _normalize_preview_limit


def test_live_ceilings_apply_to_discovery_and_execution(monkeypatch):
    for n in (2, 5):
        monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS", str(n))
        monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", str(n + 1))
        monkeypatch.setenv("POLISYOS_RUNTIME_PREVIEW_MAX_BYTES", str(n * 1024))
        assert runtime_constraints() == {
            "nl_resource_edition": NL_RESOURCE_EDITION_V1,
            "max_parallel_models": n,
            "max_nl_iterations": n + 1,
            "artifact_preview_max_bytes": n * 1024,
        }
        assert nl_execution_limits(10, 16) == (n + 1, n)
        assert nl_execution_limits(1, 1) == (1, 1)
        assert _normalize_preview_limit(12000, default_value=12000) == n * 1024
        assert _normalize_preview_limit(1024, default_value=12000) == 1024
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", "10000")
    assert nl_execution_limits(100, 10) == (10, 5)
    monkeypatch.setenv("POLISYOS_RUNTIME_PREVIEW_MAX_BYTES", "1")
    with pytest.raises(ValueError):
        runtime_constraints()

    from polisyos.runtime.http.app import RuntimeBootstrapError, create_runtime_api_app

    with pytest.raises(RuntimeBootstrapError, match="capacity profile"):
        create_runtime_api_app()


def test_nl_resume_audit_profile_is_independent_and_operator_configurable(monkeypatch):
    window_setting = "POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW"
    page_setting = "POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE"
    monkeypatch.delenv(window_setting, raising=False)
    monkeypatch.delenv(page_setting, raising=False)

    default = nl_resume_audit_read_profile()
    assert (default.history_window_size, default.page_size) == (2, 16)

    monkeypatch.setenv(window_setting, "4")
    monkeypatch.setenv(page_setting, "8")
    configured = nl_resume_audit_read_profile()
    assert (configured.history_window_size, configured.page_size) == (4, 8)
    assert configured != default

    monkeypatch.setenv(page_setting, "65")
    monkeypatch.setenv(window_setting, "2")
    wide_page = nl_resume_audit_read_profile()
    assert (wide_page.history_window_size, wide_page.page_size) == (2, 65)

    monkeypatch.setenv(page_setting, "8")
    monkeypatch.setenv(window_setting, "70")
    wide_window = nl_resume_audit_read_profile()
    assert (wide_window.history_window_size, wide_window.page_size) == (70, 8)

    monkeypatch.setenv(page_setting, str(JSON_SAFE_INTEGER_MAX + 1))
    with pytest.raises(ValueError):
        nl_resume_audit_read_profile()

    monkeypatch.setenv(window_setting, "0")
    with pytest.raises(ValueError, match="positive"):
        nl_resume_audit_read_profile()


def test_constraint_store_capacity_is_server_owned_and_versioned(monkeypatch, tmp_path):
    from polisyos.runtime.http.app import RuntimeBootstrapError, create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerConfig
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService

    setting = "POLISYOS_RUNTIME_CONSTRAINT_STORE_MAX_RECORDS"
    monkeypatch.delenv(setting, raising=False)
    default = constraint_store_capacity_profile()
    assert (
        default.operation,
        default.unit,
        default.profile_version,
        default.effective,
        default.limiting_sources,
    ) == (
        "constraint_store_snapshot",
        "constraint_records",
        CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
        CONSTRAINT_STORE_CAPACITY_DEFAULT,
        ("constraint_store_owner",),
    )

    monkeypatch.setenv(setting, "128")
    selected = constraint_store_capacity_profile()
    config = RuntimeContainerConfig(
        cas_root=tmp_path / "cas",
        core_runs_root=tmp_path / "runs",
    )
    assert selected.effective == 128
    assert config.constraint_store_capacity_profile == selected
    with pytest.raises(ValueError, match="runtime_constraint_store_capacity_profile_invalid"):
        RuntimeContainerConfig(
            cas_root=tmp_path / "cas-tampered",
            core_runs_root=tmp_path / "runs-tampered",
            constraint_store_capacity_profile=selected.model_copy(update={"effective": 40}),
        )

    self_consistent_profiles = (
        resolve_constraint_store_capacity(
            constraints={"constraint_store_owner": 9999},
            profile_version=CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION,
        ),
        resolve_constraint_store_capacity(
            constraints={"constraint_store_owner": 9999},
            profile_version="policyos.gy.constraint_store_capacity.foreign.v9",
        ),
    )
    for index, profile in enumerate(self_consistent_profiles):
        with pytest.raises(ValueError, match="runtime_constraint_store_capacity_profile_invalid"):
            RuntimeContainerConfig(
                cas_root=tmp_path / f"cas-self-consistent-{index}",
                core_runs_root=tmp_path / f"runs-self-consistent-{index}",
                constraint_store_capacity_profile=profile,
            )
        with pytest.raises(
            ValueError,
            match="control_constraint_store_capacity_profile_invalid",
        ):
            ControlPlaneService(
                cas_root=tmp_path / f"direct-service-cas-{index}",
                core_runs_root=tmp_path / f"direct-service-runs-{index}",
                constraint_store_capacity_profile=profile,
            )

    with pytest.raises(ValueError, match="runtime_constraint_store_capacity_not_established"):
        RuntimeContainerConfig(
            cas_root=tmp_path / "cas-unknown",
            core_runs_root=tmp_path / "runs-unknown",
            constraint_store_capacity_profile=resolve_constraint_store_capacity(
                constraints={"unresolved_server_owner": None}
            ),
        )

    for invalid in ("0", "-1", "not-an-integer", str(JSON_SAFE_INTEGER_MAX + 1)):
        monkeypatch.setenv(setting, invalid)
        with pytest.raises(ValueError):
            constraint_store_capacity_profile()
        with pytest.raises(RuntimeBootstrapError, match="capacity profile"):
            create_runtime_api_app()


def test_nl_expansion_requires_complete_explicit_edition(monkeypatch):
    for setting in (
        "POLISYOS_RUNTIME_NL_LIMIT_EDITION",
        "POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS",
        "POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS",
        "POLISYOS_RUNTIME_NL_MAX_ITERATIONS",
        "POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS",
        "POLISYOS_RUNTIME_PREVIEW_MAX_BYTES",
    ):
        monkeypatch.delenv(setting, raising=False)

    assert nl_resource_edition().profile_version == NL_RESOURCE_EDITION_V1
    assert require_nl_request_within_edition(10, 16).profile_version == NL_RESOURCE_EDITION_V1
    with pytest.raises(ValueError, match="exceeds_selected_resource_edition"):
        require_nl_request_within_edition(11, 1)
    with pytest.raises(ValueError, match="exceeds_selected_resource_edition"):
        require_nl_request_within_edition(1, 17)
    with pytest.raises(ValueError, match="invalid"):
        require_nl_request_within_edition(True, 1)
    with pytest.raises(ValueError, match="invalid"):
        require_nl_request_within_edition(1, JSON_SAFE_INTEGER_MAX + 1)

    monkeypatch.setenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS", "24")
    with pytest.raises(ValueError, match="explicit_edition"):
        nl_resource_edition()
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_LIMIT_EDITION", NL_RESOURCE_EDITION_APPROVED_V2)
    with pytest.raises(ValueError, match="APPROVED_MAX_PARALLEL_MODELS is required"):
        nl_resource_edition()
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS", "48")
    assert nl_resource_edition().profile_version == NL_RESOURCE_EDITION_APPROVED_V2
    assert runtime_constraints() == {
        "nl_resource_edition": NL_RESOURCE_EDITION_APPROVED_V2,
        "max_parallel_models": 48,
        "max_nl_iterations": 24,
        "artifact_preview_max_bytes": 2_000_000,
    }
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS", "0")
    with pytest.raises(ValueError, match="positive JSON-safe integer"):
        nl_resource_edition()


def test_nl_request_bounds_and_saved_profile_replay_use_selected_edition(monkeypatch):
    for setting in (
        "POLISYOS_RUNTIME_NL_MAX_ITERATIONS",
        "POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS",
    ):
        monkeypatch.delenv(setting, raising=False)
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_LIMIT_EDITION", NL_RESOURCE_EDITION_APPROVED_V2)
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS", "24")
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS", "48")

    request = NaturalLanguageRunRequest(
        request="Assess the policy options.",
        max_iterations=24,
        max_parallel_models=48,
    )
    selected = require_nl_request_within_edition(
        request.max_iterations, request.max_parallel_models
    )
    assert selected.profile_version == NL_RESOURCE_EDITION_APPROVED_V2
    iteration_profile, parallel_profile = nl_execution_profile(24, 48)
    assert iteration_profile.profile_version == NL_RESOURCE_EDITION_APPROVED_V2
    assert parallel_profile.profile_version == NL_RESOURCE_EDITION_APPROVED_V2
    assert (iteration_profile.effective, parallel_profile.effective) == (24, 48)

    # Historical profiles are reconciled against their saved inputs and edition,
    # independently of the currently selected edition for fresh work.
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_LIMIT_EDITION", NL_RESOURCE_EDITION_V1)
    monkeypatch.delenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS")
    monkeypatch.delenv("POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS")
    assert (
        verify_limit(
            iteration_profile,
            operation="nl.iterations",
            unit="iterations",
            constraints=dict(iteration_profile.constraints),
            profile_version=iteration_profile.profile_version,
            requested=iteration_profile.requested,
        )
        == iteration_profile
    )
    assert (
        verify_limit(
            parallel_profile,
            operation="nl.parallel",
            unit="models",
            constraints=dict(parallel_profile.constraints),
            profile_version=parallel_profile.profile_version,
            requested=parallel_profile.requested,
        )
        == parallel_profile
    )
    with pytest.raises(ValueError, match="resource profile or capacity decision mismatch"):
        verify_limit(
            iteration_profile.model_copy(update={"profile_version": NL_RESOURCE_EDITION_V1}),
            operation="nl.iterations",
            unit="iterations",
            constraints={"edition": 24, "deployment": 24},
            profile_version=NL_RESOURCE_EDITION_APPROVED_V2,
            requested=24,
        )
    with pytest.raises(ValueError, match="exceeds_selected_resource_edition"):
        require_nl_request_within_edition(24, 48)
    with pytest.raises(ValueError):
        NaturalLanguageRunRequest(request="Strict request fields", max_iterations="24")


def test_legacy_nl_profiles_keep_their_saved_v1_shape(monkeypatch):
    for setting in (
        "POLISYOS_RUNTIME_NL_LIMIT_EDITION",
        "POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS",
        "POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS",
    ):
        monkeypatch.delenv(setting, raising=False)
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", "7")
    monkeypatch.setenv("POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS", "20")

    iteration_profile, parallel_profile = nl_execution_profile(9, 12)

    assert iteration_profile.profile_version == "v1"
    assert dict(iteration_profile.constraints) == {"protocol": 10, "deployment": 7}
    assert iteration_profile.effective == 7
    assert parallel_profile.profile_version == "v1"
    assert dict(parallel_profile.constraints) == {"protocol": 16, "deployment": 20}
    assert parallel_profile.effective == 12
    assert (
        verify_limit(
            iteration_profile,
            operation="nl.iterations",
            unit="iterations",
            constraints={"protocol": 10, "deployment": 7},
            profile_version="v1",
            requested=9,
        )
        == iteration_profile
    )


def test_chunked_input_uses_the_bound_ceiling_on_replay(monkeypatch):
    monkeypatch.setenv("POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES", "4")
    selected = authorization_body_limit()
    monkeypatch.setenv("POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES", "3")
    assert _resolve_body_ceiling(None) == 3
    assert _resolve_body_ceiling(selected) == 4

    async def run(limit):
        chunks = iter([b"a", b"bc", b"d"])

        async def receive():
            chunk = next(chunks)
            return {"type": "http.request", "body": chunk, "more_body": chunk != b"d"}

        body, replay = await _capture_and_replay_body(
            Request({"type": "http", "headers": []}), receive, ceiling=limit
        )
        assert (await replay())["body"] == body == b"abcd"
        assert (await replay())["body"] == b""

    asyncio.run(run(_resolve_body_ceiling(selected)))
    with pytest.raises(RuntimeHTTPError) as caught:
        asyncio.run(run(_resolve_body_ceiling(None)))
    assert caught.value.status_code == 413
