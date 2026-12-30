"""Actual WDI/Fabric transport against two test-owned, bounded source profiles."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import aiohttp
import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
    AcquisitionAuthorityError,
    LiveSourceExecutionEvidence,
)
from polisyos.data_forge.domains.catalog.knowledge.overlay import (
    ObservationProvenanceClass,
    derive_canonical_observations,
)
from polisyos.fabric.connectors.sources import http_base
from polisyos.runtime.quality import acquisition_timing as timing
from polisyos.runtime.quality.acquisition_executor import (
    LiveAcquisitionExecutionError,
    LiveCatalogExecutionConstraints,
    execute_live_catalog_acquisition,
)
from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteRecoveryRequired
from tests._helpers.lane01_wdi_profiles import (
    CPI_PROFILE,
    GDP_PROFILE,
    UNEMPLOYMENT_PROFILE,
    CandidateWDIProfile,
    build_fixture_wdi_authority,
    fixture_wdi_response,
)


def _constraints(
    profile: CandidateWDIProfile, *, country: str | None = None, year: int | None = None
):
    selected_year = profile.year if year is None else year
    return LiveCatalogExecutionConstraints(
        country_code=country or profile.country_code,
        start_year=selected_year,
        end_year=selected_year,
        page_size=1000,
        max_response_bytes=65_536,
        max_decompressed_bytes=65_536,
        timeout_cap_seconds=15.0,
        heartbeat_cap_seconds=5.0,
    )


@pytest.mark.parametrize(
    ("profile", "remaining_seconds", "fault"),
    [
        pytest.param(GDP_PROFILE, None, None, id="gdp-original-limit"),
        pytest.param(UNEMPLOYMENT_PROFILE, None, None, id="labor-original-limit"),
        pytest.param(GDP_PROFILE, 4.5, None, id="gdp-operation-limits-transport"),
        pytest.param(CPI_PROFILE, 4.5, None, id="cpi-operation-limits-transport"),
        pytest.param(CPI_PROFILE, 0.5, "expired", id="cpi-refuses-before-transport"),
        pytest.param(CPI_PROFILE, 0.1, "stall", id="cpi-cancels-in-flight-transport"),
        pytest.param(CPI_PROFILE, 4.5, "provider-timeout", id="cpi-keeps-provider-timeout"),
    ],
)
def test_native_connector_reopens_exact_profile_and_rejects_missing_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: CandidateWDIProfile,
    remaining_seconds: float | None,
    fault: str | None,
) -> None:
    authority, entry = build_fixture_wdi_authority(tmp_path / "repo", profile)
    body = fixture_wdi_response(profile)
    calls: list[tuple[str, str, dict[str, str]]] = []
    request_timeouts: list[float | None] = []
    session_timeouts: list[float | None] = []
    async_timeout = http_base._http_request_timeout
    worker_tick = 55.0
    transport_finished = False

    def observe_request_timeout(seconds: float | None) -> asyncio.Timeout:
        request_timeouts.append(seconds)
        return async_timeout(seconds)

    monkeypatch.setattr(http_base, "_http_request_timeout", observe_request_timeout)
    scope = None
    if remaining_seconds is not None:
        monkeypatch.setattr(timing, "time", SimpleNamespace(monotonic=lambda: worker_tick))
        now = datetime.now(UTC)
        attempt = timing.CandidateAcquisitionAttemptTime(
            limits=timing.CandidateAcquisitionTimeLimits(
                operation_timeout_seconds=remaining_seconds
            ),
            job_id="wdi-fixture",
            attempt=1,
            created_at=now,
            started_at=now,
        )
        attempt.enter("source_acquisition")
        scope = timing.candidate_acquisition_attempt_time(attempt)
        if fault == "expired":
            worker_tick += 1

    class Response:
        status = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

        async def read(self) -> bytes:
            return body

        def release(self) -> None:
            pass

        async def wait_for_close(self) -> None:
            pass

        def close(self) -> None:
            pass

    async def intercept(
        session: aiohttp.ClientSession, method: str, url: object, **kwargs: object
    ) -> Response:
        nonlocal transport_finished, worker_tick
        params = kwargs["params"]
        assert isinstance(params, Mapping)
        calls.append((method, str(url), {str(k): str(v) for k, v in params.items()}))
        session_timeouts.append(session.timeout.total)
        if fault == "stall":
            try:
                await asyncio.sleep(0.35)
            finally:
                worker_tick += 1
        if fault == "provider-timeout":
            raise TimeoutError("controlled upstream timeout")
        transport_finished = True
        return Response()

    def forbid_socket(*args: object, **kwargs: object) -> None:
        del args, kwargs
        pytest.fail("controlled WDI fixture attempted a network socket")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", intercept)
    monkeypatch.setattr(socket.socket, "connect", forbid_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", forbid_socket)
    store = FileSystemCAS(tmp_path / "cas")
    journal_path = tmp_path / "journal.jsonl"

    def acquire() -> LiveSourceExecutionEvidence:
        with scope if scope is not None else nullcontext():
            return execute_live_catalog_acquisition(
                authority=authority,
                entry_id=entry.entry_id,
                attempt_id="lane01-fixture-wdi-001",
                constraints=_constraints(profile),
                journal_path=journal_path,
                cas_root=tmp_path / "cas",
                artifact_store=store,
            )

    if fault is not None:
        error_type, code = (
            (LiveAcquisitionExecutionError, "retry_exhausted_error")
            if fault == "provider-timeout"
            else (AcquisitionRouteRecoveryRequired, "candidate_acquisition_deadline_exceeded")
        )
        with pytest.raises(error_type, match=code):
            acquire()
        rows = [json.loads(line) for line in journal_path.read_text().splitlines()]
        kinds = [row["event_kind"] for row in rows]
        assert kinds[0] == "request"
        assert kinds[-1] == "live_attempt_terminal"
        assert "raw_response" not in kinds
        assert rows[-1]["failure_code"] == code
        assert rows[-1]["response_admitted"] is False
        if fault == "expired":
            assert kinds == ["request", "live_attempt_terminal"]
            assert calls == request_timeouts == []
        else:
            assert len(calls) == 1
            assert "transport_attempt" in kinds
            assert request_timeouts == [pytest.approx(remaining_seconds, abs=0.02)]
        assert transport_finished is False
        return

    evidence = acquire()
    assert (
        evidence.authorization.budget.timeout_cap_seconds
        == _constraints(profile).timeout_cap_seconds
    )
    authorized = int(evidence.authorization.budget.timeout_seconds)
    assert session_timeouts == [authorized]
    if remaining_seconds is None:
        assert request_timeouts == [None]
    else:
        assert request_timeouts == [pytest.approx(remaining_seconds, abs=0.05)]
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert calls[0][1].endswith(f"/country/{profile.country_code}/indicator/{profile.indicator_id}")
    assert calls[0][2]["date"] == f"{profile.year}:{profile.year}"
    reader = FileSystemCAS(tmp_path / "cas")
    reopened = authority.resolve_live_source_execution(entry.entry_id, evidence, reader)
    assert reopened.row_count == 1
    assert reopened.data.iloc[0]["value"] == profile.fixture_value
    assert reopened.data.iloc[0]["country_code"] == profile.country_code
    assert reopened.data.iloc[0]["year"] == profile.year

    normalized = authority.resolve_live_source_body(entry.entry_id, evidence, reader)
    (observation,) = derive_canonical_observations(
        normalized,
        passport=SimpleNamespace(
            epoch_id=1,
            source_watermark=evidence.raw_body_sha256,
            dataset_version="controlled-test-release",
            observation_class=(
                ObservationProvenanceClass.MODEL_OUTPUT
                if profile is UNEMPLOYMENT_PROFILE
                else ObservationProvenanceClass.OBSERVED
            ),
        ),
        registration=authority.resolve(entry.entry_id).registration,
    )
    expected = (
        profile.fixture_value / 100 if profile is UNEMPLOYMENT_PROFILE else profile.fixture_value
    )
    assert observation.value == pytest.approx(expected)
    assert (observation.country_code, observation.year) == (profile.country_code, profile.year)
    if profile is UNEMPLOYMENT_PROFILE:
        assert observation.observation_class is ObservationProvenanceClass.MODEL_OUTPUT

    normalized_blob = store._member_path(evidence.normalized_data_artifact_id, "blob", None)
    assert normalized_blob.is_file()
    normalized_blob.unlink()
    with pytest.raises(AcquisitionAuthorityError, match="live_artifact_unresolved") as refused:
        authority.resolve_live_source_execution(entry.entry_id, evidence, reader)
    assert str(refused.value) == f"live_artifact_unresolved: {evidence.normalized_data_artifact_id}"


@pytest.mark.parametrize("profile", [GDP_PROFILE, UNEMPLOYMENT_PROFILE])
@pytest.mark.parametrize("mismatch", ["country", "period"])
def test_wrong_scope_is_refused_before_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: CandidateWDIProfile, mismatch: str
) -> None:
    authority, entry = build_fixture_wdi_authority(tmp_path / "repo", profile)

    async def refuse_transport(*args: object, **kwargs: object):
        del args, kwargs
        pytest.fail("out-of-scope source reached transport")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", refuse_transport)
    constraints = (
        _constraints(profile, country="DEU")
        if mismatch == "country"
        else _constraints(profile, year=2023)
    )
    with pytest.raises(LiveAcquisitionExecutionError, match="outside_authority_"):
        execute_live_catalog_acquisition(
            authority=authority,
            entry_id=entry.entry_id,
            attempt_id="lane01-fixture-wdi-001",
            constraints=constraints,
            journal_path=tmp_path / "journal.jsonl",
            cas_root=tmp_path / "cas",
            artifact_store=FileSystemCAS(tmp_path / "cas"),
        )
